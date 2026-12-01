"""Tests for A13/P05 review packet binding, owner decision invalidation, and atomic private export."""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

IMPL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL_ROOT / "src"))
sys.path.insert(0, str(IMPL_ROOT / "tests"))

from slp_pipeline.appraisal import append_flag_disposition  # noqa: E402
from slp_pipeline.bundle import assemble_candidate_bundle, freeze_candidate_bytes  # noqa: E402
from slp_pipeline.canonical import (  # noqa: E402
    PipelineError,
    canonical_json_bytes,
    sha256_file,
    write_canonical_json_atomic,
)
from slp_pipeline.check import build_check_request, validate_and_build_checker_receipt  # noqa: E402
from slp_pipeline.draft import build_draft_request, validate_and_map_draft_response  # noqa: E402
from slp_pipeline.export import final_validate_approved_candidate, stage_approved_candidate  # noqa: E402
from slp_pipeline.gates import run_actual_app_validator  # noqa: E402
from slp_pipeline.prepare import prepare_work  # noqa: E402
from slp_pipeline.review import build_review_packet, verify_and_import_owner_decision  # noqa: E402
from test_gates import APP_ROOT, build_valid_draft_response_for_prepared  # noqa: E402
from test_prepare import _write_synthetic_work  # noqa: E402


def _build_full_fixture_state(priv: Path, *, checker_mode: str = "simulated", decision_mode: str = "test_only") -> dict:
    src_p, prov_p, _, reg = _write_synthetic_work(priv)
    prep_res = prepare_work(private_root=priv, work_id="SYNTH-A", registry=reg, prefer_spacy=True)
    prep = prep_res["prepared"]
    cid = prep["candidate_id"]

    dreq = build_draft_request(prep)
    draft_resp = build_valid_draft_response_for_prepared(prep)
    mapped = validate_and_map_draft_response(prep, dreq["requested_item_ids"], draft_resp)
    bundle = assemble_candidate_bundle(
        prepared=prep,
        mapped_draft_items=mapped,
        synopsis="A short original workshop and harbor story created strictly for local pipeline testing.",
    )
    frozen = freeze_candidate_bytes(bundle=bundle, private_root=priv, candidate_id=cid)
    cand_p = frozen["candidate_path"]
    cand_sha = frozen["candidate_sha256"]

    struct_receipt = run_actual_app_validator(
        candidate_path=cand_p, app_root=APP_ROOT, stage="structural_check", candidate_id=cid
    )
    struct_p = priv / "runs" / cid / "receipts" / f"structural.{cand_sha[:12]}.receipt.json"
    write_canonical_json_atomic(struct_p, struct_receipt)

    creq = build_check_request(bundle, prep)
    # All simulated checker items agree with draft key
    chk_items = []
    ex_by_ctx = {}
    for sec in bundle["sections"]:
        vmap = {v["sense_id"]: v for v in sec["vocabulary"]}
        for ex in sec["exercises"]:
            c = vmap[ex["sense_id"]]["context"]
            ex_by_ctx[(sec["section_key"], c["before"], c["surface_form"], c["after"])] = ex
    for sec in prep["sections"]:
        for t in sec["targets"]:
            c = t["context"]
            ex = ex_by_ctx[(sec["section_key"], c["before"], c["surface_form"], c["after"])]
            chk_items.append({
                "item_id": t["item_id"],
                "decision": "choose",
                "chosen_option_id": ex["correct_option_id"],
                "evidence": "Supported by the quoted context sentence.",
                "observed_flags": [],
            })

    chk_receipt = validate_and_build_checker_receipt(
        check_request=creq, response_payload={"items": chk_items}, candidate_id=cid,
        candidate_sha256=cand_sha, mode=checker_mode, code_revision="test-a13",
        provider="deepseek-sim", model_id="deepseek-flash-sim", session_id="sess-sim-1",
        settings_sha256="d" * 64 if checker_mode == "live" else "sim-settings-1", charged_usd="0.002",
    )
    chk_p = priv / "runs" / cid / "receipts" / f"check.{cand_sha[:12]}.receipt.json"
    chk_sha, _ = write_canonical_json_atomic(chk_p, chk_receipt)

    pkt_res = build_review_packet(
        private_root=priv, candidate_id=cid, candidate_path=cand_p, prepared=prep,
        provenance_path=prov_p, checker_receipt_path=chk_p, structural_receipt_path=struct_p,
        flags=prep_res["flags"], code_revision="test-a13",
        # Synthetic-only preflight contract for tests exercising live-mode guards.
        expected_checker_contract={
            "provider": "deepseek-sim", "model_id": "deepseek-flash-sim",
            "settings_sha256": "d" * 64, "code_revision": "test-a13", "mode": "live",
        } if checker_mode == "live" else None,
    )
    pkt_p = pkt_res["review_packet_path"]
    pkt_sha = pkt_res["review_packet_sha256"]

    dec_obj = {
        "format": "slp.owner_decision.v1",
        "candidate_id": cid,
        "candidate_sha256": cand_sha,
        "review_packet_sha256": pkt_sha,
        "checker_receipt_sha256": chk_sha,
        "disposition": "approved",
        "decided_utc": "2026-11-30T19:40:00Z",
        "owner_ref": "owner-synthetic-01",
        "reason": "Synthetic test-only fixture approval.",
        "mode": decision_mode,
    }
    dec_p = priv / "reviews" / cid / f"decision.{cand_sha[:12]}.json"
    write_canonical_json_atomic(dec_p, dec_obj)

    return {
        "priv": priv, "src_p": src_p, "prov_p": prov_p, "prep": prep, "prep_res": prep_res,
        "cid": cid, "bundle": bundle, "cand_p": cand_p, "cand_sha": cand_sha,
        "struct_p": struct_p, "chk_p": chk_p, "chk_sha": chk_sha, "chk_receipt": chk_receipt,
        "pkt_p": pkt_p, "pkt_sha": pkt_sha, "pkt_res": pkt_res, "dec_p": dec_p, "dec_obj": dec_obj,
    }


