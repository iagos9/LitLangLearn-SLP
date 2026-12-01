"""Rights and provenance intake gate (FR-01 / NFR-05).

Verifies exact source bytes against provenance.source_sha256 and enforces
fail-closed rights_hold for missing fields, ineligible status, or hash mismatch.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .canonical import PipelineError, load_strict_json_file, sha256_file

REQUIRED_PROVENANCE_FIELDS = (
    "format",
    "work_id",
    "work_key",
    "title",
    "author",
    "edition",
    "translator",
    "source_url",
    "retrieved_utc",
    "source_sha256",
    "rights_jurisdictions",
    "rights_basis",
    "obligations",
    "rights_state",
    "decision_reason",
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def verify_provenance(provenance_path: Path, source_path: Path) -> dict[str, Any]:
    """Load provenance JSON, verify required fields, eligibility, and raw source SHA-256."""
    if not provenance_path.exists():
        raise PipelineError("rights_hold", "missing_provenance", f"Missing provenance file: {provenance_path}")
    if not source_path.exists():
        raise PipelineError("rights_hold", "missing_source", f"Missing original source file: {source_path}")

    try:
        prov, prov_sha, _ = load_strict_json_file(provenance_path)
    except Exception as exc:
        raise PipelineError("rights_hold", "malformed_provenance", f"Invalid provenance JSON: {exc}") from exc

    if not isinstance(prov, dict):
        raise PipelineError("rights_hold", "malformed_provenance", "Provenance root must be an object")

    missing = [k for k in REQUIRED_PROVENANCE_FIELDS if k not in prov]
    if missing:
        raise PipelineError("rights_hold", "incomplete_provenance", f"Missing provenance fields: {missing}")

    if prov["format"] != "slp.provenance.v1":
        raise PipelineError("rights_hold", "invalid_provenance_format", f"Unexpected format: {prov['format']!r}")

    for str_key in ("work_id", "work_key", "title", "author", "edition", "source_url", "retrieved_utc", "rights_basis", "decision_reason"):
        val = prov[str_key]
        if not isinstance(val, str) or not val.strip():
            raise PipelineError("rights_hold", "blank_provenance_field", f"Provenance field {str_key!r} must be nonblank string")

    if prov["translator"] is not None and (not isinstance(prov["translator"], str) or not prov["translator"].strip()):
        raise PipelineError("rights_hold", "invalid_translator_field", "translator must be null or nonblank string")

    if (
        not isinstance(prov["rights_jurisdictions"], list)
        or not prov["rights_jurisdictions"]
        or not all(isinstance(x, str) and x.strip() for x in prov["rights_jurisdictions"])
    ):
        raise PipelineError("rights_hold", "missing_rights_jurisdictions", "rights_jurisdictions must be a nonempty list of nonblank strings")
    if (
        not isinstance(prov["obligations"], list)
        or not prov["obligations"]
        or not all(isinstance(x, str) and x.strip() for x in prov["obligations"])
    ):
        raise PipelineError("rights_hold", "missing_obligations", "obligations must be a nonempty list of nonblank strings")

    if prov["rights_state"] != "eligible":
        raise PipelineError(
            "rights_hold",
            "rights_not_eligible",
            f"Source rights_state is {prov['rights_state']!r}; only 'eligible' may enter preparation",
        )

    expected_sha = str(prov["source_sha256"])
    if not SHA256_RE.match(expected_sha):
        raise PipelineError("rights_hold", "invalid_source_sha256", "Provenance source_sha256 is not valid lowercase SHA-256")

    actual_sha = sha256_file(source_path)
    if actual_sha != expected_sha:
        raise PipelineError(
            "rights_hold",
            "source_hash_mismatch",
            f"Original source SHA-256 mismatch: expected {expected_sha}, got {actual_sha}",
        )

    return {
        "provenance": prov,
        "provenance_sha256": prov_sha,
        "source_sha256": actual_sha,
        "source_bytes_len": source_path.stat().st_size,
    }
