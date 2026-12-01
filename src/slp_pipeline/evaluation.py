"""Sanitized pilot evaluation metrics and privacy-marker scanner (FR-11 / NFR-05, NFR-07, NFR-08)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .canonical import load_strict_json_file, utc_now_iso
from .ledger import BudgetLedger
from .model_io import scan_forbidden_markers


def scan_paths_for_private_markers(
    paths: list[Path],
    forbidden_markers: list[str] | set[str],
) -> list[str]:
    """Scan UTF-8 files (JSON or text) for synthetic rater/private marker leakage."""
    hits: list[str] = []
    markers = [m for m in forbidden_markers if m]
    for p in paths:
        if not p.exists() or p.is_dir():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for m in markers:
            if m in text:
                hits.append(f"{p.as_posix()}:{m}")
    return hits


def aggregate_pilot_metrics(
    *,
    private_root: Path,
    review_durations_minutes: dict[str, float | None] | None = None,
    forbidden_markers: list[str] | set[str] | None = None,
    work_filter: str | None = None,
) -> dict[str, Any]:
    """Produce sanitized per-work outcome, cost, retry, and review-time aggregates (unknowns visible)."""
    budget_path = private_root / "budget-ledger.json"
    budget_summary = BudgetLedger(budget_path).summarize() if budget_path.exists() else {
        "aggregate_cap_usd": "1.00",
        "known_charges_usd": "0",
        "unresolved_reservations_usd": "0",
        "total_exposure_usd": "0",
        "remaining_headroom_usd": "1.00",
        "total_actual_usd": "0",
        "total_calls": 0,
        "by_candidate": {},
    }

    runs_dir = private_root / "runs"
    works: dict[str, dict[str, Any]] = {}
    if runs_dir.exists():
        for run_path in sorted(runs_dir.iterdir()):
            if not run_path.is_dir():
                continue
            cid = run_path.name
            prep_path = run_path / "prepared.json"
            work_id = None
            work_key = None
            prepared_sha = None
            if prep_path.exists():
                prep_obj, prepared_sha, _ = load_strict_json_file(prep_path)
                work_id = prep_obj.get("work_id")
                work_key = prep_obj.get("work_key")
            if work_filter is not None and work_filter not in (cid, work_id, work_key):
                continue
            receipts_dir = run_path / "receipts"
            stages: dict[str, str] = {}
            if receipts_dir.exists():
                loaded_receipts: list[tuple[str, str, str, str, str]] = []
                for rf in receipts_dir.glob("*.receipt.json"):
                    obj, _, _ = load_strict_json_file(rf)
                    if not isinstance(obj, dict):
                        continue
                    stage_name = str(obj.get("stage", rf.stem))
                    outcome = str(obj.get("outcome", "unknown"))
                    ts_fin = str(obj.get("finished_utc") or obj.get("staged_utc") or "")
                    ts_start = str(obj.get("started_utc") or "")
                    loaded_receipts.append((ts_fin, ts_start, rf.name, stage_name, outcome))
                # Sort chronologically so an older pass can never overwrite a newer fail (A15-11)
                loaded_receipts.sort(key=lambda item: (item[0], item[1], item[2]))
                for _, _, _, stage_name, outcome in loaded_receipts:
                    stages[stage_name] = outcome
            dur = (review_durations_minutes or {}).get(cid)
            works[cid] = {
                "candidate_id": cid,
                "work_id": work_id,
                "work_key": work_key,
                "prepared_sha256": prepared_sha,
                "stages": stages,
                "active_review_minutes": dur if dur is not None else "unknown",
                "budget": budget_summary["by_candidate"].get(cid, {"calls": 0, "total_actual_usd": "0"}),
            }

    out = {
        "format": "slp.evaluation_summary.v1",
        "generated_utc": utc_now_iso(),
        "volunteer_ratings_collected": 0,
        "budget_summary": budget_summary,
        "works": works,
    }
    if forbidden_markers:
        hits = scan_forbidden_markers(out, forbidden_markers)
        if hits:
            raise ValueError(f"Private/rater marker leaked into sanitized evaluation summary: {hits}")
    return out
