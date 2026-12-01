"""Reproducible lexical profiling with verified NGSL 1.2 and spaCy (or explicit stdlib fallback).

Implements FR-03, AG01 recommendation, and docs/design/hybrid-contracts.md §2 & §6:
- Verifies unmodified NGSL 1.2 resource SHA-256 hashes against resources/ngsl/MANIFEST.json.
- Primary mode uses trained spaCy en_core_web_sm (rejects blank pipelines lacking tagger/lemmatizer).
- Explicit fallback mode uses Python stdlib regex + NGSL 1.2 research flemma lookup.
- NFKC/apostrophe/hyphen normalization is strictly lookup-only and never mutates stored text.
- Never copies NGSL definitions into app bundles and never claims validated CEFR classification.
"""

from __future__ import annotations

import csv
import re
import unicodedata
from pathlib import Path
from typing import Any

from .canonical import PipelineError, load_strict_json_file, sha256_file
from .constants import EXCLUDED_AUTO_POS, UD_TO_APP_POS

APOSTROPHES = "\u2019\u2018\u02bc"
HYPHENS = "\u2010\u2011\u2012\u2013"
COMMON_ABBREVIATIONS = frozenset({"dr.", "mr.", "mrs.", "ms.", "mme.", "st.", "prof.", "sr.", "jr."})
CONTRACTION_S_STEMS = frozenset({"it", "he", "she", "that", "there", "here", "what", "who", "where", "let"})
_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019\u2018\u02bc-][A-Za-z0-9]+)*")


def default_ngsl_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "resources" / "ngsl"


def normalize_lookup_key(text: str) -> str:
    """Lookup-only NFKC + apostrophe/hyphen normalization (never mutates stored prose)."""
    out = unicodedata.normalize("NFKC", text)
    for ch in APOSTROPHES:
        out = out.replace(ch, "'")
    for ch in HYPHENS:
        out = out.replace(ch, "-")
    return out


def load_verified_ngsl(ngsl_dir: Path | None = None) -> dict[str, Any]:
    """Load unmodified NGSL 1.2 files after verifying SHA-256 hashes against MANIFEST.json."""
    root = ngsl_dir or default_ngsl_dir()
    manifest_path = root / "MANIFEST.json"
    if not manifest_path.exists():
        raise PipelineError("lexis_hold", "missing_ngsl_manifest", f"Missing NGSL manifest: {manifest_path}")
    manifest, manifest_sha, _ = load_strict_json_file(manifest_path)

    verified_hashes: dict[str, str] = {}
    for entry in manifest.get("files", []):
        fname = entry["filename"]
        fpath = root / fname
        if not fpath.exists():
            raise PipelineError("lexis_hold", "missing_ngsl_file", f"Missing NGSL resource: {fpath}")
        actual = sha256_file(fpath)
        if actual != entry["sha256"]:
            raise PipelineError("lexis_hold", "ngsl_hash_mismatch", f"NGSL file {fname} SHA-256 mismatch")
        verified_hashes[fname] = actual

    required_csvs = {"NGSL_12_stats.csv", "NGSL_12_lemmatized_for_research.csv", "SUP_lemmatized.csv"}
    missing_manifest = sorted(required_csvs - set(verified_hashes.keys()))
    if missing_manifest:
        raise PipelineError(
            "lexis_hold",
            "incomplete_ngsl_manifest",
            f"NGSL manifest missing required files: {missing_manifest}",
        )

    core_lemmas: dict[str, dict[str, str]] = {}
    with (root / "NGSL_12_stats.csv").open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            lemma = row["Lemma"].strip().lower()
            if lemma:
                core_lemmas[lemma] = {
                    "sfi_rank": row["SFI Rank"].strip(),
                    "sfi": row["SFI"].strip(),
                    "u_per_million": row["Adjusted Frequency per Million (U)"].strip(),
                }

    research_form_to_head: dict[str, set[str]] = {}
    with (root / "NGSL_12_lemmatized_for_research.csv").open("r", encoding="utf-8-sig", newline="") as f:
        lines = [ln for ln in f if ln.strip() and not ln.startswith("##")]
    for row in csv.reader(lines):
        head = row[0].strip().lower()
        for cell in row:
            form = cell.strip().lower()
            if form:
                research_form_to_head.setdefault(form, set()).add(head)

    sup_heads: set[str] = set()
    sup_form_to_head: dict[str, set[str]] = {}
    with (root / "SUP_lemmatized.csv").open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f):
            cells = [c.strip().lower() for c in row if c.strip()]
            if not cells:
                continue
            head = cells[0]
            sup_heads.add(head)
            for c in cells:
                sup_form_to_head.setdefault(c, set()).add(head)

    if len(core_lemmas) != 2809 or len(sup_heads) != 52:
        raise PipelineError("lexis_hold", "unexpected_ngsl_counts", "Verified NGSL 1.2 expected 2809 core / 52 SUP")

    return {
        "resource": manifest["resource"],
        "license": manifest["license"],
        "manifest_sha256": manifest_sha,
        "file_sha256s": verified_hashes,
        "core_lemmas": core_lemmas,
        "research_form_to_head": research_form_to_head,
        "sup_heads": sup_heads,
        "sup_form_to_head": sup_form_to_head,
    }


