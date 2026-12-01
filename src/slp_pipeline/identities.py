"""Persistent work/section registry and deterministic typed-tuple UUIDv5 identities.

Implements docs/design/hybrid-contracts.md Section 3 (F-05 resolution):
- story_id and section_key derive strictly from (work_key, logical_section_id)
  and NEVER incorporate source_sha256 or paragraph spans.
- Version and entity IDs include work_key, explicit version_no, and typed prefixes.
- Distinct entity prefixes prevent collisions across story/version/section/sense/exercise/option.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from .canonical import (
    SAFE_SHA256_RE,
    SAFE_WORK_ID_RE,
    PipelineError,
    load_strict_json_file,
    write_canonical_json_atomic,
)
from .constants import DEFAULT_WORK_REGISTRY, PIPELINE_NAMESPACE

SAFE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def validate_safe_candidate_id(candidate_id: Any, *, hold_stage: str = "intake_hold") -> str:
    if not isinstance(candidate_id, str) or not SAFE_KEY_RE.fullmatch(candidate_id):
        raise PipelineError(hold_stage, "invalid_candidate_id", f"Unsafe or malformed candidate_id: {candidate_id!r}")
    return candidate_id


def validate_safe_work_id(work_id: Any, *, hold_stage: str = "intake_hold") -> str:
    if not isinstance(work_id, str) or not SAFE_WORK_ID_RE.fullmatch(work_id):
        raise PipelineError(hold_stage, "invalid_work_id", f"Unsafe or malformed work_id: {work_id!r}")
    return work_id


def validate_safe_sha256(digest: Any, *, hold_stage: str = "structural_hold", label: str = "sha256") -> str:
    if not isinstance(digest, str) or not SAFE_SHA256_RE.fullmatch(digest):
        raise PipelineError(hold_stage, f"invalid_{label}", f"Expected 64 lowercase hex chars for {label}, got {digest!r}")
    return digest


def _require_version_no(version_no: Any) -> int:
    if isinstance(version_no, bool) or not isinstance(version_no, int) or version_no < 1:
        raise ValueError("version_no must be a positive integer (never bool)")
    return version_no


def typed_key(*parts: object) -> str:
    """Serialize typed tuple unambiguously as compact canonical JSON for UUIDv5 input."""
    return json.dumps(list(parts), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def derive_uuid(entity_prefix: str, *parts: object, namespace: UUID = PIPELINE_NAMESPACE) -> str:
    if not entity_prefix or not isinstance(entity_prefix, str):
        raise ValueError("entity_prefix must be a non-empty string")
    return str(uuid5(namespace, typed_key(entity_prefix, *parts)))


def derive_story_id(work_key: str, namespace: UUID = PIPELINE_NAMESPACE) -> str:
    return derive_uuid("story", work_key, namespace=namespace)


def derive_section_key(work_key: str, logical_section_id: str, namespace: UUID = PIPELINE_NAMESPACE) -> str:
    return derive_uuid("section", work_key, logical_section_id, namespace=namespace)


def derive_story_version_id(work_key: str, version_no: int, namespace: UUID = PIPELINE_NAMESPACE) -> str:
    v = _require_version_no(version_no)
    return derive_uuid("story_version", work_key, v, namespace=namespace)


def derive_section_version_id(
    work_key: str, logical_section_id: str, version_no: int, namespace: UUID = PIPELINE_NAMESPACE
) -> str:
    v = _require_version_no(version_no)
    return derive_uuid("section_version", work_key, logical_section_id, v, namespace=namespace)


def derive_item_id(
    work_key: str,
    logical_section_id: str,
    paragraph_index: int,
    surface_start: int,
    surface_end: int,
    lemma: str,
    part_of_speech: str,
    namespace: UUID = PIPELINE_NAMESPACE,
) -> str:
    return derive_uuid(
        "item",
        work_key,
        logical_section_id,
        paragraph_index,
        surface_start,
        surface_end,
        lemma,
        part_of_speech,
        namespace=namespace,
    )


def derive_sense_id(
    work_key: str, logical_section_id: str, item_id: str, version_no: int, namespace: UUID = PIPELINE_NAMESPACE
) -> str:
    v = _require_version_no(version_no)
    return derive_uuid("sense", work_key, logical_section_id, item_id, v, namespace=namespace)


def derive_exercise_id(
    work_key: str, logical_section_id: str, item_id: str, version_no: int, namespace: UUID = PIPELINE_NAMESPACE
) -> str:
    v = _require_version_no(version_no)
    return derive_uuid("exercise", work_key, logical_section_id, item_id, v, namespace=namespace)


def derive_option_id(
    work_key: str,
    logical_section_id: str,
    item_id: str,
    version_no: int,
    slot: int,
    namespace: UUID = PIPELINE_NAMESPACE,
) -> str:
    v = _require_version_no(version_no)
    if isinstance(slot, bool) or not isinstance(slot, int) or slot not in (1, 2, 3, 4):
        raise ValueError(f"Option slot must be in 1..4, got {slot!r}")
    return derive_uuid("option", work_key, logical_section_id, item_id, v, slot, namespace=namespace)


def derive_candidate_id(work_key: str, source_sha256: str, version_no: int) -> str:
    """Deterministic path-safe private working lineage ID from work, edition hash, and version."""
    if not SAFE_KEY_RE.match(work_key):
        raise ValueError(f"Invalid work_key: {work_key!r}")
    if not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("source_sha256 must be 64 lowercase hex chars")
    v = _require_version_no(version_no)
    return f"{work_key}_v{v}_{source_sha256[:12]}"


class WorkRegistry:
    """Persistent registry separating logical work/section identities from A/B labels and source hashes."""

    def __init__(self, registry_path: Path | None = None, works: dict[str, dict[str, Any]] | None = None) -> None:
        self.registry_path = registry_path
        if works is not None:
            self.works = works
        elif registry_path is not None and registry_path.exists():
            data, _, _ = load_strict_json_file(registry_path)
            if data.get("format") != "slp.work_registry.v1":
                raise PipelineError("intake_hold", "invalid_registry_format", "Invalid work registry format")
            self.works = data["works"]
        else:
            self.works = json.loads(json.dumps(DEFAULT_WORK_REGISTRY))

    def save(self, dest: Path | None = None) -> str:
        target = dest or self.registry_path
        if target is None:
            raise ValueError("No registry destination path specified")
        payload = {
            "format": "slp.work_registry.v1",
            "namespace": str(PIPELINE_NAMESPACE),
            "works": self.works,
        }
        digest, _ = write_canonical_json_atomic(target, payload)
        return digest

    def resolve_work(self, work_id: str, provenance_work_key: str | None = None) -> dict[str, Any]:
        """Resolve stable work registration independent of ephemeral labels."""
        if work_id in self.works:
            entry = self.works[work_id]
        else:
            # Also allow lookup by canonical work_key or provenance_work_key
            matched = None
            for rec in self.works.values():
                if rec["work_key"] == work_id or (
                    provenance_work_key and provenance_work_key in rec.get("provenance_work_keys", [])
                ):
                    matched = rec
                    break
            if matched is None:
                raise PipelineError(
                    "intake_hold",
                    "unregistered_work",
                    f"Work {work_id!r} (provenance key {provenance_work_key!r}) is not registered",
                )
            entry = matched

        work_key = str(entry["work_key"])
        slug = str(entry["slug"])
        if not SAFE_KEY_RE.match(work_key) or not SLUG_RE.match(slug):
            raise PipelineError("intake_hold", "invalid_work_registry_entry", f"Bad work_key/slug: {work_key}/{slug}")
        if provenance_work_key and provenance_work_key not in entry.get("provenance_work_keys", [work_key]):
            raise PipelineError(
                "intake_hold",
                "work_key_mismatch",
                f"Provenance work_key {provenance_work_key!r} does not match registered work {work_key!r}",
            )
        resolved_sections = []
        for sec in entry["logical_sections"]:
            lsid = str(sec["logical_section_id"])
            resolved_sections.append({
                "logical_section_id": lsid,
                "position": int(sec["position"]),
                "title": str(sec["title"]),
                "section_key": derive_section_key(work_key, lsid),
            })
        return {
            "work_id": work_id,
            "work_key": work_key,
            "slug": slug,
            "story_id": derive_story_id(work_key),
            "logical_sections": resolved_sections,
        }
