"""Exact Decimal budget reservations, candidate-wide retry slots, and transactional stage ledger.

Implements NFR-06, NFR-08, FR-10, FR-11, docs/design/hybrid-contracts.md §5, and C01-F01:
- Aggregate US$1.00 ceiling across all pilot calls (trial, initial wave, repairs, failures).
- Exclusive cross-instance & cross-process locked transactions (in-process lock + OS file
  lock on `<ledger_path>.lock`) wrapping reload -> validate -> mutate -> atomic fsync+replace.
  Fails closed on lock contention, corrupted ledger, cap tampering, or write failure; no
  provider call may proceed without a durable persisted reservation.
- Reserve worst-case Decimal charge BEFORE submission; hold on unknown/missing bound.
- Failed/timed-out/unreconciled calls retain upper-bound reservation exposure and mark
  total_actual_usd='unknown' (never coerced to 0).
- Initial wave: <=2 disjoint section batches per (candidate_id, role), max 1 initial
  attempt per item_id (prevents renaming a repair as a second initial batch).
- Repair slot: at most 1 repair request total per (candidate_id, role); partial-item
  repair consumes that entire repair slot; failed calls count.
- Cache hits for unchanged successful items do not consume calls or reservations.
"""

from __future__ import annotations

import copy
import errno
import os
import threading
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path
from typing import Any, Iterator

from .canonical import (
    PipelineError,
    is_reparse_or_symlink,
    load_strict_json_file,
    utc_now_iso,
    write_canonical_json_atomic,
)
from .constants import (
    AGGREGATE_CAP_USD,
    MAX_INITIAL_BATCHES_PER_ROLE_CANDIDATE,
    MAX_REPAIR_REQUESTS_PER_ROLE_CANDIDATE,
    MAX_TOTAL_REQUESTS_PER_ROLE_CANDIDATE,
    TARGET_COST_PER_STORY_USD,
)

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover - POSIX branch
    import fcntl


_LOCAL_LOCKS_GUARD = threading.Lock()
_LOCAL_LOCKS: dict[str, threading.Lock] = {}


def _get_process_local_lock(lock_path: Path) -> threading.Lock:
    key = os.path.normcase(str(lock_path.resolve()))
    with _LOCAL_LOCKS_GUARD:
        lock = _LOCAL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_LOCKS[key] = lock
        return lock


@contextmanager
def _exclusive_ledger_lock(ledger_path: Path, *, timeout_seconds: float = 5.0) -> Iterator[None]:
    """Acquire both an in-process thread lock and an OS-level cross-process exclusive file lock."""
    if timeout_seconds < 0:
        raise PipelineError("cost_hold", "invalid_lock_timeout", "lock_timeout_seconds must be >= 0")

    lock_path = ledger_path.parent / f"{ledger_path.name}.lock"
    if is_reparse_or_symlink(ledger_path.parent) or is_reparse_or_symlink(ledger_path) or is_reparse_or_symlink(lock_path):
        raise PipelineError("cost_hold", "ledger_lock_failed", f"Symlink or junction rejected for ledger path: {ledger_path}")

    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PipelineError("cost_hold", "ledger_lock_failed", f"Cannot create ledger directory: {exc}") from exc

    deadline = time.monotonic() + float(timeout_seconds)
    local_lock = _get_process_local_lock(lock_path)

    # 1. Acquire process-local lock with bounded timeout (serializes same-process instances/threads)
    remaining = max(0.0, deadline - time.monotonic())
    if not local_lock.acquire(timeout=remaining if timeout_seconds > 0 else 0.0):
        raise PipelineError(
            "cost_hold",
            "ledger_lock_contention",
            f"Timed out waiting for in-process lock on {lock_path}",
        )

    fd: int | None = None
    os_locked = False
    try:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise PipelineError("cost_hold", "ledger_lock_failed", f"Cannot open ledger lock file {lock_path}: {exc}") from exc

        # 2. Acquire OS-level cross-process exclusive byte-range / flock lock with bounded retries
        sleep_s = 0.005
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - POSIX branch
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os_locked = True
                break
            except OSError as exc:
                contention_errnos = {errno.EACCES, errno.EAGAIN, errno.EDEADLK, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}
                win_err = getattr(exc, "winerror", None)
                is_contention = exc.errno in contention_errnos or win_err in (32, 33, 5)
                if not is_contention:
                    raise PipelineError("cost_hold", "ledger_lock_failed", f"OS lock error on {lock_path}: {exc}") from exc
                now = time.monotonic()
                if now >= deadline:
                    raise PipelineError(
                        "cost_hold",
                        "ledger_lock_contention",
                        f"Timed out after {timeout_seconds}s acquiring exclusive lock on {lock_path}",
                    ) from exc
                time.sleep(min(sleep_s, max(0.001, deadline - now)))
                sleep_s = min(0.025, sleep_s * 1.5)

        yield
    finally:
        if fd is not None:
            if os_locked:
                try:
                    if os.name == "nt":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:  # pragma: no cover - POSIX branch
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        local_lock.release()