def map_ud_pos_to_app(ud_pos: str) -> str | None:
    """Closed automatic mapping per hybrid-contracts.md §2; returns None for excluded/unknown tags."""
    if ud_pos in EXCLUDED_AUTO_POS:
        return None
    return UD_TO_APP_POS.get(ud_pos)


def split_sentences_stdlib(paragraph: str) -> list[tuple[int, int]]:
    """Abbreviation-aware sentence splitter returning exact paragraph-relative code-point spans."""
    spans: list[tuple[int, int]] = []
    start = 0
    n = len(paragraph)
    i = 0
    while i < n:
        ch = paragraph[i]
        if ch in ".!?":
            end = i + 1
            while end < n and paragraph[end] in "\"'\u201d\u2019)]":
                end += 1
            is_abbrev = False
            if ch == ".":
                ws = i
                while ws > start and paragraph[ws - 1].isalpha():
                    ws -= 1
                if paragraph[ws : i + 1].lower() in COMMON_ABBREVIATIONS:
                    is_abbrev = True
            if not is_abbrev:
                j = end
                while j < n and paragraph[j].isspace():
                    j += 1
                if j < n and (paragraph[j].isupper() or paragraph[j] in '"\'\u201c\u2018('):
                    spans.append((start, end))
                    start = j
                    i = j
                    continue
        i += 1
    if start < n:
        end = n
        while end > start and paragraph[end - 1].isspace():
            end -= 1
        if end > start:
            spans.append((start, end))
    return spans


def profile_paragraphs(
    paragraphs: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    *,
    ngsl_dir: Path | None = None,
    prefer_spacy: bool = True,
    spacy_model_name: str = "en_core_web_sm",
) -> dict[str, Any]:
    """Compute reproducible NGSL 1.2 lexical profile and per-paragraph linguistic annotations."""
    ngsl = load_verified_ngsl(ngsl_dir)

    nlp = None
    spacy_version = None
    model_version = None
    model_license = None
    if prefer_spacy:
        try:
            import spacy  # type: ignore

            nlp = spacy.load(spacy_model_name)
            if "tagger" not in nlp.pipe_names or "lemmatizer" not in nlp.pipe_names:
                raise PipelineError(
                    "lexis_hold",
                    "untrained_spacy_pipeline",
                    f"spaCy model {spacy_model_name!r} lacks required tagger/lemmatizer components: {nlp.pipe_names}",
                )
            spacy_version = spacy.__version__
            model_version = nlp.meta.get("version")
            model_license = nlp.meta.get("license")
        except ImportError:
            nlp = None
        except OSError:
            nlp = None

    if nlp is not None:
        return _profile_with_spacy(
            paragraphs,
            sections,
            ngsl,
            nlp,
            spacy_version=str(spacy_version),
            model_name=spacy_model_name,
            model_version=str(model_version),
            model_license=str(model_license),
        )
    return _profile_with_stdlib_proxy(paragraphs, sections, ngsl)


