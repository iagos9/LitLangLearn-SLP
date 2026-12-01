"""Canonical JSON serialization, strict duplicate-key parsing, SHA-256, and atomic writes.

Implements docs/design/hybrid-contracts.md Section 4:
- UTF-8 without BOM
- ensure_ascii=False, recursive sort_keys=True, indent=2, allow_nan=False
- LF line endings, exactly one terminal newline
- Reject duplicate object keys on import
- Raw-byte hashing for frozen external receipts/decisions (no self-reference)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SAFE_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_WORK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class PipelineError(Exception):
    """Base error carrying a structured hold stage and diagnostic code."""

    def __init__(self, hold_stage: str, diagnostic_code: str, message: str) -> None:
        super().__init__(message)
        self.hold_stage = hold_stage
        self.diagnostic_code = diagnostic_code
        self.message = message


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize object canonically per C00 contract §4 (UTF-8 no BOM, sorted keys, LF, 1 trailing newline)."""
    text = json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        allow_nan=False,
    )
    # Normalize any accidental CRLF from json output (stdlib emits LF, enforce strictly)
    text = text.replace("\r\n", "\n")
    if not text.endswith("\n"):
        text += "\n"
    return text.encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_sha256(obj: Any) -> str:
    return sha256_bytes(canonical_json_bytes(obj))


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"Duplicate JSON object key rejected: {key!r}")
        out[key] = value
    return out


def loads_strict_json(raw: bytes | str) -> Any:
    """Parse JSON strictly: UTF-8 (no BOM allowed), reject NaN/Infinity and duplicate keys."""
    if isinstance(raw, bytes):
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError("UTF-8 BOM is forbidden in canonical JSON artifacts")
        text = raw.decode("utf-8")
    else:
        if raw.startswith("\ufeff"):
            raise ValueError("UTF-8 BOM is forbidden in canonical JSON artifacts")
        text = raw

    def _reject_const(val: str) -> Any:
        raise ValueError(f"Non-JSON constant rejected: {val}")

    return json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_const,
    )


def load_strict_json_file(path: Path) -> tuple[Any, str, bytes]:
    """Read raw file bytes, parse strictly, and return (parsed_obj, raw_sha256, raw_bytes)."""
    raw = path.read_bytes()
    return loads_strict_json(raw), sha256_bytes(raw), raw


def load_strict_json_or_hold(
    path: Path,
    *,
    hold_stage: str,
    missing_code: str,
    malformed_code: str,
    label: str = "JSON artifact",
) -> tuple[Any, str, bytes]:
    """Read and parse strict JSON file, always converting missing/dir/corrupt files to PipelineError."""
    if not path.exists():
        raise PipelineError(hold_stage, missing_code, f"Missing {label}: {path}")
    if path.is_dir():
        raise PipelineError(hold_stage, malformed_code, f"Expected file for {label}, found directory: {path}")
    try:
        return load_strict_json_file(path)
    except Exception as exc:
        raise PipelineError(hold_stage, malformed_code, f"Malformed {label} at {path}: {exc}") from exc


def is_reparse_or_symlink(path: Path) -> bool:
    """Detect POSIX/Windows symlinks (including broken links) and Windows NTFS directory junctions."""
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc) and is_junc():
        return True
    return False


def assert_safe_subpath(
    root: Path,
    rel_path: Path,
    *,
    hold_stage: str = "export_hold",
    code: str = "path_containment_violation",
    allow_root: bool = False,
) -> Path:
    """Strictly contain relative path under root, rejecting '.', '', traversal, colons, symlinks, and junctions."""
    if rel_path.is_absolute() or rel_path.anchor:
        raise PipelineError(hold_stage, code, f"Path must be strictly relative: {rel_path}")
    if not rel_path.parts:
        raise PipelineError(hold_stage, code, f"Relative path cannot be empty or '.': {rel_path!r}")
    for part in rel_path.parts:
        if part in ("..", ".", "") or "/" in part or "\\" in part or ":" in part:
            raise PipelineError(hold_stage, code, f"Unsafe path segment: {part!r}")

    if is_reparse_or_symlink(root):
        raise PipelineError(hold_stage, code, f"Base directory cannot be a symlink or junction: {root}")
    root_resolved = root.resolve()

    cur = root
    for part in rel_path.parts:
        cur = cur / part
        if is_reparse_or_symlink(cur):
            raise PipelineError(hold_stage, code, f"Symlink or junction rejected in path: {cur}")

    resolved_target = (root / rel_path).resolve()
    if not resolved_target.is_relative_to(root_resolved):
        raise PipelineError(
            hold_stage,
            code,
            f"Resolved path {resolved_target} escapes base root {root_resolved}",
        )
    if not allow_root and resolved_target == root_resolved:
        raise PipelineError(hold_stage, code, f"Target path cannot equal base root {root_resolved}")
    return resolved_target


def write_bytes_atomic(dest: Path, data: bytes) -> str:
    """Write exact bytes atomically via a same-directory temporary file and os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return sha256_bytes(data)


def write_canonical_json_atomic(dest: Path, obj: Any) -> tuple[str, bytes]:
    """Serialize obj canonically and write atomically; return (sha256, bytes)."""
    data = canonical_json_bytes(obj)
    digest = write_bytes_atomic(dest, data)
    return digest, data
