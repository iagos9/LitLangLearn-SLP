"""Final validation gate and atomic exact-byte private export staging (FR-08, FR-09 / NFR-02, NFR-05).

Implements docs/design/hybrid-contracts.md §4 and architecture.md staging rules:
- Recomputes EVERY raw-byte binding hash at final-validate and again at stage.
- Enforces non-approved dispositions ('withheld', 'changes_requested') cannot progress.
- Enforces live export gate rejects fixture/simulated checker or test_only owner decisions.
- Copies frozen candidate raw bytes atomically without ever re-serializing JSON.
- Enforces strict path containment + per-component symlink rejection inside PRIVATE_ROOT/exports/.
- Holds on conflicting destination (preserving existing file), succeeds idempotently on exact same hash.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .appraisal import load_authoritative_flags
from .bundle import check_local_bundle_structure
from .canonical import (
    PipelineError,
    assert_safe_subpath,
    is_reparse_or_symlink,
    load_strict_json_or_hold,
    sha256_bytes,
    sha256_file,
    utc_now_iso,
    write_bytes_atomic,
    write_canonical_json_atomic,
)
from .check import (
    build_check_request,
    extract_checker_provenance,
    verify_checker_receipt_for_candidate,
)
from .constants import DEFAULT_POLICY_CODE
from .gates import capture_verified_app_context, run_actual_app_validator
from .identities import SAFE_KEY_RE, SLUG_RE, validate_safe_candidate_id
from .review import verify_and_import_owner_decision
from .rights import verify_provenance


def _verify_candidate_prepared_rights_binding(
    cand_obj: Any,
    prepared: dict[str, Any],
    rights: dict[str, Any],
    candidate_id: str,
    *,
    hold_stage: str,
) -> None:
    """Bind candidate bundle, prepared metadata, and verified rights together (A15-01)."""
    if not isinstance(prepared, dict) or prepared.get("candidate_id") != candidate_id:
        raise PipelineError(hold_stage, "prepared_candidate_id_mismatch", f"prepared.candidate_id != {candidate_id!r}")
    if (
        prepared.get("source_sha256") != rights["source_sha256"]
        or prepared.get("provenance_sha256") != rights["provenance_sha256"]
    ):
        raise PipelineError(hold_stage, "prepared_rights_hash_mismatch", "prepared hashes do not match verified provenance/source")
    if (
        not isinstance(cand_obj, dict)
        or cand_obj.get("story", {}).get("story_id") != prepared.get("story_id")
        or cand_obj.get("story", {}).get("slug") != prepared.get("slug")
        or cand_obj.get("version", {}).get("version_no") != prepared.get("version_no")
    ):
        raise PipelineError(hold_stage, "candidate_prepared_identity_mismatch", "Candidate story/version identity does not match prepared")


def final_validate_approved_candidate(
    *,
    private_root: Path,
    app_root: Path,
    candidate_id: str,
    candidate_path: Path,
    prepared: dict[str, Any],
    provenance_path: Path,
    source_path: Path,
    checker_receipt_path: Path,
    review_packet_path: Path,
    decision_path: Path,
    policy_code: str = DEFAULT_POLICY_CODE,
    require_baseline: bool = True,
    code_revision: str = "local-dev",
    expected_checker_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify rights, bindings, approval disposition, and rerun actual app validator on exact bytes."""
    cid = validate_safe_candidate_id(candidate_id, hold_stage="validation_hold")

    # 1. Re-verify rights & raw source hash
    rights = verify_provenance(provenance_path, source_path)

    # 2. Recompute raw-byte hashes of candidate, checker receipt, review packet
    cand_obj, cand_sha, _ = load_strict_json_or_hold(
        candidate_path,
        hold_stage="validation_hold",
        missing_code="missing_candidate_file",
        malformed_code="malformed_candidate_json",
        label="candidate bundle",
    )
    chk_obj, chk_sha, _ = load_strict_json_or_hold(
        checker_receipt_path,
        hold_stage="validation_hold",
        missing_code="missing_checker_receipt",
        malformed_code="malformed_checker_receipt",
        label="checker receipt",
    )
    pkt_obj, pkt_sha, _ = load_strict_json_or_hold(
        review_packet_path,
        hold_stage="validation_hold",
        missing_code="missing_review_packet",
        malformed_code="malformed_review_packet",
        label="review packet",
    )

    _verify_candidate_prepared_rights_binding(cand_obj, prepared, rights, cid, hold_stage="validation_hold")

    # 2b. Enforce local baseline-gap checks (A15-04)
    local_errors = check_local_bundle_structure(cand_obj, expected_policy_code=policy_code)
    if local_errors:
        raise PipelineError("validation_hold", "local_structural_check_failed", "; ".join(local_errors))

    # 3. Verify review packet schema & bindings match current files
    if (
        not isinstance(pkt_obj, dict)
        or pkt_obj.get("format") != "slp.review_packet.v1"
        or pkt_obj.get("candidate_id") != cid
        or pkt_obj.get("candidate_sha256") != cand_sha
        or pkt_obj.get("checker_receipt_sha256") != chk_sha
        or pkt_obj.get("checker_mode") != (chk_obj.get("mode") if isinstance(chk_obj, dict) else None)
        or pkt_obj.get("provenance_sha256") != rights["provenance_sha256"]
        or pkt_obj.get("source_sha256") != rights["source_sha256"]
    ):
        raise PipelineError("validation_hold", "stale_review_evidence_mismatch", "Review packet bindings are stale or malformed")

    # 4. Verify current app context matches review packet app_context_sha256
    try:
        _, cur_app_ctx_sha, _ = capture_verified_app_context(
            app_root, policy_code=policy_code, require_baseline=require_baseline
        )
    except PipelineError as exc:
        raise PipelineError("validation_hold", exc.diagnostic_code, exc.message) from exc
    if pkt_obj.get("app_context_sha256") != cur_app_ctx_sha:
        raise PipelineError(
            "validation_hold",
            "app_context_sha256_mismatch",
            f"Current app_context_sha256 {cur_app_ctx_sha} differs from reviewed {pkt_obj.get('app_context_sha256')}",
        )

    # 5. Re-verify checker receipt provenance, stage/outcome/items & blind fingerprints (A15-01, C01-F02)
    try:
        cur_creq = build_check_request(cand_obj, prepared)
    except PipelineError as exc:
        raise PipelineError("validation_hold", exc.diagnostic_code, exc.message) from exc
    verify_checker_receipt_for_candidate(
        chk_obj,
        cur_creq,
        cid,
        expected_checker_contract=expected_checker_contract,
        hold_stage="validation_hold",
    )
    cur_checker_prov = extract_checker_provenance(chk_obj)
    if pkt_obj.get("checker_provenance") != cur_checker_prov:
        raise PipelineError(
            "validation_hold",
            "checker_provenance_mismatch",
            "Review packet checker_provenance is missing or differs from verified checker receipt provenance",
        )

    # 5b. Re-verify authoritative persistent flag store & exact reviewed flag history (C01-F03)
    cur_auth_flags, cur_flags_sha, _ = load_authoritative_flags(
        private_root,
        cid,
        expected_prepared_flag_ids=prepared.get("flag_ids", []),
        expected_source_sha256=rights["source_sha256"],
        hold_stage="validation_hold",
    )
    if pkt_obj.get("flags_sha256") != cur_flags_sha or pkt_obj.get("flags") != cur_auth_flags:
        raise PipelineError(
            "validation_hold",
            "stale_flag_history_mismatch",
            f"Authoritative flag history {cur_flags_sha} differs from reviewed packet flags_sha256 {pkt_obj.get('flags_sha256')!r}",
        )

    # 6. Verify owner decision raw-byte bindings and disposition == 'approved'
    dec_info = verify_and_import_owner_decision(
        decision_path=decision_path,
        expected_candidate_id=cid,
        expected_candidate_sha256=cand_sha,
        expected_review_packet_sha256=pkt_sha,
        expected_checker_receipt_sha256=chk_sha,
    )
    if dec_info["decision"]["disposition"] != "approved":
        raise PipelineError(
            "validation_hold",
            "disposition_not_approved",
            f"Owner disposition is {dec_info['decision']['disposition']!r}; only 'approved' may proceed",
        )

    # 7. Rerun actual Node app validator on the unchanged candidate bytes
    final_receipt = run_actual_app_validator(
        candidate_path=candidate_path,
        app_root=app_root,
        stage="final_validate",
        policy_code=policy_code,
        require_baseline=require_baseline,
        code_revision=code_revision,
        candidate_id=cid,
        decision_sha256=dec_info["decision_sha256"],
        mode="local",
    )
    final_receipt["review_packet_sha256"] = pkt_sha
    final_receipt["checker_receipt_sha256"] = chk_sha
    final_receipt["checker_provenance"] = cur_checker_prov
    final_receipt["flags_sha256"] = cur_flags_sha
    final_receipt["input_sha256s"]["review_packet_sha256"] = pkt_sha
    final_receipt["input_sha256s"]["checker_receipt_sha256"] = chk_sha
    final_receipt["input_sha256s"]["flags_sha256"] = cur_flags_sha

    receipt_path = assert_safe_subpath(
        private_root / "runs",
        Path(cid) / "receipts" / f"final_validate.{cand_sha[:12]}.receipt.json",
        hold_stage="validation_hold",
    )
    final_receipt_sha, _ = write_canonical_json_atomic(receipt_path, final_receipt)
    return {
        "final_receipt_path": receipt_path,
        "final_receipt_sha256": final_receipt_sha,
        "final_receipt": final_receipt,
        "decision_sha256": dec_info["decision_sha256"],
        "candidate_sha256": cand_sha,
    }


