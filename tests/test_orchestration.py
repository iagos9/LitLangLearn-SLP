"""End-to-end A14 orchestration, Windows space-path CLI, resume-after-hold, and preservation tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

IMPL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL_ROOT / "src"))
sys.path.insert(0, str(IMPL_ROOT / "tests"))

from slp_pipeline.bundle import assemble_candidate_bundle, freeze_candidate_bytes  # noqa: E402
from slp_pipeline.canonical import PipelineError, sha256_file, write_canonical_json_atomic  # noqa: E402
from slp_pipeline.check import build_check_request, validate_and_build_checker_receipt  # noqa: E402
from slp_pipeline.draft import build_draft_request, validate_and_map_draft_response  # noqa: E402
from slp_pipeline.export import final_validate_approved_candidate, stage_approved_candidate  # noqa: E402
from slp_pipeline.gates import run_actual_app_validator  # noqa: E402
from slp_pipeline.prepare import prepare_work  # noqa: E402
from slp_pipeline.review import build_review_packet  # noqa: E402
from test_gates import APP_ROOT, build_valid_draft_response_for_prepared  # noqa: E402
from test_prepare import _write_synthetic_work  # noqa: E402
from test_safeguards import HAS_SPACY, _make_agreeing_checker_items  # noqa: E402


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(IMPL_ROOT / "src")
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "slp_pipeline", *args],
        cwd=str(IMPL_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


class TestOrchestrationAndCLI(unittest.TestCase):
    def test_existing_synthetic_slp_script_preserved_and_runnable(self) -> None:
        """Preserve original implementation/slp.py synthetic bundle producer intact."""
        help_proc = subprocess.run(
            [sys.executable, str(IMPL_ROOT / "slp.py"), "--help"],
            cwd=str(IMPL_ROOT),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        if not APP_ROOT.exists():
            return
        with tempfile.TemporaryDirectory(prefix="slp-orig-preserve ") as td:
            out_path = Path(td) / "synthetic story with spaces.v1.json"
            proc = subprocess.run(
                [sys.executable, str(IMPL_ROOT / "slp.py"), "--app-root", str(APP_ROOT), "--output", str(out_path)],
                cwd=str(IMPL_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_path.exists())
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data["format"], "litlanglearn.content.v1")
            self.assertEqual(len(data["sections"]), 2)

    def test_cli_version_and_prepare_status_with_windows_space_paths(self) -> None:
        """CLI prepare, draft-request, status, and hold exit codes work on paths with spaces & explicit UTF-8."""
        proc_v = _run_cli(["--version"])
        self.assertEqual(proc_v.returncode, 0, proc_v.stderr)
        self.assertIn("slp_pipeline", proc_v.stdout)

        if not HAS_SPACY:
            self.skipTest("spaCy en_core_web_sm not installed in this Python interpreter")

        with tempfile.TemporaryDirectory(prefix="slp space root ") as td:
            priv = Path(td) / "Private Run With Spaces"
            src_p, prov_p, _, _ = _write_synthetic_work(
                priv, work_id="A", work_key="o-henry-the-gift-of-the-magi-en-original"
            )
            p_out = _run_cli([
                "prepare",
                "--private-root", str(priv),
                "--work", "A",
                "--source", str(src_p),
                "--provenance", str(prov_p),
            ])
            self.assertEqual(p_out.returncode, 0, p_out.stdout + p_out.stderr)
            prep_json = json.loads(p_out.stdout)
            self.assertEqual(prep_json["status"], "pass")
            cid = prep_json["candidate_id"]
            self.assertEqual(prep_json["section_target_counts"], {"part-01": 5, "part-02": 5})

            # CLI status filtered by --work A
            s_out = _run_cli(["status", "--private-root", str(priv), "--work", "A"])
            self.assertEqual(s_out.returncode, 0, s_out.stderr)
            stat = json.loads(s_out.stdout)
            self.assertIn(cid, stat["works"])
            self.assertEqual(stat["works"][cid]["stages"]["prepare"], "pass")

            # CLI draft-request to a destination path containing spaces
            req_out_path = Path(td) / "Manual Bridge Output" / "draft request 01.json"
            d_out = _run_cli([
                "draft-request",
                "--private-root", str(priv),
                "--candidate", cid,
                "--out", str(req_out_path),
            ])
            self.assertEqual(d_out.returncode, 0, d_out.stdout + d_out.stderr)
            self.assertTrue(req_out_path.exists())
            d_meta = json.loads(d_out.stdout)
            self.assertEqual(d_meta["requested_items"], 10)

            # Deliberate CLI hold returns exit code 2 with structured JSON
            hold_out = _run_cli([
                "draft-request",
                "--private-root", str(priv),
                "--candidate", "nonexistent-candidate-id",
                "--out", str(Path(td) / "never.json"),
            ])
            self.assertEqual(hold_out.returncode, 2)
            hold_json = json.loads(hold_out.stdout)
            self.assertEqual(hold_json["status"], "hold")
            self.assertEqual(hold_json["hold_stage"], "intake_hold")

    def test_sequential_two_work_workflow_and_cli_gate_pipeline_after_hold(self) -> None:
        """FR-10/NFR-08: Work 1 stages via CLI on space path; Work 2 hits hold then resumes without replaying Work 1."""
        if not APP_ROOT.exists():
            self.skipTest(f"Read-only APP_ROOT not present at {APP_ROOT}")
        if not HAS_SPACY:
            self.skipTest("spaCy en_core_web_sm not installed in this Python interpreter")

        with tempfile.TemporaryDirectory(prefix="slp two work spaces ") as td:
            priv = Path(td) / "Private Pilot Space"
            # --- Work 1 (A): complete fixture workflow via CLI gates ---
            src1, prov1, _, reg1 = _write_synthetic_work(
                priv, work_id="A", work_key="o-henry-the-gift-of-the-magi-en-original"
            )
            res1 = prepare_work(private_root=priv, work_id="A", registry=reg1, prefer_spacy=True)
            prep1 = res1["prepared"]
            cid1 = prep1["candidate_id"]
            dreq1 = build_draft_request(prep1)
            mapped1 = validate_and_map_draft_response(
                prep1, dreq1["requested_item_ids"], build_valid_draft_response_for_prepared(prep1)
            )
            bundle1 = assemble_candidate_bundle(
                prepared=prep1, mapped_draft_items=mapped1, synopsis="Work 1 synthetic fixture."
            )
            frozen1 = freeze_candidate_bytes(bundle=bundle1, private_root=priv, candidate_id=cid1)
            cand1_p = frozen1["candidate_path"]
            cand1_sha = frozen1["candidate_sha256"]

            # CLI structural-check + check-request on paths with spaces
            sc = _run_cli([
                "structural-check", "--private-root", str(priv), "--app-root", str(APP_ROOT),
                "--candidate", cid1, "--candidate-sha256", cand1_sha,
            ])
            self.assertEqual(sc.returncode, 0, sc.stdout + sc.stderr)
            struct1_p = priv / "runs" / cid1 / "receipts" / f"structural_check.{cand1_sha[:12]}.receipt.json"
            self.assertTrue(struct1_p.exists())

            creq_file = Path(td) / "Bridge Dir With Spaces" / "check req 1.json"
            cr_cli = _run_cli([
                "check-request", "--private-root", str(priv), "--candidate", cid1,
                "--candidate-sha256", cand1_sha, "--out", str(creq_file),
            ])
            self.assertEqual(cr_cli.returncode, 0, cr_cli.stdout + cr_cli.stderr)
            self.assertTrue(creq_file.exists())

            creq1 = build_check_request(bundle1, prep1)
            chk1_rec = validate_and_build_checker_receipt(
                check_request=creq1, response_payload={"items": _make_agreeing_checker_items(bundle1, prep1)},
                candidate_id=cid1, candidate_sha256=cand1_sha, mode="simulated", code_revision="a14-cli",
                provider="ds-sim", model_id="ds-sim", session_id="s1", settings_sha256="set1",
            )
            chk1_p = priv / "runs" / cid1 / "receipts" / f"check.{cand1_sha[:12]}.receipt.json"
            chk1_sha, _ = write_canonical_json_atomic(chk1_p, chk1_rec)
            pkt1 = build_review_packet(
                private_root=priv, candidate_id=cid1, candidate_path=cand1_p, prepared=prep1,
                provenance_path=prov1, checker_receipt_path=chk1_p, structural_receipt_path=struct1_p,
                flags=res1["flags"],
            )
            dec1_p = priv / "reviews" / cid1 / f"decision.{cand1_sha[:12]}.json"
            write_canonical_json_atomic(dec1_p, {
                "format": "slp.owner_decision.v1", "candidate_id": cid1, "candidate_sha256": cand1_sha,
                "review_packet_sha256": pkt1["review_packet_sha256"], "checker_receipt_sha256": chk1_sha,
                "disposition": "approved", "decided_utc": "2026-11-30T19:45:00Z",
                "owner_ref": "owner-synthetic-01", "reason": "Fixture CLI test approval", "mode": "test_only",
            })

            # CLI final-validate & CLI stage (fixture mode)
            fv = _run_cli([
                "final-validate", "--private-root", str(priv), "--app-root", str(APP_ROOT),
                "--candidate", cid1, "--candidate-sha256", cand1_sha,
                "--checker-receipt", str(chk1_p), "--review-packet", str(pkt1["review_packet_path"]),
                "--decision", str(dec1_p),
            ])
            self.assertEqual(fv.returncode, 0, fv.stdout + fv.stderr)
            fin1_p = priv / "runs" / cid1 / "receipts" / f"final_validate.{cand1_sha[:12]}.receipt.json"

            st_cli = _run_cli([
                "stage", "--private-root", str(priv), "--app-root", str(APP_ROOT),
                "--candidate", cid1, "--candidate-sha256", cand1_sha,
                "--checker-receipt", str(chk1_p), "--review-packet", str(pkt1["review_packet_path"]),
                "--decision", str(dec1_p), "--final-receipt", str(fin1_p), "--gate-mode", "fixture",
            ])
            self.assertEqual(st_cli.returncode, 0, st_cli.stdout + st_cli.stderr)
            st_json = json.loads(st_cli.stdout)
            self.assertEqual(st_json["status"], "staged")
            self.assertEqual(st_json["export_sha256"], cand1_sha)
            self.assertFalse(st_json["idempotent_reused"])

            # --- Work 2 (B): deliberate rights hold, then fix & resume WITHOUT replaying Work 1 ---
            src2, prov2, _, reg2 = _write_synthetic_work(
                priv, work_id="B", work_key="oscar-wilde-the-selfish-giant-en-original"
            )
            bad_prov = json.loads(prov2.read_text(encoding="utf-8"))
            bad_prov["rights_state"] = "hold_unverified"
            prov2.write_text(json.dumps(bad_prov, indent=2) + "\n", encoding="utf-8")

            with self.assertRaises(PipelineError) as cm_hold:
                prepare_work(private_root=priv, work_id="B", registry=reg2, prefer_spacy=True)
            self.assertEqual(cm_hold.exception.hold_stage, "rights_hold")

            # Fix Work 2 rights and complete preparation; Work 1 remains untouched & idempotent
            bad_prov["rights_state"] = "eligible"
            prov2.write_text(json.dumps(bad_prov, indent=2) + "\n", encoding="utf-8")
            res2 = prepare_work(private_root=priv, work_id="B", registry=reg2, prefer_spacy=True)
            self.assertEqual(res2["prepared"]["work_id"], "B")

            # Work 1 idempotent stage confirms no replay needed and hash unchanged
            st_retry = _run_cli([
                "stage", "--private-root", str(priv), "--app-root", str(APP_ROOT),
                "--candidate", cid1, "--candidate-sha256", cand1_sha,
                "--checker-receipt", str(chk1_p), "--review-packet", str(pkt1["review_packet_path"]),
                "--decision", str(dec1_p), "--final-receipt", str(fin1_p), "--gate-mode", "fixture",
            ])
            self.assertEqual(st_retry.returncode, 0, st_retry.stdout + st_retry.stderr)
            self.assertTrue(json.loads(st_retry.stdout)["idempotent_reused"])

            # CLI status shows both works accurately
            stat_all = json.loads(_run_cli(["status", "--private-root", str(priv)]).stdout)
            self.assertEqual(len(stat_all["works"]), 2)
            self.assertEqual(stat_all["works"][cid1]["stages"]["stage"], "pass")
            self.assertEqual(stat_all["works"][res2["candidate_id"]]["stages"]["prepare"], "pass")


if __name__ == "__main__":
    unittest.main(verbosity=2)
