"""Human review packet assembly, persistent flag union, and exact raw-byte decision binding (FR-07, FR-08 / NFR-02, NFR-04).

Implements docs/design/hybrid-contracts.md §4:
- Recomputes blind fingerprints from the actual candidate bytes on disk so stale
  checker receipts cannot silently enter a review packet.
- Recomputes disagreement/abstention fresh against current draft keys even when
  blind inputs were unchanged.
- Preserves 100% of persistent flags (and checker observed_flags) even after model agreement.
- Hashes external review_packet, checker_receipt, and owner_decision by RAW FILE BYTES
  with zero self-referential hashes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .appraisal import create_flag, reconcile_and_persist_authoritative_flags
from .canonical import (
    PipelineError,
    assert_safe_subpath,
    canonical_sha256,
    load_strict_json_or_hold,
    utc_now_iso,
    write_canonical_json_atomic,
)
from .check import (
    build_check_request,
    extract_checker_provenance,
    verify_checker_receipt_for_candidate,
)
from .constants import ALLOWED_DECISION_MODES, ALLOWED_DISPOSITIONS
from .identities import derive_sense_id, validate_safe_candidate_id

REQUIRED_DECISION_FIELDS = (
    "format",
    "candidate_id",
    "candidate_sha256",
    "review_packet_sha256",
    "checker_receipt_sha256",
    "disposition",
    "decided_utc",
    "owner_ref",
    "reason",
    "mode",
)


def build_review_packet(
    *,
    private_root: Path,
    candidate_id: str,
    candidate_path: Path,
    prepared: dict[str, Any],
    provenance_path: Path,
    checker_receipt_path: Path,
    structural_receipt_path: Path,
    flags: list[dict[str, Any]] | None = None,
    expected_checker_contract: dict[str, Any] | None = None,
    code_revision: str = "local-dev",
) -> dict[str, Any]:
    """Assemble and freeze immutable slp.review_packet.v1 bound to exact raw artifact hashes."""
    cid = validate_safe_candidate_id(candidate_id, hold_stage="validation_hold")
    cand_obj, cand_sha, _ = load_strict_json_or_hold(
        candidate_path,
        hold_stage="validation_hold",
        missing_code="missing_candidate_file",
        malformed_code="malformed_candidate_json",
        label="candidate bundle",
    )
    prov_obj, prov_sha, _ = load_strict_json_or_hold(
        provenance_path,
        hold_stage="rights_hold",
        missing_code="missing_provenance",
        malformed_code="malformed_provenance",
        label="provenance record",
    )
    chk_obj, chk_sha, _ = load_strict_json_or_hold(
        checker_receipt_path,
        hold_stage="check_hold",
        missing_code="missing_checker_receipt",
        malformed_code="malformed_checker_receipt",
        label="checker receipt",
    )
    struct_obj, struct_sha, _ = load_strict_json_or_hold(
        structural_receipt_path,
        hold_stage="validation_hold",
        missing_code="missing_structural_receipt",
        malformed_code="malformed_structural_receipt",
        label="structural receipt",
    )

    # Verify provenance eligibility and prepared/candidate identity bindings (A15-01)
    if not isinstance(prov_obj, dict) or prov_obj.get("rights_state") != "eligible":
        raise PipelineError("rights_hold", "rights_not_eligible", f"Provenance rights_state must be 'eligible', got {prov_obj.get('rights_state') if isinstance(prov_obj, dict) else None!r}")
    if prepared.get("candidate_id") != cid:
        raise PipelineError("validation_hold", "prepared_candidate_id_mismatch", f"prepared.candidate_id {prepared.get('candidate_id')!r} != {cid!r}")
    if (
        prov_obj.get("source_sha256") != prepared.get("source_sha256")
        or prov_sha != prepared.get("provenance_sha256")
    ):
        raise PipelineError("rights_hold", "provenance_prepared_mismatch", "Provenance hash or source_sha256 does not match prepared artifact")
    if (
        not isinstance(cand_obj, dict)
        or cand_obj.get("story", {}).get("story_id") != prepared.get("story_id")
        or cand_obj.get("story", {}).get("slug") != prepared.get("slug")
        or cand_obj.get("version", {}).get("version_no") != prepared.get("version_no")
    ):
        raise PipelineError("validation_hold", "candidate_prepared_identity_mismatch", "Candidate story/version identity does not match prepared")

    if (
        not isinstance(struct_obj, dict)
        or struct_obj.get("stage") != "structural_check"
        or struct_obj.get("outcome") != "pass"
        or struct_obj.get("candidate_sha256") != cand_sha
        or (struct_obj.get("candidate_id") is not None and struct_obj.get("candidate_id") != cid)
    ):
        raise PipelineError(
            "validation_hold",
            "stale_structural_receipt",
            "Structural receipt must be a passing structural_check matching exact candidate_sha256",
        )

    # Recompute exact per-item blind fingerprints from the actual candidate bytes on disk & verify complete checker provenance (C01-F02)!
    cur_check_req = build_check_request(cand_obj, prepared)
    chk_by_item = verify_checker_receipt_for_candidate(
        chk_obj,
        cur_check_req,
        cid,
        expected_checker_contract=expected_checker_contract,
        hold_stage="check_hold",
    )
    checker_prov = extract_checker_provenance(chk_obj)

    # Index prepared target -> item_id via deterministic derived sense_id (A15-06)
    source_sha = prepared["source_sha256"]
    work_key = prepared["work_key"]
    version_no = int(prepared["version_no"])

    target_by_sec_sense: dict[tuple[str, str], dict[str, Any]] = {}
    for sec in prepared["sections"]:
        sk = sec["section_key"]
        lsid = sec["logical_section_id"]
        for t in sec["targets"]:
            expected_sid = derive_sense_id(work_key, lsid, t["item_id"], version_no)
            target_by_sec_sense[(sk, expected_sid)] = t

    # Collect checker observed_flags first so authoritative flags.json reconciles & persists atomically (C01-F03)
    checker_observed_flag_objs: list[dict[str, Any]] = []
    for sec in cand_obj["sections"]:
        sk = sec["section_key"]
        for ex in sec["exercises"]:
            t = target_by_sec_sense[(sk, ex["sense_id"])]
            item_id = t["item_id"]
            chk_row = chk_by_item[item_id]
            for obs in chk_row.get("observed_flags", []):
                checker_observed_flag_objs.append(
                    create_flag(
                        origin="blind_checker",
                        category="checker_observed",
                        source_sha256=source_sha,
                        scope={"level": "item", "item_id": item_id, "section_key": sk},
                        reason=obs,
                        opened_utc=chk_obj.get("finished_utc") or utc_now_iso(),
                    )
                )

    all_flags, auth_flags_sha, _ = reconcile_and_persist_authoritative_flags(
        private_root,
        cid,
        prepared_flag_ids=prepared.get("flag_ids", []),
        expected_source_sha256=source_sha,
        caller_flags=flags,
        additional_flags=checker_observed_flag_objs,
        hold_stage="validation_hold",
    )

    items_evidence: list[dict[str, Any]] = []
    agree_count = 0
    disagree_count = 0
    abstain_count = 0

    for sec in cand_obj["sections"]:
        sk = sec["section_key"]
        vocab_by_sense = {v["sense_id"]: v for v in sec["vocabulary"]}
        for ex in sec["exercises"]:
            sid = ex["sense_id"]
            v = vocab_by_sense[sid]
            t = target_by_sec_sense[(sk, sid)]
            item_id = t["item_id"]
            chk_row = chk_by_item[item_id]

            # Recompute agreement fresh against current candidate correct_option_id
            if chk_row["decision"] == "abstain":
                status = "abstain"
                abstain_count += 1
            elif chk_row["chosen_option_id"] == ex["correct_option_id"]:
                status = "agree"
                agree_count += 1
            else:
                status = "disagree"
                disagree_count += 1

            # Attach work, section, paragraph, and item flags (A15-12)
            p_idx = t["paragraph_index"]
            item_flags = [
                f for f in all_flags
                if f["scope"].get("level") == "work"
                or (f["scope"].get("level") == "section" and f["scope"].get("section_key") == sk)
                or (f["scope"].get("level") == "paragraph" and f["scope"].get("paragraph_index") == p_idx)
                or f["scope"].get("item_id") == item_id
            ]
            items_evidence.append({
                "item_id": item_id,
                "section_position": sec["position"],
                "section_title": sec["title"],
                "lemma": v["lemma"],
                "part_of_speech": v["part_of_speech"],
                "definition": v["definition"],
                "context": v["context"],
                "prompt": ex["prompt"],
                "options": ex["options"],
                "proposed_correct_option_id": ex["correct_option_id"],
                "proposed_explanation": ex["explanation"],
                "checker_mode": chk_obj["mode"],
                "checker_decision": chk_row["decision"],
                "checker_chosen_option_id": chk_row["chosen_option_id"],
                "checker_evidence": chk_row["evidence"],
                "checker_observed_flags": chk_row["observed_flags"],
                "agreement_status": status,
                "persistent_flag_ids": [f["flag_id"] for f in item_flags],
            })

    packet = {
        "format": "slp.review_packet.v1",
        "created_utc": utc_now_iso(),
        "code_revision": code_revision,
        "candidate_id": cid,
        "candidate_sha256": cand_sha,
        "source_sha256": source_sha,
        "provenance_sha256": prov_sha,
        "structural_receipt_sha256": struct_sha,
        "app_context_sha256": struct_obj["app_context_sha256"],
        "checker_receipt_sha256": chk_sha,
        "checker_mode": chk_obj["mode"],
        "checker_provenance": checker_prov,
        "flags_sha256": auth_flags_sha,
        "provenance_summary": {
            "title": prov_obj["title"],
            "author": prov_obj["author"],
            "edition": prov_obj["edition"],
            "rights_jurisdictions": prov_obj["rights_jurisdictions"],
            "rights_state": prov_obj["rights_state"],
        },
        "passages": [
            {"position": s["position"], "title": s["title"], "paragraphs": s["paragraphs"]}
            for s in cand_obj["sections"]
        ],
        "agreement_summary": {
            "total_core_items": len(items_evidence),
            "agree": agree_count,
            "disagree": disagree_count,
            "abstain": abstain_count,
            "persistent_flag_count": len(all_flags),
        },
        "flags": all_flags,
        "items": items_evidence,
    }

    # Content-addressed filename prevents silently overwriting a previously frozen packet (A15-08)
    expected_pkt_sha = canonical_sha256(packet)
    packet_path = assert_safe_subpath(
        private_root / "reviews",
        Path(cid) / f"packet.{cand_sha[:12]}.{chk_sha[:12]}.{expected_pkt_sha[:12]}.json",
        hold_stage="validation_hold",
    )
    packet_sha, _ = write_canonical_json_atomic(packet_path, packet)
    return {
        "review_packet_path": packet_path,
        "review_packet_sha256": packet_sha,
        "review_packet": packet,
    }


def verify_and_import_owner_decision(
    *,
    decision_path: Path,
    expected_candidate_id: str,
    expected_candidate_sha256: str,
    expected_review_packet_sha256: str,
    expected_checker_receipt_sha256: str,
) -> dict[str, Any]:
    """Verify raw-byte owner_decision file against exact candidate, packet, and checker hashes."""
    dec, raw_decision_sha, raw_bytes = load_strict_json_or_hold(
        decision_path,
        hold_stage="validation_hold",
        missing_code="missing_owner_decision",
        malformed_code="malformed_owner_decision",
        label="owner decision",
    )

    if not isinstance(dec, dict):
        raise PipelineError("validation_hold", "malformed_owner_decision", "Owner decision root must be an object")

    # Guard against circular self-reference
    if raw_decision_sha in raw_bytes.decode("utf-8", errors="replace"):
        raise PipelineError("validation_hold", "self_referential_decision_hash", "Decision file must not embed its own hash")

    missing = [k for k in REQUIRED_DECISION_FIELDS if k not in dec]
    if missing:
        raise PipelineError("validation_hold", "incomplete_owner_decision", f"Missing owner decision fields: {missing}")
    extra = sorted(set(dec.keys()) - set(REQUIRED_DECISION_FIELDS))
    if extra:
        raise PipelineError(
            "validation_hold",
            "unexpected_decision_fields",
            f"Owner decision contains unrecognized keys: {extra}",
        )

    if dec["format"] != "slp.owner_decision.v1":
        raise PipelineError("validation_hold", "invalid_decision_format", f"Unexpected format: {dec['format']!r}")
    if dec["disposition"] not in ALLOWED_DISPOSITIONS:
        raise PipelineError("validation_hold", "invalid_disposition", f"Invalid disposition: {dec['disposition']!r}")
    if dec["mode"] not in ALLOWED_DECISION_MODES:
        raise PipelineError("validation_hold", "invalid_decision_mode", f"Invalid decision mode: {dec['mode']!r}")
    for k in ("decided_utc", "owner_ref", "reason"):
        if not isinstance(dec[k], str) or not dec[k].strip():
            raise PipelineError("validation_hold", "blank_decision_field", f"Decision field {k!r} must be nonblank")

    if dec["candidate_id"] != expected_candidate_id:
        raise PipelineError("validation_hold", "decision_candidate_id_mismatch", "Decision candidate_id mismatch")
    if dec["candidate_sha256"] != expected_candidate_sha256:
        raise PipelineError(
            "validation_hold",
            "stale_candidate_hash_mismatch",
            f"Decision candidate_sha256 {dec['candidate_sha256']} != current {expected_candidate_sha256}",
        )
    if (
        dec["review_packet_sha256"] != expected_review_packet_sha256
        or dec["checker_receipt_sha256"] != expected_checker_receipt_sha256
    ):
        raise PipelineError(
            "validation_hold",
            "stale_review_evidence_mismatch",
            "Decision review_packet_sha256 or checker_receipt_sha256 does not match current review evidence",
        )

    return {
        "decision": dec,
        "decision_sha256": raw_decision_sha,
        "decision_path": decision_path,
    }
