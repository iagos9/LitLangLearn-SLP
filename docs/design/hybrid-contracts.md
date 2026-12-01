# C00 binding implementation contracts

Accepted for implementation on December 1, 2026. These contracts resolve the AG05 ambiguities and supersede conflicting P01 details. They are implementation decisions, not tested pipeline behavior. Read with the baseline and accepted recommendations; do not weaken the actual app validator.

## 1. Source fidelity and offsets (F-01)

Retain the exact downloaded bytes and SHA-256. Use P02 work byte boundaries and exclusions; distinguish anthology front matter/other tales/picture placeholders from actual prose. Parse paragraph boundaries before unwrapping physical source lines.

Implement an explicit `unwrap_intra_paragraph_linebreaks` transform: replace each physical CRLF/LF inside one source paragraph with one ASCII space, preserving all other characters. Any extra indentation removal must be a separate precisely logged formatting transform, never a generic whitespace/punctuation cleanup. Never merge blank-line-separated paragraphs, simplify text or normalize source apostrophes for display.

Record original half-open byte spans and an ordered edit/span map, transform version/settings, original and transformed hashes. All sentence/surface spans are zero-based end-exclusive Unicode code points in the final stored paragraph. Verify `apply_documented_transforms(original_span) == stored_paragraph`, ordered complete-work coverage, and recover original spans from retained originals/edit records. Byte offsets are not code-point offsets. Internal lexical NFKC/case/apostrophe normalization is lookup-only and must not leak into paragraph/context/prompt text.

F-01's claim that embedded line breaks necessarily fail the consumer is too broad: consistent contexts can contain them. Unwrapping is our explicit readability/extraction choice, with fidelity established under the recorded transform, not a claim that the validator mandates it.

## 2. POS, target and context selection (F-02/F-03/F-04)

Closed automatic mapping: `NOUN→noun`, `VERB/AUX→verb`, `ADJ→adjective`, `ADV→adverb`, `ADP→preposition`, `CCONJ/SCONJ→conjunction`, `PRON→pronoun`, `DET→determiner`. Exclude PROPN, NUM, PUNCT, SYM, X, SPACE and unknown tags from automatic core selection. `phrase` requires an explicit editorial selection; preserve original POS evidence and appraisal. Mapping is not proof of sense accuracy.

Require >=2 ordered sections, >=5 core senses/section, one exercise/core sense, none/glossary, exactly four distinct nonblank options. Enforce nonblank lemma/section title/labels locally even where the consumer is permissive. Check whole-word boundaries, exact context reconstruction, consumer one-sentence heuristic and first-three-character surface/lemma rule. Reselect unsuitable targets; do not modify prose or pretend a regex is lemmatization. Abbreviation/irregular-form warnings are candidate-specific, not blanket bans on every paragraph containing an abbreviation.

One-sentence paragraph contexts expose a paragraph and are ineligible. Multiple targets may come from one multi-sentence paragraph when combined outside-reader strings do not reveal it; paragraph count is not a one-target-per-paragraph constraint. Run the actual combined A-15 check after generation, retain cross-story leakage as an explicit editorial limitation/checklist item, and avoid explanations quoting other reader-only sentences. AG02's 1-section/1-item fixture is only for isolated hashing; actual Node integration requires a full valid two-section/ten-core fixture such as the original synthetic producer shape.

## 3. Persistent identities (F-05)

Register stable work keys independent of A/B labels and source hashes, e.g. `o-henry-the-gift-of-the-magi-en-original` and `oscar-wilde-the-selfish-giant-en-original`. Persist logical section IDs `part-01`, `part-02` with an editorial boundary map. Use one fixed recorded UUIDv5 namespace and unambiguous typed tuple keys; freeze namespace in A10 before artifacts are generated.

`story_id = uuid5(namespace, typed('story', work_key))`; `section_key = uuid5(namespace, typed('section', work_key, logical_section_id))`. Do not include source hash or paragraph spans in these logical identity keys. Source hash/locations belong in provenance/version bindings. Changed section semantics need explicit registry mapping/new section ID, not automatic guessed continuity.

Version/entity keys include work, explicit `version_no` and typed entity/item/slot key. IDs persist across private retries of the same logical item/version; raw-byte candidate SHA identifies each private revision. Material published edits require a new version and version-specific entities; published rows never mutate. A published sense ID is reused only for identical immutable sense data. Test source-header change without logical identity churn, private retry stability, disjoint entity prefixes and explicit new-version behavior.

## 4. Frozen checker schema and hashes (F-06)

Canonical JSON for candidate and fingerprint objects: UTF-8 without BOM; `ensure_ascii=False`, recursive `sort_keys=True`, `indent=2`, `allow_nan=False`, LF, exactly one terminal newline. Reject duplicate keys on import and preserve array order. No Unicode/display normalization. Hash SHA-256 lowercase hex over exact encoded bytes.

