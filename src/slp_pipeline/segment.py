"""Contiguous complete-work section partitioning (FR-02 / NFR-01, NFR-02)."""

from __future__ import annotations

from typing import Any

from .canonical import PipelineError
from .constants import MIN_SECTIONS


def partition_sections(
    paragraphs: list[dict[str, Any]],
    section_specs: list[dict[str, Any]],
    registered_sections: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Partition ordered paragraphs into contiguous, gap-free, non-overlapping sections.

    Each section_spec provides {"logical_section_id": "part-01", "paragraph_span": [start, end]}
    (or position-matched against registered_sections).
    """
    n_paras = len(paragraphs)
    if n_paras < MIN_SECTIONS:
        raise PipelineError(
            "segmentation_hold",
            "insufficient_paragraphs",
            f"Need at least {MIN_SECTIONS} paragraphs to form {MIN_SECTIONS} sections, got {n_paras}",
        )
    if len(section_specs) < MIN_SECTIONS:
        raise PipelineError(
            "segmentation_hold",
            "insufficient_sections",
            f"At least {MIN_SECTIONS} sections required, got {len(section_specs)}",
        )

    reg_by_id = {s["logical_section_id"]: s for s in registered_sections}
    reg_by_pos = {int(s["position"]): s for s in registered_sections}

    sections: list[dict[str, Any]] = []
    seen_logical_ids: set[str] = set()
    expected_start = 0

    for idx, spec in enumerate(section_specs, 1):
        span = spec.get("paragraph_span")
        if not isinstance(span, (list, tuple)) or len(span) != 2:
            raise PipelineError("segmentation_hold", "invalid_section_span", f"Section {idx} missing [start, end] span")
        p_start, p_end = int(span[0]), int(span[1])
        if p_start != expected_start:
            raise PipelineError(
                "segmentation_hold",
                "section_gap_or_overlap",
                f"Section {idx} starts at {p_start}, expected contiguous {expected_start}",
            )
        if p_end <= p_start or p_end > n_paras:
            raise PipelineError(
                "segmentation_hold",
                "invalid_section_bounds",
                f"Section {idx} span [{p_start}, {p_end}) invalid for {n_paras} paragraphs",
            )

        lsid = spec.get("logical_section_id")
        reg = reg_by_id.get(lsid) if lsid else reg_by_pos.get(idx)
        if reg is None:
            raise PipelineError(
                "segmentation_hold",
                "unregistered_logical_section",
                f"Section {idx} (logical_section_id={lsid!r}) not found in work registry",
            )
        resolved_lsid = reg["logical_section_id"]
        if resolved_lsid in seen_logical_ids:
            raise PipelineError(
                "segmentation_hold",
                "duplicate_logical_section_id",
                f"Duplicate logical_section_id {resolved_lsid!r} in section specifications",
            )
        seen_logical_ids.add(resolved_lsid)
        title = str(spec.get("title") or reg["title"]).strip()
        if not title:
            raise PipelineError("segmentation_hold", "blank_section_title", f"Section {idx} title must be nonblank")

        indices = list(range(p_start, p_end))
        sections.append({
            "logical_section_id": reg["logical_section_id"],
            "section_key": reg["section_key"],
            "position": idx,
            "title": title,
            "paragraph_indices": indices,
            "paragraph_count": len(indices),
            "targets": [],
        })
        expected_start = p_end

    if expected_start != n_paras:
        raise PipelineError(
            "segmentation_hold",
            "incomplete_work_coverage",
            f"Sections covered {expected_start} of {n_paras} paragraphs; complete work must be retained",
        )

    return sections
