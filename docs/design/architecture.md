# Unit 3 pipeline architecture

## Scope and evidence

The pilot is a local Python CLI with a file-based model bridge and an owner-operated review gate. Its goal is to process two eligible, complete works in order, A then B, and privately stage each approved app bundle. P00 established the private directories and verified their Windows access controls. Encryption remains unverified. The existing `slp.py` and `verify_unit3.py` prove synthetic file compatibility at the recorded revisions. The real-story pipeline below is designed. P00 receipt · Synthetic evidence · Accepted decisions

```mermaid
flowchart LR
    operator["Local operator / Python CLI"]
    ownerReview["Owner review and exact approval"]
    Q["OpenRouter · Qwen3.5 Flash\nDraft role"]
    D["DeepSeek direct · Flash\nIndependent blind role"]
    app["Existing app · read-only validator, policy and story inventory"]
    downstream["Outside pilot · authorized app integration and publication"]

    subgraph local["PRIVATE_ROOT · local working artifacts"]
      source[("Original bytes and provenance")]
      prep["Rights, preserving intake, segmentation, lexis, appraisal and selection"]
      bridge["Draft/check bridge"]
      structural["Candidate serialization and structural gate"]
      check["Bound checker result"]
      packet[("Review packet and decision")]
      final["Final actual app validation"]
      export[("Exact validated bytes · private staging")]
      ledger[("Stage receipts, flags and budget ledger")]
      eval[("Future coded rater ledger · separate")]
    end

    operator -->|"source and rights record"| source
    source -->|"eligible edition and verified source hash"| prep
    prep -->|"verbatim contexts and target IDs"| bridge
    bridge -->|"delimited passage and draft request"| Q
    Q -->|"definitions, options, key and explanation"| bridge
    bridge -->|"validated draft fields"| structural
    app -->|"verified Node validator, policy and story context"| structural
    structural -->|"passage, context, question and options allowlist"| D
    D -->|"one answer or abstention, evidence and flags per item"| check
    check -->|"separate checker receipt"| packet
    structural -->|"frozen candidate bytes and structural PASS"| packet
    ledger -->|"persistent flags and provenance"| packet
    operator -->|"resume stages and record outcomes"| ledger
    operator -.->|"future consented evaluations"| eval
    packet -->|"exact candidate hash and review evidence"| ownerReview
    ownerReview -->|"explicit approval bound to hash and packet"| final
    ownerReview -->|"change request or withholding"| operator
    app -->|"same verified app contract"| final
    final -->|"matching PASS and eligible approved bytes"| export
    export -.->|"separate authorized handoff"| downstream
```

The operator submits model payloads in separate sessions and imports each response with its receipt. Models receive literary passages as delimited data, have no repository access or tools and cannot change state or authorize export. The checker uses fresh context and receives the allowlisted question data only. The packet reunites draft and checker evidence for the owner. Model agreement can coexist with ambiguity, regional usage or an unsupported grading key. An editorial flag stays visible even after agreement or resolution.

The app contract is the existing `litlanglearn.content.v1` authored JSON and the actual Node validator at the verified app revision. Its expected story, version, section, vocabulary, exercise and option fields are listed in the baseline. Use the verified policy file, require exactly one match for the configured policy code and start with the existing `mastery-v1` policy. The baseline’s 16 groups are a handoff mapping of checks. They have no canonical numbering in the app. [App baseline, sections 2–4 and 7](../BASELINE.md)

During the initial structural check and again after approval, run `node tools/validate-content.mjs <private-candidate-path>` from the verified app root with `LLL_ROOT` unset, or an isolated context with identical validator dependencies, policy and complete story inventory. Pin their hashes and the app revision in a context receipt and require exit 0 with a PASS for the explicit candidate. Fail closed on changed context or an unexpected result. The app stays read-only. Downstream integration requires a separately authorized content migration, database publishing checks and aligned client deployment. [App baseline](../BASELINE.md)

## State and revision rules

`source_registered → prepared → drafted → structurally_checked → blind_checked → awaiting_review → approved → finally_validated → staged`. Rights and cost holds record the blocked stage and reason. `changes_requested` and `withheld` are recorded owner decisions. A change request opens a new revision at the affected stage. A withheld revision remains ineligible. Each artifact records its parents. A state derives from matching receipts, so an old success marker cannot advance a later revision.

