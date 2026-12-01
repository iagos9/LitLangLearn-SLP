"""Unit 3: deterministic, original synthetic content; Python standard library only."""

import argparse
import json
from pathlib import Path
from uuid import UUID, uuid5


# Persistent namespace and semantic keys: changing prose must not silently mint IDs.
# This is a version-1 test fixture, not an editor for published story versions.
NAMESPACE = UUID("af3c7554-5d8c-4a41-b17e-0e4c1667e860")
POLICY_CODE = "mastery-v1"

# lemma, POS, definition, original context sentence, paraphrased answer, distractors
SCENES = (
    ("The seed table", (
        ("basket", "noun", "A container woven from thin strips.",
         "Neri put a basket beside the seed table.", "A holder made of interlaced material",
         ("A mark showing distance", "A tool for heating metal", "A sheet used for writing")),
        ("sort", "verb", "To arrange things into groups by type.",
         "Bo helped sort the seeds by size.", "Separate objects into matching sets",
         ("Hide objects under soil", "Measure how heavy objects are", "Throw objects into water")),
        ("smooth", "adjective", "Having an even surface without rough areas.",
         "Neri chose a smooth stone for the sign.", "Level and easy to slide a hand across",
         ("Full of sharp ridges", "Too heavy to carry", "Bright enough to light a room")),
        ("gently", "adverb", "In a soft and careful manner.",
         "Bo gently brushed dust from the tray.", "With light movements that avoid damage",
         ("With great speed and force", "Without looking at the task", "At exactly the same hour")),
        ("borrow", "verb", "To take something temporarily with permission.",
         "Neri went to borrow a pencil from Bo.", "Use another person's item and later return it",
         ("Give an item away forever", "Make a new item from wood", "Trade an item for money")),
    )),
    ("A place for planting", (
        ("shelter", "noun", "A place that protects against bad weather.",
         "Bo found shelter under the garden roof.", "Somewhere to stay dry during a storm",
         ("A route across a deep river", "An instrument for counting seeds", "A message asking for help")),
        ("narrow", "adjective", "Measuring only a small distance from side to side.",
         "Neri followed a narrow path between the beds.", "Having little room across its width",
         ("Stretching far into the sky", "Covered entirely by ice", "Curving back toward its start")),
        ("notice", "verb", "To become aware of something through observation.",
         "Bo stopped to notice a shoot near his shoe.", "Spot a detail that draws attention",
         ("Remove a plant by its roots", "Write a request for supplies", "Forget a familiar face")),
        ("steady", "adjective", "Firmly held without shaking or moving.",
         "Neri kept a steady hand on the watering can.", "Stable instead of trembling",
         ("Unable to hold any water", "Extremely cold to touch", "Changing color every minute")),
        ("share", "verb", "To let others use or have part of something.",
         "Bo offered to share his packet of seeds.", "Divide a supply so another person receives some",
         ("Keep a supply for oneself alone", "Lose a supply by accident", "Count a supply without touching it")),
    )),
)


def stable_id(key):
    return str(uuid5(NAMESPACE, key))


def build_bundle(app_root):
    """Read only policy metadata; never ingest app story prose or grading values."""
    policies = json.loads((app_root / "content/policies.v1.json").read_text(encoding="utf-8"))
    matches = [p for p in policies["policies"] if p["code"] == POLICY_CODE]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one actual app policy {POLICY_CODE}")
    sections = []
    for position, (title, rows) in enumerate(SCENES, 1):
        key = f"section/{position}"
        section = {
            "section_key": stable_id(key),
            "section_version_id": stable_id(f"{key}/v1"),
            "position": position, "title": title,
            "paragraphs": [], "vocabulary": [], "exercises": [],
        }
        for lemma, pos, definition, sentence, answer, distractors in rows:
            item_key = f"{key}/{lemma}"
            before, surface, after = sentence.partition(lemma)
            if not surface:
                raise ValueError(f"Missing surface form: {lemma}")
            # The second sentence stays reader-only, so contexts do not expose a paragraph.
            section["paragraphs"].append(
                sentence + " Beyond the fence, violet ribbons fluttered above a row of copper bells."
            )
            sense_id = stable_id(f"{item_key}/sense/v1")
            section["vocabulary"].append({
                "sense_id": sense_id, "lemma": lemma, "part_of_speech": pos,
                "definition": definition, "role": "core",
                "context": {"before": before, "surface_form": surface, "after": after},
            })
            # Vary the answer position deterministically; never remove it in the negative test.
            labels = list(distractors)
            labels.insert((position + len(section["exercises"])) % 4, answer)
            options = [
                {"option_id": stable_id(f"{item_key}/option/{n}/v1"), "label": label}
                for n, label in enumerate(labels, 1)
            ]
            section["exercises"].append({
                "exercise_id": stable_id(f"{item_key}/exercise/v1"),
                "sense_id": sense_id, "kind": "mc_meaning_in_context",
                "prompt": f'What does "{surface}" mean in this scene?',
                "options": options,
                "correct_option_id": next(o["option_id"] for o in options if o["label"] == answer),
                "explanation": f"Here the intended meaning is: {answer.lower()}.",
            })
        sections.append(section)
    return {
        "format": "litlanglearn.content.v1",
        "note": "Original synthetic Unit 3 fixture; no sourced app story or answer values.",
        "story": {
            "story_id": stable_id("story"), "slug": "neri-and-bo-seed-table",
            "target_language": "en", "cefr_level": "B1", "access_tier": "open",
        },
        "version": {
            "story_version_id": stable_id("story/v1"), "version_no": 1,
            "policy_code": matches[0]["code"], "title": "Neri and Bo Prepare a Garden",
            "synopsis": "Two neighbors prepare seeds and choose a growing space together.",
        },
        "sections": sections,
    }


def write_bundle(app_root, output):
    data = (json.dumps(build_bundle(app_root), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    output.write_bytes(data)
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    write_bundle(args.app_root.resolve(), args.output.resolve())
    print(f"Wrote synthetic bundle: {args.output}")
