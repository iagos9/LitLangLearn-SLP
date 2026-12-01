"""Editorial appraisal and authoritative append-only persistent flags (FR-03, FR-07 / NFR-04, C01-F03).

Persistent flags live authoritatively in `<PRIVATE_ROOT>/runs/<candidate_id>/flags.json`,
survive model agreement and disposition updates, and NEVER delete original flags or history.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .canonical import (
    SAFE_SHA256_RE,
    PipelineError,
    assert_safe_subpath,
    load_strict_json_or_hold,
    utc_now_iso,
    write_canonical_json_atomic,
)
from .constants import ALLOWED_CEFR_LEVELS
from .identities import derive_uuid, validate_safe_candidate_id

REQUIRED_FLAG_KEYS = frozenset({
    "format",
    "flag_id",
    "origin",
    "category",
    "source_sha256",
    "scope",
    "reason",
    "opened_utc",
    "dispositions",
})
REQUIRED_DISPOSITION_KEYS = frozenset({"revision", "actor", "reason", "recorded_utc"})


def create_flag(
    *,
    origin: str,
    category: str,
    source_sha256: str,
    scope: dict[str, Any],
    reason: str,
    opened_utc: str | None = None,
) -> dict[str, Any]:
    clean_origin = origin.strip() if isinstance(origin, str) else ""
    clean_category = category.strip() if isinstance(category, str) else ""
    clean_reason = reason.strip() if isinstance(reason, str) else ""
    if not clean_origin or not clean_category or not clean_reason:
        raise PipelineError("appraisal_hold", "invalid_flag", "Flag origin, category, and reason must be nonblank")
    if not isinstance(scope, dict):
        raise PipelineError("appraisal_hold", "invalid_flag", "Flag scope must be an object")
    flag_id = derive_uuid("flag", clean_origin, clean_category, source_sha256, scope, clean_reason)
    return {
        "format": "slp.flag.v1",
        "flag_id": flag_id,
        "origin": clean_origin,
        "category": clean_category,
        "source_sha256": source_sha256,
        "scope": copy.deepcopy(scope),
        "reason": clean_reason,
        "opened_utc": opened_utc or utc_now_iso(),
        "dispositions": [],
    }


def append_flag_disposition(
    flag: dict[str, Any],
    *,
    revision: str,
    actor: str,
    reason: str,
    recorded_utc: str | None = None,
) -> dict[str, Any]:
    """Append a disposition record without mutating or deleting the original flag."""
    if not revision.strip() or not actor.strip() or not reason.strip():
        raise PipelineError("appraisal_hold", "invalid_disposition", "Disposition revision, actor, and reason must be nonblank")
    updated = copy.deepcopy(flag)
    updated["dispositions"] = list(updated.get("dispositions", [])) + [
        {
            "revision": revision.strip(),
            "actor": actor.strip(),
            "reason": reason.strip(),
            "recorded_utc": recorded_utc or utc_now_iso(),
        }
    ]
    return updated


def validate_flag_record(
    flag: Any,
    *,
    expected_source_sha256: str | None = None,
    hold_stage: str = "validation_hold",
) -> dict[str, Any]:
    """Strictly validate one persistent slp.flag.v1 record and its deterministic flag_id."""
    if not isinstance(flag, dict):
        raise PipelineError(hold_stage, "malformed_flag_record", "Flag record must be a JSON object")
    missing = sorted(REQUIRED_FLAG_KEYS - set(flag.keys()))
    extra = sorted(set(flag.keys()) - REQUIRED_FLAG_KEYS)
    if missing or extra:
        raise PipelineError(
            hold_stage,
            "malformed_flag_record",
            f"Flag record key mismatch: missing={missing}, extra={extra}",
        )
    if flag["format"] != "slp.flag.v1":
        raise PipelineError(hold_stage, "malformed_flag_record", f"Unexpected flag format: {flag['format']!r}")
    for k in ("flag_id", "origin", "category", "reason", "opened_utc"):
        if not isinstance(flag[k], str) or not flag[k].strip():
            raise PipelineError(hold_stage, "malformed_flag_record", f"Flag field {k!r} must be nonblank string")
    src_sha = flag["source_sha256"]
    if not isinstance(src_sha, str) or not SAFE_SHA256_RE.fullmatch(src_sha):
        raise PipelineError(hold_stage, "malformed_flag_record", f"Invalid flag source_sha256: {src_sha!r}")
    if expected_source_sha256 is not None and src_sha != expected_source_sha256:
        raise PipelineError(
            hold_stage,
            "flag_source_hash_mismatch",
            f"Flag {flag['flag_id']} source_sha256 {src_sha} != expected {expected_source_sha256}",
        )
    if not isinstance(flag["scope"], dict):
        raise PipelineError(hold_stage, "malformed_flag_record", f"Flag {flag['flag_id']} scope must be an object")

    expected_id = derive_uuid(
        "flag",
        flag["origin"],
        flag["category"],
        src_sha,
        flag["scope"],
        flag["reason"],
    )
    if flag["flag_id"] != expected_id:
        raise PipelineError(
            hold_stage,
            "tampered_flag_history",
            f"Flag {flag['flag_id']} content does not match deterministic flag_id {expected_id}",
        )

    disps = flag["dispositions"]
    if not isinstance(disps, list):
        raise PipelineError(hold_stage, "malformed_flag_record", f"Flag {flag['flag_id']} dispositions must be a list")
    for idx, d in enumerate(disps):
        if not isinstance(d, dict):
            raise PipelineError(hold_stage, "malformed_flag_record", f"Flag {flag['flag_id']} dispositions[{idx}] must be an object")
        if set(d.keys()) != REQUIRED_DISPOSITION_KEYS:
            raise PipelineError(
                hold_stage,
                "malformed_flag_record",
                f"Flag {flag['flag_id']} dispositions[{idx}] invalid keys: {sorted(d.keys())}",
            )
        for dk in REQUIRED_DISPOSITION_KEYS:
            if not isinstance(d[dk], str) or not d[dk].strip():
                raise PipelineError(
                    hold_stage,
                    "malformed_flag_record",
                    f"Flag {flag['flag_id']} dispositions[{idx}].{dk} must be nonblank",
                )
    return copy.deepcopy(flag)


def authoritative_flags_path(private_root: Path, candidate_id: str, *, hold_stage: str = "validation_hold") -> Path:
    cid = validate_safe_candidate_id(candidate_id, hold_stage=hold_stage)
    return assert_safe_subpath(private_root / "runs", Path(cid) / "flags.json", hold_stage=hold_stage)


def load_authoritative_flags(
    private_root: Path,
    candidate_id: str,
    *,
    expected_prepared_flag_ids: list[str] | set[str] | None = None,
    expected_source_sha256: str | None = None,
    hold_stage: str = "validation_hold",
) -> tuple[list[dict[str, Any]], str, Path]:
    """Load and validate authoritative `<PRIVATE_ROOT>/runs/<cid>/flags.json` and raw SHA-256."""
    fpath = authoritative_flags_path(private_root, candidate_id, hold_stage=hold_stage)
    obj, raw_sha, _ = load_strict_json_or_hold(
        fpath,
        hold_stage=hold_stage,
        missing_code="missing_flags_file",
        malformed_code="malformed_flags_file",
        label="authoritative flags store",
    )
    if not isinstance(obj, dict) or obj.get("format") != "slp.flags.v1" or not isinstance(obj.get("flags"), list):
        raise PipelineError(hold_stage, "malformed_flags_file", f"Invalid flags store format at {fpath}")

    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for raw_flag in obj["flags"]:
        f_obj = validate_flag_record(raw_flag, expected_source_sha256=expected_source_sha256, hold_stage=hold_stage)
        fid = f_obj["flag_id"]
        if fid in seen:
            raise PipelineError(hold_stage, "duplicate_flag_id", f"Duplicate flag_id {fid} in {fpath}")
        seen.add(fid)
        validated.append(f_obj)

    if expected_prepared_flag_ids is not None:
        missing_prep = sorted(set(expected_prepared_flag_ids) - seen)
        if missing_prep:
            raise PipelineError(
                hold_stage,
                "omitted_persistent_flags",
                f"Authoritative flags store is missing upstream prepared flag_ids: {missing_prep}",
            )

    return validated, raw_sha, fpath


def _assert_append_only_flag_update(
    existing: dict[str, Any],
    candidate: dict[str, Any],
    *,
    hold_stage: str,
) -> dict[str, Any]:
    """Verify candidate flag preserves immutable fields and existing disposition prefix verbatim."""
    for immutable_k in ("origin", "category", "source_sha256", "scope", "reason", "opened_utc"):
        if existing[immutable_k] != candidate[immutable_k]:
            raise PipelineError(
                hold_stage,
                "tampered_flag_history",
                f"Flag {existing['flag_id']} altered immutable field {immutable_k!r}",
            )
    old_disps = existing["dispositions"]
    new_disps = candidate["dispositions"]
    if len(new_disps) < len(old_disps) or new_disps[: len(old_disps)] != old_disps:
        raise PipelineError(
            hold_stage,
            "tampered_flag_history",
            f"Flag {existing['flag_id']} deleted or altered prior disposition history",
        )
    return copy.deepcopy(candidate)


def reconcile_and_persist_authoritative_flags(
    private_root: Path,
    candidate_id: str,
    *,
    prepared_flag_ids: list[str] | set[str],
    expected_source_sha256: str,
    caller_flags: list[dict[str, Any]] | None = None,
    additional_flags: list[dict[str, Any]] | None = None,
    hold_stage: str = "validation_hold",
) -> tuple[list[dict[str, Any]], str, Path]:
    """Load authoritative flags, reject omissions/duplicates/history tampering, merge append-only additions, and persist."""
    auth_flags, auth_sha, fpath = load_authoritative_flags(
        private_root,
        candidate_id,
        expected_prepared_flag_ids=prepared_flag_ids,
        expected_source_sha256=expected_source_sha256,
        hold_stage=hold_stage,
    )
    auth_by_id = {f["flag_id"]: f for f in auth_flags}
    merged_order: list[str] = [f["flag_id"] for f in auth_flags]
    merged_by_id: dict[str, dict[str, Any]] = {fid: copy.deepcopy(f) for fid, f in auth_by_id.items()}

    if caller_flags is not None:
        if not isinstance(caller_flags, list):
            raise PipelineError(hold_stage, "malformed_flag_record", "caller_flags must be a list or None")
        caller_seen: set[str] = set()
        caller_validated: list[dict[str, Any]] = []
        for raw_f in caller_flags:
            vf = validate_flag_record(raw_f, expected_source_sha256=expected_source_sha256, hold_stage=hold_stage)
            fid = vf["flag_id"]
            if fid in caller_seen:
                raise PipelineError(hold_stage, "duplicate_flag_id", f"Duplicate flag_id {fid} in supplied flags")
            caller_seen.add(fid)
            caller_validated.append(vf)

        # Reject ANY omission of prepared OR authoritative persistent flags! (C01-F03)
        required_ids = set(prepared_flag_ids) | set(auth_by_id.keys())
        omitted = sorted(required_ids - caller_seen)
        if omitted:
            raise PipelineError(
                hold_stage,
                "omitted_persistent_flags",
                f"Supplied flags omitted {len(omitted)} persistent flag(s): {omitted}",
            )

        for vf in caller_validated:
            fid = vf["flag_id"]
            if fid in merged_by_id:
                merged_by_id[fid] = _assert_append_only_flag_update(merged_by_id[fid], vf, hold_stage=hold_stage)
            else:
                merged_order.append(fid)
                merged_by_id[fid] = vf

    for raw_add in additional_flags or []:
        vf = validate_flag_record(raw_add, expected_source_sha256=expected_source_sha256, hold_stage=hold_stage)
        fid = vf["flag_id"]
        if fid not in merged_by_id:
            merged_order.append(fid)
            merged_by_id[fid] = vf

    final_flags = [merged_by_id[fid] for fid in merged_order]
    if final_flags != auth_flags:
        new_sha, _ = write_canonical_json_atomic(fpath, {"format": "slp.flags.v1", "flags": final_flags})
        return final_flags, new_sha, fpath
    return final_flags, auth_sha, fpath


def record_persistent_flag(
    private_root: Path,
    candidate_id: str,
    flag: dict[str, Any],
    *,
    expected_source_sha256: str | None = None,
) -> tuple[list[dict[str, Any]], str, Path]:
    """Append a new persistent flag into authoritative `<PRIVATE_ROOT>/runs/<cid>/flags.json`."""
    auth_flags, auth_sha, fpath = load_authoritative_flags(
        private_root, candidate_id, expected_source_sha256=expected_source_sha256, hold_stage="appraisal_hold"
    )
    vf = validate_flag_record(flag, expected_source_sha256=expected_source_sha256, hold_stage="appraisal_hold")
    if any(f["flag_id"] == vf["flag_id"] for f in auth_flags):
        return auth_flags, auth_sha, fpath
    updated = auth_flags + [vf]
    new_sha, _ = write_canonical_json_atomic(fpath, {"format": "slp.flags.v1", "flags": updated})
    return updated, new_sha, fpath


def record_flag_disposition(
    private_root: Path,
    candidate_id: str,
    flag_id: str,
    *,
    revision: str,
    actor: str,
    reason: str,
    recorded_utc: str | None = None,
) -> tuple[list[dict[str, Any]], str, Path]:
    """Append a disposition to an existing flag in authoritative `<PRIVATE_ROOT>/runs/<cid>/flags.json`."""
    auth_flags, _, fpath = load_authoritative_flags(private_root, candidate_id, hold_stage="appraisal_hold")
    found = False
    updated: list[dict[str, Any]] = []
    for f in auth_flags:
        if f["flag_id"] == flag_id:
            updated.append(
                append_flag_disposition(f, revision=revision, actor=actor, reason=reason, recorded_utc=recorded_utc)
            )
            found = True
        else:
            updated.append(f)
    if not found:
        raise PipelineError("appraisal_hold", "unknown_flag_id", f"Flag {flag_id!r} not found in {fpath}")
    new_sha, _ = write_canonical_json_atomic(fpath, {"format": "slp.flags.v1", "flags": updated})
    return updated, new_sha, fpath


def build_appraisal(
    *,
    work_key: str,
    source_sha256: str,
    provisional_cefr: str,
    rationale: str,
    suitability: str = "suitable_for_pilot_preparation",
    screening_flags: list[str] | None = None,
    opened_utc: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build provisional human editorial appraisal and initial persistent flags."""
    if provisional_cefr not in ALLOWED_CEFR_LEVELS:
        raise PipelineError("appraisal_hold", "invalid_cefr_estimate", f"Unsupported CEFR level: {provisional_cefr!r}")
    if not rationale.strip():
        raise PipelineError("appraisal_hold", "missing_appraisal_rationale", "Appraisal rationale must be nonblank")
    if suitability == "unsuitable":
        raise PipelineError("appraisal_hold", "unsuitable_text", f"Work {work_key} appraised as unsuitable")

    flags: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    ts = opened_utc or utc_now_iso()
    for raw_flag in screening_flags or []:
        text = str(raw_flag).strip()
        if not text:
            continue
        cat = "archaic_regional" if "archaic" in text.lower() or "regional" in text.lower() else "editorial_note"
        f_obj = create_flag(
            origin="appraisal",
            category=cat,
            source_sha256=source_sha256,
            scope={"level": "work", "work_key": work_key},
            reason=text,
            opened_utc=ts,
        )
        if f_obj["flag_id"] not in seen_ids:
            seen_ids.add(f_obj["flag_id"])
            flags.append(f_obj)

    appraisal = {
        "cefr_estimate": provisional_cefr,
        "cefr_provisional": True,
        "cefr_method": "editorial_appraisal_provisional_not_automated_classifier",
        "suitability": suitability,
        "rationale": rationale.strip(),
        "flag_ids": [f["flag_id"] for f in flags],
    }
    return appraisal, flags
