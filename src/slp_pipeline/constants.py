"""Frozen pipeline constants, namespaces, and C00 contract enumerations.

Frozen in A10 before any pipeline artifacts are generated, per
docs/design/hybrid-contracts.md Section 3.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

PIPELINE_VERSION = "0.1.0"

# Frozen UUIDv5 namespace for all persistent pipeline identities (distinct from slp.py synthetic namespace).
PIPELINE_NAMESPACE = UUID("8b7d42f0-3c59-4e8a-9f12-6d0a1e4b8c35")

# Consumer baseline contract (BASELINE.md)
APP_CONTENT_FORMAT = "litlanglearn.content.v1"
DEFAULT_POLICY_CODE = "mastery-v1"
APP_BASELINE_FALLBACK = "f5a4a34f06a70e886e0f337eb527a2ceb12ead07"
APP_VERIFY_FILES = (
    "tools/validate-content.mjs",
    "tools/lib/a15.mjs",
    "content/policies.v1.json",
    "package.json",
)

ALLOWED_APP_POS = frozenset({
    "noun",
    "verb",
    "adjective",
    "adverb",
    "phrase",
    "preposition",
    "conjunction",
    "pronoun",
    "determiner",
})

# Closed automatic Universal Dependencies -> LitLangLearn POS mapping (hybrid-contracts.md §2)
UD_TO_APP_POS: dict[str, str] = {
    "NOUN": "noun",
    "VERB": "verb",
    "AUX": "verb",
    "ADJ": "adjective",
    "ADV": "adverb",
    "ADP": "preposition",
    "CCONJ": "conjunction",
    "SCONJ": "conjunction",
    "PRON": "pronoun",
    "DET": "determiner",
}

EXCLUDED_AUTO_POS = frozenset({"PROPN", "NUM", "PUNCT", "SYM", "X", "SPACE", "INTJ", "PART"})

ALLOWED_CEFR_LEVELS = frozenset({"A1", "A2", "B1", "B2", "C1", "C2"})
ALLOWED_ROLES = frozenset({"core", "glossary"})
ALLOWED_MODES = frozenset({"local", "fixture", "simulated", "live"})
ALLOWED_DECISION_MODES = frozenset({"owner", "test_only"})
ALLOWED_DISPOSITIONS = frozenset({"approved", "changes_requested", "withheld"})

# Protocol versions (hybrid-contracts.md §4)
BLIND_ITEM_PROTOCOL_VERSION = "slp.blind-item.v1"
BLIND_BATCH_PROTOCOL_VERSION = "slp.blind-batch.v1"
DRAFT_REQUEST_PROTOCOL_VERSION = "slp.draft-request.v1"

# Budget & retry limits (hybrid-contracts.md §5)
AGGREGATE_CAP_USD = Decimal("1.00")
MAX_INITIAL_BATCHES_PER_ROLE_CANDIDATE = 2
MAX_REPAIR_REQUESTS_PER_ROLE_CANDIDATE = 1
MAX_TOTAL_REQUESTS_PER_ROLE_CANDIDATE = 3
TARGET_COST_PER_STORY_USD = Decimal("0.25")
MIN_SECTIONS = 2
MIN_CORE_ITEMS_PER_SECTION = 5
REQUIRED_OPTIONS_PER_EXERCISE = 4

# Registered canonical work keys for the pilot (hybrid-contracts.md §3)
DEFAULT_WORK_REGISTRY: dict[str, dict[str, object]] = {
    "A": {
        "work_key": "o-henry-the-gift-of-the-magi-en-original",
        "provenance_work_keys": ["pilot-7256-original-en", "o-henry-the-gift-of-the-magi-en-original"],
        "slug": "the-gift-of-the-magi",
        "logical_sections": [
            {"logical_section_id": "part-01", "position": 1, "title": "Part 1: The Search for a Gift"},
            {"logical_section_id": "part-02", "position": 2, "title": "Part 2: The Exchange of Treasures"},
        ],
    },
    "B": {
        "work_key": "oscar-wilde-the-selfish-giant-en-original",
        "provenance_work_keys": ["pilot-902-original-en", "oscar-wilde-the-selfish-giant-en-original"],
        "slug": "the-selfish-giant",
        "logical_sections": [
            {"logical_section_id": "part-01", "position": 1, "title": "Part 1: The Walled Garden"},
            {"logical_section_id": "part-02", "position": 2, "title": "Part 2: The Return of Spring"},
        ],
    },
}
