"""Blind checking request builder, per-item fingerprinting, and response validation (FR-06, FR-07 / NFR-02, NFR-03).

Implements docs/design/hybrid-contracts.md §4 strictly:
- Exact per-item slp.blind-item.v1 object (protocol_version, passage, item{item_id, context, question, options}).
- Exact batch slp.blind-batch.v1 object with recursive allowlist & forbidden-marker enforcement.
- NO candidate_sha256, NO proposed keys, NO definitions, NO explanations, NO flags in blind requests.
- Exact 1-to-1 item cardinality, valid option_id membership on 'choose', null option_id on 'abstain',
  nonblank passage-grounded evidence, and strict cache-reuse verification.
"""

from __future__ import annotations

from typing import Any

from .canonical import SAFE_SHA256_RE, PipelineError, canonical_sha256, utc_now_iso
from .constants import ALLOWED_MODES, BLIND_BATCH_PROTOCOL_VERSION, BLIND_ITEM_PROTOCOL_VERSION
from .identities import derive_sense_id
from .model_io import (
    CHECK_SYSTEM_PROMPT,
    FORBIDDEN_MODEL_CONTROL_KEYS,
    scan_forbidden_markers,
    validate_blind_batch_allowlist,
)

CHECKER_CONTRACT_KEYS = frozenset({"provider", "model_id", "settings_sha256", "prompt_sha256", "code_revision", "mode"})
REQUIRED_CHECKER_NONBLANK_STR_FIELDS = (
    "candidate_id",
    "code_revision",
    "provider",
    "model_id",
    "session_id",
    "settings_sha256",
    "started_utc",
    "finished_utc",
)
REQUIRED_CHECKER_SHA256_FIELDS = ("prompt_sha256", "payload_sha256", "response_sha256")


def build_blind_item_object(
    *,
    passage: list[str],
    item_id: str,
    context: dict[str, str],
    question: str,
    options: list[dict[str, str]],
) -> dict[str, Any]:
    """Construct the exact C00 §4 canonical per-item blind object."""
    return {
        "protocol_version": BLIND_ITEM_PROTOCOL_VERSION,
        "passage": list(passage),
        "item": {
            "item_id": str(item_id),
            "context": {
                "before": str(context["before"]),
                "surface_form": str(context["surface_form"]),
                "after": str(context["after"]),
            },
            "question": str(question),
            "options": [
                {"option_id": str(o["option_id"]), "label": str(o["label"])}
                for o in options
            ],
        },
    }


def compute_blind_input_sha256(blind_item_obj: dict[str, Any]) -> str:
    return canonical_sha256(blind_item_obj)