def _parse_decimal(value: Decimal | str | int | None, field_name: str) -> Decimal:
    if value is None or isinstance(value, bool) or isinstance(value, float):
        raise PipelineError(
            "cost_hold",
            f"invalid_{field_name}",
            f"{field_name} must be an exact Decimal/str/int (never float or None), got {type(value).__name__}",
        )
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PipelineError("cost_hold", f"invalid_{field_name}", f"Unparseable Decimal for {field_name}: {value!r}") from exc
    if not dec.is_finite() or dec < Decimal("0"):
        raise PipelineError("cost_hold", f"invalid_{field_name}", f"{field_name} must be finite and >= 0, got {dec}")
    return dec


class BudgetLedger:
    """Transactional persistent Decimal budget and retry ledger serialized across instances & processes."""

    def __init__(
        self,
        ledger_path: Path,
        cap_usd: Decimal = AGGREGATE_CAP_USD,
        *,
        lock_timeout_seconds: float = 5.0,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        configured = _parse_decimal(cap_usd, "cap_usd")
        if configured > AGGREGATE_CAP_USD:
            raise PipelineError("cost_hold", "ledger_cap_exceeds_limit", f"cap_usd ${configured} exceeds ${AGGREGATE_CAP_USD}")
        self._configured_cap_usd = configured
        self.cap_usd = configured
        self.revision: int = 0
        self.entries: list[dict[str, Any]] = []
        with _exclusive_ledger_lock(self.ledger_path, timeout_seconds=self.lock_timeout_seconds):
            self._load_from_disk_unlocked()

    def _load_from_disk_unlocked(self) -> None:
        """Reload authoritative ledger state from disk while holding the exclusive lock."""
        if not self.ledger_path.exists():
            self.cap_usd = self._configured_cap_usd
            self.revision = 0
            self.entries = []
            return
        if self.ledger_path.is_dir():
            raise PipelineError("cost_hold", "invalid_ledger_format", f"Ledger path is a directory: {self.ledger_path}")
        try:
            data, _, _ = load_strict_json_file(self.ledger_path)
        except Exception as exc:
            raise PipelineError("cost_hold", "corrupted_budget_ledger", f"Failed to parse budget ledger {self.ledger_path}: {exc}") from exc

        if not isinstance(data, dict) or data.get("format") != "slp.budget_ledger.v1":
            raise PipelineError("cost_hold", "invalid_ledger_format", "Invalid budget ledger format")
        disk_cap = _parse_decimal(data.get("aggregate_cap_usd"), "aggregate_cap_usd")
        if disk_cap > self._configured_cap_usd or disk_cap > AGGREGATE_CAP_USD:
            raise PipelineError(
                "cost_hold",
                "ledger_cap_exceeds_limit",
                f"On-disk aggregate_cap_usd ${disk_cap} exceeds enforced limit ${self._configured_cap_usd}",
            )
        raw_entries = data.get("entries", [])
        if not isinstance(raw_entries, list):
            raise PipelineError("cost_hold", "invalid_ledger_format", "Ledger 'entries' must be a list")

        seen_attempt_ids: set[str] = set()
        validated_entries: list[dict[str, Any]] = []
        for idx, row in enumerate(raw_entries):
            if not isinstance(row, dict):
                raise PipelineError("cost_hold", "invalid_ledger_format", f"Ledger entry {idx} must be an object")
            aid = row.get("attempt_id")
            if not isinstance(aid, str) or not aid.strip():
                raise PipelineError("cost_hold", "invalid_ledger_format", f"Ledger entry {idx} missing attempt_id")
            if aid in seen_attempt_ids:
                raise PipelineError("cost_hold", "corrupted_budget_ledger", f"Duplicate attempt_id {aid!r} in ledger")
            seen_attempt_ids.add(aid)
            validated_entries.append(copy.deepcopy(row))

        rev = data.get("revision", len(validated_entries))
        if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
            raise PipelineError("cost_hold", "invalid_ledger_format", f"Invalid ledger revision: {rev!r}")

        self.cap_usd = disk_cap
        self.revision = rev
        self.entries = validated_entries

    def _summarize_unlocked(self) -> dict[str, Any]:
        known = Decimal("0")
        unresolved = Decimal("0")
        has_unknown_actual = False
        by_candidate: dict[str, dict[str, Any]] = {}

        for e in self.entries:
            cid = e["candidate_id"]
            c_rec = by_candidate.setdefault(
                cid,
                {
                    "calls": 0,
                    "initial_calls": 0,
                    "repair_calls": 0,
                    "failed_calls": 0,
                    "known_charges_usd": Decimal("0"),
                    "unresolved_reservations_usd": Decimal("0"),
                    "has_unknown": False,
                },
            )
            c_rec["calls"] += 1
            if e["call_kind"] == "initial":
                c_rec["initial_calls"] += 1
            elif e["call_kind"] == "repair":
                c_rec["repair_calls"] += 1
            if e.get("outcome") in ("fail", "timeout"):
                c_rec["failed_calls"] += 1

            state = e.get("reservation_state")
            if state == "reconciled":
                amt = _parse_decimal(e["actual_charge_usd"], "actual_charge_usd")
                known += amt
                c_rec["known_charges_usd"] += amt
            elif state in ("reserved", "unresolved_retained"):
                bound = _parse_decimal(e["estimated_upper_bound_usd"], "estimated_upper_bound_usd")
                unresolved += bound
                c_rec["unresolved_reservations_usd"] += bound
                # Incomplete/unreconciled reservations MUST mark total_actual_usd as "unknown", never 0 (NFR-06 / C00 §5)
                has_unknown_actual = True
                c_rec["has_unknown"] = True
            else:
                raise PipelineError(
                    "cost_hold",
                    "invalid_reservation_state",
                    f"Unrecognized reservation_state {state!r} on attempt {e.get('attempt_id')!r}",
                )

        total_exposure = known + unresolved
        headroom = self.cap_usd - total_exposure
        per_cand_out = {
            cid: {
                "calls": v["calls"],
                "initial_calls": v["initial_calls"],
                "repair_calls": v["repair_calls"],
                "failed_calls": v["failed_calls"],
                "known_charges_usd": str(v["known_charges_usd"]),
                "unresolved_reservations_usd": str(v["unresolved_reservations_usd"]),
                "total_actual_usd": "unknown" if v["has_unknown"] else str(v["known_charges_usd"]),
            }
            for cid, v in sorted(by_candidate.items())
        }
        return {
            "aggregate_cap_usd": str(self.cap_usd),
            "known_charges_usd": str(known),
            "unresolved_reservations_usd": str(unresolved),
            "total_exposure_usd": str(total_exposure),
            "remaining_headroom_usd": str(headroom),
            "total_actual_usd": "unknown" if has_unknown_actual else str(known),
            "total_calls": len(self.entries),
            "revision": self.revision,
            "by_candidate": per_cand_out,
        }

    def _save_unlocked(self) -> str:
        payload = {
            "format": "slp.budget_ledger.v1",
            "revision": self.revision,
            "aggregate_cap_usd": str(self.cap_usd),
            "target_cost_per_story_usd": str(TARGET_COST_PER_STORY_USD),
            "entries": self.entries,
            "summary": self._summarize_unlocked(),
        }
        try:
            digest, _ = write_canonical_json_atomic(self.ledger_path, payload)
        except Exception as exc:
            raise PipelineError("cost_hold", "ledger_write_failed", f"Durable ledger commit failed: {exc}") from exc
        return digest

    def save(self) -> str:
        """Persist authoritative state; mutations must use reserve_call/reconcile_call.

        A stale object's cached entries must never roll back durable reservations.
        """
        with _exclusive_ledger_lock(self.ledger_path, timeout_seconds=self.lock_timeout_seconds):
            self._load_from_disk_unlocked()
            return self._save_unlocked()

    def _entry_by_id(self, attempt_id: str) -> dict[str, Any] | None:
        for e in self.entries:
            if e["attempt_id"] == attempt_id:
                return e
        return None

    def summarize(self) -> dict[str, Any]:
        """Reload authoritative disk state under lock and compute an up-to-date summary."""
        with _exclusive_ledger_lock(self.ledger_path, timeout_seconds=self.lock_timeout_seconds):
            self._load_from_disk_unlocked()
            return self._summarize_unlocked()

    def reserve_call(
        self,
        *,
        attempt_id: str,
        candidate_id: str,
        role: str,
        call_kind: str,
        item_ids: list[str],
        provider: str,
        model_id: str,
        estimated_upper_bound_usd: Decimal | str | None,
        is_trial: bool = False,
        settings_sha256: str = "",
        prompt_sha256: str = "",
    ) -> dict[str, Any]:
        """Atomically reload, validate retry/wave/cap bounds, and durably persist reservation under exclusive lock."""
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise PipelineError("cost_hold", "invalid_attempt_id", "attempt_id must be a nonblank string")
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise PipelineError("cost_hold", "invalid_candidate_id", "candidate_id must be a nonblank string")
        if call_kind not in ("initial", "repair"):
            raise PipelineError("cost_hold", "invalid_call_kind", f"call_kind must be 'initial' or 'repair', got {call_kind!r}")
        if role not in ("draft", "check"):
            raise PipelineError("cost_hold", "invalid_role", f"role must be 'draft' or 'check', got {role!r}")
        if not item_ids:
            raise PipelineError("cost_hold", "empty_item_ids", "Call reservation requires at least one item_id")
        if len(item_ids) != len(set(item_ids)):
            raise PipelineError("cost_hold", "duplicate_item_ids_in_call", "Duplicate item_ids in a single call request")
        if estimated_upper_bound_usd is None:
            raise PipelineError("cost_hold", "missing_cost_bound", "Worst-case cost bound is unavailable; holding call")
        proposed = _parse_decimal(estimated_upper_bound_usd, "estimated_upper_bound_usd")

        with _exclusive_ledger_lock(self.ledger_path, timeout_seconds=self.lock_timeout_seconds):
            # Always reload authoritative state inside lock (prevents stale-instance/cross-process races!)
            self._load_from_disk_unlocked()
            prev_entries = copy.deepcopy(self.entries)
            prev_rev = self.revision

            # Prevent duplicate attempt_id replay on resume or concurrent workers
            existing = self._entry_by_id(attempt_id)
            if existing is not None:
                raise PipelineError("cost_hold", "duplicate_attempt_id", f"Attempt {attempt_id!r} already exists in ledger")

            # Enforce initial-wave and candidate-wide repair bounds (hybrid-contracts.md §5)
            role_entries = [e for e in self.entries if e["candidate_id"] == candidate_id and e["role"] == role]
            initial_entries = [e for e in role_entries if e["call_kind"] == "initial"]
            repair_entries = [e for e in role_entries if e["call_kind"] == "repair"]

            if len(role_entries) >= MAX_TOTAL_REQUESTS_PER_ROLE_CANDIDATE:
                hold_stage = "draft_hold" if role == "draft" else "check_hold"
                raise PipelineError(
                    hold_stage,
                    "retry_limit_exhausted",
                    f"{role} for {candidate_id} reached max {MAX_TOTAL_REQUESTS_PER_ROLE_CANDIDATE} calls",
                )

            if call_kind == "initial":
                if len(initial_entries) >= MAX_INITIAL_BATCHES_PER_ROLE_CANDIDATE:
                    hold_stage = "draft_hold" if role == "draft" else "check_hold"
                    raise PipelineError(
                        hold_stage,
                        "initial_wave_batch_limit_exceeded",
                        f"{role} for {candidate_id} already used {len(initial_entries)} initial batches (max {MAX_INITIAL_BATCHES_PER_ROLE_CANDIDATE})",
                    )
                already_initial_items = {iid for e in initial_entries for iid in e.get("item_ids", [])}
                overlap = sorted(set(item_ids) & already_initial_items)
                if overlap:
                    hold_stage = "draft_hold" if role == "draft" else "check_hold"
                    raise PipelineError(
                        hold_stage,
                        "duplicate_initial_item_attempt",
                        f"Initial wave items must be disjoint; items already attempted initially: {overlap}",
                    )
            else:  # repair
                if len(repair_entries) >= MAX_REPAIR_REQUESTS_PER_ROLE_CANDIDATE:
                    hold_stage = "draft_hold" if role == "draft" else "check_hold"
                    raise PipelineError(
                        hold_stage,
                        "retry_limit_exhausted",
                        f"{role} for {candidate_id} already consumed its {MAX_REPAIR_REQUESTS_PER_ROLE_CANDIDATE} repair slot",
                    )

            # Enforce hard US$1.00 aggregate cap using exact Decimal against authoritative disk exposure
            summary = self._summarize_unlocked()
            current_exposure = Decimal(summary["total_exposure_usd"])
            projected = current_exposure + proposed
            if projected > self.cap_usd:
                raise PipelineError(
                    "cost_hold",
                    "aggregate_cap_exceeded",
                    f"Projected exposure ${projected} exceeds aggregate cap ${self.cap_usd} "
                    f"(known=${summary['known_charges_usd']}, unresolved=${summary['unresolved_reservations_usd']}, proposed=${proposed})",
                )

            entry = {
                "format": "slp.budget_entry.v1",
                "attempt_id": attempt_id,
                "attempt_number": len(role_entries) + 1,
                "candidate_id": candidate_id,
                "role": role,
                "call_kind": call_kind,
                "is_trial": bool(is_trial),
                "item_ids": list(item_ids),
                "provider": provider,
                "model_id": model_id,
                "settings_sha256": settings_sha256,
                "prompt_sha256": prompt_sha256,
                "estimated_upper_bound_usd": str(proposed),
                "reservation_state": "reserved",
                "outcome": "pending",
                "actual_charge_usd": None,
                "usage": None,
                "latency_ms": None,
                "diagnostic_code": None,
                "reserved_utc": utc_now_iso(),
                "reconciled_utc": None,
            }
            self.entries.append(entry)
            self.revision += 1
            try:
                self._save_unlocked()
            except Exception:
                self.entries = prev_entries
                self.revision = prev_rev
                raise
            return copy.deepcopy(entry)

    def reconcile_call(
        self,
        attempt_id: str,
        *,
        outcome: str,
        actual_charge_usd: Decimal | str | None,
        usage: dict[str, Any] | None = None,
        latency_ms: int | None = None,
        diagnostic_code: str | None = None,
    ) -> dict[str, Any]:
        """Atomically reload and reconcile an attempt; retain upper-bound exposure on unknown/timeout charges."""
        if outcome not in ("pass", "fail", "timeout"):
            raise PipelineError("cost_hold", "invalid_outcome", f"Invalid call outcome: {outcome!r}")
        parsed_actual: Decimal | None = None
        if actual_charge_usd is not None and actual_charge_usd != "unknown":
            parsed_actual = _parse_decimal(actual_charge_usd, "actual_charge_usd")

        with _exclusive_ledger_lock(self.ledger_path, timeout_seconds=self.lock_timeout_seconds):
            self._load_from_disk_unlocked()
            prev_entries = copy.deepcopy(self.entries)
            prev_rev = self.revision

            entry = self._entry_by_id(attempt_id)
            if entry is None:
                raise PipelineError("cost_hold", "unknown_attempt_id", f"No reservation found for {attempt_id!r}")
            if entry.get("reservation_state") == "reconciled":
                raise PipelineError(
                    "cost_hold",
                    "attempt_already_reconciled",
                    f"Attempt {attempt_id!r} is already reconciled and cannot be overwritten",
                )

            entry["outcome"] = outcome
            entry["usage"] = usage
            entry["latency_ms"] = latency_ms
            entry["diagnostic_code"] = diagnostic_code
            entry["reconciled_utc"] = utc_now_iso()

            if parsed_actual is None:
                entry["actual_charge_usd"] = "unknown"
                entry["reservation_state"] = "unresolved_retained"
            else:
                entry["actual_charge_usd"] = str(parsed_actual)
                entry["reservation_state"] = "reconciled"

            self.revision += 1
            try:
                self._save_unlocked()
            except Exception:
                self.entries = prev_entries
                self.revision = prev_rev
                raise
            return copy.deepcopy(entry)


def estimate_worst_case_usd(
    *,
    input_tokens: int,
    max_output_tokens: int,
    max_reasoning_tokens: int,
    input_rate_per_million_usd: Decimal | str,
    output_rate_per_million_usd: Decimal | str,
    fee_multiplier: Decimal | str = Decimal("1.00"),
) -> Decimal:
    """Compute conservative worst-case Decimal reservation including billable reasoning tokens and fees."""
    if input_tokens < 0 or max_output_tokens <= 0 or max_reasoning_tokens < 0:
        raise PipelineError("cost_hold", "invalid_token_bounds", "Token bounds must be non-negative with max_output_tokens > 0")
    in_rate = _parse_decimal(input_rate_per_million_usd, "input_rate_per_million_usd")
    out_rate = _parse_decimal(output_rate_per_million_usd, "output_rate_per_million_usd")
    mult = _parse_decimal(fee_multiplier, "fee_multiplier")
    if mult < Decimal("1"):
        raise PipelineError("cost_hold", "invalid_fee_multiplier", "fee_multiplier must be >= 1")
    million = Decimal("1000000")
    raw_cost = (Decimal(input_tokens) * in_rate + Decimal(max_output_tokens + max_reasoning_tokens) * out_rate) / million
    return (raw_cost * mult).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