def _profile_with_spacy(
    paragraphs: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    ngsl: dict[str, Any],
    nlp: Any,
    *,
    spacy_version: str,
    model_name: str,
    model_version: str,
    model_license: str,
) -> dict[str, Any]:
    core_lemmas = ngsl["core_lemmas"]
    core_forms = ngsl["research_form_to_head"]
    sup_heads = ngsl["sup_heads"]
    sup_forms = ngsl["sup_form_to_head"]

    sec_by_para = {}
    for sec in sections:
        for pi in sec["paragraph_indices"]:
            sec_by_para[pi] = sec["position"]

    total_lexical = 0
    in_core_strict = 0
    in_core_reconciled = 0
    in_core_plus_sup = 0
    excluded_punct_space = 0
    excluded_numbers = 0
    excluded_possessive = 0
    missing_lemmas = 0
    propn_total = 0
    propn_in_core = 0
    ool_counts: dict[tuple[str, str], int] = {}
    paragraph_analyses: list[dict[str, Any]] = []

    for para in paragraphs:
        p_idx = para["paragraph_index"]
        text = para["text"]
        doc = nlp(text)
        sents = []
        for s in doc.sents:
            # Trim outer whitespace from sentence spans without altering text
            s_start, s_end = s.start_char, s.end_char
            while s_start < s_end and text[s_start].isspace():
                s_start += 1
            while s_end > s_start and text[s_end - 1].isspace():
                s_end -= 1
            if s_end > s_start:
                sents.append([s_start, s_end])

        tokens_out: list[dict[str, Any]] = []
        for tok in doc:
            if tok.is_space or tok.is_punct:
                excluded_punct_space += 1
                continue
            if tok.like_num and re.fullmatch(r"[\d.,+-]+", tok.text):
                excluded_numbers += 1
                continue
            if tok.tag_ == "POS":
                excluded_possessive += 1
                continue

            norm_lemma = normalize_lookup_key(tok.lemma_).lower().strip()
            if not norm_lemma:
                missing_lemmas += 1

            total_lexical += 1
            is_propn = tok.pos_ == "PROPN"
            if is_propn:
                propn_total += 1

            c_strict = norm_lemma in core_lemmas
            c_rec = c_strict or (norm_lemma in core_forms) or (norm_lemma.rstrip(".") in core_lemmas)
            c_sup = c_rec or (norm_lemma in sup_heads) or (norm_lemma in sup_forms)

            if c_strict:
                in_core_strict += 1
            if c_rec:
                in_core_reconciled += 1
                if is_propn:
                    propn_in_core += 1
            if c_sup:
                in_core_plus_sup += 1
            else:
                key = (norm_lemma, tok.pos_)
                ool_counts[key] = ool_counts.get(key, 0) + 1

            app_pos = map_ud_pos_to_app(tok.pos_)
            tokens_out.append({
                "surface": tok.text,
                "span": [tok.idx, tok.idx + len(tok.text)],
                "lemma": tok.lemma_,
                "lookup_lemma": norm_lemma,
                "ud_pos": tok.pos_,
                "app_pos": app_pos,
                "is_propn": is_propn,
                "in_ngsl_core": c_rec,
                "in_ngsl_core_or_sup": c_sup,
            })

        paragraph_analyses.append({
            "paragraph_index": p_idx,
            "section_position": sec_by_para[p_idx],
            "sentence_spans": sents,
            "sentence_count": len(sents),
            "tokens": tokens_out,
        })

    denom_excl_propn = total_lexical - propn_total
    matched_excl_propn = in_core_reconciled - propn_in_core

    return {
        "method": "spacy_trained_plus_ngsl_1.2",
        "lemma_status": "trained_pos_informed_lemmatizer",
        "tool_versions": {
            "spacy": spacy_version,
            "model": f"{model_name}=={model_version}",
            "model_license": model_license,
            "pipeline_components": list(nlp.pipe_names),
        },
        "lexicon": {
            "resource": ngsl["resource"],
            "license": ngsl["license"],
            "manifest_sha256": ngsl["manifest_sha256"],
            "core_headwords": 2809,
            "sup_headwords": 52,
        },
        "denominator_definition": (
            "Alphabetic/alphanumeric lexical tokens excluding whitespace, pure punctuation, "
            "standalone numeric digits, and possessive clitics (tag == POS); hyphens split by tokenizer; "
            "NFKC/apostrophe normalization is lookup-only."
        ),
        "counts": {
            "lexical_denominator": total_lexical,
            "excluded_punct_space": excluded_punct_space,
            "excluded_numbers": excluded_numbers,
            "excluded_possessive_clitics": excluded_possessive,
            "missing_lemmas": missing_lemmas,
            "propn_tokens": propn_total,
            "ngsl_core_strict_lemma_matched": in_core_strict,
            "ngsl_core_reconciled_matched": in_core_reconciled,
            "ngsl_core_plus_sup_matched": in_core_plus_sup,
        },
        "coverage": {
            "ngsl_core_strict_lemma": round(in_core_strict / total_lexical, 4) if total_lexical else 0.0,
            "ngsl_core_reconciled": round(in_core_reconciled / total_lexical, 4) if total_lexical else 0.0,
            "ngsl_core_plus_sup": round(in_core_plus_sup / total_lexical, 4) if total_lexical else 0.0,
            "ngsl_core_excl_propn": round(matched_excl_propn / denom_excl_propn, 4) if denom_excl_propn else 0.0,
        },
        "cefr_claim": "none (lexical coverage is a descriptive familiarity metric, not CEFR classification)",
        "out_of_list_summary": [
            {"lemma": lem, "ud_pos": pos, "app_pos": map_ud_pos_to_app(pos), "count": cnt}
            for (lem, pos), cnt in sorted(ool_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:60]
        ],
        "paragraph_analyses": paragraph_analyses,
    }


