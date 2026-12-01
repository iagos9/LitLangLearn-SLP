"""Preserving intake and documented line-unwrapping transforms (FR-02 / NFR-01).

Implements docs/design/hybrid-contracts.md Section 1 (F-01 resolution):
- Retains exact downloaded bytes and SHA-256.
- Parses blank-line-separated paragraph boundaries BEFORE unwrapping physical lines.
- Applies explicit `unwrap_intra_paragraph_linebreaks` (CRLF/LF -> single ASCII space),
  and optional explicit `strip_leading_indentation` only when configured.
- Never merges blank-line-separated paragraphs, simplifies prose, or alters punctuation/apostrophes.
- Records half-open original byte spans, ordered edit map, original & transformed hashes,
  and asserts apply_documented_transforms(original_span) == stored_paragraph for 100% of paragraphs.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .canonical import PipelineError, sha256_bytes

TRANSFORM_VERSION = "slp.intake-transforms.v1"

# Matches CRLF or LF inside a paragraph
_LINEBREAK_RE = re.compile(r"\r\n|\n")
# Matches paragraph-separating blank line(s) in raw bytes
_BLANK_LINE_SEP_RE = re.compile(rb"(?:\r\n|\n)[ \t]*(?:\r\n|\n)+")


def apply_documented_transforms(
    raw_paragraph_bytes: bytes,
    *,
    encoding: str = "utf-8",
    unwrap_linebreaks: bool = True,
    strip_leading_indentation: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Deterministically decode a single raw paragraph byte slice and apply only documented transforms.

    Returns (final_paragraph_text, ordered_edits).
    """
    try:
        decoded = raw_paragraph_bytes.decode(encoding, errors="strict")
    except UnicodeDecodeError as exc:
        raise PipelineError("intake_hold", "undecodable_source", f"Strict {encoding} decode failed: {exc}") from exc

    edits: list[dict[str, Any]] = []
    current = decoded

    if strip_leading_indentation:
        lines = re.split(r"(\r\n|\n)", current)
        rebuilt: list[str] = []
        offset = 0
        for part in lines:
            if part in ("\r\n", "\n"):
                rebuilt.append(part)
                offset += len(part)
            else:
                stripped = part.lstrip(" \t")
                removed = len(part) - len(stripped)
                if removed > 0:
                    edits.append({
                        "action": "strip_leading_indentation",
                        "decoded_char_span": [offset, offset + removed],
                        "removed_len": removed,
                    })
                rebuilt.append(stripped)
                offset += len(part)
        current = "".join(rebuilt)

    if unwrap_linebreaks:
        out_parts: list[str] = []
        last = 0
        for match in _LINEBREAK_RE.finditer(current):
            s, e = match.span()
            out_parts.append(current[last:s])
            out_parts.append(" ")
            edits.append({
                "action": "unwrap_intra_paragraph_linebreaks",
                "decoded_char_span": [s, e],
                "original_seq": "\\r\\n" if match.group(0) == "\r\n" else "\\n",
                "replacement": " ",
            })
            last = e
        out_parts.append(current[last:])
        current = "".join(out_parts)

    return current, edits


def _split_work_raw_blocks(raw: bytes, w_start: int, w_end: int) -> tuple[int, int, int, int, list[tuple[int, int]]]:
    """Deterministically split raw[w_start:w_end] on blank lines before any line unwrapping."""
    work_slice = raw[w_start:w_end]
    lead_m = re.match(rb"^(?:\r\n|\n)+", work_slice)
    lead_trim = lead_m.end() if lead_m else 0
    trail_m = re.search(rb"(?:\r\n|\n)+$", work_slice[lead_trim:])
    trail_trim = len(trail_m.group(0)) if trail_m else 0
    inner_start = w_start + lead_trim
    inner_end = w_end - trail_trim
    inner_bytes = raw[inner_start:inner_end]
    raw_blocks: list[tuple[int, int]] = []
    pos = 0
    for sep in _BLANK_LINE_SEP_RE.finditer(inner_bytes):
        b_start = inner_start + pos
        b_end = inner_start + sep.start()
        if b_end > b_start:
            raw_blocks.append((b_start, b_end))
        pos = sep.end()
    if pos < len(inner_bytes):
        raw_blocks.append((inner_start + pos, inner_end))
    return lead_trim, trail_trim, inner_start, inner_end, raw_blocks


