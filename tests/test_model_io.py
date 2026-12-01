"""Unit tests for A12/P04 bridge, recursive blindness allowlist, and Decimal budget/retry ledger."""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

IMPL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL_ROOT / "src"))

from slp_pipeline.canonical import PipelineError, canonical_sha256  # noqa: E402
from slp_pipeline.check import (  # noqa: E402
    build_blind_item_object,
    build_check_request,
    compute_blind_input_sha256,
    find_reusable_check_items,
    validate_and_build_checker_receipt,
)
from slp_pipeline.draft import build_draft_request, validate_and_map_draft_response  # noqa: E402
from slp_pipeline.identities import derive_exercise_id, derive_item_id, derive_option_id, derive_section_key, derive_sense_id  # noqa: E402
from slp_pipeline.ledger import BudgetLedger, estimate_worst_case_usd  # noqa: E402
from slp_pipeline.model_io import ManualFileBridgeAdapter, validate_blind_batch_allowlist  # noqa: E402


def _make_mini_prepared_and_candidate() -> tuple[dict, dict, list[str]]:
    wk = "synth-bridge-en-original"
    sk = derive_section_key(wk, "part-01")
    paras = [
        "Elena carried a brass lantern along the quiet pier. Cold spray drifted over the dark timber pilings.",
        "Mara folded the yellow parchment inside a velvet satchel. Rain tapped against the harbor window.",
    ]
    item_core = derive_item_id(wk, "part-01", 0, 22, 29, "lantern", "noun")
    item_core2 = derive_item_id(wk, "part-01", 1, 23, 32, "parchment", "noun")
    item_gloss = derive_item_id(wk, "part-01", 1, 42, 48, "velvet", "noun")

    prepared = {
        "candidate_id": f"{wk}_v1_{'a'*12}",
        "work_key": wk,
        "version_no": 1,
        "paragraphs": [
            {"paragraph_index": 0, "text": paras[0]},
            {"paragraph_index": 1, "text": paras[1]},
        ],
        "sections": [
            {
                "logical_section_id": "part-01",
                "section_key": sk,
                "position": 1,
                "title": "Harbor Dusk",
                "paragraph_indices": [0, 1],
                "targets": [
                    {
                        "item_id": item_core,
                        "role": "core",
                        "lemma": "lantern",
                        "part_of_speech": "noun",
                        "paragraph_index": 0,
                        "context": {"before": "Elena carried a brass ", "surface_form": "lantern", "after": " along the quiet pier."},
                    },
                    {
                        "item_id": item_core2,
                        "role": "core",
                        "lemma": "parchment",
                        "part_of_speech": "noun",
                        "paragraph_index": 1,
                        "context": {"before": "Mara folded the yellow ", "surface_form": "parchment", "after": " inside a velvet satchel."},
                    },
                    {
                        "item_id": item_gloss,
                        "role": "glossary",
                        "lemma": "velvet",
                        "part_of_speech": "noun",
                        "paragraph_index": 1,
                        "context": {"before": "Mara folded the yellow parchment inside a ", "surface_form": "velvet", "after": " satchel."},
                    },
                ],
            }
        ],
    }

    s1 = derive_sense_id(wk, "part-01", item_core, 1)
    s2 = derive_sense_id(wk, "part-01", item_core2, 1)
    opts1 = [{"option_id": derive_option_id(wk, "part-01", item_core, 1, i), "label": lbl} for i, lbl in enumerate([
        "A portable hand-held lamp", "A heavy dock rope", "A narrow wooden bridge", "A folded map"
    ], 1)]
    opts2 = [{"option_id": derive_option_id(wk, "part-01", item_core2, 1, i), "label": lbl} for i, lbl in enumerate([
        "A stiff writing sheet made from skin", "A glass harbor bell", "A leather coin pouch", "A copper nail"
    ], 1)]

    cand = {
        "format": "litlanglearn.content.v1",
        "sections": [
            {
                "section_key": sk,
                "position": 1,
                "title": "Harbor Dusk",
                "paragraphs": paras,
                "vocabulary": [
                    {"sense_id": s1, "lemma": "lantern", "part_of_speech": "noun", "definition": "A movable light.", "role": "core", "context": prepared["sections"][0]["targets"][0]["context"]},
                    {"sense_id": s2, "lemma": "parchment", "part_of_speech": "noun", "definition": "Prepared animal skin used for writing.", "role": "core", "context": prepared["sections"][0]["targets"][1]["context"]},
                ],
                "exercises": [
                    {"exercise_id": derive_exercise_id(wk, "part-01", item_core, 1), "sense_id": s1, "kind": "mc_meaning_in_context", "prompt": 'What does "lantern" mean here?', "options": opts1, "correct_option_id": opts1[0]["option_id"], "explanation": "It refers to Elena's hand-held light."},
                    {"exercise_id": derive_exercise_id(wk, "part-01", item_core2, 1), "sense_id": s2, "kind": "mc_meaning_in_context", "prompt": 'What does "parchment" mean here?', "options": opts2, "correct_option_id": opts2[0]["option_id"], "explanation": "It names the stiff writing sheet."},
                ],
            }
        ],
    }
    return prepared, cand, [item_core, item_core2, item_gloss]


