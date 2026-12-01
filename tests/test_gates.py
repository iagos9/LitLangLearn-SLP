"""Tests for A13/P05 canonical bundle serialization and actual read-only Node app validator."""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
import os
from pathlib import Path

IMPL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL_ROOT / "src"))
sys.path.insert(0, str(IMPL_ROOT / "tests"))

from slp_pipeline.bundle import (  # noqa: E402
    assemble_candidate_bundle,
    check_local_bundle_structure,
    compute_definition_option_overlap,
    freeze_candidate_bytes,
)
from slp_pipeline.canonical import PipelineError, canonical_json_bytes, sha256_file  # noqa: E402
from slp_pipeline.draft import build_draft_request, validate_and_map_draft_response  # noqa: E402
from slp_pipeline.gates import capture_verified_app_context, run_actual_app_validator  # noqa: E402
from slp_pipeline.prepare import prepare_work  # noqa: E402
from test_prepare import _write_synthetic_work  # noqa: E402

APP_ROOT = Path(os.environ.get("SLP_TEST_APP_ROOT", "../litlanglearn")).resolve()


def build_valid_draft_response_for_prepared(prepared: dict) -> dict:
    """Construct a valid synthetic draft_response (<=0.5 definition/answer overlap, zero A-15 leaks)."""
    items = []
    # Distinct crisp paraphrased option labels and definitions per lemma (low lexical overlap)
    word_bank = {
        "spectacle": ("Eyewear consisting of two lenses mounted in a frame.", "Corrective glasses worn over the eyes", ("A curved metal handle", "A woven wool blanket", "A flat wooden board")),
        "fragile": ("Easily broken, cracked, or damaged.", "Delicate and likely to snap under strain", ("Heavy and built from iron", "Bright enough to light a hall", "Loud enough to wake neighbors")),
        "escapement": ("A mechanical gear device that regulates a clock's ticks.", "An internal timing mechanism controlling movement", ("A narrow stone doorway", "A copper boiling kettle", "A painted wooden box")),
        "lacquered": ("Coated with a hard, glossy protective varnish.", "Finished with a shiny polished glaze", ("Covered in thick winter frost", "Torn along every corner", "Soaked through with sea mist")),
        "cabinet": ("A cupboard with shelves or drawers for storage.", "An upright wooden case holding tools", ("A small sailing vessel", "A wide brick chimney", "A leather riding boot")),
        "apprentice": ("A beginner learning a trade from a skilled worker.", "A junior trainee studying craft methods", ("An elderly harbor captain", "A traveling street musician", "A wealthy bank director")),
        "slender": ("Gracefully thin and narrow in shape.", "Slim rather than thick or wide", ("Rough with sharp jagged edges", "Short and completely square", "Soft like damp clay")),
        "lantern": ("A portable lamp enclosed by protective glass.", "A hand-held light shielded from wind", ("A thick hemp anchor rope", "A curved brass trumpet", "A folded chart of roads")),
        "tarnished": ("Dulled or discolored on the surface from age.", "Stained dark and no longer gleaming", ("Freshly carved from pale pine", "Tightly sealed with red wax", "Warm from a nearby stove")),
        "almanac": ("An annual reference book of calendars and facts.", "A yearly handbook listing dates and tides", ("A porcelain drinking cup", "A heavy woolen cloak", "A wooden stair railing")),
        "parchment": ("Prepared animal skin used as a writing sheet.", "Stiff cream material meant for ink records", ("A shiny silver pocket coin", "A bundle of dried herbs", "A coarse linen sail")),
        "ledger": ("An accounting book recording financial or daily entries.", "A bound volume tracking careful accounts", ("A tall iron streetlamp", "A wicker market basket", "A painted glass bottle")),
        "swiftly": ("At high speed or with rapid motion.", "Quickly without slow hesitation", ("In complete darkness at midnight", "With loud angry shouting", "Under heavy winter snow")),
        "piling": ("A long timber post driven upright to support a dock.", "A sturdy vertical beam holding up a wharf", ("A small paper envelope", "A braided silk ribbon", "A carved ivory button")),
        "heirloom": ("A valued possession passed down across generations.", "A treasured family object kept over decades", ("A temporary wooden fence", "A cheap tin spoon", "A freshly baked loaf")),
        "satchel": ("A small shoulder bag used for carrying papers.", "A strapped pouch holding portable items", ("A round copper mirror", "A tall brick archway", "A sharp garden spade")),
        "merchant": ("A person who buys and sells goods for trade.", "A shopkeeper dealing in commercial wares", ("A solitary lighthouse keeper", "A sleepy village blacksmith", "A young ship carpenter")),
        "delicate": ("Very fine in texture and needing gentle care.", "Dainty and easily harmed by rough handling", ("Built for lifting massive stones", "Stiff and impossible to bend", "Dark with thick chimney soot")),
        "trinket": ("A small ornament or jewel of modest worth.", "A tiny decorative keepsake or charm", ("A massive iron warehouse door", "A long oak dining table", "A sturdy canvas tent")),
        "lightly": ("With minimal weight, force, or seriousness.", "Casually without heavy concern", ("After many hours of bitter arguing", "Inside a locked basement vault", "With furious hammering blows")),
        "copper": ("A reddish-brown metallic element.", "Warm-toned metal prized for crafting", ("Pale blue river ice", "Coarse white beach sand", "Dark green pine needles")),
        "rimmed": ("Bordered around the outer edge.", "Framed along its circular perimeter", ("Filled completely to the bottom", "Hidden beneath loose stones", "Split straight down the center")),
        "intricate": ("Having many complex interrelated details.", "Elaborately patterned with tiny parts", ("Plain with zero decoration", "Wide and totally empty", "Soft and easy to fold")),
        "lingered": ("Stayed in a place longer than expected.", "Remained slowly instead of leaving at once", ("Rushed forward at top speed", "Vanished beneath deep water", "Dropped straight to the floor")),
        "linger": ("To stay in a place longer than expected.", "Remain slowly instead of leaving at once", ("Rush forward at top speed", "Vanish beneath deep water", "Drop straight to the floor")),
        "velvet": ("A soft closely woven fabric with a smooth pile.", "Plush cloth with a gentle nap", ("Rigid rusted sheet metal", "Rough twisted hemp twine", "Clear blown window glass")),
        "seldom": ("Not often; occurring only rarely.", "Infrequently on very few occasions", ("Every single morning without fail", "Inside crowded public halls", "At the loudest possible pitch")),
        "harbor": ("A sheltered coastal place where ships moor safely.", "A protected port along the water", ("A dry sandy desert ridge", "A high snowy mountain pass", "A quiet forest clearing")),
        "timber": ("Wood prepared for building and carpentry.", "Cut lumber used in construction", ("Liquid oil stored in jars", "Finely woven wool yarn", "Crushed limestone gravel")),
        "drifted": ("Moved slowly along carried by air or water.", "Floated gently across the breeze", ("Sank rapidly like heavy lead", "Bounced loudly down stone stairs", "Burned with bright orange sparks")),
        "drift": ("To move slowly along carried by air or water.", "Float gently across the breeze", ("Sink rapidly like heavy lead", "Bounce loudly down stone stairs", "Burn with bright orange sparks")),
        "forgotten": ("No longer remembered or kept in mind.", "Lost from memory over passing years", ("Written freshly in bold ink", "Guarded behind iron gates", "Spoken aloud every afternoon")),
        "forget": ("To fail to remember something.", "Lose track of a past memory", ("Record clearly on fresh paper", "Guard tightly behind locked doors", "Announce loudly to a crowd")),
        "trade": ("To exchange goods or services commercially.", "Swap or barter items with buyers", ("Hide objects beneath dry leaves", "Wash garments in cold rain", "Measure walls with chalk")),
    }
    fallback_idx = 0
    for sec in prepared["sections"]:
        for t in sec["targets"]:
            lem = t["lemma"]
            surf = t["context"]["surface_form"]
            if lem in word_bank:
                defn, ans, dists = word_bank[lem]
            else:
                fallback_idx += 1
                defn = f"Contextual sense #{fallback_idx} expressing a distinct literary concept."
                ans = f"Specific meaning #{fallback_idx} fitting this narrative detail"
                dists = (
                    f"Unrelated physical tool #{fallback_idx} made of iron",
                    f"Distant weather event #{fallback_idx} over mountains",
                    f"Formal legal fee #{fallback_idx} paid at noon",
                )
            pos_slot = (len(items) % 4) + 1
            labels = list(dists)
            labels.insert(pos_slot - 1, ans)
            items.append({
                "item_id": t["item_id"],
                "definition": defn,
                "prompt": f'What does "{surf}" mean in this sentence?',
                "options": [{"slot": s, "label": lbl} for s, lbl in enumerate(labels, 1)],
                "correct_slot": pos_slot,
                "explanation": f"Here the word expresses: {ans.lower()}.",
            })
    return {"items": items}


