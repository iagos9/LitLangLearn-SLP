"""Deep C01 acceptance closure regressions for C01-F01, C01-F02, and C01-F03.

Covers:
- C01-F01: Cross-instance stale objects, real concurrent OS subprocess workers,
  retry-history/duplicate-attempt preservation, reconciliation interleavings, restart
  persistence, lock contention fail-closed, and durable-write rollback.
- C01-F02: Missing/changed checker provenance (prompt_sha256, settings_sha256, provider,
  model_id, code_revision, session_id, payload/response hashes) enforced across
  verify, review, final_validate, and stage; legitimate partial-batch aggregation and
  explanation-only carry-forward reuse with explicit provenance; zero grading leaks.
- C01-F03: Authoritative flags.json loading/binding, omission/duplicate/tamper holds,
  and post-packet flag additions & disposition updates invalidating final_validate & stage.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

IMPL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL_ROOT / "src"))
sys.path.insert(0, str(IMPL_ROOT / "tests"))

from slp_pipeline.appraisal import (  # noqa: E402
    append_flag_disposition,
    create_flag,
    load_authoritative_flags,
    record_flag_disposition,
    record_persistent_flag,
)
from slp_pipeline.bundle import freeze_candidate_bytes  # noqa: E402
from slp_pipeline.canonical import PipelineError, write_canonical_json_atomic  # noqa: E402
from slp_pipeline.check import (  # noqa: E402
    aggregate_checker_receipts,
    build_check_request,
    validate_and_build_checker_receipt,
    verify_checker_receipt_for_candidate,
)
from slp_pipeline.export import final_validate_approved_candidate, stage_approved_candidate  # noqa: E402
from slp_pipeline.gates import run_actual_app_validator  # noqa: E402
from slp_pipeline.ledger import BudgetLedger  # noqa: E402
from slp_pipeline.review import build_review_packet  # noqa: E402
from test_gates import APP_ROOT  # noqa: E402
from test_review_export import _build_full_fixture_state  # noqa: E402
from test_safeguards import HAS_SPACY, _make_agreeing_checker_items  # noqa: E402

_CONCURRENT_RESERVE_WORKER = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from slp_pipeline.canonical import PipelineError
from slp_pipeline.ledger import BudgetLedger

ledger_path = Path(sys.argv[2])
attempt_id = sys.argv[3]
candidate_id = sys.argv[4]
call_kind = sys.argv[5]
item_id = sys.argv[6]
bound = sys.argv[7]

led = BudgetLedger(ledger_path, lock_timeout_seconds=10.0)
try:
    led.reserve_call(
        attempt_id=attempt_id,
        candidate_id=candidate_id,
        role="draft",
        call_kind=call_kind,
        item_ids=[item_id],
        provider="fixture",
        model_id="fixture",
        estimated_upper_bound_usd=bound,
    )
    print(json.dumps({"ok": True, "attempt_id": attempt_id}))
except PipelineError as exc:
    print(json.dumps({"ok": False, "attempt_id": attempt_id, "code": exc.diagnostic_code}))
"""

_HOLD_LOCK_WORKER = """
import os, sys, time
from pathlib import Path
lock_path = Path(sys.argv[1])
ready_path = Path(sys.argv[2])
lock_path.parent.mkdir(parents=True, exist_ok=True)
fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
if os.name == "nt":
    import msvcrt
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
ready_path.write_text("LOCKED", encoding="utf-8")
time.sleep(2.0)
if os.name == "nt":
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    fcntl.flock(fd, fcntl.LOCK_UN)
os.close(fd)
"""