def _is_reparse_or_symlink(path: Path) -> bool:
    return is_reparse_or_symlink(path)


def _assert_safe_export_destination(export_root: Path, rel_dest: Path) -> Path:
    """Strictly contain destination inside export_root and reject '.', '', traversal, symlinks, or junctions."""
    return assert_safe_subpath(export_root, rel_dest, hold_stage="export_hold", code="path_containment_violation")


def stage_approved_candidate(
    *,
    private_root: Path,
    app_root: Path,
    candidate_id: str,
    candidate_path: Path,
    prepared: dict[str, Any],
    provenance_path: Path,
    source_path: Path,
    checker_receipt_path: Path,
    review_packet_path: Path,
    decision_path: Path,
    final_receipt_path: Path,
    gate_mode: str = "live",
    policy_code: str = DEFAULT_POLICY_CODE,
    require_baseline: bool = True,
    relative_dest_override: Path | None = None,
    expected_checker_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Copy verified exact candidate bytes atomically into PRIVATE_ROOT/exports/ after all gates pass."""
    if gate_mode not in ("live", "fixture"):
        raise PipelineError("export_hold", "invalid_gate_mode", f"gate_mode must be 'live' or 'fixture', got {gate_mode!r}")
    cid = validate_safe_candidate_id(candidate_id, hold_stage="export_hold")

    # 1. Rights eligibility
    try:
        rights = verify_provenance(provenance_path, source_path)
    except PipelineError as exc:
        raise PipelineError("export_hold", exc.diagnostic_code, exc.message) from exc

    # 2. Load raw bytes and recompute ALL bindings from disk
    cand_obj, cand_sha, cand_bytes = load_strict_json_or_hold(
        candidate_path,
        hold_stage="export_hold",
        missing_code="missing_candidate_file",
        malformed_code="malformed_candidate_json",
        label="candidate bundle",
    )
    chk_obj, chk_sha, _ = load_strict_json_or_hold(
        checker_receipt_path,
        hold_stage="export_hold",
        missing_code="missing_checker_receipt",
        malformed_code="malformed_checker_receipt",
        label="checker receipt",
    )
    pkt_obj, pkt_sha, _ = load_strict_json_or_hold(
        review_packet_path,
        hold_stage="export_hold",
        missing_code="missing_review_packet",
        malformed_code="malformed_review_packet",
        label="review packet",
    )
    final_obj, final_sha, _ = load_strict_json_or_hold(
        final_receipt_path,
        hold_stage="export_hold",
        missing_code="missing_final_validator_receipt",
        malformed_code="malformed_final_validator_receipt",
        label="final validator receipt",
    )

    _verify_candidate_prepared_rights_binding(cand_obj, prepared, rights, cid, hold_stage="export_hold")

    # Enforce local baseline-gap checks at staging boundary too (A15-04)
    local_errors = check_local_bundle_structure(cand_obj, expected_policy_code=policy_code)
    if local_errors:
        raise PipelineError("export_hold", "local_structural_check_failed", "; ".join(local_errors))

    # 3. Verify owner decision & disposition == 'approved'
    try:
        dec_info = verify_and_import_owner_decision(
            decision_path=decision_path,
            expected_candidate_id=cid,
            expected_candidate_sha256=cand_sha,
            expected_review_packet_sha256=pkt_sha,
            expected_checker_receipt_sha256=chk_sha,
        )
    except PipelineError as exc:
        raise PipelineError("export_hold", exc.diagnostic_code, exc.message) from exc

    dec = dec_info["decision"]
    dec_sha = dec_info["decision_sha256"]
    if dec["disposition"] != "approved":
        raise PipelineError("export_hold", "disposition_not_approved", f"Disposition is {dec['disposition']!r}")

    # 4. Enforce live-mode evidence gate (AG02-05 / FR-09)
    if gate_mode == "live":
        if (
            not isinstance(chk_obj, dict)
            or not isinstance(final_obj, dict)
            or chk_obj.get("mode") != "live"
            or dec.get("mode") != "owner"
            or final_obj.get("mode") != "local"
        ):
            raise PipelineError(
                "export_hold",
                "non_live_evidence_in_live_gate",
                f"Live staging requires checker.mode='live', decision.mode='owner', final.mode='local'; "
                f"got checker={chk_obj.get('mode') if isinstance(chk_obj, dict) else None!r}, "
                f"decision={dec.get('mode')!r}, final={final_obj.get('mode') if isinstance(final_obj, dict) else None!r}",
            )

    # 5. Verify final validator receipt, review packet, & current app context match exact candidate & decision (A15-01)
    try:
        _, cur_app_ctx_sha, _ = capture_verified_app_context(
            app_root, policy_code=policy_code, require_baseline=require_baseline
        )
    except PipelineError as exc:
        raise PipelineError("export_hold", exc.diagnostic_code, exc.message) from exc
    if (
        not isinstance(final_obj, dict)
        or not isinstance(pkt_obj, dict)
        or final_obj.get("format") != "slp.stage_receipt.v1"
        or final_obj.get("stage") != "final_validate"
        or final_obj.get("outcome") != "pass"
        or final_obj.get("exit_code") != 0
        or final_obj.get("app_state_unchanged") is not True
        or final_obj.get("candidate_id") != cid
        or final_obj.get("candidate_sha256") != cand_sha
        or final_obj.get("decision_sha256") != dec_sha
        or final_obj.get("review_packet_sha256") != pkt_sha
        or final_obj.get("checker_receipt_sha256") != chk_sha
        or final_obj.get("app_context_sha256") != cur_app_ctx_sha
        or pkt_obj.get("format") != "slp.review_packet.v1"
        or pkt_obj.get("candidate_id") != cid
        or pkt_obj.get("candidate_sha256") != cand_sha
        or pkt_obj.get("checker_receipt_sha256") != chk_sha
        or pkt_obj.get("checker_mode") != (chk_obj.get("mode") if isinstance(chk_obj, dict) else None)
        or pkt_obj.get("app_context_sha256") != cur_app_ctx_sha
        or pkt_obj.get("source_sha256") != rights["source_sha256"]
        or pkt_obj.get("provenance_sha256") != rights["provenance_sha256"]
    ):
        raise PipelineError(
            "export_hold",
            "final_validation_binding_mismatch",
            "Final validator receipt, review packet, or app_context_sha256 does not match exact candidate and decision",
        )

    # 6. Verify checker receipt complete provenance, items & blind_input_sha256 (A15-01, C01-F02)
    try:
        cur_creq = build_check_request(cand_obj, prepared)
    except PipelineError as exc:
        raise PipelineError("export_hold", exc.diagnostic_code, exc.message) from exc
    verify_checker_receipt_for_candidate(
        chk_obj,
        cur_creq,
        cid,
        expected_checker_contract=expected_checker_contract,
        hold_stage="export_hold",
    )
    cur_checker_prov = extract_checker_provenance(chk_obj)
    if (
        pkt_obj.get("checker_provenance") != cur_checker_prov
        or final_obj.get("checker_provenance") != cur_checker_prov
    ):
        raise PipelineError(
            "export_hold",
            "checker_provenance_mismatch",
            "Review packet or final receipt checker_provenance does not match verified checker receipt",
        )

    # 6b. Re-verify authoritative persistent flag store & exact reviewed flag history (C01-F03)
    cur_auth_flags, cur_flags_sha, _ = load_authoritative_flags(
        private_root,
        cid,
        expected_prepared_flag_ids=prepared.get("flag_ids", []),
        expected_source_sha256=rights["source_sha256"],
        hold_stage="export_hold",
    )
    if (
        pkt_obj.get("flags_sha256") != cur_flags_sha
        or pkt_obj.get("flags") != cur_auth_flags
        or final_obj.get("flags_sha256") != cur_flags_sha
    ):
        raise PipelineError(
            "export_hold",
            "stale_flag_history_mismatch",
            f"Authoritative flag history {cur_flags_sha} differs from reviewed/validated flags_sha256",
        )

    # 7. Construct safe relative destination and enforce path containment + symlink/junction checks BEFORE mkdir (A15-07)
    slug = str(cand_obj["story"]["slug"])
    version_no = int(cand_obj["version"]["version_no"])
    if not SAFE_KEY_RE.match(cid) or not SLUG_RE.match(slug):
        raise PipelineError("export_hold", "path_containment_violation", f"Unsafe candidate_id/slug: {cid}/{slug}")

    if is_reparse_or_symlink(private_root):
        raise PipelineError("export_hold", "path_containment_violation", "private_root cannot be a symlink or junction")
    export_root = private_root / "exports"
    if is_reparse_or_symlink(export_root):
        raise PipelineError("export_hold", "path_containment_violation", "Export root cannot be a symlink or junction")
    export_root.mkdir(parents=True, exist_ok=True)
    rel_dest = relative_dest_override if relative_dest_override is not None else Path(cid) / cand_sha / f"{slug}.v{version_no}.json"
    dest_path = _assert_safe_export_destination(export_root, rel_dest)

    # 8. Conflict vs idempotent same-hash retry vs atomic raw-byte copy (NEVER re-serialize JSON!)
    idempotent_reused = False
    if dest_path.exists():
        if dest_path.is_dir():
            raise PipelineError(
                "export_hold",
                "destination_conflict",
                f"Existing destination {dest_path} is a directory; refusing to overwrite",
            )
        existing_sha = sha256_file(dest_path)
        if existing_sha != cand_sha:
            raise PipelineError(
                "export_hold",
                "destination_conflict",
                f"Existing file at {dest_path} has hash {existing_sha} != {cand_sha}; refusing to overwrite",
            )
        idempotent_reused = True
    else:
        write_bytes_atomic(dest_path, cand_bytes)

    # 9. Verify exact byte equality on disk before emitting staged receipt
    staged_sha = sha256_file(dest_path)
    if staged_sha != cand_sha:
        raise PipelineError("export_hold", "staged_hash_mismatch", f"Staged hash {staged_sha} != candidate {cand_sha}")

    export_receipt = {
        "format": "slp.export_receipt.v1",
        "stage": "stage",
        "outcome": "pass",
        "gate_mode": gate_mode,
        "candidate_id": cid,
        "candidate_sha256": cand_sha,
        "decision_sha256": dec_sha,
        "review_packet_sha256": pkt_sha,
        "checker_receipt_sha256": chk_sha,
        "checker_provenance": cur_checker_prov,
        "flags_sha256": cur_flags_sha,
        "final_receipt_sha256": final_sha,
        "app_context_sha256": cur_app_ctx_sha,
        "private_relative_destination": rel_dest.as_posix(),
        "export_sha256": staged_sha,
        "idempotent_reused": idempotent_reused,
        "staged_utc": utc_now_iso(),
    }
    exp_receipt_path = assert_safe_subpath(
        private_root / "runs",
        Path(cid) / "receipts" / f"export.{cand_sha[:12]}.receipt.json",
        hold_stage="export_hold",
    )
    exp_receipt_sha, _ = write_canonical_json_atomic(exp_receipt_path, export_receipt)

    return {
        "staged_path": dest_path,
        "export_sha256": staged_sha,
        "idempotent_reused": idempotent_reused,
        "export_receipt_path": exp_receipt_path,
        "export_receipt_sha256": exp_receipt_sha,
        "export_receipt": export_receipt,
    }
