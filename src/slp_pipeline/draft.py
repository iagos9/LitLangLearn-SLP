"""Draft request building and strict draft response validation/slot mapping (FR-04 / NFR-03, NFR-05).

Maps model-returned option slots (1..4) deterministically to local UUIDv5 option_ids
and rejects missing/duplicate/extra items, blank/duplicate option labels, glossary
exercises, unexpected control keys, and synthetic private/rater markers.
"""

from __future__ import annotations

from typing import Any

from .canonical import PipelineError, canonical_sha256
from .constants import DRAFT_REQUEST_PROTOCOL_VERSION, REQUIRED_OPTIONS_PER_EXERCISE
from .identities import derive_exercise_id, derive_option_id, derive_sense_id
from .model_io import (
    DRAFT_SYSTEM_PROMPT,
    FORBIDDEN_MODEL_CONTROL_KEYS,
    format_delimited_passage,
    scan_forbidden_markers,
)


def build_draft_request(
    prepared: dict[str, Any],
    *,
    section_positions: list[int] | None = None,
    item_ids: list[str] | None = None,
    forbidden_markers: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Construct a delimited draft request for selected sections/items with zero tools."""
    para_by_idx = {p["paragraph_index"]: p["text"] for p in prepared["paragraphs"]}
    allowed_items = set(item_ids) if item_ids is not None else None
    sections_out: list[dict[str, Any]] = []
    requested_item_ids: list[str] = []

    for sec in prepared["sections"]:
        if section_positions is not None and sec["position"] not in section_positions:
            continue
        sec_targets = [
            t for t in sec["targets"] if allowed_items is None or t["item_id"] in allowed_items
        ]
        if not sec_targets:
            continue
        ordered_paras = [para_by_idx[i] for i in sec["paragraph_indices"]]
        items_out = []
        for t in sec_targets:
            requested_item_ids.append(t["item_id"])
            items_out.append({
                "item_id": t["item_id"],
                "lemma": t["lemma"],
                "part_of_speech": t["part_of_speech"],
                "role": t["role"],
                "context": dict(t["context"]),
            })
        sections_out.append({
            "logical_section_id": sec["logical_section_id"],
            "position": sec["position"],
            "title": sec["title"],
            "passage": ordered_paras,
            "delimited_passage": format_delimited_passage(ordered_paras),
            "items": items_out,
        })

    if not requested_item_ids:
        raise PipelineError("draft_hold", "empty_draft_request", "No targets matched draft request filter")
    if allowed_items is not None:
        missing = sorted(allowed_items - set(requested_item_ids))
        if missing:
            raise PipelineError("draft_hold", "unknown_requested_item_ids", f"Unknown item_ids requested: {missing}")

    req = {
        "protocol_version": DRAFT_REQUEST_PROTOCOL_VERSION,
        "tools": [],
        "candidate_id": prepared["candidate_id"],
        "version_no": prepared["version_no"],
        "sections": sections_out,
    }
    if forbidden_markers:
        hits = scan_forbidden_markers(req, forbidden_markers)
        if hits:
            raise PipelineError("draft_hold", "privacy_marker_in_draft_request", f"Forbidden markers in draft request: {hits}")
    return {
        "system_prompt": DRAFT_SYSTEM_PROMPT,
        "prompt_sha256": canonical_sha256(DRAFT_SYSTEM_PROMPT),
        "request": req,
        "payload_sha256": canonical_sha256(req),
        "requested_item_ids": requested_item_ids,
    }


def validate_and_map_draft_response(
    prepared: dict[str, Any],
    requested_item_ids: list[str],
    response_payload: dict[str, Any],
    *,
    forbidden_markers: list[str] | set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Validate draft response strictly and map slots 1..4 to deterministic local UUIDv5 IDs.

    Returns mapping item_id -> locally normalized draft item (with sense_id, exercise_id, option_ids).
    """
    if not isinstance(response_payload, dict):
        raise PipelineError("draft_hold", "malformed_draft_response", "Draft response must be a JSON object")

    # Reject unexpected top-level keys (e.g. injected control fields like owner_decision / bypass_validator)
    extra_top = set(response_payload.keys()) - {"items"}
    if extra_top:
        code = "untrusted_model_control_attempt" if (extra_top & FORBIDDEN_MODEL_CONTROL_KEYS) else "unexpected_draft_top_keys"
        raise PipelineError("draft_hold", code, f"Unexpected keys in draft response: {sorted(extra_top)}")

    if forbidden_markers:
        hits = scan_forbidden_markers(response_payload, forbidden_markers)
        if hits:
            raise PipelineError("draft_hold", "privacy_marker_in_draft_response", f"Forbidden markers in draft response: {hits}")

    raw_items = response_payload.get("items")
    if not isinstance(raw_items, list):
        raise PipelineError("draft_hold", "missing_draft_items", "Draft response 'items' must be a list")

    # Index prepared targets by item_id
    target_meta: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for sec in prepared["sections"]:
        for t in sec["targets"]:
            target_meta[t["item_id"]] = (sec, t)

    seen_ids: list[str] = []
    mapped: dict[str, dict[str, Any]] = {}
    work_key = prepared["work_key"]
    version_no = int(prepared["version_no"])

    for idx, row in enumerate(raw_items):
        if not isinstance(row, dict):
            raise PipelineError("draft_hold", "malformed_draft_item", f"Draft items[{idx}] must be an object")
        ctrl = set(row.keys()) & FORBIDDEN_MODEL_CONTROL_KEYS
        if ctrl:
            raise PipelineError("draft_hold", "untrusted_model_control_attempt", f"Control keys in draft item {idx}: {sorted(ctrl)}")

        item_id = row.get("item_id")
        if not isinstance(item_id, str) or item_id not in target_meta:
            raise PipelineError("draft_hold", "unknown_draft_item_id", f"Unknown item_id in draft response: {item_id!r}")
        if item_id in mapped:
            raise PipelineError("draft_hold", "duplicate_draft_item_id", f"Duplicate item_id in draft response: {item_id!r}")
        seen_ids.append(item_id)

        sec, target = target_meta[item_id]
        role = target["role"]
        lsid = sec["logical_section_id"]
        sense_id = derive_sense_id(work_key, lsid, item_id, version_no)

        definition = row.get("definition")
        if not isinstance(definition, str) or not definition.strip():
            raise PipelineError("draft_hold", "blank_definition", f"Item {item_id} has blank definition")

        if role == "glossary":
            allowed_glossary = {"item_id", "definition"}
            extra_g = set(row.keys()) - allowed_glossary
            if extra_g:
                raise PipelineError(
                    "draft_hold",
                    "glossary_item_has_exercise_fields",
                    f"Glossary item {item_id} must not include exercise fields: {sorted(extra_g)}",
                )
            mapped[item_id] = {
                "item_id": item_id,
                "logical_section_id": lsid,
                "role": "glossary",
                "sense_id": sense_id,
                "definition": definition.strip(),
                "exercise": None,
            }
            continue

        # Core item validation
        allowed_core = {"item_id", "definition", "prompt", "options", "correct_slot", "explanation"}
        extra_c = set(row.keys()) - allowed_core
        missing_c = allowed_core - set(row.keys())
        if extra_c:
            raise PipelineError("draft_hold", "unexpected_draft_item_keys", f"Core item {item_id} unexpected keys: {sorted(extra_c)}")
        if missing_c:
            raise PipelineError("draft_hold", "missing_draft_item_keys", f"Core item {item_id} missing keys: {sorted(missing_c)}")

        prompt = row["prompt"]
        explanation = row["explanation"]
        if not isinstance(prompt, str) or not prompt.strip():
            raise PipelineError("draft_hold", "blank_prompt", f"Core item {item_id} prompt must be nonblank")
        if not isinstance(explanation, str) or not explanation.strip():
            raise PipelineError("draft_hold", "blank_explanation", f"Core item {item_id} explanation must be nonblank")

        # BASELINE.md Rule 13: prompt quotes surface_form in straight double quotes (case-insensitive)
        surface = target["context"]["surface_form"]
        if f'"{surface.lower()}"' not in prompt.lower():
            raise PipelineError(
                "draft_hold",
                "prompt_missing_quoted_surface",
                f"Core item {item_id} prompt must quote exact surface_form {surface!r} in straight double quotes",
            )

        opts = row["options"]
        if not isinstance(opts, list) or len(opts) != REQUIRED_OPTIONS_PER_EXERCISE:
            raise PipelineError(
                "draft_hold",
                "invalid_option_count",
                f"Core item {item_id} requires exactly {REQUIRED_OPTIONS_PER_EXERCISE} options",
            )

        seen_slots: set[int] = set()
        seen_norm_labels: set[str] = set()
        mapped_options: list[dict[str, Any]] = []
        slot_to_option_id: dict[int, str] = {}

        for o_idx, opt in enumerate(opts):
            if not isinstance(opt, dict):
                raise PipelineError("draft_hold", "malformed_option", f"Item {item_id} option {o_idx} must be an object")
            if set(opt.keys()) != {"slot", "label"}:
                raise PipelineError("draft_hold", "unexpected_option_keys", f"Item {item_id} option {o_idx} keys must be slot/label")
            slot = opt["slot"]
            label = opt["label"]
            if isinstance(slot, bool) or not isinstance(slot, int) or slot not in (1, 2, 3, 4):
                raise PipelineError("draft_hold", "invalid_option_slot", f"Item {item_id} invalid slot {slot!r}")
            if slot in seen_slots:
                raise PipelineError("draft_hold", "duplicate_option_slot", f"Item {item_id} duplicate slot {slot}")
            seen_slots.add(slot)

            # Closes BASELINE.md unique-empty-option gap locally!
            if not isinstance(label, str) or not label.strip():
                raise PipelineError("draft_hold", "blank_option_label", f"Item {item_id} option slot {slot} has blank label")
            norm_lbl = label.strip().lower()
            if norm_lbl in seen_norm_labels:
                raise PipelineError("draft_hold", "duplicate_option_label", f"Item {item_id} has duplicate option label {label!r}")
            seen_norm_labels.add(norm_lbl)

            opt_id = derive_option_id(work_key, lsid, item_id, version_no, slot)
            slot_to_option_id[slot] = opt_id
            mapped_options.append({"slot": slot, "option_id": opt_id, "label": label.strip()})

        correct_slot = row["correct_slot"]
        if isinstance(correct_slot, bool) or not isinstance(correct_slot, int) or correct_slot not in slot_to_option_id:
            raise PipelineError("draft_hold", "invalid_correct_slot", f"Item {item_id} invalid correct_slot {correct_slot!r}")

        mapped[item_id] = {
            "item_id": item_id,
            "logical_section_id": lsid,
            "role": "core",
            "sense_id": sense_id,
            "definition": definition.strip(),
            "exercise": {
                "exercise_id": derive_exercise_id(work_key, lsid, item_id, version_no),
                "sense_id": sense_id,
                "kind": "mc_meaning_in_context",
                "prompt": prompt.strip(),
                "options": [{"option_id": o["option_id"], "label": o["label"]} for o in mapped_options],
                "correct_option_id": slot_to_option_id[correct_slot],
                "explanation": explanation.strip(),
            },
        }

    req_set = set(requested_item_ids)
    seen_set = set(seen_ids)
    if req_set != seen_set:
        missing_ids = sorted(req_set - seen_set)
        extra_ids = sorted(seen_set - req_set)
        raise PipelineError(
            "draft_hold",
            "draft_item_cardinality_mismatch",
            f"Draft response item mismatch: missing={missing_ids}, extra={extra_ids}",
        )

    return mapped
