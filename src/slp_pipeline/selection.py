"""Target selection and consumer baseline prechecks (FR-03 / NFR-01, NFR-02).

Implements docs/design/hybrid-contracts.md §2:
- Enforces >=5 core targets per section, closed UD->app POS mapping, nonblank lemma,
  verbatim single-sentence context, whole-word boundaries, consumer one-sentence
  heuristic, first-3-char surface/lemma lowercase match, and A-15 paragraph exclusion.
- One-sentence paragraphs stay intact and are NEVER eligible as single-sentence contexts.
- Multiple targets may share a multi-sentence paragraph only if combined contexts do
  not expose 100% of that paragraph's normalized words.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from .canonical import PipelineError
from .constants import ALLOWED_APP_POS, ALLOWED_ROLES, MIN_CORE_ITEMS_PER_SECTION
from .identities import derive_item_id

# Mirrors BASELINE.md Rule 11 heuristic (terminal punctuation followed by uppercase start)
CONSUMER_TWO_SENTENCE_RE = re.compile(r'[.!?]["\'\u201d\u2019)]*\s+[A-Z"\'\u201c]')


def nfkc_words(text: str) -> list[str]:
    """Normalize NFKC, lowercase, and extract Unicode-aware word tokens (approximating tools/lib/a15.mjs)."""
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).lower())


def a15_paragraph_exposed(paragraph: str, outside_strings: list[str], min_span: int = 3) -> bool:
    """Check whether combined outside-reader strings cover 100% of a paragraph's words.

    Approximates tools/lib/a15.mjs locally (3+ word spans or full match for <3-word paragraphs).
    """
    p_words = nfkc_words(paragraph)
    if not p_words:
        return False
    covered = [False] * len(p_words)
    for text in outside_strings:
        s_words = nfkc_words(text)
        if not s_words:
            continue
        if len(p_words) < min_span:
            # Short paragraph exposed if exact word sequence appears
            for j in range(len(s_words) - len(p_words) + 1):
                if s_words[j : j + len(p_words)] == p_words:
                    return True
            continue
        if len(s_words) < min_span:
            continue
        for i in range(len(p_words)):
            for j in range(len(s_words)):
                k = 0
                while i + k < len(p_words) and j + k < len(s_words) and p_words[i + k] == s_words[j + k]:
                    k += 1
                if k >= min_span:
                    for pos in range(i, i + k):
                        covered[pos] = True
    return all(covered)


def check_whole_word_boundaries(sentence: str, rel_start: int, rel_end: int) -> bool:
    """Confirm surface span marks Unicode-aware whole-word boundaries inside sentence."""
    if rel_start < 0 or rel_end <= rel_start or rel_end > len(sentence):
        return False
    if rel_start > 0 and sentence[rel_start - 1].isalnum():
        return False
    if rel_end < len(sentence) and sentence[rel_end].isalnum():
        return False
    return True


def check_first_three_char_rule(surface: str, lemma: str) -> bool:
    """Consumer BASELINE.md Rule 11: lowercase first-3-character match (or shorter full prefix)."""
    s = surface.strip().lower()
    l = lemma.strip().lower()
    n = min(3, len(s), len(l))
    return n > 0 and s[:n] == l[:n]


def check_consumer_one_sentence_heuristic(sentence: str) -> bool:
    """Consumer BASELINE.md Rule 11: rejects terminal punctuation followed by capitalized start."""
    return CONSUMER_TWO_SENTENCE_RE.search(sentence.strip()) is None


def _find_containing_sentence(
    sentence_spans: list[list[int]], surface_span: tuple[int, int]
) -> tuple[int, int] | None:
    w_start, w_end = surface_span
    for s_start, s_end in sentence_spans:
        if s_start <= w_start and w_end <= s_end:
            return (s_start, s_end)
    return None


def validate_and_build_target(
    *,
    work_key: str,
    logical_section_id: str,
    paragraph_index: int,
    paragraph_text: str,
    sentence_spans: list[list[int]],
    surface_span: tuple[int, int],
    lemma: str,
    part_of_speech: str,
    role: str = "core",
    ud_pos: str | None = None,
    selection_origin: str = "auto_ool_prechecked",
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a candidate target against all C00/BASELINE prechecks.

    Returns (target_dict, None) if valid, else (None, rejection_reason).
    """
    if role not in ALLOWED_ROLES:
        return None, f"invalid_role:{role}"
    if part_of_speech not in ALLOWED_APP_POS:
        return None, f"invalid_app_pos:{part_of_speech}"
    if part_of_speech == "phrase" and selection_origin != "editorial":
        return None, "phrase_requires_editorial_selection"
    if not isinstance(lemma, str) or not lemma.strip():
        return None, "blank_lemma"

    if len(sentence_spans) <= 1:
        return None, "a15_one_sentence_paragraph_ineligible"

    w_start, w_end = surface_span
    sent_span = _find_containing_sentence(sentence_spans, (w_start, w_end))
    if sent_span is None:
        return None, "surface_not_within_single_sentence"
    s_start, s_end = sent_span

    sentence_text = paragraph_text[s_start:s_end]
    surface_form = paragraph_text[w_start:w_end]
    if not surface_form.strip():
        return None, "blank_surface_form"

    rel_start = w_start - s_start
    rel_end = w_end - s_start
    if not check_whole_word_boundaries(sentence_text, rel_start, rel_end):
        return None, "partial_word_boundary"

    if not check_consumer_one_sentence_heuristic(sentence_text):
        return None, "consumer_two_sentence_heuristic_rejected"

    clean_lemma = lemma.strip().lower()
    if not check_first_three_char_rule(surface_form, clean_lemma):
        return None, "consumer_three_char_prefix_mismatch"

    # Single context alone must never expose its paragraph
    if a15_paragraph_exposed(paragraph_text, [sentence_text]):
        return None, "a15_single_context_exposes_paragraph"

    before = sentence_text[:rel_start]
    after = sentence_text[rel_end:]
    if before + surface_form + after != sentence_text:
        return None, "context_reconstruction_mismatch"
    if sentence_text not in paragraph_text:
        return None, "context_not_verbatim_in_paragraph"

    item_id = derive_item_id(
        work_key,
        logical_section_id,
        paragraph_index,
        w_start,
        w_end,
        clean_lemma,
        part_of_speech,
    )
    return (
        {
            "item_id": item_id,
            "role": role,
            "lemma": clean_lemma,
            "part_of_speech": part_of_speech,
            "ud_pos": ud_pos,
            "selection_origin": selection_origin,
            "paragraph_index": paragraph_index,
            "sentence_span": [s_start, s_end],
            "surface_span": [w_start, w_end],
            "context": {
                "before": before,
                "surface_form": surface_form,
                "after": after,
            },
        },
        None,
    )


