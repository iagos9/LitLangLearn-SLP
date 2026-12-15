"""Unit 5 study helper. Run from the repository root with Python 3.14."""
from pathlib import Path
import argparse
import platform
import subprocess
import sys
import tempfile
import trace
import unittest

HERE = Path(__file__).resolve().parent
REPO = HERE
sys.path[:0] = [str(REPO / "tests"), str(REPO / "src")]
sys.dont_write_bytecode = True


def identify():
    def git(*args):
        return subprocess.check_output(["git", "-C", str(REPO), *args], text=True).strip()
    print("LitLangLearn-SLP   |   Python", platform.python_version())
    print("Branch:", git("branch", "--show-current"), "  |  Commit:", git("rev-parse", "--short", "HEAD"))
    if git("status", "--porcelain", "--", "src", "tests", "u5.py"):
        print("WARNING: local source or test changes. HEAD alone does not identify this run.")


def fixture():
    # Synthetic response adapted from the repository's test_model_io.py.
    from test_model_io import _make_mini_prepared_and_candidate
    prepared, _, ids = _make_mini_prepared_and_candidate()
    response = {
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
    return prepared, ids, response


def map_item(change):
    from slp_pipeline.draft import validate_and_map_draft_response
    prepared, ids, response = fixture()
    item = response["items"][0]
    change(item, item["options"])
    mapped = validate_and_map_draft_response(prepared, ids, response)
    return mapped[ids[0]]["exercise"]


def unchanged(item, choices):
    pass


def duplicate(item, choices):
    choices[1]["label"] = " A HAND-HELD LAMP "


def similar(item, choices):
    choices[1]["label"] = "A portable lamp"


class TestLantern(unittest.TestCase):
    def test_valid_mapping(self):
        exercise = map_item(unchanged)
        options = exercise["options"]
        self.assertEqual(len(options), 4)
        self.assertEqual(exercise["correct_option_id"], options[0]["option_id"])

    def test_normalized_duplicate(self):
        from slp_pipeline.canonical import PipelineError
        with self.assertRaises(PipelineError) as caught:
            map_item(duplicate)
        self.assertEqual(caught.exception.diagnostic_code, "duplicate_option_label")

    def check_rejection(self, change, expected):
        from slp_pipeline.canonical import PipelineError
        with self.assertRaises(PipelineError) as caught:
            map_item(change)
        self.assertEqual(caught.exception.diagnostic_code, expected)

    def test_three_choices(self):
        self.check_rejection(lambda row, opts: opts.pop(), "invalid_option_count")

    def test_five_choices(self):
        self.check_rejection(lambda row, opts: opts.append({"slot":5, "label":"A stone"}),
                             "invalid_option_count")

    def test_blank_label(self):
        self.check_rejection(lambda row, opts: opts[1].update(label=" "), "blank_option_label")

    def test_bad_answer_key(self):
        self.check_rejection(lambda row, opts: row.update(correct_slot=5), "invalid_correct_slot")

    def test_boolean_slot(self):
        self.check_rejection(lambda row, opts: opts[1].update(slot=True), "invalid_option_slot")

    def test_duplicate_slot(self):
        self.check_rejection(lambda row, opts: opts[1].update(slot=1), "duplicate_option_slot")

    def test_semantically_similar_labels(self):
        self.assertEqual(len(map_item(similar)["options"]), 4)


def demonstrate():
    from slp_pipeline.canonical import PipelineError
    print("draft.py  /  validate_and_map_draft_response")
    print('Synthetic item: What does "lantern" mean in this passage?')
    for label, change in [("Original", unchanged), ("Remove last", lambda i, o: o.pop()),
                          ("Repeat label", duplicate), ("Blank label", lambda i,o: o[1].update(label=" ")),
                          ("Similar meaning", similar)]:
        print("\n" + label)
        def display(item, choices):
            change(item, choices)
            print(" ", [x["label"] for x in choices])
        try:
            exercise = map_item(display)
            key = next(x["label"] for x in exercise["options"]
                       if x["option_id"] == exercise["correct_option_id"])
            print("  MAPPED", len(exercise["options"]), "choices  |  Key:", key)
        except PipelineError as err:
            print("  REJECTED  |", err.diagnostic_code)


class BriefResult(unittest.TextTestResult):
    def getDescription(self, test):
        return test._testMethodName


class TestOptionShape(unittest.TestCase):
    def test_non_object_option(self):
        from slp_pipeline.canonical import PipelineError
        with self.assertRaises(PipelineError) as caught:
            map_item(lambda row, opts: opts.__setitem__(1, "A dock rope"))
        self.assertEqual(caught.exception.diagnostic_code, "malformed_option")

    def test_missing_label_field(self):
        from slp_pipeline.canonical import PipelineError
        with self.assertRaises(PipelineError) as caught:
            map_item(lambda row, opts: opts[1].pop("label"))
        self.assertEqual(caught.exception.diagnostic_code, "unexpected_option_keys")


def run_tests(verbose, extended):
    from test_model_io import TestModelIOAndBudget
    suites = [unittest.defaultTestLoader.loadTestsFromTestCase(cls)
              for cls in (TestLantern, TestModelIOAndBudget)]
    print("Study helper (u5.py):", suites[0].countTestCases(),
          "| Repository (test_model_io.py):", suites[1].countTestCases(), flush=True)
    if extended:
        suites.append(unittest.defaultTestLoader.loadTestsFromTestCase(TestOptionShape))
        print("Additional helper tests: non-object option and missing label field")
    runner = unittest.TextTestRunner(stream=sys.stdout, verbosity=2 if verbose else 1,
                                     resultclass=BriefResult)
    return runner.run(unittest.TestSuite(suites))


def measure(extended):
    tracer = trace.Trace(count=True, trace=False)
    result = tracer.runfunc(run_tests, False, extended)
    if not result.wasSuccessful():
        return result
    print("\nPython trace   |   Selected module line coverage")
    print("Module              Hit   Miss  Lines   Coverage")
    root = REPO / "src" / "slp_pipeline"
    counts = tracer.results().counts
    with tempfile.TemporaryDirectory() as folder:
        for module in ("draft.py", "check.py", "model_io.py", "ledger.py"):
            target = root / module
            subset = {k:v for k,v in counts.items() if Path(k[0]) == target}
            if not subset:
                raise RuntimeError(f"No trace for {target}")
            dest = Path(folder) / module
            trace.CoverageResults(counts=subset).write_results(coverdir=str(dest))
            rows = next(dest.glob("*.cover")).read_text(encoding="utf-8").splitlines()
            hit = sum(line[:5].strip().isdigit() for line in rows if line[5:6] == ":")
            missing = [n for n,line in enumerate(rows,1) if line.startswith(">>>>>>")]
            total = hit + len(missing)
            if not hit or len(rows) != len(target.read_text(encoding="utf-8").splitlines()):
                raise RuntimeError("Unexpected Python trace output format")
            print(f"{module:18} {hit:4} {len(missing):6} {total:6} {hit/total:9.1%}")
            if module == "draft.py":
                gaps = [n for n in missing if 198 <= n <= 238]
    print("Unreached draft.py lines in 198-238:", gaps)
    print("Scope: selected tests and files only. No branch measurement.")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("demo", "tests", "coverage"))
    parser.add_argument("--extended", action="store_true")
    args = parser.parse_args()
    identify()
    if args.mode == "demo":
        demonstrate()
    else:
        outcome = measure(args.extended) if args.mode == "coverage" else run_tests(True, args.extended)
        sys.exit(0 if outcome.wasSuccessful() else 1)