def _profile_with_stdlib_proxy(
    paragraphs: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    ngsl: dict[str, Any],
) -> dict[str, Any]:
    core_forms = ngsl["research_form_to_head"]
    sup_forms = ngsl["sup_form_to_head"]

    sec_by_para = {}
    for sec in sections:
        for pi in sec["paragraph_indices"]:
            sec_by_para[pi] = sec["position"]

    total_lexical = 0
    in_core = 0
    in_core_or_sup = 0
    excluded_numbers = 0
    excluded_possessive = 0
    likely_propn_total = 0
    likely_propn_in_core = 0
    ool_counts: dict[str, int] = {}
    paragraph_analyses: list[dict[str, Any]] = []

    for para in paragraphs:
        p_idx = para["paragraph_index"]
        text = para["text"]
        sents = [[s, e] for s, e in split_sentences_stdlib(text)]
        sent_first_starts = set()
        for s, e in sents:
            m0 = _WORD_RE.search(text, s, e)
            if m0:
                sent_first_starts.add(m0.start())

        tokens_out: list[dict[str, Any]] = []
        for m in _WORD_RE.finditer(text):
            raw_tok = m.group(0)
            norm = normalize_lookup_key(raw_tok)
            lower = norm.lower()
            if re.fullmatch(r"\d+(?:-\d+)*", lower):
                excluded_numbers += 1
                continue

            is_abbrev = m.end() < len(text) and text[m.end()] == "." and (lower + ".") in COMMON_ABBREVIATIONS
            is_likely_propn = (
                raw_tok[0].isupper()
                and m.start() not in sent_first_starts
                and not is_abbrev
                and lower != "i"
            )

            parts = [p for p in lower.split("-") if p] if ("-" in lower and lower not in core_forms) else [lower]
            for part in parts:
                if re.fullmatch(r"\d+", part):
                    excluded_numbers += 1
                    continue
                if "'" in part:
                    left, right = part.split("'", 1)
                    if right == "s" and left not in CONTRACTION_S_STEMS:
                        units = [left]
                        excluded_possessive += 1
                    else:
                        units = [u for u in (left, right) if u]
                else:
                    units = [part]

                for u in units:
                    total_lexical += 1
                    in_c = u in core_forms
                    in_s = in_c or (u in sup_forms)
                    if in_c:
                        in_core += 1
                    if in_s:
                        in_core_or_sup += 1
                    else:
                        ool_counts[u] = ool_counts.get(u, 0) + 1
                    if is_likely_propn:
                        likely_propn_total += 1
                        if in_c:
                            likely_propn_in_core += 1

            # Emit whole token record for fallback selection (surface only; POS unknown -> None)
            in_any_core = lower in core_forms
            tokens_out.append({
                "surface": raw_tok,
                "span": [m.start(), m.end()],
                "lemma": "",
                "lookup_lemma": lower,
                "ud_pos": "UNKNOWN",
                "app_pos": None,
                "is_propn": is_likely_propn,
                "in_ngsl_core": in_any_core,
                "in_ngsl_core_or_sup": in_any_core or (lower in sup_forms),
            })

        paragraph_analyses.append({
            "paragraph_index": p_idx,
            "section_position": sec_by_para[p_idx],
            "sentence_spans": sents,
            "sentence_count": len(sents),
            "tokens": tokens_out,
        })

    denom_excl_propn = total_lexical - likely_propn_total
    matched_excl_propn = in_core - likely_propn_in_core

    return {
        "method": "stdlib_regex_flemma_proxy",
        "lemma_status": "flemma_lookup_only_no_pos_disambiguation",
        "tool_versions": {"spacy": None, "model": None},
        "lexicon": {
            "resource": ngsl["resource"],
            "license": ngsl["license"],
            "manifest_sha256": ngsl["manifest_sha256"],
            "core_headwords": 2809,
            "sup_headwords": 52,
        },
        "denominator_definition": (
            "Stdlib regex fallback: alphanumeric tokens with lookup-only NFKC/apostrophe normalization, "
            "excluding standalone digits and heuristic possessive 's; matched against NGSL 1.2 research flemma table."
        ),
        "counts": {
            "lexical_denominator": total_lexical,
            "excluded_punct_space": 0,
            "excluded_numbers": excluded_numbers,
            "excluded_possessive_clitics": excluded_possessive,
            "missing_lemmas": total_lexical,
            "propn_tokens": likely_propn_total,
            "ngsl_core_strict_lemma_matched": in_core,
            "ngsl_core_reconciled_matched": in_core,
            "ngsl_core_plus_sup_matched": in_core_or_sup,
        },
        "coverage": {
            "ngsl_core_strict_lemma": round(in_core / total_lexical, 4) if total_lexical else 0.0,
            "ngsl_core_reconciled": round(in_core / total_lexical, 4) if total_lexical else 0.0,
            "ngsl_core_plus_sup": round(in_core_or_sup / total_lexical, 4) if total_lexical else 0.0,
            "ngsl_core_excl_propn": round(matched_excl_propn / denom_excl_propn, 4) if denom_excl_propn else 0.0,
        },
        "cefr_claim": "none (stdlib flemma proxy only; not POS-disambiguated or CEFR classification)",
        "out_of_list_summary": [
            {"lemma": u, "ud_pos": "UNKNOWN", "app_pos": None, "count": cnt}
            for u, cnt in sorted(ool_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:60]
        ],
        "paragraph_analyses": paragraph_analyses,
    }