def build_check_request(
    candidate_bundle: dict[str, Any],
    prepared: dict[str, Any],
    *,
    item_ids: list[str] | None = None,
    forbidden_markers: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Construct allowlisted slp.blind-batch.v1 request from a frozen candidate bundle.

    Verifies deterministic sense_id + context + lemma + POS binding back to prepared targets,
    rejects duplicate/dropped core items, and verifies section paragraph parity.
    """
    work_key = prepared["work_key"]
    version_no = int(prepared["version_no"])
    para_by_idx = {p["paragraph_index"]: p["text"] for p in prepared["paragraphs"]}

    target_by_sec_sense: dict[tuple[str, str], dict[str, Any]] = {}
    expected_paras_by_sk: dict[str, list[str]] = {}
    expected_core_ids: set[str] = set()
    for sec in prepared["sections"]:
        sk = sec["section_key"]
        lsid = sec["logical_section_id"]
        expected_paras_by_sk[sk] = [para_by_idx[i] for i in sec["paragraph_indices"]]
        for t in sec["targets"]:
            expected_sid = derive_sense_id(work_key, lsid, t["item_id"], version_no)
            target_by_sec_sense[(sk, expected_sid)] = t
            if t["role"] == "core":
                expected_core_ids.add(t["item_id"])

    allowed_items = set(item_ids) if item_ids is not None else None
    blind_items: list[dict[str, Any]] = []
    fingerprints: dict[str, str] = {}
    allowed_options_by_item: dict[str, list[str]] = {}

    bundle_sections = candidate_bundle.get("sections", [])
    if not isinstance(bundle_sections, list) or not bundle_sections:
        raise PipelineError("check_hold", "invalid_candidate_sections", "Candidate bundle sections missing or invalid")

    if item_ids is None:
        if [s.get("section_key") for s in bundle_sections] != [s["section_key"] for s in prepared["sections"]]:
            raise PipelineError("check_hold", "section_inventory_mismatch", "Candidate sections do not match prepared sections")

    for sec in bundle_sections:
        sk = sec.get("section_key")
        passage = list(sec.get("paragraphs", []))
        if sk not in expected_paras_by_sk:
            raise PipelineError("check_hold", "unknown_section_key", f"Candidate section_key {sk!r} not in prepared")
        if passage != expected_paras_by_sk[sk]:
            raise PipelineError("check_hold", "section_paragraph_mismatch", f"Candidate paragraphs altered for section {sk}")
        vocab_by_sense = {v["sense_id"]: v for v in sec.get("vocabulary", [])}
        for ex in sec.get("exercises", []):
            sid = ex.get("sense_id")
            vocab = vocab_by_sense.get(sid)
            if vocab is None:
                raise PipelineError("check_hold", "orphan_exercise_sense", f"Exercise {ex.get('exercise_id')} references missing sense")
            target = target_by_sec_sense.get((sk, sid))
            if target is None:
                raise PipelineError(
                    "check_hold",
                    "unmapped_candidate_item",
                    f"Candidate sense_id {sid!r} does not match deterministic prepared target binding",
                )
            if target["role"] != "core":
                raise PipelineError("check_hold", "glossary_exercise_forbidden", f"Exercise targets non-core item {target['item_id']}")
            ctx = vocab["context"]
            t_ctx = target["context"]
            if (
                ctx.get("before") != t_ctx["before"]
                or ctx.get("surface_form") != t_ctx["surface_form"]
                or ctx.get("after") != t_ctx["after"]
                or vocab.get("lemma") != target["lemma"]
                or vocab.get("part_of_speech") != target["part_of_speech"]
            ):
                raise PipelineError(
                    "check_hold",
                    "candidate_target_metadata_mismatch",
                    f"Candidate item {target['item_id']} context/lemma/POS diverges from prepared target",
                )

            item_id = target["item_id"]
            if allowed_items is not None and item_id not in allowed_items:
                continue
            if item_id in fingerprints:
                raise PipelineError("check_hold", "duplicate_candidate_item_id", f"Duplicate exercise for item_id {item_id}")

            blind_obj = build_blind_item_object(
                passage=passage,
                item_id=item_id,
                context=ctx,
                question=ex["prompt"],  # C00 §4: question is an exact copy of app prompt
                options=ex["options"],
            )
            fp = compute_blind_input_sha256(blind_obj)
            blind_items.append(blind_obj)
            fingerprints[item_id] = fp
            allowed_options_by_item[item_id] = [o["option_id"] for o in ex["options"]]

    if not blind_items:
        raise PipelineError("check_hold", "empty_check_request", "No core exercises matched blind check filter")
    if allowed_items is not None:
        missing = sorted(allowed_items - set(fingerprints.keys()))
        if missing:
            raise PipelineError("check_hold", "unknown_check_item_ids", f"Unknown item_ids in check filter: {missing}")
    else:
        missing_core = sorted(expected_core_ids - set(fingerprints.keys()))
        if missing_core:
            raise PipelineError(
                "check_hold",
                "missing_prepared_core_items",
                f"Candidate bundle is missing prepared core exercises: {missing_core}",
            )

    batch_payload = {
        "protocol_version": BLIND_BATCH_PROTOCOL_VERSION,
        "items": blind_items,
    }
    errors = validate_blind_batch_allowlist(batch_payload, forbidden_markers=forbidden_markers)
    if errors:
        raise PipelineError("check_hold", "blind_request_allowlist_violation", "; ".join(errors))

    return {
        "system_prompt": CHECK_SYSTEM_PROMPT,
        "prompt_sha256": canonical_sha256(CHECK_SYSTEM_PROMPT),
        "tools": [],
        "request": batch_payload,
        "payload_sha256": canonical_sha256(batch_payload),
        "blind_input_sha256s": fingerprints,
        "allowed_options_by_item": allowed_options_by_item,
        "requested_item_ids": list(fingerprints.keys()),
    }


def validate_and_build_checker_receipt(
    *,
    check_request: dict[str, Any],
    response_payload: dict[str, Any],
    candidate_id: str,
    candidate_sha256: str,
    mode: str,
    code_revision: str,
    provider: str,
    model_id: str,
    session_id: str,
    settings_sha256: str,
    attempt: int = 1,
    usage: dict[str, Any] | None = None,
    latency_ms: int | None = None,
    charged_usd: str = "unknown",
    started_utc: str | None = None,
    finished_utc: str | None = None,
    forbidden_markers: list[str] | set[str] | None = None,
    raw_response_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate blind checker response strictly and assemble external slp.stage_receipt.v1."""
    if mode not in ALLOWED_MODES:
        raise PipelineError("check_hold", "invalid_checker_mode", f"Unsupported checker mode: {mode!r}")
    for field_name, val in (
        ("candidate_id", candidate_id),
        ("code_revision", code_revision),
        ("provider", provider),
        ("model_id", model_id),
        ("session_id", session_id),
        ("settings_sha256", settings_sha256),
    ):
        if not isinstance(val, str) or not val.strip():
            raise PipelineError("check_hold", "incomplete_checker_provenance", f"Checker provenance field {field_name!r} must be nonblank")
    if not isinstance(response_payload, dict):
        raise PipelineError("check_hold", "malformed_check_response", "Checker response must be a JSON object")

    extra_top = set(response_payload.keys()) - {"items"}
    if extra_top:
        code = "untrusted_model_control_attempt" if (extra_top & FORBIDDEN_MODEL_CONTROL_KEYS) else "unexpected_check_top_keys"
        raise PipelineError("check_hold", code, f"Unexpected keys in checker response: {sorted(extra_top)}")

    if forbidden_markers:
        hits = scan_forbidden_markers(response_payload, forbidden_markers)
        if hits:
            raise PipelineError("check_hold", "privacy_marker_in_check_response", f"Forbidden markers in checker response: {hits}")

    raw_items = response_payload.get("items")
    if not isinstance(raw_items, list):
        raise PipelineError("check_hold", "missing_check_items", "Checker response 'items' must be a list")

    req_ids = list(check_request["requested_item_ids"])
    req_set = set(req_ids)
    allowed_opts = check_request["allowed_options_by_item"]
    fingerprints = check_request["blind_input_sha256s"]

    seen_ids: set[str] = set()
    validated_items: list[dict[str, Any]] = []

    for idx, row in enumerate(raw_items):
        if not isinstance(row, dict):
            raise PipelineError("check_hold", "malformed_check_item", f"Checker items[{idx}] must be an object")
        ctrl = set(row.keys()) & FORBIDDEN_MODEL_CONTROL_KEYS
        if ctrl:
            raise PipelineError("check_hold", "untrusted_model_control_attempt", f"Control keys in checker item {idx}: {sorted(ctrl)}")

        allowed_row_keys = {"item_id", "decision", "chosen_option_id", "evidence", "observed_flags"}
        extra_k = set(row.keys()) - allowed_row_keys
        missing_k = allowed_row_keys - set(row.keys())
        if extra_k:
            raise PipelineError("check_hold", "unexpected_check_item_keys", f"Checker item {idx} unexpected keys: {sorted(extra_k)}")
        if missing_k:
            raise PipelineError("check_hold", "missing_check_item_keys", f"Checker item {idx} missing keys: {sorted(missing_k)}")

        item_id = row["item_id"]
        if not isinstance(item_id, str) or item_id not in req_set:
            raise PipelineError("check_hold", "checker_item_cardinality_mismatch", f"Unrequested item_id in checker response: {item_id!r}")
        if item_id in seen_ids:
            raise PipelineError("check_hold", "checker_item_cardinality_mismatch", f"Duplicate item_id in checker response: {item_id!r}")
        seen_ids.add(item_id)

        decision = row["decision"]
        chosen = row["chosen_option_id"]
        evidence = row["evidence"]
        obs_flags = row["observed_flags"]

        if decision not in ("choose", "abstain"):
            raise PipelineError("check_hold", "invalid_checker_decision", f"Item {item_id} invalid decision {decision!r}")
        if decision == "choose":
            if not isinstance(chosen, str) or chosen not in allowed_opts[item_id]:
                raise PipelineError(
                    "check_hold",
                    "invalid_checker_option_reference",
                    f"Item {item_id} chosen_option_id {chosen!r} is not in this exercise's allowed options",
                )
        else:  # abstain
            if chosen is not None:
                raise PipelineError(
                    "check_hold",
                    "invalid_abstention_option",
                    f"Item {item_id} abstained but populated chosen_option_id={chosen!r}",
                )

        if not isinstance(evidence, str) or not evidence.strip():
            raise PipelineError("check_hold", "blank_checker_evidence", f"Item {item_id} requires nonblank passage-grounded evidence")
        if not isinstance(obs_flags, list) or not all(isinstance(f, str) and f.strip() for f in obs_flags):
            raise PipelineError("check_hold", "invalid_observed_flags", f"Item {item_id} observed_flags must be a list of nonblank strings")

        validated_items.append({
            "item_id": item_id,
            "blind_input_sha256": fingerprints[item_id],
            "decision": decision,
            "chosen_option_id": chosen,
            "evidence": evidence.strip(),
            "observed_flags": [f.strip() for f in obs_flags],
        })

    if seen_ids != req_set:
        missing = sorted(req_set - seen_ids)
        raise PipelineError("check_hold", "checker_item_cardinality_mismatch", f"Checker response missing requested items: {missing}")

    # Deterministic order matching requested_item_ids
    by_id = {it["item_id"]: it for it in validated_items}
    ordered_items = [by_id[iid] for iid in req_ids]

    now = utc_now_iso()
    resp_sha = raw_response_sha256 or canonical_sha256(response_payload)
    return {
        "format": "slp.stage_receipt.v1",
        "stage": "blind_check",
        "outcome": "pass",
        "mode": mode,
        "code_revision": code_revision,
        "started_utc": started_utc or now,
        "finished_utc": finished_utc or now,
        "candidate_id": candidate_id,
        "input_sha256s": {
            "candidate_sha256": candidate_sha256,
            "payload_sha256": check_request["payload_sha256"],
        },
        "output_sha256s": {
            "response_sha256": resp_sha,
        },
        "settings_sha256": settings_sha256,
        "diagnostic_code": "blind_check_ok",
        "role": "check",
        "provider": provider,
        "model_id": model_id,
        "session_id": session_id,
        "prompt_sha256": check_request["prompt_sha256"],
        "payload_sha256": check_request["payload_sha256"],
        "response_sha256": resp_sha,
        "attempt": attempt,
        "usage": usage,
        "latency_ms": latency_ms,
        "charged_usd": charged_usd,
        "items": ordered_items,
    }


def extract_checker_provenance(checker_receipt: dict[str, Any]) -> dict[str, Any]:
    """Return canonical checker execution provenance snapshot for downstream review/final/export binding."""
    session_ids: set[str] = set()
    if isinstance(checker_receipt.get("session_id"), str) and checker_receipt["session_id"].strip():
        session_ids.add(checker_receipt["session_id"])
    for batch in checker_receipt.get("source_batches", []) or []:
        if isinstance(batch, dict) and isinstance(batch.get("session_id"), str) and batch["session_id"].strip():
            session_ids.add(batch["session_id"])
    return {
        "provider": checker_receipt["provider"],
        "model_id": checker_receipt["model_id"],
        "prompt_sha256": checker_receipt["prompt_sha256"],
        "settings_sha256": checker_receipt["settings_sha256"],
        "code_revision": checker_receipt["code_revision"],
        "mode": checker_receipt["mode"],
        "session_ids": sorted(session_ids),
    }


def _validate_checker_provenance_block(
    record: Any,
    *,
    expected_prompt_sha256: str,
    expected_contract: dict[str, Any] | None,
    hold_stage: str,
    label: str = "Checker receipt",
) -> None:
    """Enforce complete nonblank provenance + current prompt hash + accepted contract matching."""
    if not isinstance(record, dict):
        raise PipelineError(hold_stage, "invalid_checker_receipt", f"{label} must be a JSON object")
    if record.get("mode") not in ALLOWED_MODES:
        raise PipelineError(hold_stage, "invalid_checker_mode", f"{label} has unsupported mode: {record.get('mode')!r}")

    missing_or_blank: list[str] = []
    for k in ("code_revision", "provider", "model_id", "session_id", "settings_sha256", "started_utc", "finished_utc"):
        val = record.get(k)
        if not isinstance(val, str) or not val.strip():
            missing_or_blank.append(k)
    for k in REQUIRED_CHECKER_SHA256_FIELDS:
        val = record.get(k)
        if not isinstance(val, str) or not SAFE_SHA256_RE.fullmatch(val):
            missing_or_blank.append(k)
    if missing_or_blank:
        raise PipelineError(
            hold_stage,
            "incomplete_checker_provenance",
            f"{label} missing or malformed required provenance fields: {sorted(set(missing_or_blank))}",
        )

    # Live evidence requires an independently supplied preflight contract. Merely
    # copying provider/model/settings from the receipt would compare it to itself.
    if record["mode"] == "live":
        if not SAFE_SHA256_RE.fullmatch(record["settings_sha256"]):
            raise PipelineError(hold_stage, "incomplete_checker_provenance", "Live settings_sha256 must be a SHA-256 digest")
        required = ("provider", "model_id", "settings_sha256", "code_revision", "mode")
        if not isinstance(expected_contract, dict) or any(
            not isinstance(expected_contract.get(k), str) or not expected_contract[k].strip()
            for k in required
        ):
            raise PipelineError(
                hold_stage, "missing_live_checker_contract",
                "Live checker evidence requires the full accepted provider/model/settings/code/mode contract",
            )

    if record["prompt_sha256"] != expected_prompt_sha256:
        raise PipelineError(
            hold_stage,
            "checker_prompt_hash_mismatch",
            f"{label} prompt_sha256 {record['prompt_sha256']} != current {expected_prompt_sha256}",
        )

    if expected_contract is not None:
        if not isinstance(expected_contract, dict):
            raise PipelineError(hold_stage, "invalid_checker_contract", "expected_checker_contract must be a dict")
        extra_ck = sorted(set(expected_contract.keys()) - CHECKER_CONTRACT_KEYS)
        if extra_ck:
            raise PipelineError(hold_stage, "invalid_checker_contract", f"Unrecognized expected_checker_contract keys: {extra_ck}")
        for k, exp_val in expected_contract.items():
            if exp_val is None:
                continue
            if record.get(k) != exp_val:
                raise PipelineError(
                    hold_stage,
                    "checker_provenance_mismatch",
                    f"{label} {k}={record.get(k)!r} does not match expected {exp_val!r}",
                )


def verify_checker_receipt_for_candidate(
    checker_receipt: Any,
    current_check_request: dict[str, Any],
    candidate_id: str,
    *,
    expected_checker_contract: dict[str, Any] | None = None,
    hold_stage: str = "check_hold",
) -> dict[str, dict[str, Any]]:
    """Strictly verify a frozen checker receipt's complete provenance, batch lineage, cardinality, options, and blind fingerprints."""
    if not isinstance(checker_receipt, dict):
        raise PipelineError(hold_stage, "invalid_checker_receipt", "Checker receipt must be a JSON object")
    if checker_receipt.get("format") != "slp.stage_receipt.v1":
        raise PipelineError(hold_stage, "invalid_checker_receipt", f"Unexpected checker receipt format: {checker_receipt.get('format')!r}")
    if checker_receipt.get("stage") != "blind_check" or checker_receipt.get("outcome") != "pass":
        raise PipelineError(
            hold_stage,
            "invalid_checker_receipt",
            f"Checker receipt must have stage='blind_check' and outcome='pass', got stage={checker_receipt.get('stage')!r}, outcome={checker_receipt.get('outcome')!r}",
        )
    if checker_receipt.get("role") not in (None, "check"):
        raise PipelineError(hold_stage, "invalid_checker_receipt", f"Unexpected checker role: {checker_receipt.get('role')!r}")
    if checker_receipt.get("candidate_id") != candidate_id:
        raise PipelineError(
            hold_stage,
            "checker_candidate_id_mismatch",
            f"Checker receipt candidate_id {checker_receipt.get('candidate_id')!r} != {candidate_id!r}",
        )

    # Enforce complete required provenance against current prompt + accepted execution contract (C01-F02)
    cur_prompt_sha = current_check_request["prompt_sha256"]
    _validate_checker_provenance_block(
        checker_receipt,
        expected_prompt_sha256=cur_prompt_sha,
        expected_contract=expected_checker_contract,
        hold_stage=hold_stage,
        label="Checker receipt",
    )

    in_hashes = checker_receipt.get("input_sha256s")
    out_hashes = checker_receipt.get("output_sha256s")
    if not isinstance(in_hashes, dict) or in_hashes.get("payload_sha256") != checker_receipt["payload_sha256"]:
        raise PipelineError(hold_stage, "incomplete_checker_provenance", "Checker receipt input_sha256s.payload_sha256 missing or inconsistent")
    if not isinstance(out_hashes, dict) or out_hashes.get("response_sha256") != checker_receipt["response_sha256"]:
        raise PipelineError(hold_stage, "incomplete_checker_provenance", "Checker receipt output_sha256s.response_sha256 missing or inconsistent")

    raw_items = checker_receipt.get("items")
    if not isinstance(raw_items, list):
        raise PipelineError(hold_stage, "invalid_checker_receipt", "Checker receipt 'items' must be a list")

    cur_fps = current_check_request["blind_input_sha256s"]
    allowed_opts = current_check_request["allowed_options_by_item"]
    expected_ids = set(cur_fps.keys())

    # If receipt aggregates partial batches / carried-forward items, verify every source batch's provenance & disjoint coverage!
    source_batches = checker_receipt.get("source_batches")
    if source_batches is not None:
        if not isinstance(source_batches, list) or not source_batches:
            raise PipelineError(hold_stage, "incomplete_checker_provenance", "source_batches must be a nonempty list when present")
        top_contract = {
            "provider": checker_receipt["provider"],
            "model_id": checker_receipt["model_id"],
            "settings_sha256": checker_receipt["settings_sha256"],
            "prompt_sha256": checker_receipt["prompt_sha256"],
            "code_revision": checker_receipt["code_revision"],
            "mode": checker_receipt["mode"],
        }
        covered_by_batches: set[str] = set()
        for b_idx, batch in enumerate(source_batches):
            _validate_checker_provenance_block(
                batch,
                expected_prompt_sha256=cur_prompt_sha,
                expected_contract=top_contract,
                hold_stage=hold_stage,
                label=f"Checker source_batches[{b_idx}]",
            )
            b_items = batch.get("item_ids")
            if not isinstance(b_items, list) or not b_items or not all(isinstance(x, str) and x.strip() for x in b_items):
                raise PipelineError(hold_stage, "incomplete_checker_provenance", f"source_batches[{b_idx}].item_ids must be nonempty list")
            for iid in b_items:
                if iid in covered_by_batches:
                    raise PipelineError(hold_stage, "checker_item_cardinality_mismatch", f"Duplicate item {iid!r} across source_batches")
                if iid not in expected_ids:
                    raise PipelineError(hold_stage, "checker_item_cardinality_mismatch", f"Unrequested item {iid!r} in source_batches[{b_idx}]")
                covered_by_batches.add(iid)
        if covered_by_batches != expected_ids:
            raise PipelineError(
                hold_stage,
                "incomplete_checker_provenance",
                f"source_batches coverage mismatch: missing={sorted(expected_ids - covered_by_batches)}",
            )

    by_item: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(raw_items):
        if not isinstance(row, dict):
            raise PipelineError(hold_stage, "invalid_checker_receipt", f"Checker receipt items[{idx}] must be an object")
        iid = row.get("item_id")
        if not isinstance(iid, str) or iid not in expected_ids:
            raise PipelineError(hold_stage, "checker_item_cardinality_mismatch", f"Unrequested item_id in checker receipt: {iid!r}")
        if iid in by_item:
            raise PipelineError(hold_stage, "checker_item_cardinality_mismatch", f"Duplicate item_id in checker receipt: {iid!r}")
        if row.get("blind_input_sha256") != cur_fps[iid]:
            raise PipelineError(
                hold_stage,
                "blind_input_fingerprint_mismatch",
                f"Checker blind_input_sha256 for item {iid} is stale for current candidate",
            )
        dec = row.get("decision")
        chosen = row.get("chosen_option_id")
        ev = row.get("evidence")
        obs = row.get("observed_flags")
        if dec == "choose":
            if not isinstance(chosen, str) or chosen not in allowed_opts[iid]:
                raise PipelineError(
                    hold_stage,
                    "invalid_checker_option_reference",
                    f"Checker receipt item {iid} has invalid chosen_option_id {chosen!r}",
                )
        elif dec == "abstain":
            if chosen is not None:
                raise PipelineError(hold_stage, "invalid_abstention_option", f"Checker receipt item {iid} abstained with non-null option")
        else:
            raise PipelineError(hold_stage, "invalid_checker_decision", f"Checker receipt item {iid} has invalid decision {dec!r}")
        if not isinstance(ev, str) or not ev.strip():
            raise PipelineError(hold_stage, "blank_checker_evidence", f"Checker receipt item {iid} has blank evidence")
        if not isinstance(obs, list) or not all(isinstance(f, str) and f.strip() for f in obs):
            raise PipelineError(hold_stage, "invalid_observed_flags", f"Checker receipt item {iid} has invalid observed_flags")
        by_item[iid] = row

    missing = sorted(expected_ids - set(by_item.keys()))
    if missing:
        raise PipelineError(hold_stage, "checker_missing_current_item", f"Checker receipt missing current items: {missing}")

    if checker_receipt["payload_sha256"] != current_check_request["payload_sha256"]:
        raise PipelineError(
            hold_stage,
            "checker_payload_hash_mismatch",
            f"Checker receipt payload_sha256 {checker_receipt['payload_sha256']} != current blind batch {current_check_request['payload_sha256']}",
        )

    return by_item


def aggregate_checker_receipts(
    *,
    current_check_request: dict[str, Any],
    source_receipts: list[tuple[dict[str, Any], str | None]],
    candidate_id: str,
    candidate_sha256: str,
    expected_provider: str,
    expected_model_id: str,
    expected_settings_sha256: str,
    expected_mode: str,
    expected_code_revision: str,
) -> dict[str, Any]:
    """Aggregate partial-batch and/or carried-forward checker receipts with full explicit provenance (C01-F02)."""
    if not source_receipts:
        raise PipelineError("check_hold", "empty_source_receipts", "At least one source checker receipt is required")

    contract = {
        "provider": expected_provider,
        "model_id": expected_model_id,
        "settings_sha256": expected_settings_sha256,
        "prompt_sha256": current_check_request["prompt_sha256"],
        "code_revision": expected_code_revision,
        "mode": expected_mode,
    }
    cur_fps = current_check_request["blind_input_sha256s"]
    allowed_opts = current_check_request["allowed_options_by_item"]
    req_ids = list(current_check_request["requested_item_ids"])

    chosen_by_item: dict[str, dict[str, Any]] = {}
    source_batches: list[dict[str, Any]] = []
    started_list: list[str] = []
    finished_list: list[str] = []

    for s_idx, (rec, rec_sha) in enumerate(source_receipts):
        if not isinstance(rec, dict) or rec.get("format") != "slp.stage_receipt.v1":
            raise PipelineError("check_hold", "invalid_checker_receipt", f"Source receipt {s_idx} invalid format")
        if rec.get("stage") != "blind_check" or rec.get("outcome") != "pass":
            raise PipelineError("check_hold", "invalid_checker_receipt", f"Source receipt {s_idx} must be passing blind_check")
        if rec.get("candidate_id") != candidate_id:
            raise PipelineError("check_hold", "checker_candidate_id_mismatch", f"Source receipt {s_idx} candidate_id mismatch")
        _validate_checker_provenance_block(
            rec,
            expected_prompt_sha256=current_check_request["prompt_sha256"],
            expected_contract=contract,
            hold_stage="check_hold",
            label=f"Source checker receipt[{s_idx}]",
        )
        batch_used_ids: list[str] = []
        for row in rec.get("items", []):
            if not isinstance(row, dict):
                continue
            iid = row.get("item_id")
            if iid not in cur_fps or row.get("blind_input_sha256") != cur_fps[iid]:
                continue
            if iid in chosen_by_item:
                continue  # First matching receipt in precedence order wins (e.g., newer repair listed before older carry-forward)
            dec = row.get("decision")
            chosen = row.get("chosen_option_id")
            ev = row.get("evidence")
            obs = row.get("observed_flags")
            if dec == "choose":
                if not isinstance(chosen, str) or chosen not in allowed_opts[iid]:
                    raise PipelineError("check_hold", "invalid_checker_option_reference", f"Invalid chosen_option_id for {iid}")
            elif dec == "abstain":
                if chosen is not None:
                    raise PipelineError("check_hold", "invalid_abstention_option", f"Abstained item {iid} has non-null option")
            else:
                raise PipelineError("check_hold", "invalid_checker_decision", f"Invalid decision for {iid}")
            if not isinstance(ev, str) or not ev.strip():
                raise PipelineError("check_hold", "blank_checker_evidence", f"Blank evidence for {iid}")
            if not isinstance(obs, list) or not all(isinstance(f, str) and f.strip() for f in obs):
                raise PipelineError("check_hold", "invalid_observed_flags", f"Invalid observed_flags for {iid}")

            item_copy = {
                "item_id": iid,
                "blind_input_sha256": cur_fps[iid],
                "decision": dec,
                "chosen_option_id": chosen,
                "evidence": ev.strip(),
                "observed_flags": [f.strip() for f in obs],
                "source_session_id": rec["session_id"],
            }
            if rec_sha is not None:
                item_copy["source_receipt_sha256"] = rec_sha
            chosen_by_item[iid] = item_copy
            batch_used_ids.append(iid)

        if batch_used_ids:
            batch_meta: dict[str, Any] = {
                "session_id": rec["session_id"],
                "provider": rec["provider"],
                "model_id": rec["model_id"],
                "prompt_sha256": rec["prompt_sha256"],
                "settings_sha256": rec["settings_sha256"],
                "code_revision": rec["code_revision"],
                "mode": rec["mode"],
                "payload_sha256": rec["payload_sha256"],
                "response_sha256": rec["response_sha256"],
                "started_utc": rec["started_utc"],
                "finished_utc": rec["finished_utc"],
                "item_ids": batch_used_ids,
                "charged_usd": rec.get("charged_usd", "unknown"),
            }
            if rec_sha is not None:
                batch_meta["source_receipt_sha256"] = rec_sha
            source_batches.append(batch_meta)
            started_list.append(rec["started_utc"])
            finished_list.append(rec["finished_utc"])

    missing = sorted(set(req_ids) - set(chosen_by_item.keys()))
    if missing:
        raise PipelineError("check_hold", "checker_missing_current_item", f"Aggregated checker receipts missing items: {missing}")

    ordered_items = [chosen_by_item[iid] for iid in req_ids]
    agg_response_sha = canonical_sha256({"source_batches": source_batches, "items": ordered_items})
    now = utc_now_iso()
    return {
        "format": "slp.stage_receipt.v1",
        "stage": "blind_check",
        "outcome": "pass",
        "mode": expected_mode,
        "code_revision": expected_code_revision,
        "started_utc": min(started_list) if started_list else now,
        "finished_utc": max(finished_list) if finished_list else now,
        "candidate_id": candidate_id,
        "input_sha256s": {
            "candidate_sha256": candidate_sha256,
            "payload_sha256": current_check_request["payload_sha256"],
        },
        "output_sha256s": {
            "response_sha256": agg_response_sha,
        },
        "settings_sha256": expected_settings_sha256,
        "diagnostic_code": "blind_check_aggregated_ok",
        "role": "check",
        "provider": expected_provider,
        "model_id": expected_model_id,
        "session_id": f"aggregated:{len(source_batches)}",
        "prompt_sha256": current_check_request["prompt_sha256"],
        "payload_sha256": current_check_request["payload_sha256"],
        "response_sha256": agg_response_sha,
        "source_batches": source_batches,
        "items": ordered_items,
    }


def find_reusable_check_items(
    *,
    current_check_request: dict[str, Any],
    prior_checker_receipt: dict[str, Any] | None,
    expected_provider: str,
    expected_model_id: str,
    expected_settings_sha256: str,
    expected_mode: str,
    expected_code_revision: str | None = None,
    expected_candidate_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return prior checker items eligible for carry-forward ONLY when complete C00 §4 + C01-F02 provenance matches."""
    if not prior_checker_receipt or not isinstance(prior_checker_receipt, dict):
        return {}
    if prior_checker_receipt.get("format") != "slp.stage_receipt.v1":
        return {}
    if prior_checker_receipt.get("stage") != "blind_check" or prior_checker_receipt.get("outcome") != "pass":
        return {}
    if expected_candidate_id is not None and prior_checker_receipt.get("candidate_id") != expected_candidate_id:
        return {}

    contract: dict[str, Any] = {
        "provider": expected_provider,
        "model_id": expected_model_id,
        "settings_sha256": expected_settings_sha256,
        "prompt_sha256": current_check_request["prompt_sha256"],
        "mode": expected_mode,
    }
    if expected_code_revision is not None:
        contract["code_revision"] = expected_code_revision
    try:
        _validate_checker_provenance_block(
            prior_checker_receipt,
            expected_prompt_sha256=current_check_request["prompt_sha256"],
            expected_contract=contract,
            hold_stage="check_hold",
            label="Prior checker receipt",
        )
    except PipelineError:
        return {}

    reusable: dict[str, dict[str, Any]] = {}
    cur_fps = current_check_request["blind_input_sha256s"]
    allowed_opts = current_check_request["allowed_options_by_item"]
    for row in prior_checker_receipt.get("items", []):
        if not isinstance(row, dict):
            continue
        iid = row.get("item_id")
        if iid not in cur_fps or row.get("blind_input_sha256") != cur_fps[iid]:
            continue
        dec = row.get("decision")
        chosen = row.get("chosen_option_id")
        ev = row.get("evidence")
        obs = row.get("observed_flags")
        if dec == "choose" and (not isinstance(chosen, str) or chosen not in allowed_opts[iid]):
            continue
        if dec == "abstain" and chosen is not None:
            continue
        if dec not in ("choose", "abstain"):
            continue
        if not isinstance(ev, str) or not ev.strip():
            continue
        if not isinstance(obs, list) or not all(isinstance(f, str) and f.strip() for f in obs):
            continue
        reusable[iid] = dict(row)
    return reusable