class TestGatesAndActualValidator(unittest.TestCase):
    def test_full_synthetic_bundle_passes_actual_node_validator_and_negative_fails(self) -> None:
        if not APP_ROOT.exists():
            self.skipTest(f"Read-only APP_ROOT not present at {APP_ROOT}")

        with tempfile.TemporaryDirectory(prefix="slp-a13-gates-") as td:
            priv = Path(td) / "private"
            _, _, _, reg = _write_synthetic_work(priv)
            prep_res = prepare_work(private_root=priv, work_id="SYNTH-A", registry=reg, prefer_spacy=True)
            prep = prep_res["prepared"]

            dreq = build_draft_request(prep)
            draft_resp = build_valid_draft_response_for_prepared(prep)
            mapped = validate_and_map_draft_response(prep, dreq["requested_item_ids"], draft_resp)

            bundle = assemble_candidate_bundle(
                prepared=prep,
                mapped_draft_items=mapped,
                synopsis="A short original workshop and harbor story created strictly for local pipeline testing.",
            )
            frozen = freeze_candidate_bytes(
                bundle=bundle,
                private_root=priv,
                candidate_id=prep["candidate_id"],
            )
            cand_path = frozen["candidate_path"]
            orig_sha = frozen["candidate_sha256"]

            # Positive: ACTUAL read-only Node app validator MUST PASS with exit 0 & unchanged app Git state
            receipt = run_actual_app_validator(
                candidate_path=cand_path,
                app_root=APP_ROOT,
                stage="structural_check",
                require_baseline=True,
                code_revision="test-a13",
            )
            self.assertEqual(receipt["outcome"], "pass")
            self.assertEqual(receipt["exit_code"], 0)
            self.assertTrue(receipt["app_state_unchanged"])
            self.assertEqual(receipt["candidate_sha256"], orig_sha)
            self.assertEqual(sha256_file(cand_path), orig_sha)

            # Negative 1: remove 1 distractor -> blocked locally AND fails actual Node validator
            broken = copy.deepcopy(bundle)
            ex0 = broken["sections"][0]["exercises"][0]
            rem = next(o for o in ex0["options"] if o["option_id"] != ex0["correct_option_id"])
            ex0["options"].remove(rem)
            broken_path = Path(td) / "three-options.v1.json"
            broken_path.write_bytes(canonical_json_bytes(broken))
            with self.assertRaises(PipelineError) as cm_loc:
                run_actual_app_validator(candidate_path=broken_path, app_root=APP_ROOT, require_baseline=True)
            self.assertEqual(cm_loc.exception.diagnostic_code, "local_structural_check_failed")
            with self.assertRaises(PipelineError) as cm:
                run_actual_app_validator(
                    candidate_path=broken_path, app_root=APP_ROOT, require_baseline=True, enforce_local_checks=False
                )
            self.assertEqual(cm.exception.hold_stage, "structural_hold")
            self.assertIn("exactly 4 options required", cm.exception.message)

            # Negative 2: A-15 combined exposure (explanation repeats sentence 2 of a 2-sentence paragraph)
            a15_bad = copy.deepcopy(bundle)
            p0 = a15_bad["sections"][0]["paragraphs"][0]
            sent2 = p0.split(". ", 1)[1]
            a15_bad["sections"][0]["exercises"][0]["explanation"] = f"The next line says: {sent2}"
            local_errs = check_local_bundle_structure(a15_bad)
            self.assertTrue(any("A-15" in e for e in local_errs), local_errs)
            a15_path = Path(td) / "a15-exposed.v1.json"
            a15_path.write_bytes(canonical_json_bytes(a15_bad))
            with self.assertRaises(PipelineError) as cm2:
                run_actual_app_validator(
                    candidate_path=a15_path, app_root=APP_ROOT, require_baseline=True, enforce_local_checks=False
                )
            self.assertEqual(cm2.exception.hold_stage, "structural_hold")
            self.assertEqual(cm2.exception.diagnostic_code, "app_validator_failed")

    def test_local_checks_catch_overlap_and_unique_blank_option(self) -> None:
        self.assertGreater(compute_definition_option_overlap("A portable glass lamp.", "A portable glass lamp"), 0.5)
        self.assertEqual(compute_definition_option_overlap("A portable glass lamp.", "   "), 1.0)

    def test_app_context_pin_deterministic(self) -> None:
        if not APP_ROOT.exists():
            self.skipTest(f"Read-only APP_ROOT not present at {APP_ROOT}")
        ctx1, sha1, snap1 = capture_verified_app_context(APP_ROOT, require_baseline=True)
        ctx2, sha2, snap2 = capture_verified_app_context(APP_ROOT, require_baseline=True)
        self.assertEqual(sha1, sha2)
        self.assertEqual(snap1, snap2)
        self.assertIn("content/stories/the-lamp-on-gull-island.v1.json", ctx1["story_sha256s"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
