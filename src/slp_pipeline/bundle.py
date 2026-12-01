"""Canonical litlanglearn.content.v1 bundle assembly and local structural prechecks (FR-04, FR-05).

Assembles complete authored app bundles from prepared targets + mapped draft items,
enforces local structural/baseline rules (closing BASELINE.md permissive gaps like
blank option labels, blank lemmas, blank section titles, and combined A-15 checks),
and freezes canonical bytes BEFORE approval without embedding any receipt hashes.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .canonical import (
    PipelineError,
    assert_safe_subpath,
    canonical_json_bytes,
    load_strict_json_file,
    sha256_bytes,
    write_bytes_atomic,
)
from .constants import (
    ALLOWED_APP_POS,
    ALLOWED_CEFR_LEVELS,
    ALLOWED_ROLES,
    APP_CONTENT_FORMAT,
    DEFAULT_POLICY_CODE,
    MIN_CORE_ITEMS_PER_SECTION,
    MIN_SECTIONS,
    REQUIRED_OPTIONS_PER_EXERCISE,
)
from .identities import (
    SLUG_RE,
    derive_section_version_id,
    derive_story_version_id,
    validate_safe_candidate_id,
)
from .model_io import scan_forbidden_markers
from .selection import (
    a15_paragraph_exposed,
    check_consumer_one_sentence_heuristic,
    check_first_three_char_rule,
    check_whole_word_boundaries,
)

UUID_V1_8_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "its", "of", "on", "or", "that", "the", "their", "this", "to",
    "was", "were", "will", "with",
})


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", text.lower()) if w not in STOPWORDS}


def compute_definition_option_overlap(definition: str, option_label: str) -> float:
    """Mirror BASELINE.md Rule 15: distinct content-word overlap / option's distinct content words."""
    opt_words = _content_words(option_label)
    if not opt_words:
        return 1.0
    def_words = _content_words(definition)
    return len(def_words & opt_words) / len(opt_words)


def load_verified_policy_code(app_root: Path, policy_code: str = DEFAULT_POLICY_CODE) -> dict[str, Any]:
    """Read APP_ROOT/content/policies.v1.json strictly read-only and require exactly 1 match."""
    policy_path = app_root / "content" / "policies.v1.json"
    if not policy_path.exists():
        raise PipelineError("structural_hold", "missing_app_policies", f"Missing app policy file: {policy_path}")
    data, _, _ = load_strict_json_file(policy_path)
    matches = [p for p in data.get("policies", []) if p.get("code") == policy_code]
    if len(matches) != 1:
        raise PipelineError(
            "structural_hold",
            "policy_code_match_error",
            f"Expected exactly 1 app policy for {policy_code!r}, found {len(matches)}",
        )
    return matches[0]


def assemble_candidate_bundle(
    *,
    prepared: dict[str, Any],
    mapped_draft_items: dict[str, dict[str, Any]],
    synopsis: str,
    policy_code: str = DEFAULT_POLICY_CODE,
    cefr_level: str | None = None,
    title_override: str | None = None,
) -> dict[str, Any]:
    """Build complete litlanglearn.content.v1 dict from prepared work and validated draft items."""
    work_key = prepared["work_key"]
    version_no = int(prepared["version_no"])
    cefr = cefr_level or prepared["appraisal"]["cefr_estimate"]
    title = (title_override or prepared["title"]).strip()
    clean_synopsis = synopsis.strip()

    para_by_idx = {p["paragraph_index"]: p["text"] for p in prepared["paragraphs"]}
    sections_out: list[dict[str, Any]] = []

    for sec in prepared["sections"]:
        lsid = sec["logical_section_id"]
        sec_paras = [para_by_idx[i] for i in sec["paragraph_indices"]]
        vocab_out: list[dict[str, Any]] = []
        exercises_out: list[dict[str, Any]] = []

        for target in sec["targets"]:
            item_id = target["item_id"]
            if item_id not in mapped_draft_items:
                raise PipelineError("structural_hold", "missing_draft_for_target", f"Missing draft item for {item_id}")
            d_item = mapped_draft_items[item_id]
            vocab_out.append({
                "sense_id": d_item["sense_id"],
                "lemma": target["lemma"],
                "part_of_speech": target["part_of_speech"],
                "definition": d_item["definition"],
                "role": target["role"],
                "context": dict(target["context"]),
            })
            if target["role"] == "core":
                if not d_item.get("exercise"):
                    raise PipelineError("structural_hold", "missing_core_exercise", f"Core item {item_id} missing exercise")
                exercises_out.append(dict(d_item["exercise"]))
            elif d_item.get("exercise") is not None:
                raise PipelineError("structural_hold", "glossary_exercise_forbidden", f"Glossary item {item_id} cannot have an exercise")

        sections_out.append({
            "section_key": sec["section_key"],
            "section_version_id": derive_section_version_id(work_key, lsid, version_no),
            "position": int(sec["position"]),
            "title": sec["title"],
            "paragraphs": sec_paras,
            "vocabulary": vocab_out,
            "exercises": exercises_out,
        })

    return {
        "format": APP_CONTENT_FORMAT,
        "story": {
            "story_id": prepared["story_id"],
            "slug": prepared["slug"],
            "target_language": "en",
            "cefr_level": cefr,
            "access_tier": "open",
        },
        "version": {
            "story_version_id": derive_story_version_id(work_key, version_no),
            "version_no": version_no,
            "policy_code": policy_code,
            "title": title,
            "synopsis": clean_synopsis,
        },
        "sections": sections_out,
    }