class TestModelIOAndBudget(unittest.TestCase):
    def test_draft_request_delimited_no_tools_and_valid_response_mapping(self) -> None:
        prepared, _, ids = _make_mini_prepared_and_candidate()
        dreq = build_draft_request(prepared)
        self.assertEqual(dreq["request"]["tools"], [])
        self.assertIn("<<<BEGIN_UNTRUSTED_STORY_PASSAGE_DATA>>>", dreq["request"]["sections"][0]["delimited_passage"])

        resp = {
            "items": [
                {
                    "item_id": ids[0],
                    "definition": "A portable light enclosed in glass.",
                    "prompt": 'What does "lantern" mean in this passage?',
                    "options": [
                        {"slot": 1, "label": "A hand-held lamp"},
                        {"slot": 2, "label": "A dock rope"},
                        {"slot": 3, "label": "A wooden bridge"},
                        {"slot": 4, "label": "A paper map"},
                    ],
                    "correct_slot": 1,
                    "explanation": "Elena carries the brass light along the pier.",
                },
                {
                    "item_id": ids[1],
                    "definition": "A stiff sheet prepared for writing.",
                    "prompt": 'What does "parchment" mean here?',
                    "options": [
                        {"slot": 1, "label": "Material used for writing notes"},
                        {"slot": 2, "label": "A harbor bell"},
                        {"slot": 3, "label": "A brass coin"},
                        {"slot": 4, "label": "A timber post"},
                    ],
                    "correct_slot": 1,
                    "explanation": "Mara folds the writing sheet into her satchel.",
                },
                {
                    "item_id": ids[2],
                    "definition": "A soft woven fabric with a dense pile.",
                },
            ]
        }
        mapped = validate_and_map_draft_response(prepared, ids, resp)
        self.assertEqual(len(mapped), 3)
        self.assertIsNone(mapped[ids[2]]["exercise"])
        self.assertEqual(len(mapped[ids[0]]["exercise"]["options"]), 4)

        # AG02-15: injected control fields rejected
        bad_ctrl = dict(resp, owner_decision={"disposition": "approved"})
        with self.assertRaises(PipelineError) as cm:
            validate_and_map_draft_response(prepared, ids, bad_ctrl)
        self.assertEqual(cm.exception.diagnostic_code, "untrusted_model_control_attempt")

        # AG02-24: glossary with exercise, unique empty option, duplicate option, rater marker
        bad_gloss = copy.deepcopy(resp)
        bad_gloss["items"][2]["prompt"] = 'What does "velvet" mean?'
        with self.assertRaises(PipelineError) as cm:
            validate_and_map_draft_response(prepared, ids, bad_gloss)
        self.assertEqual(cm.exception.diagnostic_code, "glossary_item_has_exercise_fields")

        bad_blank = copy.deepcopy(resp)
        bad_blank["items"][0]["options"][3]["label"] = "   "
        with self.assertRaises(PipelineError) as cm:
            validate_and_map_draft_response(prepared, ids, bad_blank)
        self.assertEqual(cm.exception.diagnostic_code, "blank_option_label")

        bad_dup = copy.deepcopy(resp)
        bad_dup["items"][0]["options"][1]["label"] = " a hand-held lamp "
        with self.assertRaises(PipelineError) as cm:
            validate_and_map_draft_response(prepared, ids, bad_dup)
        self.assertEqual(cm.exception.diagnostic_code, "duplicate_option_label")

        bad_rater = copy.deepcopy(resp)
        bad_rater["items"][0]["explanation"] = "Clear [SYNTH_RATER_MARKER_999]"
        with self.assertRaises(PipelineError) as cm:
            validate_and_map_draft_response(prepared, ids, bad_rater, forbidden_markers=["SYNTH_RATER_MARKER_999"])
        self.assertEqual(cm.exception.diagnostic_code, "privacy_marker_in_draft_response")

    def test_blind_request_allowlist_and_option_order_context_fingerprints(self) -> None:
        prepared, cand, ids = _make_mini_prepared_and_candidate()
        creq = build_check_request(cand, prepared)
        self.assertEqual(creq["tools"], [])
        self.assertEqual(validate_blind_batch_allowlist(creq["request"]), [])
        # No candidate hash inside blind payload (C00 §4)
        self.assertNotIn("candidate_sha256", str(creq["request"]))

        # AG02-07: swapping options changes blind_input_sha256
        cand_swapped = copy.deepcopy(cand)
        opts = cand_swapped["sections"][0]["exercises"][0]["options"]
        opts[0], opts[1] = opts[1], opts[0]
        creq_swapped = build_check_request(cand_swapped, prepared)
        self.assertNotEqual(creq["blind_input_sha256s"][ids[0]], creq_swapped["blind_input_sha256s"][ids[0]])
        # Unaffected item 2 fingerprint stays unchanged
        self.assertEqual(creq["blind_input_sha256s"][ids[1]], creq_swapped["blind_input_sha256s"][ids[1]])

        # AG02-08: explanation-only edit preserves blind_input_sha256 while changing candidate_sha256
        cand_expl = copy.deepcopy(cand)
        cand_expl["sections"][0]["exercises"][0]["explanation"] = "Updated wording only."
        self.assertNotEqual(canonical_sha256(cand), canonical_sha256(cand_expl))
        creq_expl = build_check_request(cand_expl, prepared)
        self.assertEqual(creq["blind_input_sha256s"], creq_expl["blind_input_sha256s"])

        # AG02-12: nested forbidden keys and rater markers rejected
        contaminated = copy.deepcopy(creq["request"])
        contaminated["items"][0]["item"]["definition"] = "leaked def"
        contaminated["items"][0]["item"]["options"][0]["meta"] = {"debug": "SYNTH_RATER_MARKER_999"}
        errs = validate_blind_batch_allowlist(contaminated, forbidden_markers=["SYNTH_RATER_MARKER_999"])
        self.assertGreaterEqual(len(errs), 3)
        self.assertTrue(any("SYNTH_RATER_MARKER_999" in e for e in errs))

    def test_checker_response_cardinality_options_abstention_and_cache_reuse(self) -> None:
        prepared, cand, ids = _make_mini_prepared_and_candidate()
        creq = build_check_request(cand, prepared)
        opt0 = cand["sections"][0]["exercises"][0]["options"][0]["option_id"]
        opt1_other = cand["sections"][0]["exercises"][1]["options"][0]["option_id"]
        cand_sha = canonical_sha256(cand)

        # AG02-11: valid choose + valid abstain
        good_resp = {
            "items": [
                {"item_id": ids[0], "decision": "choose", "chosen_option_id": opt0, "evidence": "Passage says brass lantern.", "observed_flags": []},
                {"item_id": ids[1], "decision": "abstain", "chosen_option_id": None, "evidence": "Context too brief.", "observed_flags": ["ambiguous_options"]},
            ]
        }
        receipt = validate_and_build_checker_receipt(
            check_request=creq, response_payload=good_resp, candidate_id=prepared["candidate_id"],
            candidate_sha256=cand_sha, mode="simulated", code_revision="testrev",
            provider="deepseek", model_id="deepseek-flash", session_id="sess-1", settings_sha256="s1",
        )
        self.assertEqual(receipt["items"][1]["decision"], "abstain")
        self.assertIsNone(receipt["items"][1]["chosen_option_id"])

        # Cache reuse works when all bindings match, drops changed item when option order changes
        reused_all = find_reusable_check_items(
            current_check_request=creq, prior_checker_receipt=receipt,
            expected_provider="deepseek", expected_model_id="deepseek-flash",
            expected_settings_sha256="s1", expected_mode="simulated",
        )
        self.assertEqual(set(reused_all.keys()), {ids[0], ids[1]})

        # Different settings -> zero cache reuse
        reused_none = find_reusable_check_items(
            current_check_request=creq, prior_checker_receipt=receipt,
            expected_provider="deepseek", expected_model_id="deepseek-flash",
            expected_settings_sha256="s2", expected_mode="simulated",
        )
        self.assertEqual(reused_none, {})

        # AG02-09: missing / duplicate / extra items -> check_hold
        for bad_items in (
            [good_resp["items"][0]],  # missing
            [good_resp["items"][0], good_resp["items"][0], good_resp["items"][1]],  # duplicate
            good_resp["items"] + [{"item_id": ids[2], "decision": "abstain", "chosen_option_id": None, "evidence": "extra", "observed_flags": []}],
        ):
            with self.assertRaises(PipelineError) as cm:
                validate_and_build_checker_receipt(
                    check_request=creq, response_payload={"items": bad_items}, candidate_id=prepared["candidate_id"],
                    candidate_sha256=cand_sha, mode="simulated", code_revision="testrev",
                    provider="deepseek", model_id="deepseek-flash", session_id="sess-1", settings_sha256="s1",
                )
            self.assertEqual(cm.exception.diagnostic_code, "checker_item_cardinality_mismatch")

        # AG02-10: cross-exercise option_id rejected
        bad_cross = copy.deepcopy(good_resp)
        bad_cross["items"][0]["chosen_option_id"] = opt1_other
        with self.assertRaises(PipelineError) as cm:
            validate_and_build_checker_receipt(
                check_request=creq, response_payload=bad_cross, candidate_id=prepared["candidate_id"],
                candidate_sha256=cand_sha, mode="simulated", code_revision="testrev",
                provider="deepseek", model_id="deepseek-flash", session_id="sess-1", settings_sha256="s1",
            )
        self.assertEqual(cm.exception.diagnostic_code, "invalid_checker_option_reference")

        # AG02-11: invalid abstain with populated option_id rejected
        bad_abs = copy.deepcopy(good_resp)
        bad_abs["items"][1]["chosen_option_id"] = opt1_other
        with self.assertRaises(PipelineError) as cm:
            validate_and_build_checker_receipt(
                check_request=creq, response_payload=bad_abs, candidate_id=prepared["candidate_id"],
                candidate_sha256=cand_sha, mode="simulated", code_revision="testrev",
                provider="deepseek", model_id="deepseek-flash", session_id="sess-1", settings_sha256="s1",
            )
        self.assertEqual(cm.exception.diagnostic_code, "invalid_abstention_option")

    def test_budget_exact_cap_over_cap_unknown_timeout_disjoint_initial_and_one_repair(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = BudgetLedger(Path(td) / "budget.json")

            # Estimate helper uses exact Decimal
            est = estimate_worst_case_usd(
                input_tokens=10000, max_output_tokens=2000, max_reasoning_tokens=3000,
                input_rate_per_million_usd="0.30", output_rate_per_million_usd="1.20",
            )
            self.assertEqual(est, Decimal("0.009000"))

            # AG02-19: Trial batch 1 (items i1..i5) + disjoint initial batch 2 (items i6..i10)
            ledger.reserve_call(
                attempt_id="a-draft-init-1", candidate_id="cand-A", role="draft", call_kind="initial",
                item_ids=["i1", "i2", "i3", "i4", "i5"], provider="openrouter", model_id="qwen",
                estimated_upper_bound_usd="0.40", is_trial=True,
            )
            ledger.reconcile_call("a-draft-init-1", outcome="pass", actual_charge_usd="0.40")

            # Duplicate initial item rejected (cannot disguise repair as initial batch!)
            with self.assertRaises(PipelineError) as cm:
                ledger.reserve_call(
                    attempt_id="a-draft-init-dup", candidate_id="cand-A", role="draft", call_kind="initial",
                    item_ids=["i5", "i6"], provider="openrouter", model_id="qwen",
                    estimated_upper_bound_usd="0.10",
                )
            self.assertEqual(cm.exception.diagnostic_code, "duplicate_initial_item_attempt")

            # Second disjoint initial batch allowed; timed out with unknown charge -> retains $0.35 exposure!
            ledger.reserve_call(
                attempt_id="a-draft-init-2", candidate_id="cand-A", role="draft", call_kind="initial",
                item_ids=["i6", "i7", "i8", "i9", "i10"], provider="openrouter", model_id="qwen",
                estimated_upper_bound_usd="0.35",
            )
            ledger.reconcile_call("a-draft-init-2", outcome="timeout", actual_charge_usd="unknown", diagnostic_code="timeout")
            summary = ledger.summarize()
            self.assertEqual(summary["total_actual_usd"], "unknown")
            self.assertEqual(summary["unresolved_reservations_usd"], "0.35")
            self.assertEqual(summary["remaining_headroom_usd"], "0.25")

            # Missing cost bound -> cost_hold (AG02-17)
            with self.assertRaises(PipelineError) as cm:
                ledger.reserve_call(
                    attempt_id="a-draft-nobound", candidate_id="cand-A", role="draft", call_kind="repair",
                    item_ids=["i6"], provider="openrouter", model_id="qwen", estimated_upper_bound_usd=None,
                )
            self.assertEqual(cm.exception.diagnostic_code, "missing_cost_bound")

            # Over-cap by $0.0001 -> cost_hold (AG02-16)
            with self.assertRaises(PipelineError) as cm:
                ledger.reserve_call(
                    attempt_id="a-draft-over", candidate_id="cand-A", role="draft", call_kind="repair",
                    item_ids=["i6"], provider="openrouter", model_id="qwen", estimated_upper_bound_usd="0.2501",
                )
            self.assertEqual(cm.exception.diagnostic_code, "aggregate_cap_exceeded")

            # Exact at cap ($0.40 + $0.35 + $0.25 == $1.00) -> allowed! Partial repair consumes whole repair slot!
            ledger.reserve_call(
                attempt_id="a-draft-rep-1", candidate_id="cand-A", role="draft", call_kind="repair",
                item_ids=["i6"], provider="openrouter", model_id="qwen", estimated_upper_bound_usd="0.25",
            )
            ledger.reconcile_call("a-draft-rep-1", outcome="fail", actual_charge_usd="0.05")

            # Second repair attempt blocked (AG02-18: max 1 repair per role per candidate!)
            with self.assertRaises(PipelineError) as cm:
                ledger.reserve_call(
                    attempt_id="a-draft-rep-2", candidate_id="cand-A", role="draft", call_kind="repair",
                    item_ids=["i7"], provider="openrouter", model_id="qwen", estimated_upper_bound_usd="0.01",
                )
            self.assertEqual(cm.exception.diagnostic_code, "retry_limit_exhausted")

    def test_manual_file_bridge_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = ManualFileBridgeAdapter()
            env_p = Path(td) / "draft.req.json"
            meta = bridge.write_request(
                role="draft", system_prompt="sys", request_payload={"items": []}, dest_path=env_p
            )
            self.assertTrue(env_p.exists())
            parsed, raw_sha = bridge.read_response(env_p)
            self.assertEqual(raw_sha, meta["envelope_sha256"])
            self.assertEqual(parsed["tools"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