| Identity or binding | Rule |
|---|---|
| Source and locations | `source_sha256` hashes the exact retrieved bytes before decoding. `work_id` is the pilot label (`A` or `B`). Register a persistent `work_key` with each distinct work so reusing a label for a different work cannot reuse story identities. `paragraph_index` is zero-based in the cleaned work. Text offsets are zero-based, end-exclusive Unicode code points within that exact paragraph. The cleaning record separately stores half-open original byte spans. |
| Logical section and target | Freeze the selected section boundary map of ordered original paragraphs. The pilot derives a section key from the registered work key, source hash and its original paragraph span. The local `item_id` uses that section key plus the exact target paragraph and surface span, lemma and part of speech. Derive lowercase UUIDv5 values using a fixed pipeline namespace and typed, unambiguous serialized key tuples. Never use timestamps, random UUIDs or model-supplied identities for retry-stable entities. |
| App identities | `story_id` derives from the stable work key. Story and section-version IDs include `version_no`. `section_key` persists for the registered logical section. App `sense_id`, `exercise_id` and `option_id` derive from stable item/version keys, with the option ID including an explicitly mapped slot from 1–4. Use distinct entity prefixes and reject collisions. Keep IDs stable for a private retry of the same logical entity. A future publishing workflow must register identity continuity and allocate a new version for material changes to published content. Reuse a published sense ID only when all immutable sense data are identical. |
| Candidate bytes | `candidate_id` identifies a private working lineage (deterministic from work, edition and intended `version_no`). The revision is `candidate_sha256`, SHA-256 of the complete, final app JSON bytes. Serialize once with UTF-8, no BOM, recursively sorted keys, fixed indentation, LF and one terminal newline. Keep arrays explicitly ordered, reject duplicate keys and non-JSON values, and write atomically. Approvals and receipts live beside the app JSON so its hash has no self-reference. |
| Stage receipts | Store stage, outcome, mode, code revision, UTC timestamps, parent hashes and output hashes. Cache reuse requires matching source/parent hashes, code revision, settings, prompt hashes, provider and exact model ID where applicable. Successful unchanged items may be carried forward only against the exact blind request fingerprint. |
| Check and review | Fingerprint the checker’s exact per-item passage/context, item ID, question and ordered option IDs/labels, with the checker protocol version. A change to those inputs, including option order, invalidates the affected blind results. Key, definition or explanation edits with an identical blind-visible input may reuse answers, but must recompute disagreement, rerun structural checks and re-present the review packet. Recompute flags from upstream evidence and keep earlier flags and their dispositions in the history. |
| Approval and export | Every candidate byte change clears approval and final PASS for the new hash. A changed review packet or checker receipt requires a fresh owner decision even if the candidate hash is unchanged. Changed rights or app context blocks staging until the applicable checks and approval are current. Recompute candidate, context and receipt hashes at staging. No metadata is generated inside the candidate after review. |

## Storage and staging

- Keep originals and provenance in `PRIVATE_ROOT/sources/{A,B}/`, derived artifacts in `PRIVATE_ROOT/runs/<candidate_id>/` and review packets and decisions in `PRIVATE_ROOT/reviews/<candidate_id>/`. Use revision- or request-hash filenames for immutable artifacts. Keep raw model traffic and actual grades private. Only sanitized counts, codes, hashes, timings and placeholder commands belong in Git evidence under `docs/evidence/unit3/`.
- The exporter requires an eligible source, completed **live** checker results covering every current item, an explicit owner approval of the same candidate and review evidence, and final PASS on the same bytes and verified app context. Fixture and simulated paths may exercise gates using test-only decisions inside temporary test storage.
- Copy the verified candidate bytes atomically to `PRIVATE_ROOT/exports/<candidate_id>/<candidate_sha256>/<slug>.v<version_no>.json`. Resolve and check destination paths inside the private export root. Verify the destination hash before recording `staged`. An interrupted same-hash retry can finalize a previously verified copy. An existing conflicting destination is a hold. The process does not serialize the candidate again.

See [module interfaces](modules.md) and [requirements and acceptance checks](requirements.md).