class TestReviewAndExportGates(unittest.TestCase):
    def setUp(self) -> None:
        if not APP_ROOT.exists():
            self.skipTest(f"Read-only APP_ROOT not present at {APP_ROOT}")

    def test_stage_requires_matching_approval_and_final_pass_and_preserves_exact_bytes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-a13-rev-") as td:
            st = _build_full_fixture_state(Path(td) / "private", checker_mode="simulated", decision_mode="test_only")

            # Persistent archaic/regional flag survived full model agreement! (AG02-13)
            pkt = st["pkt_res"]["review_packet"]
            self.assertEqual(pkt["agreement_summary"]["agree"], 10)
            self.assertGreaterEqual(pkt["agreement_summary"]["persistent_flag_count"], 1)
            f_updated = append_flag_disposition(
                pkt["flags"][0], revision=st["cand_sha"], actor="owner-synthetic-01", reason="Reviewed synthetic flag"
            )
            self.assertEqual(f_updated["flag_id"], pkt["flags"][0]["flag_id"])
            self.assertEqual(len(f_updated["dispositions"]), 1)

            # AG02-01: Missing approval denies final-validate
            with self.assertRaises(PipelineError) as cm:
                final_validate_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=st["pkt_p"], decision_path=Path(td) / "missing.json",
                )
            self.assertEqual(cm.exception.diagnostic_code, "missing_owner_decision")

            # Valid final-validate with test-only fixture approval passes actual Node validator
            fin = final_validate_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
            )
            self.assertEqual(fin["final_receipt"]["outcome"], "pass")

            # AG02-05: Live export gate MUST REJECT simulated checker / test_only approval!
            with self.assertRaises(PipelineError) as cm_live:
                stage_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                    final_receipt_path=fin["final_receipt_path"], gate_mode="live",
                )
            self.assertEqual(cm_live.exception.diagnostic_code, "non_live_evidence_in_live_gate")

            # Fixture mode staging succeeds with exact byte equality (AG02-22)
            staged = stage_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                final_receipt_path=fin["final_receipt_path"], gate_mode="fixture",
            )
            self.assertEqual(staged["staged_path"].read_bytes(), st["cand_p"].read_bytes())
            self.assertEqual(staged["export_sha256"], st["cand_sha"])
            self.assertFalse(staged["idempotent_reused"])

            # AG02-21b: Repeat staging with identical bytes succeeds idempotently
            staged2 = stage_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                final_receipt_path=fin["final_receipt_path"], gate_mode="fixture",
            )
            self.assertTrue(staged2["idempotent_reused"])

            # AG02-21a: Conflicting destination bytes -> export_hold leaving existing untouched
            staged["staged_path"].write_bytes(b'{"corrupted": true}\n')
            with self.assertRaises(PipelineError) as cm_conf:
                stage_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                    final_receipt_path=fin["final_receipt_path"], gate_mode="fixture",
                )
            self.assertEqual(cm_conf.exception.diagnostic_code, "destination_conflict")
            self.assertEqual(staged["staged_path"].read_bytes(), b'{"corrupted": true}\n')

    def test_stale_candidate_stale_review_withheld_and_path_traversal_denied(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-a13-neg-") as td:
            st = _build_full_fixture_state(Path(td) / "private")
            fin = final_validate_approved_candidate(
                private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
            )

            # AG02-20: Path traversal destination rejected
            with self.assertRaises(PipelineError) as cm_trav:
                stage_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=st["pkt_p"], decision_path=st["dec_p"],
                    final_receipt_path=fin["final_receipt_path"], gate_mode="fixture",
                    relative_dest_override=Path("../escaped/evil.v1.json"),
                )
            self.assertEqual(cm_trav.exception.diagnostic_code, "path_containment_violation")

            # AG02-04: Withheld and changes_requested dispositions denied
            for disp in ("withheld", "changes_requested"):
                alt_dec = dict(st["dec_obj"], disposition=disp)
                alt_dec_p = Path(td) / f"dec-{disp}.json"
                write_canonical_json_atomic(alt_dec_p, alt_dec)
                with self.assertRaises(PipelineError) as cm_disp:
                    final_validate_approved_candidate(
                        private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                        candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                        source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                        review_packet_path=st["pkt_p"], decision_path=alt_dec_p,
                    )
                self.assertEqual(cm_disp.exception.diagnostic_code, "disposition_not_approved")

            # Formatting-only edit to owner_decision changes raw decision_sha256 -> breaks final_receipt binding!
            raw_text = st["dec_p"].read_text(encoding="utf-8") + "\n"  # 1 extra trailing newline
            reformatted_dec_p = Path(td) / "reformatted-dec.json"
            reformatted_dec_p.write_text(raw_text, encoding="utf-8", newline="\n")
            with self.assertRaises(PipelineError) as cm_fmt:
                stage_approved_candidate(
                    private_root=st["priv"], app_root=APP_ROOT, candidate_id=st["cid"],
                    candidate_path=st["cand_p"], prepared=st["prep"], provenance_path=st["prov_p"],
                    source_path=st["src_p"], checker_receipt_path=st["chk_p"],
                    review_packet_path=st["pkt_p"], decision_path=reformatted_dec_p,
                    final_receipt_path=fin["final_receipt_path"], gate_mode="fixture",
                )
            self.assertEqual(cm_fmt.exception.diagnostic_code, "final_validation_binding_mismatch")

            # AG02-03: Changed review packet / checker receipt with UNCHANGED candidate bytes invalidates approval
            chk2 = copy.deepcopy(st["chk_receipt"])
            chk2["items"][0]["observed_flags"] = ["newly_surfaced_flag"]
            chk2_p = Path(td) / "chk2.json"
            write_canonical_json_atomic(chk2_p, chk2)
            pkt2_res = build_review_packet(
                private_root=st["priv"], candidate_id=st["cid"], candidate_path=st["cand_p"], prepared=st["prep"],
                provenance_path=st["prov_p"], checker_receipt_path=chk2_p, structural_receipt_path=st["struct_p"],
                flags=st["prep_res"]["flags"], code_revision="test-a13",
            )
            with self.assertRaises(PipelineError) as cm_ev:
                verify_and_import_owner_decision(
                    decision_path=st["dec_p"],
                    expected_candidate_id=st["cid"],
                    expected_candidate_sha256=st["cand_sha"],
                    expected_review_packet_sha256=pkt2_res["review_packet_sha256"],
                    expected_checker_receipt_sha256=sha256_file(chk2_p),
                )
            self.assertEqual(cm_ev.exception.diagnostic_code, "stale_review_evidence_mismatch")

            # AG02-02: Changed candidate bytes invalidate prior approval
            cand2 = copy.deepcopy(st["bundle"])
            cand2["sections"][0]["exercises"][0]["explanation"] = "Slightly altered explanation wording."
            cand2_p = Path(td) / "cand2.json"
            cand2_p.write_bytes(canonical_json_bytes(cand2))
            with self.assertRaises(PipelineError) as cm_cand:
                verify_and_import_owner_decision(
                    decision_path=st["dec_p"],
                    expected_candidate_id=st["cid"],
                    expected_candidate_sha256=sha256_file(cand2_p),
                    expected_review_packet_sha256=st["pkt_sha"],
                    expected_checker_receipt_sha256=st["chk_sha"],
                )
            self.assertEqual(cm_cand.exception.diagnostic_code, "stale_candidate_hash_mismatch")


if __name__ == "__main__":
    unittest.main(verbosity=2)
