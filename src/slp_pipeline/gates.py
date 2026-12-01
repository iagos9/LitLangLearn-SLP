"""Read-only app context pinning and actual Node validator gate (FR-05, FR-09 / NFR-02, NFR-05).

Verifies the read-only LitLangLearn app checkout (revision, validator tools, policy file,
and complete content/stories/*.json inventory), invokes `node tools/validate-content.mjs`
with LLL_ROOT unset, verifies zero Git state mutation on the app checkout, and returns
structured validator receipts bound to exact raw candidate_sha256 and app_context_sha256.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from .bundle import check_local_bundle_structure, load_verified_policy_code
from .canonical import (
    PipelineError,
    canonical_sha256,
    load_strict_json_or_hold,
    sha256_bytes,
    sha256_file,
    utc_now_iso,
)
from .constants import APP_BASELINE_FALLBACK, APP_VERIFY_FILES, DEFAULT_POLICY_CODE


def _run(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> dict[str, Any]:
    proc = subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return {
        "argv": argv,
        "cwd": str(cwd),
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _git_readonly(app_root: Path, *args: str) -> str:
    res = _run(
        ["git", "--no-optional-locks", "-c", f"safe.directory={app_root.resolve().as_posix()}", "-C", str(app_root), *args],
        app_root,
    )
    if res["exit_code"] != 0:
        raise PipelineError("structural_hold", "app_git_check_failed", f"Git inspection failed on app_root: {res['stderr'].strip()}")
    return res["stdout"].strip()


def capture_app_git_snapshot(app_root: Path) -> dict[str, str]:
    """Capture read-only app Git state without leaking uncommitted diffs."""
    return {
        "head": _git_readonly(app_root, "rev-parse", "HEAD"),
        "branch": _git_readonly(app_root, "branch", "--show-current"),
        "status_sha256": sha256_bytes(
            _git_readonly(app_root, "status", "--porcelain=v1", "--untracked-files=all").encode("utf-8")
        ),
        "tracked_diff_sha256": sha256_bytes(
            _git_readonly(app_root, "diff", "--no-ext-diff", "HEAD", "--").encode("utf-8")
        ),
    }


def capture_verified_app_context(
    app_root: Path,
    *,
    policy_code: str = DEFAULT_POLICY_CODE,
    require_baseline: bool = True,
    expected_revision: str = APP_BASELINE_FALLBACK,
) -> tuple[dict[str, Any], str, dict[str, str]]:
    """Pin read-only app revision, tools, policy, and complete story inventory into slp.app_context.v1."""
    app = app_root.resolve()
    if not app.exists():
        raise PipelineError("structural_hold", "missing_app_root", f"App root does not exist: {app}")
    toplevel = Path(_git_readonly(app, "rev-parse", "--show-toplevel")).resolve()
    if toplevel != app:
        raise PipelineError("structural_hold", "invalid_app_git_root", f"App path is not Git root: {app}")

    snap = capture_app_git_snapshot(app)
    if require_baseline and snap["head"] != expected_revision:
        raise PipelineError(
            "structural_hold",
            "app_revision_mismatch",
            f"App HEAD {snap['head']} differs from verified fallback {expected_revision}",
        )

    # Verify required app tool/policy/package files match committed revision when require_baseline=True
    tools_sha256s: dict[str, str] = {}
    for rel in APP_VERIFY_FILES:
        fpath = app / rel
        if not fpath.exists():
            raise PipelineError("structural_hold", "missing_app_file", f"Missing required app file: {rel}")
        if require_baseline:
            expected_blob = _git_readonly(app, "rev-parse", f"{expected_revision}:{rel}")
            actual_blob = _git_readonly(app, "hash-object", "--", rel)
            if expected_blob != actual_blob:
                raise PipelineError("structural_hold", "unverified_app_file", f"App file differs from pinned revision: {rel}")
        tools_sha256s[rel] = sha256_file(fpath)

    # Complete validator story inventory (validator scans ALL content/stories/*.json for A-15 earlier versions!)
    stories_dir = app / "content" / "stories"
    if not stories_dir.exists():
        raise PipelineError("structural_hold", "missing_app_stories_dir", "Missing content/stories directory in app")
    working_stories = sorted(p.relative_to(app).as_posix() for p in stories_dir.glob("*.json"))
    if require_baseline:
        committed = sorted(
            p for p in _git_readonly(app, "ls-tree", "-r", "--name-only", expected_revision, "content/stories").splitlines()
            if p.endswith(".json")
        )
        if committed != working_stories:
            raise PipelineError("structural_hold", "app_story_inventory_drift", "App story inventory differs from baseline")

    story_sha256s: dict[str, str] = {}
    for rel in working_stories:
        if require_baseline:
            if _git_readonly(app, "hash-object", "--", rel) != _git_readonly(app, "rev-parse", f"{expected_revision}:{rel}"):
                raise PipelineError("structural_hold", "app_story_modified", f"App story modified from baseline: {rel}")
        story_sha256s[rel] = sha256_file(app / rel)

    # Verify configured policy_code resolves uniquely
    load_verified_policy_code(app, policy_code=policy_code)

    ctx = {
        "format": "slp.app_context.v1",
        "app_revision": snap["head"],
        "policy_code": policy_code,
        "policy_sha256": tools_sha256s["content/policies.v1.json"],
        "tools_sha256s": tools_sha256s,
        "story_sha256s": story_sha256s,
    }
    return ctx, canonical_sha256(ctx), snap


def run_actual_app_validator(
    *,
    candidate_path: Path,
    app_root: Path,
    stage: str = "structural_check",
    policy_code: str = DEFAULT_POLICY_CODE,
    require_baseline: bool = True,
    code_revision: str = "local-dev",
    candidate_id: str | None = None,
    decision_sha256: str | None = None,
    mode: str = "local",
    enforce_local_checks: bool = True,
) -> dict[str, Any]:
    """Run local baseline-gap checks + actual `node tools/validate-content.mjs <candidate_path>` with LLL_ROOT unset."""
    started_utc = utc_now_iso()
    hold = "validation_hold" if stage == "final_validate" else "structural_hold"
    cand_p = candidate_path.resolve()

    cand_obj, cand_sha, _ = load_strict_json_or_hold(
        cand_p,
        hold_stage=hold,
        missing_code="missing_candidate_file",
        malformed_code="malformed_candidate_json",
        label="candidate bundle",
    )
    if enforce_local_checks:
        local_errors = check_local_bundle_structure(cand_obj, expected_policy_code=policy_code)
        if local_errors:
            raise PipelineError(hold, "local_structural_check_failed", "; ".join(local_errors))

    try:
        app_ctx, app_ctx_sha, before_snap = capture_verified_app_context(
            app_root, policy_code=policy_code, require_baseline=require_baseline
        )
    except PipelineError as exc:
        raise PipelineError(hold, exc.diagnostic_code, exc.message) from exc

    env = os.environ.copy()
    env.pop("LLL_ROOT", None)  # Mandatory: use verified app's actual policy & story inventory

    cmd = ["node", "tools/validate-content.mjs", str(cand_p)]
    res = _run(cmd, app_root.resolve(), env=env)
    after_snap = capture_app_git_snapshot(app_root.resolve())
    app_unchanged = before_snap == after_snap
    if not app_unchanged:
        raise PipelineError("validation_hold", "app_state_mutated", "Read-only app Git state changed during validation!")

    passed = (
        res["exit_code"] == 0
        and "RESULT: PASS (1 story file(s))" in res["stdout"]
        and app_unchanged
    )
    finished_utc = utc_now_iso()

    receipt: dict[str, Any] = {
        "format": "slp.stage_receipt.v1",
        "stage": stage,
        "outcome": "pass" if passed else "fail",
        "mode": mode,
        "code_revision": code_revision,
        "started_utc": started_utc,
        "finished_utc": finished_utc,
        "candidate_sha256": cand_sha,
        "app_context_sha256": app_ctx_sha,
        "app_context": app_ctx,
        "app_state_unchanged": app_unchanged,
        "input_sha256s": {
            "candidate_sha256": cand_sha,
            "app_context_sha256": app_ctx_sha,
        },
        "output_sha256s": {},
        "settings_sha256": canonical_sha256({"policy_code": policy_code, "require_baseline": require_baseline}),
        "command": cmd,
        "exit_code": res["exit_code"],
        "stdout": res["stdout"],
        "stderr": res["stderr"],
        "diagnostic_code": "validator_pass" if passed else "validator_fail",
    }
    if candidate_id is not None:
        receipt["candidate_id"] = candidate_id
    if decision_sha256 is not None:
        receipt["decision_sha256"] = decision_sha256
        receipt["input_sha256s"]["decision_sha256"] = decision_sha256

    if not passed:
        diag = (res["stdout"] + "\n" + res["stderr"]).strip()
        raise PipelineError(hold, "app_validator_failed", f"Actual app validator failed (exit {res['exit_code']}): {diag[:400]}")

    return receipt
