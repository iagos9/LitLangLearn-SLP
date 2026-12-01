"""Command-line interface for LitLangLearn Story Library Pipeline (`python -m slp_pipeline`).

Every command requires an explicit `--private-root` (and `--app-root` where app context
is inspected). Supports deterministic resume, dry-run planning, and explicit hold reporting.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .canonical import (
    PipelineError,
    assert_safe_subpath,
    load_strict_json_or_hold,
    sha256_file,
    write_canonical_json_atomic,
)
from .check import build_check_request
from .constants import DEFAULT_POLICY_CODE, PIPELINE_VERSION
from .draft import build_draft_request
from .evaluation import aggregate_pilot_metrics
from .export import final_validate_approved_candidate, stage_approved_candidate
from .gates import run_actual_app_validator
from .identities import validate_safe_candidate_id, validate_safe_sha256, validate_safe_work_id
from .model_io import ManualFileBridgeAdapter
from .prepare import prepare_work


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _load_prepared(private_root: Path, candidate_id: str) -> dict[str, Any]:
    cid = validate_safe_candidate_id(candidate_id, hold_stage="intake_hold")
    p = assert_safe_subpath(private_root / "runs", Path(cid) / "prepared.json", hold_stage="intake_hold")
    obj, _, _ = load_strict_json_or_hold(
        p,
        hold_stage="intake_hold",
        missing_code="missing_prepared_artifact",
        malformed_code="malformed_prepared_artifact",
        label="prepared artifact",
    )
    if not isinstance(obj, dict):
        raise PipelineError("intake_hold", "malformed_prepared_artifact", "Prepared artifact must be an object")
    return obj


def _resolve_candidate_path(private_root: Path, candidate_id: str, candidate_sha256: str) -> Path:
    cid = validate_safe_candidate_id(candidate_id, hold_stage="structural_hold")
    csha = validate_safe_sha256(candidate_sha256, hold_stage="structural_hold", label="candidate_sha256")
    p = assert_safe_subpath(
        private_root / "runs",
        Path(cid) / "candidates" / f"{csha}.json",
        hold_stage="structural_hold",
    )
    if not p.exists() or p.is_dir():
        raise PipelineError("structural_hold", "missing_candidate_revision", f"Candidate revision not found: {p}")
    # Verify actual disk bytes match the CLI-pinned --candidate-sha256 (A15-02)
    actual_sha = sha256_file(p)
    if actual_sha != csha:
        raise PipelineError(
            "structural_hold",
            "candidate_filename_hash_mismatch",
            f"Candidate file bytes hash {actual_sha} != pinned --candidate-sha256 {csha}",
        )
    return p


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slp_pipeline", description="LitLangLearn Story Library Pipeline CLI")
    parser.add_argument("--version", action="version", version=f"slp_pipeline {PIPELINE_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    # prepare
    p_prep = sub.add_parser("prepare", help="Run P03 local source preparation and lexical selection")
    p_prep.add_argument("--private-root", required=True, type=Path)
    p_prep.add_argument("--work", required=True, help="Work ID (e.g., A or B)")
    p_prep.add_argument("--provenance", type=Path, default=None)
    p_prep.add_argument("--source", type=Path, default=None)
    p_prep.add_argument("--screening", type=Path, default=None)
    p_prep.add_argument("--version-no", type=int, default=1)
    p_prep.add_argument("--cefr", default="B1")
    p_prep.add_argument("--stdlib-only", action="store_true", help="Use explicit stdlib flemma proxy instead of spaCy")

    # status
    p_stat = sub.add_parser("status", help="Show sanitized private-run status and budget summary")
    p_stat.add_argument("--private-root", required=True, type=Path)
    p_stat.add_argument("--work", default=None)

    # draft-request (manual bridge / dry-run)
    p_dreq = sub.add_parser("draft-request", help="Write delimited draft request envelope (no API call)")
    p_dreq.add_argument("--private-root", required=True, type=Path)
    p_dreq.add_argument("--candidate", required=True)
    p_dreq.add_argument("--section", type=int, action="append", default=None)
    p_dreq.add_argument("--out", type=Path, required=True)

    # check-request (manual bridge / allowlist)
    p_creq = sub.add_parser("check-request", help="Write allowlisted blind checker request envelope (no API call)")
    p_creq.add_argument("--private-root", required=True, type=Path)
    p_creq.add_argument("--candidate", required=True)
    p_creq.add_argument("--candidate-sha256", required=True)
    p_creq.add_argument("--out", type=Path, required=True)

    # structural-check
    p_struct = sub.add_parser("structural-check", help="Run actual read-only app validator on candidate revision")
    p_struct.add_argument("--private-root", required=True, type=Path)
    p_struct.add_argument("--app-root", required=True, type=Path)
    p_struct.add_argument("--candidate", required=True)
    p_struct.add_argument("--candidate-sha256", required=True)
    p_struct.add_argument("--policy-code", default=DEFAULT_POLICY_CODE)

    # final-validate
    p_fin = sub.add_parser("final-validate", help="Verify exact approval bindings and rerun actual app validator")
    p_fin.add_argument("--private-root", required=True, type=Path)
    p_fin.add_argument("--app-root", required=True, type=Path)
    p_fin.add_argument("--candidate", required=True)
    p_fin.add_argument("--candidate-sha256", required=True)
    p_fin.add_argument("--checker-receipt", required=True, type=Path)
    p_fin.add_argument("--review-packet", required=True, type=Path)
    p_fin.add_argument("--decision", required=True, type=Path)
    p_fin.add_argument("--expected-provider", default=None)
    p_fin.add_argument("--expected-model-id", default=None)
    p_fin.add_argument("--expected-settings-sha256", default=None)
    p_fin.add_argument("--expected-code-revision", default=None)
    p_fin.add_argument("--expected-mode", default=None)

    # stage
    p_stage = sub.add_parser("stage", help="Atomically stage exact validated approved bytes to PRIVATE_ROOT/exports/")
    p_stage.add_argument("--private-root", required=True, type=Path)
    p_stage.add_argument("--app-root", required=True, type=Path)
    p_stage.add_argument("--candidate", required=True)
    p_stage.add_argument("--candidate-sha256", required=True)
    p_stage.add_argument("--checker-receipt", required=True, type=Path)
    p_stage.add_argument("--review-packet", required=True, type=Path)
    p_stage.add_argument("--decision", required=True, type=Path)
    p_stage.add_argument("--final-receipt", required=True, type=Path)
    p_stage.add_argument("--gate-mode", choices=("live", "fixture"), default="live")
    p_stage.add_argument("--expected-provider", default=None)
    p_stage.add_argument("--expected-model-id", default=None)
    p_stage.add_argument("--expected-settings-sha256", default=None)
    p_stage.add_argument("--expected-code-revision", default=None)
    p_stage.add_argument("--expected-mode", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            res = prepare_work(
                private_root=args.private_root.resolve(),
                work_id=args.work,
                provenance_path=args.provenance,
                source_path=args.source,
                screening_path=args.screening,
                version_no=args.version_no,
                provisional_cefr=args.cefr,
                prefer_spacy=not args.stdlib_only,
            )
            p = res["prepared"]
            _print_json({
                "status": "pass",
                "stage": "prepare",
                "candidate_id": res["candidate_id"],
                "work_id": p["work_id"],
                "work_key": p["work_key"],
                "prepared_sha256": res["prepared_sha256"],
                "paragraph_count": len(p["paragraphs"]),
                "section_target_counts": {s["logical_section_id"]: len(s["targets"]) for s in p["sections"]},
                "lexical_method": p["lexical_profile"]["method"],
                "lexical_coverage": p["lexical_profile"]["coverage"],
            })
            return 0

        if args.command == "status":
            summary = aggregate_pilot_metrics(private_root=args.private_root.resolve(), work_filter=args.work)
            _print_json(summary)
            return 0

        if args.command == "draft-request":
            prep = _load_prepared(args.private_root.resolve(), args.candidate)
            dreq = build_draft_request(prep, section_positions=args.section)
            bridge = ManualFileBridgeAdapter()
            meta = bridge.write_request(
                role="draft",
                system_prompt=dreq["system_prompt"],
                request_payload=dreq["request"],
                dest_path=args.out.resolve(),
            )
            _print_json({"status": "pass", "requested_items": len(dreq["requested_item_ids"]), **meta})
            return 0

        if args.command == "check-request":
            priv = args.private_root.resolve()
            prep = _load_prepared(priv, args.candidate)
            cand_p = _resolve_candidate_path(priv, args.candidate, args.candidate_sha256)
            cand_obj, _, _ = load_strict_json_or_hold(
                cand_p,
                hold_stage="check_hold",
                missing_code="missing_candidate_file",
                malformed_code="malformed_candidate_json",
                label="candidate bundle",
            )
            creq = build_check_request(cand_obj, prep)
            bridge = ManualFileBridgeAdapter()
            meta = bridge.write_request(
                role="check",
                system_prompt=creq["system_prompt"],
                request_payload=creq["request"],
                dest_path=args.out.resolve(),
            )
            _print_json({"status": "pass", "requested_items": len(creq["requested_item_ids"]), **meta})
            return 0

        if args.command == "structural-check":
            priv = args.private_root.resolve()
            cid = validate_safe_candidate_id(args.candidate, hold_stage="structural_hold")
            cand_p = _resolve_candidate_path(priv, cid, args.candidate_sha256)
            receipt = run_actual_app_validator(
                candidate_path=cand_p,
                app_root=args.app_root.resolve(),
                stage="structural_check",
                policy_code=args.policy_code,
                candidate_id=cid,
            )
            rpath = assert_safe_subpath(
                priv / "runs",
                Path(cid) / "receipts" / f"structural_check.{receipt['candidate_sha256'][:12]}.receipt.json",
                hold_stage="structural_hold",
            )
            rsha, _ = write_canonical_json_atomic(rpath, receipt)
            _print_json({
                "status": "pass",
                "candidate_sha256": receipt["candidate_sha256"],
                "app_context_sha256": receipt["app_context_sha256"],
                "receipt_sha256": rsha,
            })
            return 0

        if args.command == "final-validate":
            priv = args.private_root.resolve()
            cid = validate_safe_candidate_id(args.candidate, hold_stage="validation_hold")
            prep = _load_prepared(priv, cid)
            wid = validate_safe_work_id(prep.get("work_id"), hold_stage="validation_hold")
            src_dir = assert_safe_subpath(priv / "sources", Path(wid), hold_stage="validation_hold")
            cand_p = _resolve_candidate_path(priv, cid, args.candidate_sha256)
            contract = {
                k: v for k, v in (
                    ("provider", args.expected_provider),
                    ("model_id", args.expected_model_id),
                    ("settings_sha256", args.expected_settings_sha256),
                    ("code_revision", args.expected_code_revision),
                    ("mode", args.expected_mode),
                ) if v is not None
            } or None
            res = final_validate_approved_candidate(
                private_root=priv,
                app_root=args.app_root.resolve(),
                candidate_id=cid,
                candidate_path=cand_p,
                prepared=prep,
                provenance_path=src_dir / "provenance.json",
                source_path=src_dir / "original.txt",
                checker_receipt_path=args.checker_receipt.resolve(),
                review_packet_path=args.review_packet.resolve(),
                decision_path=args.decision.resolve(),
                expected_checker_contract=contract,
            )
            _print_json({"status": "pass", "final_receipt_sha256": res["final_receipt_sha256"], "candidate_sha256": res["candidate_sha256"]})
            return 0

        if args.command == "stage":
            priv = args.private_root.resolve()
            cid = validate_safe_candidate_id(args.candidate, hold_stage="export_hold")
            prep = _load_prepared(priv, cid)
            wid = validate_safe_work_id(prep.get("work_id"), hold_stage="export_hold")
            src_dir = assert_safe_subpath(priv / "sources", Path(wid), hold_stage="export_hold")
            cand_p = _resolve_candidate_path(priv, cid, args.candidate_sha256)
            contract = {
                k: v for k, v in (
                    ("provider", args.expected_provider),
                    ("model_id", args.expected_model_id),
                    ("settings_sha256", args.expected_settings_sha256),
                    ("code_revision", args.expected_code_revision),
                    ("mode", args.expected_mode),
                ) if v is not None
            } or None
            res = stage_approved_candidate(
                private_root=priv,
                app_root=args.app_root.resolve(),
                candidate_id=cid,
                candidate_path=cand_p,
                prepared=prep,
                provenance_path=src_dir / "provenance.json",
                source_path=src_dir / "original.txt",
                checker_receipt_path=args.checker_receipt.resolve(),
                review_packet_path=args.review_packet.resolve(),
                decision_path=args.decision.resolve(),
                final_receipt_path=args.final_receipt.resolve(),
                gate_mode=args.gate_mode,
                expected_checker_contract=contract,
            )
            _print_json({
                "status": "staged",
                "export_sha256": res["export_sha256"],
                "idempotent_reused": res["idempotent_reused"],
                "export_receipt_sha256": res["export_receipt_sha256"],
            })
            return 0

    except PipelineError as exc:
        _print_json({
            "status": "hold",
            "hold_stage": exc.hold_stage,
            "diagnostic_code": exc.diagnostic_code,
            "message": exc.message,
        })
        return 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