Per-item `blind_input_sha256` canonical object has exactly:

```json
{
  "protocol_version": "slp.blind-item.v1",
  "passage": ["ordered exact section paragraphs"],
  "item": {
    "item_id": "persistent local identifier",
    "context": {"before": "", "surface_form": "", "after": ""},
    "question": "exact app exercise.prompt",
    "options": [{"option_id": "UUID", "label": "exact label"}]
  }
}
```

The example shows shape only, not a valid four-option item. Batch request: `protocol_version='slp.blind-batch.v1'`, `items` array of these complete item objects. Keep the actual instructions/prompt template hash, exact provider/model ID/settings, payload/response hashes and mode in an external checker receipt; cache reuse requires all to match. Include no candidate hash in blind-visible content: it is an external receipt binding, not a needed hint. Any section-passage change invalidates affected section item fingerprints; question/context/option order or labels invalidate the changed items. Recompute disagreement if a draft key changes even when blind-visible input is unchanged.

Request allowlists exclude key/correctness fields, definitions, explanations, editorial flags, rationale, owner decisions and participant data, including nested extras. `question` is an exact copy of app `prompt`. Reject unrecognized fields rather than silently trusting them. A checker receives no repository tools/history from drafting. Evidence contains brief textual reasons, not requested hidden reasoning.

Freeze external review packet, checker receipt and owner decision files, then hash **raw file bytes**, not a reserialized reconstruction. A formatting-only edit to a decision changes its hash and downstream binding. Never add a file's own hash inside that file. Dependency order: candidate → checker results/structural evidence → packet → actual owner decision → final validation receipt → export receipt. Any candidate byte change clears approval and final PASS; changed packet/check evidence requires renewed approval. Final validation hashes an already frozen decision, with its own raw hash referenced later by export. No unsigned JSON file proves cryptographic owner identity; preserve the actual owner interaction as private evidence.

## 5. Trial, retry and budget semantics (F-07)

Use exact Decimal USD values. USD1 is the combined two-story pilot ceiling; no top-ups. Reserve a safely bounded worst-case charge (input, all billable output/reasoning and applicable fees, conservative applicable rate) before submission. Known charges + unresolved reservations + proposed reservation must not exceed the ceiling. Unknown/unbounded cost or access yields a hold. Timeouts/failures retain exposure until reconciled; don't count unknown charge as zero. Provider preflight is A20, not C00.

Resolve the trial/chunk ambiguity as follows: an **initial wave** may contain at most two disjoint section batches per role/candidate for this two-section pilot. Each requested item receives at most one initial attempt, whether or not a usable response arrives. A's five-item trial is its first initial batch; remaining items form its second, not a duplicate trial or free retry. B follows the same initial-wave bound. Initial work may be combined into one call if it covers the intended items without duplication.

Each role/candidate then has **one additional repair request total**, covering any necessary affected subset. A partial-item repair consumes that whole repair slot; failed calls count. Maximum three requests/role/candidate for this batching policy, at most twelve for A/B combined, all still subject to USD1 and current dependencies. No extra requests by renaming a repair as an initial batch. Cache hits for unchanged successful items are not calls. Required rechecks after material edits consume remaining allowance; if exhausted, hold and ask only for a genuinely necessary changed scope, never silently increase limits. Report <=USD0.25 per processed story as a separate target, with failures/held outcomes included honestly.

## 6. Adoption and limits

AG01's pinned spaCy/model/NGSL stack is accepted as the preferred candidate for A10 runtime/resource verification, not as a new installation in SLP. Preserve exact resource hashes and licenses; isolate dependencies, don't copy a `.venv` or demo wholesale. Report actual lemma/POS/token denominator and distinguish NGSL core/supplementary/flemma modes. No NGSL definitions copied into app bundles and no validated CEFR claim.

AG02 case specifications are accepted for adaptation to real interfaces, not as production test results. Always exercise direct path traversal; test actual symlink/junction behavior where permitted and report skips accurately. AG03 notes remain citation candidates with explicit inaccessible/full-text gaps. AG04 portrait source is an editable starting point, **not an accepted print-ready figure**: its own QA estimates only 3.4–4pt text at page width. Re-layout/simplify/split appropriately and visually inspect readable text; SVG or DPI alone does not solve tiny text. AG05 findings are resolved here as design decisions, not evidence of fixed running code.

These rules are implementable without new owner questions. Actual candidate approvals, missing secure provider access, repository account and official-template access still require their real inputs when reached. All original source/rights scope, privacy, read-only app and no-publication boundaries remain in force.
