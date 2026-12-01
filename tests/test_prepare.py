"""Unit and integration tests for A11/P03 real-source preparation and lexical selection."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

IMPL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL_ROOT / "src"))

from slp_pipeline.canonical import PipelineError, canonical_json_bytes, loads_strict_json, sha256_bytes  # noqa: E402
from slp_pipeline.identities import (  # noqa: E402
    WorkRegistry,
    derive_exercise_id,
    derive_item_id,
    derive_option_id,
    derive_section_key,
    derive_section_version_id,
    derive_sense_id,
    derive_story_id,
    derive_story_version_id,
)
from slp_pipeline.intake import apply_documented_transforms, extract_paragraphs, verify_paragraph_reconstruction  # noqa: E402
from slp_pipeline.lexis import map_ud_pos_to_app  # noqa: E402
from slp_pipeline.prepare import prepare_work  # noqa: E402
from slp_pipeline.selection import (  # noqa: E402
    a15_paragraph_exposed,
    check_consumer_one_sentence_heuristic,
    check_first_three_char_rule,
    validate_and_build_target,
)


SYNTHETIC_STORY_BYTES = (
    b"PROJECT HEADER LINE\r\n\r\n"
    b"Elena peered through her copper-rimmed\r\nspectacles at the fragile dial. "
    b"She studied the intricate escapement beside the lacquered cabinet.\r\n\r\n"
    b"A solitary chime echoed across the cobbled square.\r\n\r\n"
    b"The apprentice carried a slender wrench past the brass lantern. "
    b"He lingered beside the tarnished almanac and folded the parchment gently.\r\n\r\n"
    b"[Picture: Decorative clock illustration]\r\n\r\n"
    b"Clara opened the heavy ledger near the quiet harbor pier. "
    b"Cold spray drifted swiftly over the dark timber pilings.\r\n\r\n"
    b"Several forgotten heirlooms rested inside a velvet satchel. "
    b"Merchants seldom traded such delicate trinkets lightly.\r\n\r\n"
    b"A distant bell rang.\r\n\r\n"
    b"PROJECT FOOTER LINE\r\n"
)


def _write_synthetic_work(
    root: Path,
    *,
    work_id: str = "SYNTH-A",
    work_key: str = "synth-clockmaker-en-original",
    rights_state: str = "eligible",
    raw_bytes: bytes = SYNTHETIC_STORY_BYTES,
    override_sha: str | None = None,
) -> tuple[Path, Path, Path, WorkRegistry]:
    src_dir = root / "sources" / work_id
    src_dir.mkdir(parents=True, exist_ok=True)
    src_p = src_dir / "original.txt"
    src_p.write_bytes(raw_bytes)
    src_sha = override_sha or sha256_bytes(raw_bytes)

    prov_p = src_dir / "provenance.json"
    prov_p.write_bytes(
        canonical_json_bytes({
            "format": "slp.provenance.v1",
            "work_id": work_id,
            "work_key": work_key,
            "title": "The Clockmaker's Errand",
            "author": "Synthetic Author",
            "edition": "Synthetic Test Edition v1",
            "translator": None,
            "source_url": "https://example.invalid/synth",
            "retrieved_utc": "2026-11-30T00:00:00Z",
            "source_sha256": src_sha,
            "rights_jurisdictions": ["US", "UK", "IE"],
            "rights_basis": "Original synthetic test prose",
            "obligations": ["Synthetic test only"],
            "rights_state": rights_state,
            "decision_reason": "Synthetic test fixture",
        })
    )

    start = raw_bytes.index(b"Elena peered")
    end = raw_bytes.index(b"\r\n\r\nPROJECT FOOTER LINE")
    screen_p = src_dir / "screening.json"
    screen_p.write_bytes(
        canonical_json_bytes({
            "source_sha256": src_sha,
            "work_raw_byte_span": [start, end],
            "exclusions_for_P03": [
                {
                    "block": 3,
                    "reason": "non-story illustration placeholder",
                    "text": "[Picture: Decorative clock illustration]",
                }
            ],
            "sections_provisional": [
                {"position": 1, "paragraph_span": [0, 3]},
                {"position": 2, "paragraph_span": [3, 6]},
            ],
            "flags": ["archaic/regional synthetic test flag"],
        })
    )

    reg = WorkRegistry(
        works={
            work_id: {
                "work_key": work_key,
                "provenance_work_keys": [work_key],
                "slug": "the-clockmakers-errand",
                "logical_sections": [
                    {"logical_section_id": "part-01", "position": 1, "title": "Part 1: The Workshop"},
                    {"logical_section_id": "part-02", "position": 2, "title": "Part 2: The Harbor"},
                ],
            }
        }
    )
    return src_p, prov_p, screen_p, reg


class TestPrepareP03(unittest.TestCase):
    def test_duplicate_json_keys_rejected(self) -> None:
        with self.assertRaises(ValueError):
            loads_strict_json('{"a": 1, "a": 2}')

    def test_unwrap_linebreaks_exact_fidelity_and_multibyte_offsets(self) -> None:
        raw = "Elena couldn\u2019t\r\nbelieve the watchmaker\u2019s dial.".encode("utf-8")
        text, edits = apply_documented_transforms(raw, unwrap_linebreaks=True)
        self.assertEqual(text, "Elena couldn\u2019t believe the watchmaker\u2019s dial.")
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["action"], "unwrap_intra_paragraph_linebreaks")
        # Byte length differs from Unicode code-point length because U+2019 is 3 bytes
        self.assertGreater(len(raw), len(text))
        # Source apostrophe U+2019 preserved verbatim
        self.assertIn("\u2019", text)

    def test_closed_ud_pos_mapping(self) -> None:
        self.assertEqual(map_ud_pos_to_app("NOUN"), "noun")
        self.assertEqual(map_ud_pos_to_app("AUX"), "verb")
        self.assertEqual(map_ud_pos_to_app("ADJ"), "adjective")
        self.assertEqual(map_ud_pos_to_app("ADP"), "preposition")
        self.assertEqual(map_ud_pos_to_app("CCONJ"), "conjunction")
        self.assertEqual(map_ud_pos_to_app("SCONJ"), "conjunction")
        for excluded in ("PROPN", "NUM", "PUNCT", "SYM", "X", "SPACE", "UNKNOWN_TAG"):
            self.assertIsNone(map_ud_pos_to_app(excluded))

    def test_persistent_identities_survive_source_header_change_and_version_bump(self) -> None:
        wk = "synth-clockmaker-en-original"
        s_id_1 = derive_story_id(wk)
        sec_k_1 = derive_section_key(wk, "part-01")
        sv1 = derive_story_version_id(wk, 1)
        sv2 = derive_story_version_id(wk, 2)
        secv1 = derive_section_version_id(wk, "part-01", 1)
        secv2 = derive_section_version_id(wk, "part-01", 2)
        item = derive_item_id(wk, "part-01", 0, 10, 17, "fragile", "adjective")
        sense_v1 = derive_sense_id(wk, "part-01", item, 1)
        sense_v2 = derive_sense_id(wk, "part-01", item, 2)
        ex_v1 = derive_exercise_id(wk, "part-01", item, 1)
        opt_v1 = derive_option_id(wk, "part-01", item, 1, 1)

        # Distinct entity prefixes produce disjoint UUIDs
        all_ids = {s_id_1, sec_k_1, sv1, sv2, secv1, secv2, item, sense_v1, sense_v2, ex_v1, opt_v1}
        self.assertEqual(len(all_ids), 11)

        # Changing source header bytes in a synthetic preparation preserves story_id and section_key
        try:
            import spacy  # type: ignore[import-not-found]
            spacy.load("en_core_web_sm")
        except Exception:
            self.skipTest("spaCy en_core_web_sm not installed in this Python interpreter")
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            _, _, _, reg1 = _write_synthetic_work(Path(td1), raw_bytes=SYNTHETIC_STORY_BYTES)
            alt_bytes = b"ALT HEADER EXTRA BYTES\r\n" + SYNTHETIC_STORY_BYTES
            _, _, _, reg2 = _write_synthetic_work(Path(td2), raw_bytes=alt_bytes)
            r1 = prepare_work(private_root=Path(td1), work_id="SYNTH-A", registry=reg1, prefer_spacy=True)
            r2 = prepare_work(private_root=Path(td2), work_id="SYNTH-A", registry=reg2, prefer_spacy=True)
            self.assertNotEqual(r1["prepared"]["source_sha256"], r2["prepared"]["source_sha256"])
            self.assertEqual(r1["prepared"]["story_id"], r2["prepared"]["story_id"])
            self.assertEqual(
                [s["section_key"] for s in r1["prepared"]["sections"]],
                [s["section_key"] for s in r2["prepared"]["sections"]],
            )

    def test_synthetic_end_to_end_prepare_deterministic_and_preserves_one_sentence_paragraphs(self) -> None:
        try:
            import spacy  # type: ignore[import-not-found]
            spacy.load("en_core_web_sm")
        except Exception:
            self.skipTest("spaCy en_core_web_sm not installed in this Python interpreter")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_p, _, _, reg = _write_synthetic_work(root)
            r1 = prepare_work(private_root=root, work_id="SYNTH-A", registry=reg, prefer_spacy=True)
            r2 = prepare_work(private_root=root, work_id="SYNTH-A", registry=reg, prefer_spacy=True)
            self.assertEqual(r1["prepared_sha256"], r2["prepared_sha256"])

            prep = r1["prepared"]
            self.assertEqual(len(prep["paragraphs"]), 6)
            verify_paragraph_reconstruction(src_p, prep)
            # Picture placeholder excluded via documented transform
            self.assertTrue(any(t["action"] == "exclude_non_story_block" for t in prep["transforms"]))
            # One-sentence paragraphs (indices 1 and 5) preserved verbatim and never targeted
            self.assertEqual(prep["paragraphs"][1]["text"], "A solitary chime echoed across the cobbled square.")
            self.assertEqual(prep["paragraphs"][5]["text"], "A distant bell rang.")
            for sec in prep["sections"]:
                self.assertGreaterEqual(len(sec["targets"]), 5)
                for t in sec["targets"]:
                    self.assertNotIn(t["paragraph_index"], (1, 5))
                    para_txt = prep["paragraphs"][t["paragraph_index"]]["text"]
                    s0, s1 = t["sentence_span"]
                    w0, w1 = t["surface_span"]
                    ctx = t["context"]
                    self.assertEqual(ctx["before"] + ctx["surface_form"] + ctx["after"], para_txt[s0:s1])
                    self.assertEqual(ctx["surface_form"], para_txt[w0:w1])

    def test_rights_hold_on_ineligible_or_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, _, reg = _write_synthetic_work(root, rights_state="rights_hold")
            with self.assertRaises(PipelineError) as cm:
                prepare_work(private_root=root, work_id="SYNTH-A", registry=reg)
            self.assertEqual(cm.exception.hold_stage, "rights_hold")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, _, reg = _write_synthetic_work(root, override_sha="0" * 64)
            with self.assertRaises(PipelineError) as cm:
                prepare_work(private_root=root, work_id="SYNTH-A", registry=reg)
            self.assertEqual(cm.exception.hold_stage, "rights_hold")
            self.assertEqual(cm.exception.diagnostic_code, "source_hash_mismatch")

    def test_selection_prechecks_reject_one_sentence_abbreviation_prefix_and_partial_word(self) -> None:
        # One-sentence paragraph rejected
        t, err = validate_and_build_target(
            work_key="w", logical_section_id="part-01", paragraph_index=0,
            paragraph_text="A solitary chime echoed across the square.",
            sentence_spans=[[0, 42]], surface_span=(11, 16), lemma="chime", part_of_speech="noun",
        )
        self.assertIsNone(t)
        self.assertEqual(err, "a15_one_sentence_paragraph_ineligible")

        # Abbreviation triggering consumer two-sentence heuristic rejected
        para = "Dr. Halvorsen peered through spectacles. He nodded slowly."
        self.assertFalse(check_consumer_one_sentence_heuristic("Dr. Halvorsen peered through spectacles."))
        t, err = validate_and_build_target(
            work_key="w", logical_section_id="part-01", paragraph_index=0,
            paragraph_text=para, sentence_spans=[[0, 40], [41, 58]],
            surface_span=(29, 39), lemma="spectacle", part_of_speech="noun",
        )
        self.assertIsNone(t)
        self.assertEqual(err, "consumer_two_sentence_heuristic_rejected")

        # 3-char prefix mismatch rejected (brought / bring)
        self.assertFalse(check_first_three_char_rule("brought", "bring"))
        para2 = "She brought a slender wrench. Then she waited quietly."
        t, err = validate_and_build_target(
            work_key="w", logical_section_id="part-01", paragraph_index=0,
            paragraph_text=para2, sentence_spans=[[0, 29], [30, 54]],
            surface_span=(4, 11), lemma="bring", part_of_speech="verb",
        )
        self.assertIsNone(t)
        self.assertEqual(err, "consumer_three_char_prefix_mismatch")

        # Partial word rejected ("ear" inside "heard")
        para3 = "She heard a faint bell. Then she smiled."
        t, err = validate_and_build_target(
            work_key="w", logical_section_id="part-01", paragraph_index=0,
            paragraph_text=para3, sentence_spans=[[0, 23], [24, 40]],
            surface_span=(5, 8), lemma="ear", part_of_speech="noun",
        )
        self.assertIsNone(t)
        self.assertEqual(err, "partial_word_boundary")

        # Phrase requires editorial selection
        t, err = validate_and_build_target(
            work_key="w", logical_section_id="part-01", paragraph_index=0,
            paragraph_text=para3, sentence_spans=[[0, 23], [24, 40]],
            surface_span=(12, 22), lemma="faint bell", part_of_speech="phrase",
            selection_origin="auto_ool_prechecked",
        )
        self.assertIsNone(t)
        self.assertEqual(err, "phrase_requires_editorial_selection")

    def test_a15_combined_exposure_detected(self) -> None:
        para = "Elena carried a brass lantern along the quiet pier. Cold spray drifted over the dark timber pilings."
        self.assertFalse(a15_paragraph_exposed(para, ["Elena carried a brass lantern along the quiet pier."]))
        self.assertTrue(
            a15_paragraph_exposed(
                para,
                [
                    "Elena carried a brass lantern along the quiet pier.",
                    "In context, cold spray drifted over the dark timber pilings.",
                ],
            )
        )

    def test_stdlib_fallback_mode_explicitly_labeled_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, _, reg = _write_synthetic_work(root)
            # In stdlib fallback without manual targets, POS is UNKNOWN so automatic core selection holds
            with self.assertRaises(PipelineError) as cm:
                prepare_work(private_root=root, work_id="SYNTH-A", registry=reg, prefer_spacy=False)
            self.assertEqual(cm.exception.hold_stage, "selection_hold")


if __name__ == "__main__":
    unittest.main(verbosity=2)