def extract_paragraphs(
    source_path: Path,
    *,
    work_raw_byte_span: tuple[int, int] | list[int],
    exclusions: list[dict[str, Any]] | None = None,
    encoding: str = "utf-8",
    unwrap_linebreaks: bool = True,
    strip_leading_indentation: bool = False,
) -> dict[str, Any]:
    """Extract ordered clean paragraphs with exact original half-open byte spans and transform verification."""
    raw = source_path.read_bytes()
    total_len = len(raw)
    source_sha = sha256_bytes(raw)

    if len(work_raw_byte_span) != 2:
        raise PipelineError("intake_hold", "invalid_work_span", "work_raw_byte_span must have [start, end]")
    w_start, w_end = int(work_raw_byte_span[0]), int(work_raw_byte_span[1])
    if w_start < 0 or w_end > total_len or w_start >= w_end:
        raise PipelineError(
            "intake_hold",
            "invalid_work_span",
            f"work_raw_byte_span [{w_start}, {w_end}) out of bounds for {total_len} bytes",
        )

    transforms: list[dict[str, Any]] = []
    if w_start > 0:
        transforms.append({
            "action": "exclude_non_story_prefix",
            "original_byte_span": [0, w_start],
            "original_sha256": sha256_bytes(raw[0:w_start]),
            "reason": "non-story wrapper, header, title/byline, or preceding anthology material",
        })
    if w_end < total_len:
        transforms.append({
            "action": "exclude_non_story_suffix",
            "original_byte_span": [w_end, total_len],
            "original_sha256": sha256_bytes(raw[w_end:total_len]),
            "reason": "non-story footer, license wrapper, or following anthology material",
        })

    # Parse blank-line-separated raw blocks strictly inside [w_start, w_end) BEFORE unwrapping lines
    lead_trim, trail_trim, inner_start, inner_end, raw_blocks = _split_work_raw_blocks(raw, w_start, w_end)
    if lead_trim > 0:
        transforms.append({
            "action": "exclude_boundary_blank_lines",
            "original_byte_span": [w_start, w_start + lead_trim],
            "original_sha256": sha256_bytes(raw[w_start : w_start + lead_trim]),
            "reason": "leading blank lines inside work span",
        })
    if trail_trim > 0:
        transforms.append({
            "action": "exclude_boundary_blank_lines",
            "original_byte_span": [inner_end, w_end],
            "original_sha256": sha256_bytes(raw[inner_end:w_end]),
            "reason": "trailing blank lines inside work span",
        })

    if not raw_blocks:
        raise PipelineError("intake_hold", "empty_story_blocks", "No paragraph blocks found inside work_raw_byte_span")

    # Build exclusion map by block index (matching P02 screening.json exclusions_for_P03) or exact normalized text
    exclusions = exclusions or []
    excluded_by_block: dict[int, dict[str, Any]] = {}
    excluded_by_text: dict[str, dict[str, Any]] = {}
    for ex in exclusions:
        if "block" in ex and ex["block"] is not None:
            b_idx = int(ex["block"])
            if b_idx in excluded_by_block:
                raise PipelineError("intake_hold", "duplicate_block_exclusion", f"Duplicate exclusion for block {b_idx}")
            excluded_by_block[b_idx] = ex
        elif "text" in ex:
            norm_key = str(ex["text"]).replace("\r\n", "\n")
            excluded_by_text[norm_key] = ex

    paragraphs: list[dict[str, Any]] = []
    matched_block_exclusions: set[int] = set()
    matched_text_exclusions: set[str] = set()
    p_index = 0

    for block_idx, (b_start, b_end) in enumerate(raw_blocks):
        block_bytes = raw[b_start:b_end]
        try:
            raw_decoded = block_bytes.decode(encoding, errors="strict")
        except UnicodeDecodeError as exc:
            raise PipelineError("intake_hold", "undecodable_source", f"Strict {encoding} decode failed: {exc}") from exc

        norm_decoded = raw_decoded.replace("\r\n", "\n")
        ex_entry = excluded_by_block.get(block_idx)
        if ex_entry is not None:
            expected_txt = ex_entry.get("text")
            if expected_txt is not None and norm_decoded != str(expected_txt).replace("\r\n", "\n"):
                raise PipelineError(
                    "intake_hold",
                    "exclusion_text_mismatch",
                    f"Exclusion at block {block_idx} did not match actual source text",
                )
            transforms.append({
                "action": "exclude_non_story_block",
                "block_index": block_idx,
                "original_byte_span": [b_start, b_end],
                "original_sha256": sha256_bytes(block_bytes),
                "reason": str(ex_entry.get("reason", "documented non-story block")),
            })
            matched_block_exclusions.add(block_idx)
            continue

        if norm_decoded in excluded_by_text:
            ex_t = excluded_by_text[norm_decoded]
            transforms.append({
                "action": "exclude_non_story_block",
                "block_index": block_idx,
                "original_byte_span": [b_start, b_end],
                "original_sha256": sha256_bytes(block_bytes),
                "reason": str(ex_t.get("reason", "documented non-story block")),
            })
            matched_text_exclusions.add(norm_decoded)
            continue

        final_text, edits = apply_documented_transforms(
            block_bytes,
            encoding=encoding,
            unwrap_linebreaks=unwrap_linebreaks,
            strip_leading_indentation=strip_leading_indentation,
        )
        if not final_text.strip():
            raise PipelineError("intake_hold", "blank_paragraph", f"Paragraph block {block_idx} decoded to blank text")

        # Mandatory fidelity assertion (hybrid-contracts.md §1):
        recheck_text, _ = apply_documented_transforms(
            raw[b_start:b_end],
            encoding=encoding,
            unwrap_linebreaks=unwrap_linebreaks,
            strip_leading_indentation=strip_leading_indentation,
        )
        if recheck_text != final_text:
            raise PipelineError("intake_hold", "reconstruction_mismatch", f"Paragraph {p_index} failed reconstruction check")

        paragraphs.append({
            "paragraph_index": p_index,
            "source_block_index": block_idx,
            "original_byte_span": [b_start, b_end],
            "original_sha256": sha256_bytes(block_bytes),
            "transformed_sha256": sha256_bytes(final_text.encode("utf-8")),
            "text": final_text,
            "char_length": len(final_text),
            "edits": edits,
        })
        p_index += 1

    # Verify all configured block AND text exclusions were actually matched (fail closed on stale exclusion config)
    missing_block_ex = set(excluded_by_block.keys()) - matched_block_exclusions
    missing_text_ex = set(excluded_by_text.keys()) - matched_text_exclusions
    if missing_block_ex or missing_text_ex:
        raise PipelineError(
            "intake_hold",
            "unmatched_exclusions",
            f"Configured exclusions did not occur in work span: blocks={sorted(missing_block_ex)}, text_count={len(missing_text_ex)}",
        )

    if unwrap_linebreaks:
        transforms.append({
            "action": "unwrap_intra_paragraph_linebreaks",
            "transform_version": TRANSFORM_VERSION,
            "settings": {
                "encoding": encoding,
                "unwrap_linebreaks": unwrap_linebreaks,
                "strip_leading_indentation": strip_leading_indentation,
                "replacement": " ",
            },
            "reason": "Replace physical CRLF/LF line wraps inside individual paragraphs with one ASCII space while preserving paragraph boundaries and all other characters",
        })

    return {
        "source_sha256": source_sha,
        "encoding": encoding,
        "transform_version": TRANSFORM_VERSION,
        "transform_settings": {
            "unwrap_linebreaks": unwrap_linebreaks,
            "strip_leading_indentation": strip_leading_indentation,
        },
        "work_raw_byte_span": [w_start, w_end],
        "transforms": transforms,
        "paragraphs": paragraphs,
    }