def check_local_bundle_structure(
    bundle: dict[str, Any],
    *,
    expected_policy_code: str = DEFAULT_POLICY_CODE,
    forbidden_markers: list[str] | set[str] | None = None,
) -> list[str]:
    """Run local structural & baseline-gap checks before invoking Node validator."""
    errors: list[str] = []
    if not isinstance(bundle, dict):
        return ["bundle root must be an object"]

    if forbidden_markers:
        hits = scan_forbidden_markers(bundle, forbidden_markers)
        if hits:
            errors.append(f"forbidden privacy markers in candidate bundle: {hits}")

    extra_root = set(bundle.keys()) - {"format", "story", "version", "sections", "note"}
    if extra_root:
        errors.append(f"unexpected top-level bundle keys: {sorted(extra_root)}")

    if bundle.get("format") != APP_CONTENT_FORMAT:
        errors.append(f"format must be {APP_CONTENT_FORMAT!r}")

    seen_uuids: set[str] = set()

    def _check_new_uuid(val: Any, label: str) -> None:
        if not isinstance(val, str) or not UUID_V1_8_RE.match(val):
            errors.append(f"{label} invalid lowercase UUID: {val!r}")
        elif val in seen_uuids:
            errors.append(f"duplicate UUID reused at {label}: {val}")
        else:
            seen_uuids.add(val)

    story = bundle.get("story")
    if not isinstance(story, dict):
        errors.append("story must be an object")
        return errors
    extra_story = set(story.keys()) - {"story_id", "slug", "target_language", "cefr_level", "access_tier"}
    if extra_story:
        errors.append(f"unexpected story keys: {sorted(extra_story)}")
    _check_new_uuid(story.get("story_id"), "story.story_id")
    if not isinstance(story.get("slug"), str) or not SLUG_RE.match(story["slug"]):
        errors.append(f"invalid story.slug: {story.get('slug')!r}")
    if story.get("target_language") != "en":
        errors.append("story.target_language must be 'en'")
    if story.get("cefr_level") not in ALLOWED_CEFR_LEVELS:
        errors.append(f"invalid story.cefr_level: {story.get('cefr_level')!r}")
    if story.get("access_tier") != "open":
        errors.append("story.access_tier must be 'open'")

    ver = bundle.get("version")
    if not isinstance(ver, dict):
        errors.append("version must be an object")
        return errors
    extra_ver = set(ver.keys()) - {"story_version_id", "version_no", "policy_code", "title", "synopsis"}
    if extra_ver:
        errors.append(f"unexpected version keys: {sorted(extra_ver)}")
    _check_new_uuid(ver.get("story_version_id"), "version.story_version_id")
    if not isinstance(ver.get("version_no"), int) or isinstance(ver.get("version_no"), bool) or ver["version_no"] < 1:
        errors.append("version.version_no must be positive integer")
    if ver.get("policy_code") != expected_policy_code:
        errors.append(f"version.policy_code {ver.get('policy_code')!r} != {expected_policy_code!r}")
    for k in ("title", "synopsis"):
        if not isinstance(ver.get(k), str) or not ver[k].strip():
            errors.append(f"version.{k} must be nonblank")

    sections = bundle.get("sections", [])
    if not isinstance(sections, list) or len(sections) < MIN_SECTIONS:
        errors.append(f"at least {MIN_SECTIONS} sections required")
        return errors

    # Collect all outside-reader strings for combined A-15 paragraph exposure check
    outside_strings: list[str] = [str(ver.get("title", "")), str(ver.get("synopsis", ""))]
    all_paragraphs: list[tuple[int, int, str]] = []

    for idx, sec in enumerate(sections, 1):
        if not isinstance(sec, dict):
            errors.append(f"sections[{idx-1}] must be an object")
            continue
        extra_sec = set(sec.keys()) - {
            "section_key", "section_version_id", "position", "title", "paragraphs", "vocabulary", "exercises"
        }
        if extra_sec:
            errors.append(f"sections[{idx-1}] unexpected keys: {sorted(extra_sec)}")
        _check_new_uuid(sec.get("section_key"), f"sections[{idx-1}].section_key")
        _check_new_uuid(sec.get("section_version_id"), f"sections[{idx-1}].section_version_id")
        if sec.get("position") != idx or isinstance(sec.get("position"), bool):
            errors.append(f"sections[{idx-1}].position expected {idx}, got {sec.get('position')!r}")
        if not isinstance(sec.get("title"), str) or not sec["title"].strip():
            errors.append(f"sections[{idx-1}].title must be nonblank")
        else:
            outside_strings.append(sec["title"])

        paras = sec.get("paragraphs", [])
        if not isinstance(paras, list) or not paras or not all(isinstance(p, str) and p.strip() for p in paras):
            errors.append(f"sections[{idx-1}].paragraphs must be nonempty list of nonblank strings")
            continue
        for pi, ptxt in enumerate(paras):
            all_paragraphs.append((idx, pi, ptxt))

        vocab = sec.get("vocabulary", [])
        if not isinstance(vocab, list):
            errors.append(f"sections[{idx-1}].vocabulary must be a list")
            continue
        core_sense_ids: set[str] = set()
        glossary_sense_ids: set[str] = set()
        vocab_by_id: dict[str, dict[str, Any]] = {}

        for v_idx, v in enumerate(vocab):
            if not isinstance(v, dict):
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] must be an object")
                continue
            extra_v = set(v.keys()) - {"sense_id", "lemma", "part_of_speech", "definition", "role", "context"}
            if extra_v:
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] unexpected keys: {sorted(extra_v)}")
            sid = v.get("sense_id")
            _check_new_uuid(sid, f"sections[{idx-1}].vocabulary[{v_idx}].sense_id")
            if not isinstance(v.get("lemma"), str) or not v["lemma"].strip():
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}].lemma must be nonblank")
            else:
                outside_strings.append(v["lemma"])
            if v.get("part_of_speech") not in ALLOWED_APP_POS:
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] invalid POS: {v.get('part_of_speech')!r}")
            if not isinstance(v.get("definition"), str) or not v["definition"].strip():
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}].definition must be nonblank")
            else:
                outside_strings.append(v["definition"])

            role = v.get("role")
            if role not in ALLOWED_ROLES:
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] invalid role: {role!r}")
            elif role == "core":
                core_sense_ids.add(sid)
            else:
                glossary_sense_ids.add(sid)

            ctx = v.get("context")
            if not isinstance(ctx, dict):
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}].context must be an object")
                continue
            extra_ctx = set(ctx.keys()) - {"before", "surface_form", "after"}
            if extra_ctx:
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}].context unexpected keys: {sorted(extra_ctx)}")
            if not all(isinstance(ctx.get(k), str) for k in ("before", "surface_form", "after")):
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}].context fields must be strings")
                continue
            before, surf, after = ctx["before"], ctx["surface_form"], ctx["after"]
            full_ctx = before + surf + after
            if not surf.strip():
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] empty surface_form")
            elif "\n" in full_ctx or "\r" in full_ctx or not any(full_ctx in p for p in paras):
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] context not verbatim within a single section paragraph")
            elif not check_whole_word_boundaries(full_ctx, len(before), len(before) + len(surf)):
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] surface_form fails whole-word boundary check")
            if not check_consumer_one_sentence_heuristic(full_ctx):
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] context fails one-sentence heuristic")
            if not check_first_three_char_rule(surf, str(v.get("lemma", ""))):
                errors.append(f"sections[{idx-1}].vocabulary[{v_idx}] fails first-3-char surface/lemma rule")
            outside_strings.append(full_ctx)
            vocab_by_id[sid] = v

        if len(core_sense_ids) < MIN_CORE_ITEMS_PER_SECTION:
            errors.append(f"sections[{idx-1}] has {len(core_sense_ids)} core items (< {MIN_CORE_ITEMS_PER_SECTION})")

        exercises = sec.get("exercises", [])
        if not isinstance(exercises, list):
            errors.append(f"sections[{idx-1}].exercises must be a list")
            continue
        exercised_senses: set[str] = set()
        for e_idx, ex in enumerate(exercises):
            if not isinstance(ex, dict):
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] must be an object")
                continue
            extra_ex = set(ex.keys()) - {"exercise_id", "sense_id", "kind", "prompt", "options", "correct_option_id", "explanation"}
            if extra_ex:
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] unexpected keys: {sorted(extra_ex)}")
            _check_new_uuid(ex.get("exercise_id"), f"sections[{idx-1}].exercises[{e_idx}].exercise_id")
            sid = ex.get("sense_id")
            if sid in glossary_sense_ids:
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] targets glossary sense {sid}")
            if sid not in core_sense_ids:
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] references unknown/non-core sense {sid}")
            if sid in exercised_senses:
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] duplicate exercise for sense {sid}")
            exercised_senses.add(sid)

            if ex.get("kind") != "mc_meaning_in_context":
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] invalid kind")
            prompt = ex.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] blank prompt")
            else:
                outside_strings.append(prompt)
                if sid in vocab_by_id:
                    surf = vocab_by_id[sid]["context"]["surface_form"]
                    if f'"{surf.lower()}"' not in prompt.lower():
                        errors.append(f"sections[{idx-1}].exercises[{e_idx}] prompt missing quoted surface {surf!r}")

            opts = ex.get("options", [])
            if not isinstance(opts, list) or len(opts) != REQUIRED_OPTIONS_PER_EXERCISE:
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] must have exactly {REQUIRED_OPTIONS_PER_EXERCISE} options")
                continue
            opt_ids: set[str] = set()
            norm_labels: set[str] = set()
            correct_opt_label = None
            for o_idx, opt in enumerate(opts):
                if not isinstance(opt, dict):
                    errors.append(f"sections[{idx-1}].exercises[{e_idx}].options[{o_idx}] must be an object")
                    continue
                extra_o = set(opt.keys()) - {"option_id", "label"}
                if extra_o:
                    errors.append(f"sections[{idx-1}].exercises[{e_idx}].options[{o_idx}] unexpected keys: {sorted(extra_o)}")
                oid = opt.get("option_id")
                _check_new_uuid(oid, f"sections[{idx-1}].exercises[{e_idx}].options[{o_idx}].option_id")
                opt_ids.add(oid)
                lbl = opt.get("label")
                if not isinstance(lbl, str) or not lbl.strip():
                    errors.append(f"sections[{idx-1}].exercises[{e_idx}].options[{o_idx}] blank option label")
                else:
                    nl = lbl.strip().lower()
                    if nl in norm_labels:
                        errors.append(f"sections[{idx-1}].exercises[{e_idx}] duplicate option label {lbl!r}")
                    norm_labels.add(nl)
                    outside_strings.append(lbl)
                    if oid == ex.get("correct_option_id"):
                        correct_opt_label = lbl

            if ex.get("correct_option_id") not in opt_ids:
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] correct_option_id not in exercise options")
            expl = ex.get("explanation")
            if not isinstance(expl, str) or not expl.strip():
                errors.append(f"sections[{idx-1}].exercises[{e_idx}] blank explanation")
            else:
                outside_strings.append(expl)

            if sid in vocab_by_id and correct_opt_label:
                overlap = compute_definition_option_overlap(vocab_by_id[sid]["definition"], correct_opt_label)
                if overlap > 0.5:
                    errors.append(
                        f"sections[{idx-1}].exercises[{e_idx}] definition/correct-option overlap {overlap:.2f} > 0.50"
                    )

        missing_ex = sorted(core_sense_ids - exercised_senses)
        if missing_ex:
            errors.append(f"sections[{idx-1}] core senses missing exercises: {missing_ex}")

    # Combined-string A-15 paragraph exposure check
    for sec_pos, pi, ptxt in all_paragraphs:
        if a15_paragraph_exposed(ptxt, outside_strings):
            errors.append(f"A-15 combined practice strings expose full paragraph (section {sec_pos}, paragraph {pi})")

    return errors


def freeze_candidate_bytes(
    *,
    bundle: dict[str, Any],
    private_root: Path,
    candidate_id: str,
    expected_policy_code: str = DEFAULT_POLICY_CODE,
    forbidden_markers: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Validate locally, serialize canonically ONCE, and freeze immutable candidate file."""
    cid = validate_safe_candidate_id(candidate_id, hold_stage="structural_hold")
    errors = check_local_bundle_structure(
        bundle,
        expected_policy_code=expected_policy_code,
        forbidden_markers=forbidden_markers,
    )
    if errors:
        raise PipelineError("structural_hold", "local_structural_check_failed", "; ".join(errors))

    raw_bytes = canonical_json_bytes(bundle)
    cand_sha = sha256_bytes(raw_bytes)
    cand_path = assert_safe_subpath(
        private_root / "runs",
        Path(cid) / "candidates" / f"{cand_sha}.json",
        hold_stage="structural_hold",
    )
    write_bytes_atomic(cand_path, raw_bytes)
    return {
        "candidate_id": cid,
        "candidate_sha256": cand_sha,
        "candidate_path": cand_path,
        "byte_length": len(raw_bytes),
    }
