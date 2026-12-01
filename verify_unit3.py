"""Run the actual app validator on temporary synthetic files and save a receipt."""

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from slp import write_bundle


BASELINE = "f5a4a34f06a70e886e0f337eb527a2ceb12ead07"
APP_FILES = (
    "tools/validate-content.mjs", "tools/lib/a15.mjs",
    "content/policies.v1.json", "content/stories/the-lamp-on-gull-island.v1.json",
    "package.json",
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def run(argv, cwd, env=None):
    process = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8")
    return {"argv": list(map(str, argv)), "cwd": str(cwd), "exit_code": process.returncode,
            "stdout": process.stdout, "stderr": process.stderr}


def git(app, *args):
    result = run(["git", "--no-optional-locks", "-c", f"safe.directory={app.as_posix()}", "-C", str(app), *args], app)
    if result["exit_code"]:
        raise RuntimeError(result["stderr"])
    return result["stdout"].strip()


def app_snapshot(app):
    # Include content of existing tracked edits without putting that content in the receipt.
    return {
        "head": git(app, "rev-parse", "HEAD"),
        "branch": git(app, "branch", "--show-current"),
        "status_sha256": sha256(git(app, "status", "--porcelain=v1", "--untracked-files=all").encode()),
        "tracked_diff_sha256": sha256(git(app, "diff", "--no-ext-diff", "HEAD", "--").encode()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-root", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, default=Path("docs/evidence/unit3/validation.json"))
    args = parser.parse_args()
    app = args.app_root.resolve()
    slp = Path(__file__).resolve().parent
    if Path(git(app, "rev-parse", "--show-toplevel")).resolve() != app:
        raise RuntimeError("App path must be the actual Git root")
    before = app_snapshot(app)
    if before["head"] != BASELINE:
        raise RuntimeError("App HEAD changed: compare with the documented fallback before testing")
    verified = []
    for path in APP_FILES:
        expected = git(app, "rev-parse", f"{BASELINE}:{path}")
        actual = git(app, "hash-object", "--", path)
        if expected != actual:
            raise RuntimeError(f"Unverified working file: {path}")
        verified.append({"path": path, "git_blob": actual,
                         "sha256": sha256((app / path).read_bytes())})
    # The validator enumerates repository story files even for one explicit candidate.
    committed_stories = git(app, "ls-tree", "-r", "--name-only", BASELINE, "content/stories").splitlines()
    working_stories = sorted(p.relative_to(app).as_posix() for p in (app / "content/stories").glob("*.json"))
    if sorted(p for p in committed_stories if p.endswith(".json")) != working_stories:
        raise RuntimeError("Repository story inventory differs from fallback")
    for path in working_stories:
        if git(app, "hash-object", "--", path) != git(app, "rev-parse", f"{BASELINE}:{path}"):
            raise RuntimeError(f"Repository story differs from fallback: {path}")
    env = os.environ.copy()
    env.pop("LLL_ROOT", None)  # Use the verified app's actual policy and story context.
    receipt = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "baseline": BASELINE, "slp_root": str(slp), "app_root": str(app),
        "slp_revision": git(slp, "rev-parse", "HEAD"),
        "slp_source_sha256": {p: sha256((slp / p).read_bytes()) for p in ("slp.py", "verify_unit3.py")},
        "app_before": before, "verified_app_files": verified,
        "node": run(["node", "--version"], app)["stdout"].strip(),
        "python": run([os.sys.executable, "--version"], slp)["stdout"].strip(),
        "validator_environment": "Inherited environment with LLL_ROOT removed; no env values captured",
        "tests": [],
    }
    with tempfile.TemporaryDirectory(prefix="litlanglearn-slp-unit3-") as directory:
        valid = Path(directory) / "synthetic.v1.json"
        second = Path(directory) / "repeat.v1.json"
        broken = Path(directory) / "three-options.v1.json"
        generation = run([os.sys.executable, str(slp / "slp.py"), "--app-root", str(app),
                          "--output", str(valid)], slp)
        if generation["exit_code"]:
            raise RuntimeError(generation["stderr"])
        receipt["generation"] = generation
        original = valid.read_bytes()
        receipt["deterministic_bytes"] = original == write_bundle(app, second)
        assert receipt["deterministic_bytes"], "Repeated generation changed bytes"
        receipt["bundle_sha256"] = sha256(original)
        doc = json.loads(original)
        bad = deepcopy(doc)
        exercise = bad["sections"][0]["exercises"][0]
        removed = next(o for o in exercise["options"] if o["option_id"] != exercise["correct_option_id"])
        exercise["options"].remove(removed)
        broken.write_bytes((json.dumps(bad, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        receipt["negative_mutation"] = "Remove exactly one distractor from sections[0].exercises[0].options; keep correct_option_id"
        expected = "exactly 4 options required"
        for name, candidate, code in (("positive", valid, 0), ("negative", broken, 1), ("positive_again", valid, 0)):
            result = run(["node", "tools/validate-content.mjs", str(candidate)], app, env)
            result["name"] = name
            receipt["tests"].append(result)
            print(f"{name}: exit {result['exit_code']}\n{result['stdout']}{result['stderr']}")
            result["expected_result"] = (
                result["exit_code"] == code and
                ("RESULT: PASS (1 story file(s))" in result["stdout"] if code == 0 else
                 expected in result["stdout"] and "RESULT: FAIL (1 error(s))" in result["stdout"]
                 and sum(line.startswith("ERROR ") for line in result["stdout"].splitlines()) == 1)
            )
        receipt["original_unchanged"] = valid.read_bytes() == original
    receipt["temporary_files_removed"] = not Path(directory).exists()
    receipt["app_after"] = app_snapshot(app)
    receipt["app_state_unchanged"] = before == receipt["app_after"]
    receipt["passed"] = (all(t["expected_result"] for t in receipt["tests"])
                         and receipt["original_unchanged"] and receipt["app_state_unchanged"])
    receipt["finished_utc"] = datetime.now(timezone.utc).isoformat()
    args.receipt.parent.mkdir(parents=True, exist_ok=True)
    args.receipt.write_bytes((json.dumps(receipt, indent=2) + "\n").encode("utf-8"))
    print(f"Receipt: {args.receipt}; passed={receipt['passed']}")
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
