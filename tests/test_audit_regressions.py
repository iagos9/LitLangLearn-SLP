"""Regression tests closing all A15 independent audit findings (A15-01 through A15-13)."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

IMPL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL_ROOT / "src"))
sys.path.insert(0, str(IMPL_ROOT / "tests"))

from slp_pipeline.appraisal import append_flag_disposition, create_flag  # noqa: E402
from slp_pipeline.bundle import check_local_bundle_structure  # noqa: E402
from slp_pipeline.canonical import PipelineError, canonical_json_bytes, sha256_bytes, write_canonical_json_atomic  # noqa: E402
from slp_pipeline.check import (  # noqa: E402
    build_check_request,
    find_reusable_check_items,
    validate_and_build_checker_receipt,
)
from slp_pipeline.evaluation import aggregate_pilot_metrics  # noqa: E402
from slp_pipeline.export import (  # noqa: E402
    _assert_safe_export_destination,
    final_validate_approved_candidate,
    stage_approved_candidate,
)
from slp_pipeline.gates import run_actual_app_validator  # noqa: E402
from slp_pipeline.identities import derive_story_version_id, typed_key  # noqa: E402
from slp_pipeline.intake import extract_paragraphs, verify_paragraph_reconstruction  # noqa: E402
from slp_pipeline.ledger import BudgetLedger, estimate_worst_case_usd  # noqa: E402
from slp_pipeline.model_io import ManualFileBridgeAdapter, validate_blind_batch_allowlist  # noqa: E402
from slp_pipeline.prepare import prepare_work  # noqa: E402
from slp_pipeline.review import build_review_packet, verify_and_import_owner_decision  # noqa: E402
from slp_pipeline.segment import partition_sections  # noqa: E402
from slp_pipeline.selection import check_whole_word_boundaries, nfkc_words  # noqa: E402
from test_gates import APP_ROOT  # noqa: E402
from test_orchestration import _run_cli  # noqa: E402
from test_prepare import SYNTHETIC_STORY_BYTES, _write_synthetic_work  # noqa: E402
from test_review_export import _build_full_fixture_state  # noqa: E402
from test_safeguards import HAS_SPACY, _build_local_candidate_without_app, _make_agreeing_checker_items  # noqa: E402


class TestA15AuditRegressions(unittest.TestCase):
    def test_a15_03_blind_allowlist_rejects_nested_question_and_item_id(self) -> None:
        """A15-03: Non-string nested objects in item_id or question must fail blind allowlist."""
        st = _build_local_candidate_without_app(Path(tempfile.mkdtemp(prefix="slp-a15-03-")))
        creq = build_check_request(st["bundle"], st["prep"])
        bad = copy.deepcopy(creq["request"])
        bad["items"][0]["item"]["question"] = {"text": 'What does "x" mean?', "hint": "pick option 1"}
        bad["items"][0]["item"]["item_id"] = {"nested": "bad"}
        errs = validate_blind_batch_allowlist(bad)
        self.assertTrue(any("question" in e for e in errs), errs)
        self.assertTrue(any("item_id" in e for e in errs), errs)

    def test_a15_05_ledger_reserved_unknown_reconcile_immutability_cap_and_ceiling(self) -> None:
        """A15-05: Reserved reports 'unknown'; double-reconcile blocked; disk cap cannot exceed $1; ROUND_CEILING."""
        with tempfile.TemporaryDirectory(prefix="slp-a15-05-") as td:
            p = Path(td) / "budget.json"
            led = BudgetLedger(p)
            led.reserve_call(
                attempt_id="a1", candidate_id="A", role="draft", call_kind="initial",
                item_ids=["i1"], provider="or", model_id="q", estimated_upper_bound_usd="0.20",
            )
            # Crash/reload before reconcile: total_actual_usd MUST be "unknown", NEVER "0"!
            reloaded = BudgetLedger(p)
            self.assertEqual(reloaded.summarize()["total_actual_usd"], "unknown")
            self.assertEqual(reloaded.summarize()["by_candidate"]["A"]["total_actual_usd"], "unknown")

            # Reconcile once -> succeeds; second reconcile -> blocked!
            reloaded.reconcile_call("a1", outcome="pass", actual_charge_usd="0.20")
            self.assertEqual(reloaded.summarize()["total_actual_usd"], "0.20")
            with self.assertRaises(PipelineError) as cm_dup:
                reloaded.reconcile_call("a1", outcome="pass", actual_charge_usd="0.01")
            self.assertEqual(cm_dup.exception.diagnostic_code, "attempt_already_reconciled")

            # Tampering on-disk aggregate_cap_usd > $1.00 fails closed on load
            raw = json.loads(p.read_text(encoding="utf-8"))
            raw["aggregate_cap_usd"] = "5.00"
            p.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            with self.assertRaises(PipelineError) as cm_cap:
                BudgetLedger(p)
            self.assertEqual(cm_cap.exception.diagnostic_code, "ledger_cap_exceeds_limit")

            # Tiny non-zero worst-case cost rounds UP via ROUND_CEILING (never down to $0.000000)
            est = estimate_worst_case_usd(
                input_tokens=1, max_output_tokens=1, max_reasoning_tokens=0,
                input_rate_per_million_usd="0.10", output_rate_per_million_usd="0.10",
            )
            self.assertEqual(est, Decimal("0.000001"))

    def test_a15_06_sense_id_tampering_and_dropped_core_item_rejected(self) -> None:
        """A15-06: Tampered sense_id or dropped core exercise rejected by build_check_request."""
        with tempfile.TemporaryDirectory(prefix="slp-a15-06-") as td:
            st = _build_local_candidate_without_app(Path(td) / "priv")
            # Tamper sense_id
            bad_sid = copy.deepcopy(st["bundle"])
            fake_uuid = "11111111-1111-4111-8111-111111111111"
            bad_sid["sections"][0]["vocabulary"][0]["sense_id"] = fake_uuid
            bad_sid["sections"][0]["exercises"][0]["sense_id"] = fake_uuid
            with self.assertRaises(PipelineError) as cm_sid:
                build_check_request(bad_sid, st["prep"])
            self.assertEqual(cm_sid.exception.diagnostic_code, "unmapped_candidate_item")

            # Drop one core exercise
            dropped = copy.deepcopy(st["bundle"])
            dropped["sections"][0]["exercises"].pop()
            with self.assertRaises(PipelineError) as cm_drop:
                build_check_request(dropped, st["prep"])
            self.assertEqual(cm_drop.exception.diagnostic_code, "missing_prepared_core_items")

    def test_a15_07_dot_and_empty_export_paths_rejected(self) -> None:
        """A15-07: Path('.') and Path('') must be rejected by _assert_safe_export_destination."""
        with tempfile.TemporaryDirectory(prefix="slp-a15-07-") as td:
            exp_root = Path(td) / "exports"
            exp_root.mkdir()
            for bad in (Path("."), Path("")):
                with self.assertRaises(PipelineError) as cm:
                    _assert_safe_export_destination(exp_root, bad)
                self.assertEqual(cm.exception.diagnostic_code, "path_containment_violation")

    def test_a15_08_decision_extra_keys_rejected_and_review_packet_immutable(self) -> None:
        """A15-08: Unrecognized keys in owner_decision rejected; repeat build_review_packet does not overwrite prior file."""
        with tempfile.TemporaryDirectory(prefix="slp-a15-08-") as td:
            st = _build_local_candidate_without_app(Path(td) / "priv")
            creq = build_check_request(st["bundle"], st["prep"])
            chk_rec = validate_and_build_checker_receipt(
                check_request=creq,
                response_payload={"items": _make_agreeing_checker_items(st["bundle"], st["prep"])},
                candidate_id=st["cid"],
                candidate_sha256=st["cand_sha"],
                mode="simulated",
                code_revision="rev1",
                provider="ds",
                model_id="ds",
                session_id="sess-a15-08",
                settings_sha256="s1",
            )
            chk_p = Path(td) / "chk.json"
            chk_sha, _ = write_canonical_json_atomic(chk_p, chk_rec)
            struct_p = Path(td) / "struct.json"
            write_canonical_json_atomic(struct_p, {
                "stage": "structural_check", "outcome": "pass", "candidate_id": st["cid"],
                "candidate_sha256": st["cand_sha"], "app_context_sha256": "ctx-1",
            })

            pkt1 = build_review_packet(
                private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                prepared=st["prep"], provenance_path=st["prov_p"], checker_receipt_path=chk_p,
                structural_receipt_path=struct_p, flags=st["prep_res"]["flags"],
            )
            extra_flag = create_flag(
                origin="editorial", category="note", source_sha256=st["prep"]["source_sha256"],
                scope={"level": "section", "section_key": st["prep"]["sections"][0]["section_key"]},
                reason="Section-level editorial flag", opened_utc="2026-11-30T20:00:00Z",
            )
            pkt2 = build_review_packet(
                private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"],
                prepared=st["prep"], provenance_path=st["prov_p"], checker_receipt_path=chk_p,
                structural_receipt_path=struct_p, flags=list(st["prep_res"]["flags"]) + [extra_flag],
            )
            # Immutability: distinct packet hashes MUST produce distinct file paths; pkt1 remains intact
            self.assertNotEqual(pkt1["review_packet_path"], pkt2["review_packet_path"])
            self.assertTrue(pkt1["review_packet_path"].exists())
            # A15-12: Section-level flag attached to section 1 items!
            self.assertIn(extra_flag["flag_id"], pkt2["review_packet"]["items"][0]["persistent_flag_ids"])

            # Extra unrecognized keys in owner_decision rejected
            bad_dec_p = Path(td) / "bad_dec.json"
            write_canonical_json_atomic(bad_dec_p, {
                "format": "slp.owner_decision.v1", "candidate_id": st["cid"], "candidate_sha256": st["cand_sha"],
                "review_packet_sha256": pkt1["review_packet_sha256"], "checker_receipt_sha256": chk_sha,
                "disposition": "approved", "decided_utc": "2026-11-30T20:00:00Z",
                "owner_ref": "owner-synthetic-01", "reason": "ok", "mode": "test_only",
                "bypass_validator": True,
            })
            with self.assertRaises(PipelineError) as cm:
                verify_and_import_owner_decision(
                    decision_path=bad_dec_p, expected_candidate_id=st["cid"],
                    expected_candidate_sha256=st["cand_sha"],
                    expected_review_packet_sha256=pkt1["review_packet_sha256"],
                    expected_checker_receipt_sha256=chk_sha,
                )
            self.assertEqual(cm.exception.diagnostic_code, "unexpected_decision_fields")

    def test_a15_09_dropped_paragraph_duplicate_section_unmatched_text_excl_and_flag_merge(self) -> None:
        """A15-09: Dropped paragraph rejected; duplicate logical_section_id rejected; unmatched text exclusion rejected; repeat prepare preserves flag dispositions."""
        with tempfile.TemporaryDirectory(prefix="slp-a15-09-") as td:
            root = Path(td)
            src_p, _, _, reg = _write_synthetic_work(root)
            start = SYNTHETIC_STORY_BYTES.index(b"Elena peered")
            end = SYNTHETIC_STORY_BYTES.index(b"\r\n\r\nPROJECT FOOTER LINE")

            # Stale text exclusion rejected
            with self.assertRaises(PipelineError) as cm_ex:
                extract_paragraphs(src_p, work_raw_byte_span=[start, end], exclusions=[{"text": "DOES NOT EXIST"}])
            self.assertEqual(cm_ex.exception.diagnostic_code, "unmatched_exclusions")

            # Dropped paragraph rejected by verify_paragraph_reconstruction
            intake_rec = extract_paragraphs(
                src_p, work_raw_byte_span=[start, end],
                exclusions=[{"text": "[Picture: Decorative clock illustration]", "reason": "pic"}],
            )
            self.assertTrue(verify_paragraph_reconstruction(src_p, intake_rec))
            tampered = copy.deepcopy(intake_rec)
            tampered["paragraphs"].pop(2)
            for idx, p in enumerate(tampered["paragraphs"]):
                p["paragraph_index"] = idx
            with self.assertRaises(PipelineError) as cm_drop:
                verify_paragraph_reconstruction(src_p, tampered)
            self.assertEqual(cm_drop.exception.diagnostic_code, "incomplete_work_block_coverage")

            # Duplicate logical_section_id rejected
            reg_secs = reg.resolve_work("SYNTH-A")["logical_sections"]
            with self.assertRaises(PipelineError) as cm_dupsec:
                partition_sections(
                    intake_rec["paragraphs"],
                    [
                        {"logical_section_id": "part-01", "paragraph_span": [0, 3]},
                        {"logical_section_id": "part-01", "paragraph_span": [3, 6]},
                    ],
                    reg_secs,
                )
            self.assertEqual(cm_dupsec.exception.diagnostic_code, "duplicate_logical_section_id")

            # Repeat prepare_work preserves appended dispositions in flags.json
            if HAS_SPACY:
                r1 = prepare_work(private_root=root, work_id="SYNTH-A", registry=reg, prefer_spacy=True)
                updated = append_flag_disposition(
                    r1["flags"][0], revision="rev1", actor="owner-synthetic-01", reason="Reviewed"
                )
                write_canonical_json_atomic(r1["flags_path"], {"format": "slp.flags.v1", "flags": [updated] + r1["flags"][1:]})
                r2 = prepare_work(private_root=root, work_id="SYNTH-A", registry=reg, prefer_spacy=True)
                self.assertEqual(len(r2["flags"][0]["dispositions"]), 1)
                self.assertEqual(r2["flags"][0]["dispositions"][0]["reason"], "Reviewed")

    def test_a15_10_11_12_13_cache_code_rev_eval_chrono_unicode_and_typed_key(self) -> None:
        """A15-10/11/12/13: code_revision cache invalidation, bridge user_message delimiters, chronological status, Unicode boundaries, typed_key sort_keys, bool version_no."""
        # A15-12: Unicode-aware whole-word boundary & nfkc_words
        self.assertFalse(check_whole_word_boundaries("café", 0, 3))
        self.assertEqual(nfkc_words("naïve façade"), ["naïve", "façade"])

        # A15-13: typed_key key-order invariance & bool rejection
        self.assertEqual(typed_key("flag", {"b": 2, "a": 1}), typed_key("flag", {"a": 1, "b": 2}))
        with self.assertRaises(ValueError):
            derive_story_version_id("work-a", True)  # type: ignore[arg-type]

        # A15-10: bridge user_message contains delimiters matching system prompt
        with tempfile.TemporaryDirectory(prefix="slp-a15-10-") as td:
            bridge = ManualFileBridgeAdapter()
            env_p = Path(td) / "check.env.json"
            bridge.write_request(role="check", system_prompt="sys", request_payload={"items": []}, dest_path=env_p)
            env_obj = json.loads(env_p.read_text(encoding="utf-8"))
            self.assertIn("<<<BEGIN_UNTRUSTED_STORY_PASSAGE_DATA>>>", env_obj["user_message"])

            # A15-11: chronological receipt sorting prevents older 'ffff' pass overwriting newer '0000' fail
            priv = Path(td) / "priv"
            rdir = priv / "runs" / "cand-1" / "receipts"
            write_canonical_json_atomic(rdir / "final_validate.ffff00000000.receipt.json", {
                "stage": "final_validate", "outcome": "pass", "started_utc": "2026-12-01T01:00:00Z", "finished_utc": "2026-12-01T01:00:05Z"
            })
            write_canonical_json_atomic(rdir / "final_validate.000011111111.receipt.json", {
                "stage": "final_validate", "outcome": "fail", "started_utc": "2026-12-01T02:00:00Z", "finished_utc": "2026-12-01T02:00:05Z"
            })
            summary = aggregate_pilot_metrics(private_root=priv)
            self.assertEqual(summary["works"]["cand-1"]["stages"]["final_validate"], "fail")

            # A15-10: find_reusable_check_items rejects mismatched code_revision
            if HAS_SPACY:
                st = _build_local_candidate_without_app(Path(td) / "priv2")
                creq = build_check_request(st["bundle"], st["prep"])
                prior = validate_and_build_checker_receipt(
                    check_request=creq,
                    response_payload={"items": _make_agreeing_checker_items(st["bundle"], st["prep"])},
                    candidate_id=st["cid"],
                    candidate_sha256=st["cand_sha"],
                    mode="simulated",
                    code_revision="old-rev",
                    provider="ds",
                    model_id="ds",
                    session_id="sess-a15-10",
                    settings_sha256="s1",
                )
                self.assertEqual(
                    find_reusable_check_items(
                        current_check_request=creq, prior_checker_receipt=prior,
                        expected_provider="ds", expected_model_id="ds", expected_settings_sha256="s1",
                        expected_mode="simulated", expected_code_revision="new-rev", expected_candidate_id=st["cid"],
                    ),
                    {},
                )

    def test_a15_01_02_04_p0_gate_bypass_cli_hash_pin_and_local_checks_in_validator(self) -> None:
        """A15-01/02/04 (P0/P1): Failed checker blocked; CLI traversal & hash mismatch blocked; blank label blocked before Node."""
        if not APP_ROOT.exists():
            self.skipTest(f"Read-only APP_ROOT not present at {APP_ROOT}")
        if not HAS_SPACY:
            self.skipTest("spaCy en_core_web_sm not installed in this Python interpreter")

        with tempfile.TemporaryDirectory(prefix="slp-a15-p0-") as td:
            st = _build_full_fixture_state(Path(td) / "priv", checker_mode="live", decision_mode="owner")

            # A15-01: Failed checker receipt MUST be rejected by final_validate even if hashes match!
            bad_chk = copy.deepcopy(st["chk_receipt"])
            bad_chk["outcome"] = "fail"
            bad_chk_p = Path(td) / "bad-chk.json"
            bad_chk_sha, _ = write_canonical_json_atomic(bad_chk_p, bad_chk)
            bad_pkt = copy.deepcopy(st["pkt_res"]["review_packet"])
            bad_pkt["checker_receipt_sha256"] = bad_chk_sha
            bad_pkt_p = Path(td) / "bad-pkt.json"
            bad_pkt_sha, _ = write_canonical_json_atomic(bad_pkt_p, bad_pkt)
            bad_dec = dict(st["dec_obj"], review_packet_sha256=bad_pkt_sha, checker_receipt_sha256=bad_chk_sha)
            bad_dec_p = Path(td) / "bad-dec.json"
            write_canonical_json_atomic(bad_dec_p, bad_dec)
            with self.assertRaises(PipelineError) as cm_chk:
                final_validate_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=bad_chk_p,
                    review_packet_path=bad_pkt_p, decision_path=bad_dec_p,
                )
            self.assertEqual(cm_chk.exception.diagnostic_code, "invalid_checker_receipt")

            # A15-02: CLI traversal on --candidate rejected with exit 2
            trav = _run_cli([
                "structural-check", "--private-root", str(st["priv"]), "--app-root", str(APP_ROOT),
                "--candidate", "../../escaped", "--candidate-sha256", st["cand_sha"],
            ])
            self.assertEqual(trav.returncode, 2)
            self.assertEqual(json.loads(trav.stdout)["diagnostic_code"], "invalid_candidate_id")

            # A15-02: Overwriting <shaA>.json with different valid bundle bytes -> CLI rejects mismatch!
            alt_bundle = copy.deepcopy(st["bundle"])
            alt_bundle["sections"][0]["exercises"][0]["explanation"] = "Swapped explanation bytes."
            st["cand_p"].write_bytes(canonical_json_bytes(alt_bundle))
            mm = _run_cli([
                "structural-check", "--private-root", str(st["priv"]), "--app-root", str(APP_ROOT),
                "--candidate", st["cid"], "--candidate-sha256", st["cand_sha"],
            ])
            self.assertEqual(mm.returncode, 2)
            self.assertEqual(json.loads(mm.stdout)["diagnostic_code"], "candidate_filename_hash_mismatch")

            # A15-04: Permissive baseline gap (unique blank option label + blank lemma/title) blocked by run_actual_app_validator!
            gap_bundle = copy.deepcopy(st["bundle"])
            gap_bundle["sections"][0]["title"] = ""
            gap_bundle["sections"][0]["vocabulary"][0]["lemma"] = ""
            gap_bundle["sections"][0]["exercises"][0]["options"][3]["label"] = ""
            gap_p = Path(td) / "gap-bundle.json"
            gap_p.write_bytes(canonical_json_bytes(gap_bundle))
            with self.assertRaises(PipelineError) as cm_gap:
                run_actual_app_validator(candidate_path=gap_p, app_root=APP_ROOT)
            self.assertEqual(cm_gap.exception.diagnostic_code, "local_structural_check_failed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
