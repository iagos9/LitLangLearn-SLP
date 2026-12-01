# Provider cost contract — C02 repair

This implements the fail-closed budget rule in [hybrid-contracts.md §5](hybrid-contracts.md#5-trial-retry-and-budget-semantics-f-07). It replaces the old `ceil(UTF-8 bytes / 2) + 256` estimate, which neither bounded tokenization nor covered the response schema. Multiplying that estimate by 1.25 did not establish a billing ceiling.

## Trusted preflight boundary

`execute_budgeted_live_call(..., cost_contract=...)` now requires independent, reviewed billing evidence. Without it, the adapter raises `cost_hold / missing_cost_contract` before reservation or HTTP. Existing A20 metadata is insufficient by itself. There is deliberately no automatic conversion from old preflight results into a trusted contract.

The operator/preflight caller supplies the evidence and is responsible for its correctness. The adapter validates contract structure, request binding, expiration and arithmetic; it cannot authenticate a provider's billing guarantees or establish the truth of an evidence reference. An evidence hash is an audit reference, not a signature or proof of review. Never let a model response, source text, or untrusted caller supply this contract. Offline test contracts are fictional and must never authorize real traffic.

Before future paid calls:

1. Use `build_live_request` with the intended role, provider, model, prompt, payload, settings and optional base URL. It returns `(url, body)` without accessing credentials, disk or network.
2. Independently verify ceilings for **all** billable input (messages, schema, chat framing and provider additions), **all** billable output (visible and reasoning), peak applicable rates, routing/fallback charges and fees for that exact request. A verified enforced context limit may provide a conservative input ceiling; bytes/characters or ordinary token estimates do not. A `max_tokens` parameter alone is insufficient without verified semantics for reasoning and billing. If any component cannot be bounded, keep the call on hold.
3. Retain a dated private evidence record and verify its raw-file SHA-256. Include the applicable provider/model/endpoint, source evidence, rate validity, routing behavior, token limits, fee coverage and reviewer conclusion. Choose a validity deadline covering the request's possible completion/billing time; re-review on pricing or configuration changes.
4. Supply the exact fields below. The request digest is `canonical_sha256({"url": url, "body": body})`, using the project's canonical serialization. It binds the final logical request, including response schema and reasoning/thinking settings. It is not the private traffic-file digest.
5. Keep the existing combined USD1 ledger. Do not reset it or start a fresh pilot ledger to regain budget. Historical usage-derived charges and old heuristic reservations require independent billing reconciliation before using their claimed headroom for new paid work. This repair does not rewrite or certify historical pilot receipts.

## Fields (`slp.provider_cost_contract.v1`)

All fields are required; unknown fields are rejected.

| Field | Required meaning |
|---|---|
| `schema` | `slp.provider_cost_contract.v1` |
| `request_sha256` | Canonical digest of the complete `{url, body}` envelope |
| `settings_sha256` | Independently frozen execution-settings digest |
| `evidence_ref`, `evidence_sha256` | Nonblank private evidence reference and its raw-file SHA-256; no credentials |
| `valid_until_utc` | Future ISO timestamp with timezone; checked before reservation and immediately before HTTP |
| `max_input_tokens` | Verified upper ceiling for all billable input, including schema and provider framing |
| `max_billable_output_tokens` | Verified total visible + reasoning output ceiling; at least the requested `max_tokens` |
| `input_usd_per_token`, `output_usd_per_token` | Nonnegative finite Decimal strings; must match the adapter arguments; use maximum applicable rates |
| `fee_multiplier` | Finite Decimal string >=1 covering proportional fees |
| `fixed_fee_usd` | Nonnegative finite Decimal string covering all other per-request charges, including any rounding/minimum fee |
| `reported_cost_is_total` | Boolean: true only if reviewed provider semantics establish that the response cost includes the entire charge covered by this contract |

Token ceilings must be positive integers <=1 billion. Decimal strings are limited to 64 characters and nonzero adjusted exponents -28 through 28; out-of-range values hold. Free usage requires explicit evidence and zero rates/fees, not missing metadata.

Reservation formula, using Decimal with upward rounding (including intermediate operations):

```text
ceil_to_USD_0.000001(
  (max_input_tokens * input_usd_per_token
   + max_billable_output_tokens * output_usd_per_token)
  * fee_multiplier + fixed_fee_usd
)
```

The existing ledger atomically enforces `known charges + unresolved reservations + proposed reservation <= USD1`, including concurrency, initial waves and repairs. The complete cost contract and its digest are stored with the private request; the digest is returned in call metadata. Settings and prompt digests are also recorded in the reservation.

## Reconciliation and limits

Only a valid, nonnegative OpenRouter `usage.cost` with `reported_cost_is_total=true` can automatically release unused exposure; it is rounded upward to a microdollar. Missing, malformed or incomplete charges remain `unknown`. DeepSeek usage multiplied by tariffs is no longer labelled an actual charge; its reservation remains until independently reconciled. The old `cache_hit_usd_per_token` argument remains accepted for caller compatibility but does not reduce exposure.

Timeouts, parse errors and HTTP failures retain the reservation. Local request-write failures also leave a durable reservation and make no HTTP call. A complete reported charge above the bound is recorded in full and raises `provider_cost_bound_exceeded`; later adapter calls observing that ledger raise `prior_cost_bound_breach`. Independently review such a breach; do not clear it to resume automatically. Requests already in flight cannot be recalled, and a local ledger cannot enforce billing behavior on an external provider. Safe operation depends on truthful, applicable verified ceilings and trusted callers using the shared ledger.

No live provider contract was certified as part of this offline repair. Future paid calls remain held pending the evidence above. This is an intentional compatibility change; update Antigravity's caller at its next authorized integration step, without changing historical artifacts.