def select_targets_for_sections(
    *,
    work_key: str,
    paragraphs: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    lexical_profile: dict[str, Any],
    manual_targets: dict[str, list[dict[str, Any]]] | None = None,
    core_per_section: int = MIN_CORE_ITEMS_PER_SECTION,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select or validate >=5 defensible core targets per section with full prechecks."""
    if core_per_section < MIN_CORE_ITEMS_PER_SECTION:
        raise PipelineError(
            "selection_hold",
            "below_min_core_targets",
            f"core_per_section must be >= {MIN_CORE_ITEMS_PER_SECTION}",
        )

    para_by_idx = {p["paragraph_index"]: p["text"] for p in paragraphs}
    analysis_by_idx = {pa["paragraph_index"]: pa for pa in lexical_profile["paragraph_analyses"]}

    updated_sections: list[dict[str, Any]] = []
    diagnostics: dict[str, Any] = {"sections": []}

    for sec in sections:
        lsid = sec["logical_section_id"]
        chosen: list[dict[str, Any]] = []
        used_lemmas: set[str] = set()
        contexts_by_para: dict[int, list[str]] = {}
        rejected_reasons: dict[str, int] = {}

        def _try_accept(cand_target: dict[str, Any] | None, err: str | None) -> tuple[bool, str | None]:
            if err is not None or cand_target is None:
                key = err or "unknown"
                rejected_reasons[key] = rejected_reasons.get(key, 0) + 1
                return False, key
            if cand_target["lemma"] in used_lemmas:
                reason = "duplicate_lemma_in_section"
                rejected_reasons[reason] = rejected_reasons.get(reason, 0) + 1
                return False, reason
            pi = cand_target["paragraph_index"]
            ctx = cand_target["context"]
            sent_text = ctx["before"] + ctx["surface_form"] + ctx["after"]
            trial_strings = list(contexts_by_para.get(pi, [])) + [sent_text]
            if a15_paragraph_exposed(para_by_idx[pi], trial_strings):
                reason = "a15_combined_contexts_expose_paragraph"
                rejected_reasons[reason] = rejected_reasons.get(reason, 0) + 1
                return False, reason
            used_lemmas.add(cand_target["lemma"])
            contexts_by_para.setdefault(pi, []).append(sent_text)
            chosen.append(cand_target)
            return True, None

        # 1. Explicit editorial targets if supplied for this logical_section_id
        if manual_targets and lsid in manual_targets:
            for spec in manual_targets[lsid]:
                pi = int(spec["paragraph_index"])
                if pi not in sec["paragraph_indices"]:
                    raise PipelineError(
                        "selection_hold",
                        "target_outside_section",
                        f"Manual target paragraph {pi} not in section {lsid}",
                    )
                pa = analysis_by_idx[pi]
                span = (int(spec["surface_span"][0]), int(spec["surface_span"][1]))
                target, err = validate_and_build_target(
                    work_key=work_key,
                    logical_section_id=lsid,
                    paragraph_index=pi,
                    paragraph_text=para_by_idx[pi],
                    sentence_spans=pa["sentence_spans"],
                    surface_span=span,
                    lemma=str(spec["lemma"]),
                    part_of_speech=str(spec["part_of_speech"]),
                    role=str(spec.get("role", "core")),
                    ud_pos=spec.get("ud_pos"),
                    selection_origin="editorial",
                )
                ok, rej_reason = _try_accept(target, err)
                if not ok:
                    raise PipelineError(
                        "selection_hold",
                        f"manual_target_rejected:{rej_reason}",
                        f"Manual target {spec.get('lemma')!r} in section {lsid} failed precheck: {rej_reason}",
                    )
        else:
            # 2. Automatic prechecked selection: prioritize OOL content words (NOUN/VERB/ADJ/ADV),
            # spreading across distinct multi-sentence paragraphs first, then allowing safe second targets.
            preferred_pos = {"noun", "verb", "adjective", "adverb"}
            candidates: list[tuple[int, int, int, dict[str, Any], int]] = []
            for pi in sec["paragraph_indices"]:
                pa = analysis_by_idx[pi]
                if pa["sentence_count"] <= 1:
                    continue
                sent_starts = {int(s[0]) for s in pa["sentence_spans"]}
                for tok in pa["tokens"]:
                    app_pos = tok.get("app_pos")
                    if app_pos not in preferred_pos:
                        continue
                    surface = tok["surface"]
                    if not surface.isalpha() or len(surface) < 4:
                        continue
                    # Skip mid-sentence capitalized words (proper adjectives/demonyms like "Cornish") in auto mode
                    if surface[0].isupper() and int(tok["span"][0]) not in sent_starts:
                        continue
                    # Priority: (0 if OOL else 1, -len(surface), paragraph_index, token)
                    ool_rank = 0 if not tok.get("in_ngsl_core_or_sup") else 1
                    candidates.append((ool_rank, -len(surface), pi, tok, tok["span"][0]))

            # Deterministic sort: OOL first, longer informative lexical words first, then source order
            candidates.sort(key=lambda item: (item[0], item[1], item[2], item[4]))

            # Pass 1: at most 1 target per paragraph (maximizes A-15 safety margin)
            used_paras_pass1: set[int] = set()
            for _, _, pi, tok, _ in candidates:
                if sum(1 for t in chosen if t["role"] == "core") >= core_per_section:
                    break
                if pi in used_paras_pass1:
                    continue
                pa = analysis_by_idx[pi]
                lemma = str(tok["lemma"]).strip().lower()
                target, err = validate_and_build_target(
                    work_key=work_key,
                    logical_section_id=lsid,
                    paragraph_index=pi,
                    paragraph_text=para_by_idx[pi],
                    sentence_spans=pa["sentence_spans"],
                    surface_span=(int(tok["span"][0]), int(tok["span"][1])),
                    lemma=lemma,
                    part_of_speech=str(tok["app_pos"]),
                    role="core",
                    ud_pos=tok.get("ud_pos"),
                    selection_origin="auto_ool_prechecked",
                )
                ok, _ = _try_accept(target, err)
                if ok:
                    used_paras_pass1.add(pi)

            # Pass 2 (if needed): allow a second safe target from an eligible multi-sentence paragraph
            if sum(1 for t in chosen if t["role"] == "core") < core_per_section:
                for _, _, pi, tok, _ in candidates:
                    if sum(1 for t in chosen if t["role"] == "core") >= core_per_section:
                        break
                    pa = analysis_by_idx[pi]
                    lemma = str(tok["lemma"]).strip().lower()
                    target, err = validate_and_build_target(
                        work_key=work_key,
                        logical_section_id=lsid,
                        paragraph_index=pi,
                        paragraph_text=para_by_idx[pi],
                        sentence_spans=pa["sentence_spans"],
                        surface_span=(int(tok["span"][0]), int(tok["span"][1])),
                        lemma=lemma,
                        part_of_speech=str(tok["app_pos"]),
                        role="core",
                        ud_pos=tok.get("ud_pos"),
                        selection_origin="auto_ool_prechecked",
                    )
                    _try_accept(target, err)

            # Sort final chosen targets in deterministic reading order within the section
            chosen.sort(key=lambda t: (t["paragraph_index"], t["surface_span"][0], t["item_id"]))

        core_count = sum(1 for t in chosen if t["role"] == "core")
        if core_count < MIN_CORE_ITEMS_PER_SECTION:
            raise PipelineError(
                "selection_hold",
                "insufficient_suitable_targets",
                f"Section {lsid} has only {core_count} valid core targets (< {MIN_CORE_ITEMS_PER_SECTION}); rejections={rejected_reasons}",
            )

        sec_copy = dict(sec)
        sec_copy["targets"] = chosen
        updated_sections.append(sec_copy)
        diagnostics["sections"].append({
            "logical_section_id": lsid,
            "core_count": core_count,
            "glossary_count": sum(1 for t in chosen if t["role"] == "glossary"),
            "eligible_multi_sentence_paragraphs": sum(
                1 for pi in sec["paragraph_indices"] if analysis_by_idx[pi]["sentence_count"] > 1
            ),
            "one_sentence_paragraphs_excluded_from_contexts": sum(
                1 for pi in sec["paragraph_indices"] if analysis_by_idx[pi]["sentence_count"] <= 1
            ),
            "rejected_candidates": rejected_reasons,
        })

    return updated_sections, diagnostics
