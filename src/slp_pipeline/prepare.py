"""End-to-end local work preparation stage (P03 / A11).

Combines rights -> intake -> segment -> lexis -> appraisal -> selection and
writes canonical prepared.json, flags.json, and stage receipt inside PRIVATE_ROOT.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .appraisal import build_appraisal
from .canonical import (
    PipelineError,
    assert_safe_subpath,
    canonical_sha256,
    load_strict_json_or_hold,
    utc_now_iso,
    write_canonical_json_atomic,
)
from .constants import MIN_CORE_ITEMS_PER_SECTION, PIPELINE_NAMESPACE, PIPELINE_VERSION
from .identities import (
    WorkRegistry,
    derive_candidate_id,
    validate_safe_candidate_id,
    validate_safe_work_id,
)
from .intake import extract_paragraphs, verify_paragraph_reconstruction
from .lexis import profile_paragraphs
from .rights import verify_provenance
from .segment import partition_sections
from .selection import select_targets_for_sections


def prepare_work(
    *,
    private_root: Path,
    work_id: str,
    provenance_path: Path | None = None,
    source_path: Path | None = None,
    screening_path: Path | None = None,
    version_no: int = 1,
    provisional_cefr: str = "B1",
    appraisal_rationale: str | None = None,
    manual_targets: dict[str, list[dict[str, Any]]] | None = None,
    section_specs: list[dict[str, Any]] | None = None,
    work_raw_byte_span: tuple[int, int] | list[int] | None = None,
    exclusions: list[dict[str, Any]] | None = None,
    prefer_spacy: bool = True,
    ngsl_dir: Path | None = None,
    registry: WorkRegistry | None = None,
    code_revision: str = "local-dev",
    mode: str = "local",
) -> dict[str, Any]:
    """Run full local preparation for a registered work and persist private artifacts."""
    started_utc = utc_now_iso()
    safe_work_id = validate_safe_work_id(work_id, hold_stage="intake_hold")
    src_dir = assert_safe_subpath(private_root / "sources", Path(safe_work_id), hold_stage="intake_hold")
    prov_p = provenance_path or (src_dir / "provenance.json")
    src_p = source_path or (src_dir / "original.txt")
    screen_p = screening_path or (src_dir / "screening.json")

    # 1. Rights & raw hash gate (FR-01)
    rights_rec = verify_provenance(prov_p, src_p)
    prov = rights_rec["provenance"]

    # 2. Persistent work/section registry (hybrid-contracts.md §3)
    reg_path = private_root / "work-registry.json"
    work_reg = registry or WorkRegistry(reg_path if reg_path.exists() else None)
    work_meta = work_reg.resolve_work(safe_work_id, provenance_work_key=prov["work_key"])
    if not reg_path.exists():
        work_reg.save(reg_path)

    # Load screening metadata if present (for P02 work_raw_byte_span, exclusions, provisional spans, flags)
    screening: dict[str, Any] = {}
    screening_sha: str | None = None
    if screen_p.exists():
        screening, screening_sha, _ = load_strict_json_or_hold(
            screen_p,
            hold_stage="intake_hold",
            missing_code="missing_screening",
            malformed_code="malformed_screening",
            label="screening metadata",
        )
        if not isinstance(screening, dict):
            raise PipelineError("intake_hold", "malformed_screening", "screening.json root must be an object")
        if screening.get("source_sha256") and screening["source_sha256"] != rights_rec["source_sha256"]:
            raise PipelineError("intake_hold", "screening_source_hash_mismatch", "screening.json source_sha256 mismatch")

    span = work_raw_byte_span or screening.get("work_raw_byte_span")
    if span is None:
        span = [0, rights_rec["source_bytes_len"]]
    excl = exclusions if exclusions is not None else screening.get("exclusions_for_P03", [])

    # 3. Preserving intake with explicit unwrap_intra_paragraph_linebreaks (FR-02, NFR-01)
    intake_rec = extract_paragraphs(
        src_p,
        work_raw_byte_span=span,
        exclusions=excl,
        encoding="utf-8",
        unwrap_linebreaks=True,
        strip_leading_indentation=False,
    )
    verify_paragraph_reconstruction(src_p, intake_rec)

    # 4. Contiguous complete-work segmentation (FR-02)
    if section_specs is None:
        if "sections_provisional" in screening:
            prov_secs = screening["sections_provisional"]
            if not isinstance(prov_secs, list) or len(prov_secs) > len(work_meta["logical_sections"]):
                raise PipelineError(
                    "segmentation_hold",
                    "unregistered_logical_section",
                    f"screening.sections_provisional count ({len(prov_secs) if isinstance(prov_secs, list) else 'invalid'}) "
                    f"exceeds registered logical sections ({len(work_meta['logical_sections'])})",
                )
            section_specs = [
                {
                    "logical_section_id": s.get("logical_section_id") or work_meta["logical_sections"][idx]["logical_section_id"],
                    "paragraph_span": s["paragraph_span"],
                }
                for idx, s in enumerate(prov_secs)
            ]
        else:
            if len(work_meta["logical_sections"]) < 2:
                raise PipelineError("segmentation_hold", "insufficient_sections", "Work registry must define >=2 sections")
            mid = len(intake_rec["paragraphs"]) // 2
            section_specs = [
                {"logical_section_id": work_meta["logical_sections"][0]["logical_section_id"], "paragraph_span": [0, mid]},
                {
                    "logical_section_id": work_meta["logical_sections"][1]["logical_section_id"],
                    "paragraph_span": [mid, len(intake_rec["paragraphs"])],
                },
            ]

    sections = partition_sections(
        intake_rec["paragraphs"],
        section_specs,
        work_meta["logical_sections"],
    )

    # 5. Reproducible lexical profiling with verified NGSL 1.2 (FR-03)
    lex_profile = profile_paragraphs(
        intake_rec["paragraphs"],
        sections,
        ngsl_dir=ngsl_dir,
        prefer_spacy=prefer_spacy,
    )

    # 6. Editorial appraisal & persistent flags (FR-03, FR-07, NFR-04)
    rationale = appraisal_rationale or (
        f"Provisional {provisional_cefr} appraisal for {prov['title']} ({prov['author']}); "
        "lexical coverage is descriptive only and final level/pedagogical suitability requires owner review."
    )
    appraisal, flags = build_appraisal(
        work_key=work_meta["work_key"],
        source_sha256=rights_rec["source_sha256"],
        provisional_cefr=provisional_cefr,
        rationale=rationale,
        screening_flags=list(screening.get("flags", [])),
        opened_utc=started_utc,
    )

    # 7. Target selection & baseline prechecks (FR-03, NFR-01, NFR-02)
    sections_with_targets, selection_diag = select_targets_for_sections(
        work_key=work_meta["work_key"],
        paragraphs=intake_rec["paragraphs"],
        sections=sections,
        lexical_profile=lex_profile,
        manual_targets=manual_targets,
        core_per_section=MIN_CORE_ITEMS_PER_SECTION,
    )

    # Strip heavy per-token paragraph_analyses into separate file so prepared.json stays crisp
    lex_summary = {k: v for k, v in lex_profile.items() if k != "paragraph_analyses"}
    candidate_id = validate_safe_candidate_id(
        derive_candidate_id(work_meta["work_key"], rights_rec["source_sha256"], version_no),
        hold_stage="intake_hold",
    )

    run_dir = assert_safe_subpath(private_root / "runs", Path(candidate_id), hold_stage="intake_hold")
    prep_path = run_dir / "prepared.json"
    flags_path = run_dir / "flags.json"
    receipt_path = run_dir / "receipts" / "prepare.receipt.json"

    # Merge with existing flags.json if present so repeat runs preserve opened_utc & appended dispositions!
    merged_flags: list[dict[str, Any]] = []
    existing_by_id: dict[str, dict[str, Any]] = {}
    if flags_path.exists():
        old_flags_obj, _, _ = load_strict_json_or_hold(
            flags_path,
            hold_stage="intake_hold",
            missing_code="missing_flags",
            malformed_code="malformed_flags",
            label="persistent flags",
        )
        for old_f in old_flags_obj.get("flags", []):
            existing_by_id[old_f["flag_id"]] = old_f
    seen_flag_ids: set[str] = set()
    for f in flags:
        fid = f["flag_id"]
        seen_flag_ids.add(fid)
        merged_flags.append(existing_by_id.get(fid, f))
    for old_fid, old_f in existing_by_id.items():
        if old_fid not in seen_flag_ids:
            merged_flags.append(old_f)

    prepared = {
        "format": "slp.prepared.v1",
        "pipeline_version": PIPELINE_VERSION,
        "identity_namespace": str(PIPELINE_NAMESPACE),
        "candidate_id": candidate_id,
        "work_id": safe_work_id,
        "work_key": work_meta["work_key"],
        "slug": work_meta["slug"],
        "story_id": work_meta["story_id"],
        "version_no": version_no,
        "title": prov["title"],
        "author": prov["author"],
        "source_sha256": rights_rec["source_sha256"],
        "provenance_sha256": rights_rec["provenance_sha256"],
        "screening_sha256": screening_sha,
        "encoding": intake_rec["encoding"],
        "transform_version": intake_rec["transform_version"],
        "transform_settings": intake_rec["transform_settings"],
        "work_raw_byte_span": intake_rec["work_raw_byte_span"],
        "transforms": intake_rec["transforms"],
        "paragraphs": intake_rec["paragraphs"],
        "sections": sections_with_targets,
        "lexical_profile": lex_summary,
        "selection_diagnostics": selection_diag,
        "appraisal": appraisal,
        "flag_ids": [f["flag_id"] for f in merged_flags],
    }

    prep_sha, _ = write_canonical_json_atomic(prep_path, prepared)
    flags_sha, _ = write_canonical_json_atomic(flags_path, {"format": "slp.flags.v1", "flags": merged_flags})

    settings_sha = canonical_sha256({
        "prefer_spacy": prefer_spacy,
        "version_no": version_no,
        "provisional_cefr": provisional_cefr,
        "appraisal_rationale": rationale,
        "work_raw_byte_span": intake_rec["work_raw_byte_span"],
        "exclusions": excl,
        "section_specs": section_specs,
        "manual_targets": manual_targets,
        "transform_version": intake_rec["transform_version"],
        "transform_settings": intake_rec["transform_settings"],
    })
    finished_utc = utc_now_iso()
    receipt = {
        "format": "slp.stage_receipt.v1",
        "stage": "prepare",
        "outcome": "pass",
        "mode": mode,
        "code_revision": code_revision,
        "started_utc": started_utc,
        "finished_utc": finished_utc,
        "candidate_id": candidate_id,
        "input_sha256s": {
            "source_sha256": rights_rec["source_sha256"],
            "provenance_sha256": rights_rec["provenance_sha256"],
            "screening_sha256": screening_sha,
            "ngsl_manifest_sha256": lex_summary["lexicon"]["manifest_sha256"],
        },
        "output_sha256s": {
            "prepared_sha256": prep_sha,
            "flags_sha256": flags_sha,
        },
        "settings_sha256": settings_sha,
        "diagnostic_code": "prepared_ok",
    }
    receipt_sha, _ = write_canonical_json_atomic(receipt_path, receipt)

    return {
        "candidate_id": candidate_id,
        "prepared_path": prep_path,
        "prepared_sha256": prep_sha,
        "flags_path": flags_path,
        "flags_sha256": flags_sha,
        "receipt_path": receipt_path,
        "receipt_sha256": receipt_sha,
        "prepared": prepared,
        "flags": merged_flags,
        "receipt": receipt,
    }