class TestC01F01LedgerTransactions(unittest.TestCase):
    """C01-F01: Durable cross-instance and cross-process BudgetLedger transactions."""

    def test_c01_f01_stale_instances_preserve_cap_retries_and_reconcile_interleaving(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-c01-f01-stale-") as td:
            path = Path(td) / "ledger.json"
            first, stale = BudgetLedger(path), BudgetLedger(path)
            common = dict(
                role="draft",
                call_kind="initial",
                provider="fixture",
                model_id="fixture",
                estimated_upper_bound_usd="0.60",
            )
            first.reserve_call(attempt_id="one", candidate_id="cand-a", item_ids=["i1"], **common)

            # Exact C01-F01 probe: stale instance sees committed $0.60 and fails closed!
            with self.assertRaises(PipelineError) as cm_cap:
                stale.reserve_call(attempt_id="two", candidate_id="cand-b", item_ids=["i2"], **common)
            self.assertEqual(cm_cap.exception.hold_stage, "cost_hold")
            self.assertEqual(cm_cap.exception.diagnostic_code, "aggregate_cap_exceeded")

            # Duplicate attempt_id and duplicate initial item on stale instance fail closed
            with self.assertRaises(PipelineError) as cm_dup_aid:
                stale.reserve_call(
                    attempt_id="one", candidate_id="cand-a", role="draft", call_kind="initial",
                    item_ids=["i9"], provider="fixture", model_id="fixture", estimated_upper_bound_usd="0.05",
                )
            self.assertEqual(cm_dup_aid.exception.diagnostic_code, "duplicate_attempt_id")

            with self.assertRaises(PipelineError) as cm_dup_item:
                stale.reserve_call(
                    attempt_id="one-overlap", candidate_id="cand-a", role="draft", call_kind="initial",
                    item_ids=["i1"], provider="fixture", model_id="fixture", estimated_upper_bound_usd="0.05",
                )
            self.assertEqual(cm_dup_item.exception.diagnostic_code, "duplicate_initial_item_attempt")

            # Stale instance reserves cand-a's single repair slot ($0.10); first then cannot take a second repair!
            stale.reserve_call(
                attempt_id="rep-1", candidate_id="cand-a", role="draft", call_kind="repair",
                item_ids=["i1"], provider="fixture", model_id="fixture", estimated_upper_bound_usd="0.10",
            )
            with self.assertRaises(PipelineError) as cm_rep:
                first.reserve_call(
                    attempt_id="rep-2", candidate_id="cand-a", role="draft", call_kind="repair",
                    item_ids=["i1"], provider="fixture", model_id="fixture", estimated_upper_bound_usd="0.05",
                )
            self.assertEqual(cm_rep.exception.diagnostic_code, "retry_limit_exhausted")

            # Interleaved reconciliation on stale instance 'first' MUST preserve 'rep-1' reserved by 'stale'!
            first.reconcile_call("one", outcome="pass", actual_charge_usd="0.15")
            restarted = BudgetLedger(path)
            summary = restarted.summarize()
            self.assertEqual(summary["total_calls"], 2)
            self.assertEqual(summary["known_charges_usd"], "0.15")
            self.assertEqual(summary["unresolved_reservations_usd"], "0.10")
            self.assertEqual(summary["total_exposure_usd"], "0.25")
            self.assertEqual(summary["remaining_headroom_usd"], "0.75")
            self.assertEqual(summary["total_actual_usd"], "unknown")
            self.assertEqual(summary["revision"], 3)

            # Reconciling rep-1 completes all calls -> total_actual_usd transitions from unknown to 0.23
            stale.reconcile_call("rep-1", outcome="fail", actual_charge_usd="0.08")
            final_snap = first.summarize()
            self.assertEqual(final_snap["total_calls"], 2)
            self.assertEqual(final_snap["total_actual_usd"], "0.23")
            self.assertEqual(final_snap["remaining_headroom_usd"], "0.77")
            self.assertEqual(final_snap["revision"], 4)

    def test_c01_f01_concurrent_os_processes_never_exceed_cap_or_lose_updates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-c01-f01-mp-") as td:
            ledger_path = Path(td) / "ledger.json"
            src_dir = str(IMPL_ROOT / "src")

            # Wave 1: 6 concurrent OS processes each request $0.30 (total $1.80 vs $1.00 cap)
            procs = [
                subprocess.Popen(
                    [
                        sys.executable, "-c", _CONCURRENT_RESERVE_WORKER,
                        src_dir, str(ledger_path), f"w1-att-{i}", f"cand-{i}", "initial", f"item-{i}", "0.30",
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                )
                for i in range(6)
            ]
            outcomes = []
            for p in procs:
                out, err = p.communicate(timeout=30)
                self.assertEqual(p.returncode, 0, f"Worker crashed: {err}")
                outcomes.append(json.loads(out.strip()))

            ok_count = sum(1 for o in outcomes if o["ok"])
            cap_denied = [o for o in outcomes if not o["ok"] and o["code"] == "aggregate_cap_exceeded"]
            self.assertEqual(ok_count, 3, f"Expected exactly 3/$0.90 authorized, got {outcomes}")
            self.assertEqual(len(cap_denied), 3, f"Expected 3 cap denials, got {outcomes}")

            snap = BudgetLedger(ledger_path).summarize()
            self.assertEqual(snap["total_calls"], 3)
            self.assertEqual(snap["total_exposure_usd"], "0.90")
            self.assertEqual(snap["remaining_headroom_usd"], "0.10")

            # Wave 2: 4 concurrent OS processes compete for cand-0's SINGLE repair slot ($0.02 each)
            rep_procs = [
                subprocess.Popen(
                    [
                        sys.executable, "-c", _CONCURRENT_RESERVE_WORKER,
                        src_dir, str(ledger_path), f"w2-rep-{i}", "cand-0", "repair", "item-0", "0.02",
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                )
                for i in range(4)
            ]
            rep_outcomes = []
            for p in rep_procs:
                out, err = p.communicate(timeout=30)
                self.assertEqual(p.returncode, 0, f"Repair worker crashed: {err}")
                rep_outcomes.append(json.loads(out.strip()))

            self.assertEqual(sum(1 for o in rep_outcomes if o["ok"]), 1, rep_outcomes)
            self.assertEqual(
                sum(1 for o in rep_outcomes if not o["ok"] and o["code"] == "retry_limit_exhausted"),
                3,
                rep_outcomes,
            )
            snap2 = BudgetLedger(ledger_path).summarize()
            self.assertEqual(snap2["total_calls"], 4)
            self.assertEqual(snap2["total_exposure_usd"], "0.92")

    def test_c01_f01_lock_contention_and_write_failure_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-c01-f01-lock-") as td:
            ledger_path = Path(td) / "ledger.json"
            lock_path = Path(td) / "ledger.json.lock"
            ready_path = Path(td) / "ready.flag"

            # 1. External process holds exclusive OS lock -> BudgetLedger fails closed with ledger_lock_contention
            holder = subprocess.Popen(
                [sys.executable, "-c", _HOLD_LOCK_WORKER, str(lock_path), str(ready_path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                import time
                for _ in range(100):
                    if ready_path.exists():
                        break
                    time.sleep(0.02)
                self.assertTrue(ready_path.exists(), "Lock holder did not signal readiness")

                with self.assertRaises(PipelineError) as cm_lock:
                    BudgetLedger(ledger_path, lock_timeout_seconds=0.15)
                self.assertEqual(cm_lock.exception.hold_stage, "cost_hold")
                self.assertEqual(cm_lock.exception.diagnostic_code, "ledger_lock_contention")
            finally:
                holder.communicate(timeout=10)

            # 2. Failed atomic write during reserve_call rolls back and fails closed (no unpersisted authorization)
            led = BudgetLedger(ledger_path)
            with mock.patch("slp_pipeline.ledger.write_canonical_json_atomic", side_effect=OSError("disk full")):
                with self.assertRaises(PipelineError) as cm_w:
                    led.reserve_call(
                        attempt_id="fail-write", candidate_id="cand-a", role="draft", call_kind="initial",
                        item_ids=["i1"], provider="fixture", model_id="fixture", estimated_upper_bound_usd="0.10",
                    )
            self.assertEqual(cm_w.exception.hold_stage, "cost_hold")
            self.assertEqual(cm_w.exception.diagnostic_code, "ledger_write_failed")
            self.assertEqual(led.summarize()["total_calls"], 0)
            self.assertFalse(ledger_path.exists())


class TestC01F02AndF03DownstreamGates(unittest.TestCase):
    """C01-F02 (checker provenance & aggregation) and C01-F03 (authoritative flags & invalidation)."""

    def setUp(self) -> None:
        if not APP_ROOT.exists():
            self.skipTest(f"Read-only APP_ROOT not present at {APP_ROOT}")
        if not HAS_SPACY:
            self.skipTest("spaCy en_core_web_sm not installed in this Python interpreter")

    def test_c01_f02_missing_and_changed_provenance_blocked_at_review_final_and_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-c01-f02-neg-") as td:
            st = _build_full_fixture_state(Path(td) / "priv")
            req = build_check_request(st["bundle"], st["prep"])
            accepted_contract = {
                "provider": "deepseek-sim",
                "model_id": "deepseek-flash-sim",
                "settings_sha256": "sim-settings-1",
                "code_revision": "test-a13",
                "mode": "simulated",
            }
            # Baseline valid final_validate succeeds with matching contract
            fin = final_validate_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                expected_checker_contract=accepted_contract,
            )
            self.assertEqual(fin["final_receipt"]["outcome"], "pass")

            # 1. Missing any required provenance field fails at verify, review, final_validate, AND stage
            for missing_key in ("prompt_sha256", "settings_sha256", "provider", "model_id", "code_revision", "session_id"):
                with self.subTest(missing_key=missing_key):
                    bad_chk = copy.deepcopy(st["chk_receipt"])
                    bad_chk.pop(missing_key)
                    bad_chk_p = Path(td) / f"chk-missing-{missing_key}.json"
                    bad_chk_sha, _ = write_canonical_json_atomic(bad_chk_p, bad_chk)

                    with self.assertRaises(PipelineError) as cm_v:
                        verify_checker_receipt_for_candidate(bad_chk, req, st["cid"])
                    self.assertEqual(cm_v.exception.diagnostic_code, "incomplete_checker_provenance")

                    with self.assertRaises(PipelineError) as cm_r:
                        build_review_packet(
                            private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                            prepared=st["prep"], provenance_path=st["prov_p"],
                            checker_receipt_path=bad_chk_p, structural_receipt_path=st["struct_p"],
                            flags=None,
                        )
                    self.assertEqual(cm_r.exception.diagnostic_code, "incomplete_checker_provenance")

                    # Even if someone forged review_packet & decision hashes to match bad_chk, final_validate rejects!
                    forged_pkt = copy.deepcopy(st["pkt_res"]["review_packet"])
                    forged_pkt["checker_receipt_sha256"] = bad_chk_sha
                    forged_pkt_p = Path(td) / f"pkt-missing-{missing_key}.json"
                    forged_pkt_sha, _ = write_canonical_json_atomic(forged_pkt_p, forged_pkt)
                    forged_dec_p = Path(td) / f"dec-missing-{missing_key}.json"
                    write_canonical_json_atomic(
                        forged_dec_p,
                        dict(st["dec_obj"], review_packet_sha256=forged_pkt_sha, checker_receipt_sha256=bad_chk_sha),
                    )
                    with self.assertRaises(PipelineError) as cm_f:
                        final_validate_approved_candidate(
                            private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                            candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                            source_path=st["src_p"], checker_receipt_path=bad_chk_p,
                            review_packet_path=forged_pkt_p, decision_path=forged_dec_p,
                        )
                    self.assertEqual(cm_f.exception.diagnostic_code, "incomplete_checker_provenance")

            # 2. Stale/changed prompt_sha256 AND tampered batch payload_sha256 fail closed even without explicit contract
            stale_prompt_chk = copy.deepcopy(st["chk_receipt"])
            stale_prompt_chk["prompt_sha256"] = "0" * 64
            stale_prompt_p = Path(td) / "chk-stale-prompt.json"
            write_canonical_json_atomic(stale_prompt_p, stale_prompt_chk)
            with self.assertRaises(PipelineError) as cm_pr:
                build_review_packet(
                    private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                    prepared=st["prep"], provenance_path=st["prov_p"],
                    checker_receipt_path=stale_prompt_p, structural_receipt_path=st["struct_p"],
                )
            self.assertEqual(cm_pr.exception.diagnostic_code, "checker_prompt_hash_mismatch")

            tampered_payload_chk = copy.deepcopy(st["chk_receipt"])
            tampered_payload_chk["payload_sha256"] = "f" * 64
            tampered_payload_chk["input_sha256s"]["payload_sha256"] = "f" * 64
            with self.assertRaises(PipelineError) as cm_pl:
                verify_checker_receipt_for_candidate(tampered_payload_chk, req, st["cid"])
            self.assertEqual(cm_pl.exception.diagnostic_code, "checker_payload_hash_mismatch")

            # 3. Changed expected provider / model_id / settings_sha256 fails closed at review, final_validate, AND stage!
            for field, alt_val in (
                ("provider", "other-provider"),
                ("model_id", "different-model"),
                ("settings_sha256", "changed-settings-2"),
            ):
                wrong_contract = dict(accepted_contract, **{field: alt_val})
                with self.subTest(changed_contract_field=field):
                    with self.assertRaises(PipelineError) as cm_cr:
                        build_review_packet(
                            private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                            prepared=st["prep"], provenance_path=st["prov_p"],
                            checker_receipt_path=st["chk_p"], structural_receipt_path=st["struct_p"],
                            expected_checker_contract=wrong_contract,
                        )
                    self.assertEqual(cm_cr.exception.diagnostic_code, "checker_provenance_mismatch")

                    with self.assertRaises(PipelineError) as cm_cf:
                        final_validate_approved_candidate(
                            private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                            candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                            source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                            review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                            expected_checker_contract=wrong_contract,
                        )
                    self.assertEqual(cm_cf.exception.diagnostic_code, "checker_provenance_mismatch")

                    with self.assertRaises(PipelineError) as cm_cs:
                        stage_approved_candidate(
                            private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                            candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                            source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                            review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                            final_receipt_path=fin["final_receipt_path"], gate_mode="fixture",
                            expected_checker_contract=wrong_contract,
                        )
                    self.assertEqual(cm_cs.exception.diagnostic_code, "checker_provenance_mismatch")

    def test_c01_f02_partial_batch_aggregation_and_explanation_carry_forward_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-c01-f02-agg-") as td:
            st = _build_full_fixture_state(Path(td) / "priv")
            all_items = _make_agreeing_checker_items(st["bundle"], st["prep"])
            part1_ids = [r["item_id"] for r in all_items[:5]]
            part2_ids = [r["item_id"] for r in all_items[5:]]

            req1 = build_check_request(st["bundle"], st["prep"], item_ids=part1_ids)
            req2 = build_check_request(st["bundle"], st["prep"], item_ids=part2_ids)
            full_req = build_check_request(st["bundle"], st["prep"])
            # Blind requests contain zero candidate_sha256 or grading keys
            self.assertNotIn("candidate_sha256", json.dumps(req1["request"]))
            self.assertNotIn("correct_option_id", json.dumps(req2["request"]))

            rec1 = validate_and_build_checker_receipt(
                check_request=req1, response_payload={"items": all_items[:5]},
                candidate_id=st["cid"], candidate_sha256=st["cand_sha"], mode="simulated",
                code_revision="rev-agg", provider="deepseek-sim", model_id="deepseek-flash-sim",
                session_id="sess-part-1", settings_sha256="set-agg-1", charged_usd="0.001",
            )
            rec2 = validate_and_build_checker_receipt(
                check_request=req2, response_payload={"items": all_items[5:]},
                candidate_id=st["cid"], candidate_sha256=st["cand_sha"], mode="simulated",
                code_revision="rev-agg", provider="deepseek-sim", model_id="deepseek-flash-sim",
                session_id="sess-part-2", settings_sha256="set-agg-1", charged_usd="0.001",
            )
            rec1_p, rec2_p = Path(td) / "rec1.json", Path(td) / "rec2.json"
            rec1_sha, _ = write_canonical_json_atomic(rec1_p, rec1)
            rec2_sha, _ = write_canonical_json_atomic(rec2_p, rec2)

            # Explanation-only edit -> new candidate_sha256, identical blind fingerprints -> valid carry-forward!
            cand_v2 = copy.deepcopy(st["bundle"])
            cand_v2["sections"][0]["exercises"][0]["explanation"] = "Clarified explanation without altering blind prompt or options."
            frozen_v2 = freeze_candidate_bytes(bundle=cand_v2, private_root=st["priv"], candidate_id=st["cid"])
            self.assertNotEqual(frozen_v2["candidate_sha256"], st["cand_sha"])
            struct_v2 = run_actual_app_validator(
                candidate_path=frozen_v2["candidate_path"], app_root=APP_ROOT,
                stage="structural_check", candidate_id=st["cid"],
            )
            struct_v2_p = Path(td) / "struct-v2.json"
            write_canonical_json_atomic(struct_v2_p, struct_v2)

            full_req_v2 = build_check_request(cand_v2, st["prep"])
            self.assertEqual(full_req_v2["blind_input_sha256s"], full_req["blind_input_sha256s"])
            agg_rec = aggregate_checker_receipts(
                current_check_request=full_req_v2,
                source_receipts=[(rec1, rec1_sha), (rec2, rec2_sha)],
                candidate_id=st["cid"],
                candidate_sha256=frozen_v2["candidate_sha256"],
                expected_provider="deepseek-sim",
                expected_model_id="deepseek-flash-sim",
                expected_settings_sha256="set-agg-1",
                expected_mode="simulated",
                expected_code_revision="rev-agg",
            )
            self.assertEqual(len(agg_rec["source_batches"]), 2)
            agg_p = Path(td) / "agg-chk.json"
            agg_sha, _ = write_canonical_json_atomic(agg_p, agg_rec)

            contract = {
                "provider": "deepseek-sim", "model_id": "deepseek-flash-sim",
                "settings_sha256": "set-agg-1", "code_revision": "rev-agg", "mode": "simulated",
            }
            pkt_v2 = build_review_packet(
                private_root=st["priv"], candidate_id=st["cid"], candidate_path=frozen_v2["candidate_path"],
                prepared=st["prep"], provenance_path=st["prov_p"],
                checker_receipt_path=agg_p, structural_receipt_path=struct_v2_p,
                expected_checker_contract=contract,
            )
            self.assertEqual(pkt_v2["review_packet"]["checker_provenance"]["session_ids"], ["aggregated:2", "sess-part-1", "sess-part-2"])

            dec_v2_p = Path(td) / "dec-v2.json"
            write_canonical_json_atomic(dec_v2_p, {
                "format": "slp.owner_decision.v1", "candidate_id": st["cid"],
                "candidate_sha256": frozen_v2["candidate_sha256"],
                "review_packet_sha256": pkt_v2["review_packet_sha256"],
                "checker_receipt_sha256": agg_sha,
                "disposition": "approved", "decided_utc": "2026-12-01T01:00:00Z",
                "owner_ref": "owner-synthetic-01", "reason": "Fixture carry-forward approval", "mode": "test_only",
            })
            fin_v2 = final_validate_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=frozen_v2["candidate_path"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=agg_p,
                review_packet_path=pkt_v2["review_packet_path"], decision_path=dec_v2_p,
                expected_checker_contract=contract,
            )
            staged_v2 = stage_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=frozen_v2["candidate_path"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=agg_p,
                review_packet_path=pkt_v2["review_packet_path"], decision_path=dec_v2_p,
                final_receipt_path=fin_v2["final_receipt_path"], gate_mode="fixture",
                expected_checker_contract=contract,
            )
            self.assertEqual(staged_v2["export_sha256"], frozen_v2["candidate_sha256"])

            # Corrupt one source_batch's settings_sha256 -> verification fails closed!
            bad_agg = copy.deepcopy(agg_rec)
            bad_agg["source_batches"][1]["settings_sha256"] = "tampered-settings"
            with self.assertRaises(PipelineError) as cm_sb:
                verify_checker_receipt_for_candidate(bad_agg, full_req_v2, st["cid"], expected_checker_contract=contract)
            self.assertEqual(cm_sb.exception.diagnostic_code, "checker_provenance_mismatch")

    def test_c01_f03_omission_duplicate_tampered_and_post_packet_flag_history_invalidation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-c01-f03-") as td:
            st = _build_full_fixture_state(Path(td) / "priv")
            self.assertTrue(st["prep"]["flag_ids"], "Fixture must have upstream persistent flags")

            # 1. Exact C01-F03 reproducer: flags=[] fails closed with omitted_persistent_flags!
            with self.assertRaises(PipelineError) as cm_omit:
                build_review_packet(
                    private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                    prepared=st["prep"], provenance_path=st["prov_p"],
                    checker_receipt_path=st["chk_p"], structural_receipt_path=st["struct_p"],
                    flags=[],
                )
            self.assertEqual(cm_omit.exception.diagnostic_code, "omitted_persistent_flags")

            # 2. Duplicate flag rejected
            f0 = st["prep_res"]["flags"][0]
            with self.assertRaises(PipelineError) as cm_dup:
                build_review_packet(
                    private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                    prepared=st["prep"], provenance_path=st["prov_p"],
                    checker_receipt_path=st["chk_p"], structural_receipt_path=st["struct_p"],
                    flags=[f0, f0],
                )
            self.assertEqual(cm_dup.exception.diagnostic_code, "duplicate_flag_id")

            # 3. Altered flag history (mutated reason or dropped disposition) rejected!
            tampered_f0 = copy.deepcopy(f0)
            tampered_f0["opened_utc"] = "1999-01-01T00:00:00Z"
            with self.assertRaises(PipelineError) as cm_tamp:
                build_review_packet(
                    private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                    prepared=st["prep"], provenance_path=st["prov_p"],
                    checker_receipt_path=st["chk_p"], structural_receipt_path=st["struct_p"],
                    flags=[tampered_f0] + st["prep_res"]["flags"][1:],
                )
            self.assertEqual(cm_tamp.exception.diagnostic_code, "tampered_flag_history")

            # 4. Run valid final_validate BEFORE adding a post-packet flag
            fin1 = final_validate_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
            )
            self.assertEqual(fin1["final_receipt"]["outcome"], "pass")

            # 5. Add a NEW post-packet persistent flag to authoritative flags.json -> invalidates BOTH final_validate AND stage!
            new_flag = create_flag(
                origin="editorial_review",
                category="semantic_ambiguity",
                source_sha256=st["prep"]["source_sha256"],
                scope={"level": "work", "work_key": st["prep"]["work_key"]},
                reason="Post-packet editorial concern discovered before export.",
                opened_utc="2026-12-01T01:05:00Z",
            )
            record_persistent_flag(
                st["priv"], st["cid"], new_flag, expected_source_sha256=st["prep"]["source_sha256"]
            )
            with self.assertRaises(PipelineError) as cm_post_f:
                final_validate_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                )
            self.assertEqual(cm_post_f.exception.diagnostic_code, "stale_flag_history_mismatch")

            with self.assertRaises(PipelineError) as cm_post_s:
                stage_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                    final_receipt_path=fin1["final_receipt_path"], gate_mode="fixture",
                )
            self.assertEqual(cm_post_s.exception.diagnostic_code, "stale_flag_history_mismatch")

            # 6. Rebuild fresh packet (flags=None loads authoritative flags including new_flag!), approve, validate
            pkt2 = build_review_packet(
                private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                prepared=st["prep"], provenance_path=st["prov_p"],
                checker_receipt_path=st["chk_p"], structural_receipt_path=st["struct_p"],
                flags=None,
            )
            self.assertIn(new_flag["flag_id"], {f["flag_id"] for f in pkt2["review_packet"]["flags"]})
            dec2_p = Path(td) / "dec2.json"
            write_canonical_json_atomic(
                dec2_p, dict(st["dec_obj"], review_packet_sha256=pkt2["review_packet_sha256"])
            )
            fin2 = final_validate_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=pkt2["review_packet_path"], decision_path=dec2_p,
            )

            # 7. Adding a post-packet DISPOSITION to an existing flag ALSO invalidates final_validate & stage!
            record_flag_disposition(
                st["priv"], st["cid"], new_flag["flag_id"],
                revision=st["cand_sha"], actor="owner-synthetic-01",
                reason="Added post-packet disposition note requiring fresh review binding.",
                recorded_utc="2026-12-01T01:06:00Z",
            )
            with self.assertRaises(PipelineError) as cm_disp_f:
                final_validate_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=pkt2["review_packet_path"], decision_path=dec2_p,
                )
            self.assertEqual(cm_disp_f.exception.diagnostic_code, "stale_flag_history_mismatch")

            with self.assertRaises(PipelineError) as cm_disp_s:
                stage_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=pkt2["review_packet_path"], decision_path=dec2_p,
                    final_receipt_path=fin2["final_receipt_path"], gate_mode="fixture",
                )
            self.assertEqual(cm_disp_s.exception.diagnostic_code, "stale_flag_history_mismatch")

            # 8. Fresh packet + fresh approval after disposition -> final_validate & stage PASS cleanly!
            pkt3 = build_review_packet(
                private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                prepared=st["prep"], provenance_path=st["prov_p"],
                checker_receipt_path=st["chk_p"], structural_receipt_path=st["struct_p"],
                flags=None,
            )
            dec3_p = Path(td) / "dec3.json"
            write_canonical_json_atomic(
                dec3_p, dict(st["dec_obj"], review_packet_sha256=pkt3["review_packet_sha256"])
            )
            fin3 = final_validate_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=pkt3["review_packet_path"], decision_path=dec3_p,
            )
            staged3 = stage_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=pkt3["review_packet_path"], decision_path=dec3_p,
                final_receipt_path=fin3["final_receipt_path"], gate_mode="fixture",
            )
            _, latest_flags_sha, _ = load_authoritative_flags(st["priv"], st["cid"])
            self.assertEqual(staged3["export_receipt"]["flags_sha256"], latest_flags_sha)
            self.assertEqual(staged3["export_sha256"], st["cand_sha"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