def verify_paragraph_reconstruction(source_path: Path, intake_record: dict[str, Any]) -> bool:
    """Independently re-verify complete ordered work coverage and paragraph reconstruction from raw bytes."""
    raw = source_path.read_bytes()
    if sha256_bytes(raw) != intake_record["source_sha256"]:
        raise PipelineError("intake_hold", "source_hash_mismatch", "Raw source bytes changed since intake")
    settings = intake_record["transform_settings"]
    encoding = intake_record["encoding"]
    w_start, w_end = intake_record["work_raw_byte_span"]
    _, _, _, _, expected_blocks = _split_work_raw_blocks(raw, int(w_start), int(w_end))

    excluded_spans = {
        (int(t["original_byte_span"][0]), int(t["original_byte_span"][1]))
        for t in intake_record.get("transforms", [])
        if t.get("action") == "exclude_non_story_block" and "original_byte_span" in t
    }
    expected_retained = [blk for blk in expected_blocks if blk not in excluded_spans]

    paras = intake_record["paragraphs"]
    if len(paras) != len(expected_retained):
        raise PipelineError(
            "intake_hold",
            "incomplete_work_block_coverage",
            f"Paragraph count {len(paras)} does not match expected retained source blocks {len(expected_retained)}",
        )

    prev_end = -1
    for expected_idx, (para, exp_span) in enumerate(zip(paras, expected_retained)):
        if para["paragraph_index"] != expected_idx:
            raise PipelineError("intake_hold", "paragraph_order_error", f"Expected paragraph_index {expected_idx}")
        b_start, b_end = int(para["original_byte_span"][0]), int(para["original_byte_span"][1])
        if (b_start, b_end) != exp_span:
            raise PipelineError(
                "intake_hold",
                "paragraph_span_error",
                f"Paragraph {expected_idx} span [{b_start}, {b_end}) != expected source block {list(exp_span)}",
            )
        if b_start < prev_end or b_start >= b_end or b_end > len(raw):
            raise PipelineError("intake_hold", "paragraph_span_error", f"Invalid or overlapping span for paragraph {expected_idx}")
        prev_end = b_end
        reconstructed, _ = apply_documented_transforms(
            raw[b_start:b_end],
            encoding=encoding,
            unwrap_linebreaks=bool(settings["unwrap_linebreaks"]),
            strip_leading_indentation=bool(settings["strip_leading_indentation"]),
        )
        if reconstructed != para["text"]:
            raise PipelineError("intake_hold", "reconstruction_mismatch", f"Paragraph {expected_idx} does not match transformed source span")
    return True
