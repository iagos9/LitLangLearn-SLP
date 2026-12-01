"""Live provider preflight, secure local credential loading, and budgeted HTTP adapters (A20+).

Supports:
- OpenRouter Chat Completions (drafting: qwen/qwen3.5-flash-02-23)
- DeepSeek Direct Chat Completions (independent blind checking: deepseek-flash)

Security & budget invariants:
- API keys are loaded ONLY from environment variables or an ACL-restricted local
  <PRIVATE_ROOT>/credentials.env file (symlink/escape rejected). Keys are NEVER
  logged, returned in receipts, written to traffic logs, or included in errors.
- Every billable call MUST durably reserve its worst-case Decimal upper bound in
  BudgetLedger BEFORE opening any HTTP request, and reconcile actual or "unknown"
  charges in a finally/exception handler so timeouts retain full reserved exposure.
- Neither model receives any tools or filesystem/approval/export authority.
- Live checker execution contracts always use a real 64-lowercase-hex settings_sha256.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, ROUND_CEILING, localcontext
import json
import os
from pathlib import Path
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import uuid

from .canonical import (
    SAFE_SHA256_RE,
    PipelineError,
    assert_safe_subpath,
    canonical_json_bytes,
    canonical_sha256,
    is_reparse_or_symlink,
    loads_strict_json,
    utc_now_iso,
    write_canonical_json_atomic,
)
from .ledger import BudgetLedger
from .model_io import ModelCallResult, UNTRUSTED_PASSAGE_END, UNTRUSTED_PASSAGE_START

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEEPSEEK_BASE_URL = "https://api.deepseek.com"

DEFAULT_OPENROUTER_MODEL_ID = "qwen/qwen3.5-flash-02-23"
DEFAULT_DEEPSEEK_MODEL_ID = "deepseek-flash"

# Official DeepSeek API direct peak cache-miss worst-case rates (USD per token)
# Peak: 01:00-04:00 & 06:00-10:00 UTC Mon-Fri ($0.30/1M input miss, $1.20/1M output).
# Off-peak is 50% lower ($0.15/1M input miss, $0.60/1M output); cache hit is $0.006/$0.003 per 1M.
DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN = {
    "prompt_cache_miss": "0.00000030",
    "prompt_cache_hit": "0.000000006",
    "completion": "0.00000120",
}
DEEPSEEK_FLASH_OFFPEAK_PRICING_USD_PER_TOKEN = {
    "prompt_cache_miss": "0.00000015",
    "prompt_cache_hit": "0.000000003",
    "completion": "0.00000060",
}

# Verified live 2026-12-01 from https://openrouter.ai/api/v1/models for qwen/qwen3.5-flash-02-23
OPENROUTER_QWEN35_FLASH_DEFAULT_PRICING_USD_PER_TOKEN = {
    "prompt": "0.000000065",
    "completion": "0.00000026",
}

DRAFT_JSON_SCHEMA_INSTRUCTIONS = (
    "Output ONLY a single JSON object with exact top-level key 'items' (an array with one entry per requested item_id).\n"
    "For each core item, include ONLY these exact 6 keys:\n"
    "  - item_id (exact string from request)\n"
    "  - definition (concise learner-friendly meaning in context)\n"
    "  - prompt (question quoting the exact surface_form in straight double quotes, e.g. \"word\")\n"
    "  - options (array of exactly 4 objects [{\"slot\":1,\"label\":\"...\"},{\"slot\":2,\"label\":\"...\"},{\"slot\":3,\"label\":\"...\"},{\"slot\":4,\"label\":\"...\"}] with distinct nonblank labels; the correct option must paraphrase the definition with <=50% content-word overlap)\n"
    "  - correct_slot (integer 1, 2, 3, or 4)\n"
    "  - explanation (short learner explanation that does NOT quote any other sentence from the same paragraph)\n"
    "Do not include markdown fences or extra keys."
)

CHECK_JSON_SCHEMA_INSTRUCTIONS = (
    "Output ONLY a single JSON object with exact top-level key 'items' (an array with one entry per requested item_id).\n"
    "For each item, include ONLY these exact 5 keys:\n"
    "  - item_id (exact string from request)\n"
    "  - decision ('choose' or 'abstain')\n"
    "  - chosen_option_id (exact option_id string from that item's options when decision='choose', or null when decision='abstain')\n"
    "  - evidence (brief passage-grounded justification)\n"
    "  - observed_flags (array of short nonblank strings noting ambiguity/archaic/cultural issues, or [])\n"
    "Do not include markdown fences or extra keys."
)

OPENROUTER_DRAFT_RESPONSE_SCHEMA: dict[str, Any] = {
    "name": "slp_draft_batch_response",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["items"],
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["item_id", "definition", "prompt", "options", "correct_slot", "explanation"],
                    "properties": {
                        "item_id": {"type": "string"},
                        "definition": {"type": "string"},
                        "prompt": {"type": "string"},
                        "options": {
                            "type": "array",
                            "minItems": 4,
                            "maxItems": 4,
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["slot", "label"],
                                "properties": {
                                    "slot": {"type": "integer", "enum": [1, 2, 3, 4]},
                                    "label": {"type": "string"},
                                },
                            },
                        },
                        "correct_slot": {"type": "integer", "enum": [1, 2, 3, 4]},
                        "explanation": {"type": "string"},
                    },
                },
            }
        },
    },
}


def _scrub_secret(text: str, secrets: list[str]) -> str:
    out = str(text)
    for sec in secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "[REDACTED]")
    return out


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    raw = path.read_text(encoding="utf-8")
    for line_no, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise PipelineError("config_hold", "malformed_credentials_env", f"Invalid line {line_no} in {path.name}")
        key, val = stripped.split("=", 1)
        k = key.strip()
        v = val.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        if k:
            values[k] = v
    return values


def load_private_credentials(
    private_root: Path,
    *,
    env_filename: str = "credentials.env",
    required_keys: tuple[str, ...] = ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY"),
    environ: dict[str, str] | None = None,
) -> dict[str, str]:
    """Load provider API keys from environment or ACL-restricted <PRIVATE_ROOT>/credentials.env.

    Never prints or logs secret values. Fails closed if the env file is a symlink/outside root
    or if any requested key is missing/blank.
    """
    env_map = os.environ if environ is None else environ
    p_root = Path(private_root)
    if is_reparse_or_symlink(p_root):
        raise PipelineError("config_hold", "unsafe_private_root", "private_root must not be a symlink/junction")

    file_vals: dict[str, str] = {}
    env_path = assert_safe_subpath(p_root, Path(env_filename), hold_stage="config_hold")
    if env_path.exists():
        if is_reparse_or_symlink(env_path) or not env_path.is_file():
            raise PipelineError("config_hold", "unsafe_credentials_file", "credentials.env must be a regular file inside private_root")
        file_vals = _parse_env_file(env_path)

    resolved: dict[str, str] = {}
    missing: list[str] = []
    for k in required_keys:
        val = (env_map.get(k) or file_vals.get(k) or "").strip()
        if not val:
            missing.append(k)
        else:
            resolved[k] = val

    if missing:
        raise PipelineError(
            "config_hold",
            "missing_provider_credentials",
            f"Missing required local API keys: {missing}. Place them in {env_path} or environment variables (never in Git or chat).",
        )
    return resolved


def build_live_execution_settings(
    *,
    role: str,
    provider: str,
    model_id: str,
    max_tokens: int,
    temperature: float,
    response_format_type: str,
    reasoning_config: dict[str, Any] | None = None,
    thinking_config: dict[str, Any] | None = None,
    seed: int | None = None,
) -> tuple[dict[str, Any], str]:
    """Build canonical A20 execution settings dict and its 64-hex SHA-256 digest."""
    if role not in ("draft", "check"):
        raise PipelineError("config_hold", "invalid_role", f"Unsupported role: {role!r}")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
        raise PipelineError("config_hold", "invalid_max_tokens", f"max_tokens must be positive int, got {max_tokens!r}")
    settings: dict[str, Any] = {
        "schema": "slp.live_provider_settings.v1",
        "role": role,
        "provider": provider,
        "model_id": model_id,
        "tools": [],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "response_format_type": response_format_type,
        "reasoning": reasoning_config,
        "thinking": thinking_config,
        "seed": seed,
    }
    digest = canonical_sha256(settings)
    assert SAFE_SHA256_RE.fullmatch(digest)
    return settings, digest


def build_expected_checker_contract(
    *,
    provider: str,
    model_id: str,
    settings_sha256: str,
    code_revision: str,
    mode: str = "live",
) -> dict[str, str]:
    """Construct the exact 5-field independent execution contract required by C01-r2 live gates."""
    if mode == "live" and not SAFE_SHA256_RE.fullmatch(settings_sha256):
        raise PipelineError("config_hold", "invalid_settings_sha256", "Live settings_sha256 must be 64 lowercase hex chars")
    contract = {
        "provider": provider.strip(),
        "model_id": model_id.strip(),
        "settings_sha256": settings_sha256.strip(),
        "code_revision": code_revision.strip(),
        "mode": mode.strip(),
    }
    for k, v in contract.items():
        if not v:
            raise PipelineError("config_hold", "incomplete_execution_contract", f"Missing contract field: {k}")
    return contract


def estimate_call_upper_bound_usd(
    *,
    cost_contract: dict[str, Any] | None,
    url: str,
    body: dict[str, Any],
    settings_sha256: str,
    input_usd_per_token: str,
    output_usd_per_token: str,
) -> str:
    """Validate a trusted preflight contract and round its complete USD ceiling UP.

    This function does not discover or certify provider billing limits. The caller
    must independently verify the evidence described in providers-cost-contract.md.
    No text-length heuristic or default tariff can authorize a live request.
    """
    if not isinstance(cost_contract, dict):
        raise PipelineError("cost_hold", "missing_cost_contract", "A reviewed complete-request cost contract is required")
    c = cost_contract
    required = {
        "schema", "request_sha256", "settings_sha256", "evidence_ref", "evidence_sha256",
        "valid_until_utc", "max_input_tokens", "max_billable_output_tokens",
        "input_usd_per_token", "output_usd_per_token", "fee_multiplier",
        "fixed_fee_usd", "reported_cost_is_total",
    }
    if set(c) != required or c.get("schema") != "slp.provider_cost_contract.v1":
        raise PipelineError("cost_hold", "invalid_cost_contract", "Cost contract fields/schema are incomplete or unsupported")
    if (c["request_sha256"] != canonical_sha256({"url": url, "body": body})
            or c["settings_sha256"] != settings_sha256):
        raise PipelineError("cost_hold", "cost_contract_mismatch", "Cost contract does not bind this complete request and settings")
    if (not isinstance(c["evidence_ref"], str) or not c["evidence_ref"].strip()
            or not isinstance(c["evidence_sha256"], str)
            or not SAFE_SHA256_RE.fullmatch(c["evidence_sha256"])
            or type(c["reported_cost_is_total"]) is not bool):
        raise PipelineError("cost_hold", "invalid_cost_contract", "Reviewed billing evidence and cost-reporting semantics are required")
    _check_cost_contract_expiry(c)
    for field in ("max_input_tokens", "max_billable_output_tokens"):
        if type(c[field]) is not int or not 0 < c[field] <= 1_000_000_000:
            raise PipelineError("cost_hold", "invalid_token_bounds", "Cost ceilings must be positive bounded integers")
    if c["max_billable_output_tokens"] < body["max_tokens"]:
        raise PipelineError("cost_hold", "invalid_token_bounds", "Billable output ceiling cannot be below requested max_tokens")
    try:
        rates = {}
        for field in ("input_usd_per_token", "output_usd_per_token", "fee_multiplier", "fixed_fee_usd"):
            value = c[field]
            if not isinstance(value, str) or len(value) > 64:
                raise ValueError()
            dec = Decimal(value)
            if not dec.is_finite() or dec < 0 or (dec != 0 and not -28 <= dec.adjusted() <= 28):
                raise ValueError()
            rates[field] = dec
        if rates["fee_multiplier"] < 1:
            raise ValueError()
        if (rates["input_usd_per_token"] != Decimal(str(input_usd_per_token))
                or rates["output_usd_per_token"] != Decimal(str(output_usd_per_token))):
            raise ValueError()
        # All operands are nonnegative. Directed rounding also protects intermediate
        # operations if supplied decimals exceed the context's precision.
        with localcontext() as ctx:
            ctx.prec = 100
            ctx.rounding = ROUND_CEILING
            bound = ((Decimal(c["max_input_tokens"]) * rates["input_usd_per_token"]
                      + Decimal(c["max_billable_output_tokens"]) * rates["output_usd_per_token"])
                     * rates["fee_multiplier"] + rates["fixed_fee_usd"])
            return format(bound.quantize(Decimal("0.000001"), rounding=ROUND_CEILING), "f")
    except (DecimalException, ValueError, TypeError):
        raise PipelineError("cost_hold", "invalid_cost_rates", "Cost rates/fees must be finite nonnegative decimals matching preflight") from None


def _check_cost_contract_expiry(contract: dict[str, Any]) -> None:
    try:
        expiry = datetime.fromisoformat(contract["valid_until_utc"].replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
            raise ValueError()
    except (AttributeError, TypeError, ValueError):
        raise PipelineError("cost_hold", "expired_cost_contract", "Cost evidence must have an unexpired timezone-aware validity limit") from None


def _default_http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body_obj: dict[str, Any] | None = None,
    timeout_seconds: float = 90.0,
) -> tuple[int, dict[str, Any], bytes]:
    req_headers = {"User-Agent": "LitLangLearn-SLP/0.1"}
    if headers:
        req_headers.update(headers)
    data_bytes: bytes | None = None
    if body_obj is not None:
        data_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw = resp.read()
            status = getattr(resp, "status", 200)
            obj = json.loads(raw.decode("utf-8"))
            return status, obj, raw
    except urllib.error.HTTPError as exc:
        err_body = exc.read()
        snippet = err_body.decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {snippet}") from exc


HttpJsonFn = Callable[..., tuple[int, dict[str, Any], bytes]]


def preflight_openrouter(
    *,
    model_id: str = DEFAULT_OPENROUTER_MODEL_ID,
    api_key: str | None = None,
    base_url: str = OPENROUTER_BASE_URL,
    http_fn: HttpJsonFn | None = None,
) -> dict[str, Any]:
    """Query OpenRouter metadata (and key/credits if api_key given) without billable generation."""
    call = http_fn or _default_http_json
    _, models_payload, _ = call(f"{base_url.rstrip('/')}/models", method="GET", timeout_seconds=30.0)
    models = models_payload.get("data", []) if isinstance(models_payload, dict) else []
    match = next((m for m in models if isinstance(m, dict) and m.get("id") == model_id), None)
    if match is None:
        raise PipelineError("config_hold", "openrouter_model_not_found", f"OpenRouter model {model_id!r} not found in live /models")

    pricing = match.get("pricing") or {}
    if not pricing.get("prompt") or not pricing.get("completion"):
        raise PipelineError("config_hold", "openrouter_pricing_missing", f"OpenRouter pricing incomplete for {model_id!r}")

    out: dict[str, Any] = {
        "provider": "openrouter",
        "base_url": base_url.rstrip("/"),
        "checked_utc": utc_now_iso(),
        "model_id": match["id"],
        "canonical_slug": match.get("canonical_slug"),
        "name": match.get("name"),
        "context_length": match.get("context_length"),
        "max_completion_tokens": (match.get("top_provider") or {}).get("max_completion_tokens"),
        "pricing_usd_per_token": {
            "prompt": str(pricing["prompt"]),
            "completion": str(pricing["completion"]),
        },
        "supported_parameters": list(match.get("supported_parameters") or []),
        "key_verified": False,
        "credits": None,
        "key_info": None,
    }

    if api_key:
        auth = {"Authorization": f"Bearer {api_key}"}
        try:
            _, key_resp, _ = call(f"{base_url.rstrip('/')}/key", method="GET", headers=auth, timeout_seconds=30.0)
            kdata = key_resp.get("data", key_resp) if isinstance(key_resp, dict) else {}
            raw_lbl = kdata.get("label")
            safe_lbl = "[REDACTED_KEY_LABEL]" if isinstance(raw_lbl, str) and "sk-" in raw_lbl.lower() else raw_lbl
            out["key_info"] = {
                "label": safe_lbl,
                "limit": kdata.get("limit"),
                "limit_remaining": kdata.get("limit_remaining"),
                "usage": kdata.get("usage"),
                "is_free_tier": kdata.get("is_free_tier"),
            }
            out["key_verified"] = True
        except Exception as exc:
            raise PipelineError(
                "config_hold",
                "openrouter_auth_failed",
                _scrub_secret(f"OpenRouter /key preflight failed: {exc}", [api_key]),
            ) from exc

        try:
            _, cred_resp, _ = call(f"{base_url.rstrip('/')}/credits", method="GET", headers=auth, timeout_seconds=30.0)
            cdata = cred_resp.get("data", cred_resp) if isinstance(cred_resp, dict) else {}
            total_c = cdata.get("total_credits")
            total_u = cdata.get("total_usage")
            rem = None
            if total_c is not None and total_u is not None:
                rem = format(Decimal(str(total_c)) - Decimal(str(total_u)), "f")
            out["credits"] = {
                "total_credits_usd": str(total_c) if total_c is not None else "unknown",
                "total_usage_usd": str(total_u) if total_u is not None else "unknown",
                "remaining_usd": rem if rem is not None else "unknown",
            }
        except Exception:
            out["credits"] = {"status": "unavailable_or_restricted"}

    return out


def preflight_deepseek(
    *,
    model_id: str = DEFAULT_DEEPSEEK_MODEL_ID,
    api_key: str,
    base_url: str = DEEPSEEK_BASE_URL,
    http_fn: HttpJsonFn | None = None,
) -> dict[str, Any]:
    """Query DeepSeek direct /v1/models and /user/balance without billable generation."""
    if not api_key or not api_key.strip():
        raise PipelineError("config_hold", "missing_deepseek_key", "DeepSeek API key required for authenticated preflight")
    call = http_fn or _default_http_json
    auth = {"Authorization": f"Bearer {api_key}"}

    try:
        _, models_resp, _ = call(f"{base_url.rstrip('/')}/v1/models", method="GET", headers=auth, timeout_seconds=30.0)
    except Exception as exc:
        raise PipelineError(
            "config_hold",
            "deepseek_auth_failed",
            _scrub_secret(f"DeepSeek /v1/models preflight failed: {exc}", [api_key]),
        ) from exc

    models = models_resp.get("data", []) if isinstance(models_resp, dict) else []
    available_ids = [m.get("id") for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)]
    if model_id not in available_ids:
        raise PipelineError(
            "config_hold",
            "deepseek_model_not_found",
            f"DeepSeek model {model_id!r} not in live /v1/models: {available_ids}",
        )

    try:
        _, bal_resp, _ = call(f"{base_url.rstrip('/')}/user/balance", method="GET", headers=auth, timeout_seconds=30.0)
    except Exception as exc:
        raise PipelineError(
            "config_hold",
            "deepseek_balance_failed",
            _scrub_secret(f"DeepSeek /user/balance preflight failed: {exc}", [api_key]),
        ) from exc

    is_available = bool(bal_resp.get("is_available")) if isinstance(bal_resp, dict) else False
    return {
        "provider": "deepseek",
        "base_url": base_url.rstrip("/"),
        "checked_utc": utc_now_iso(),
        "model_id": model_id,
        "available_models": sorted(available_ids),
        "key_verified": True,
        "is_available": is_available,
        "balance_infos": bal_resp.get("balance_infos", []) if isinstance(bal_resp, dict) else [],
        "pricing_usd_per_token_peak_worst_case": dict(DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN),
        "pricing_usd_per_token_offpeak": dict(DEEPSEEK_FLASH_OFFPEAK_PRICING_USD_PER_TOKEN),
    }


def _extract_json_content_from_chat_completion(raw_resp: dict[str, Any], *, hold_stage: str) -> tuple[dict[str, Any], str]:
    choices = raw_resp.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise PipelineError(hold_stage, "malformed_provider_response", "Provider response missing choices[0]")
    msg = choices[0].get("message")
    if not isinstance(msg, dict) or not isinstance(msg.get("content"), str) or not msg["content"].strip():
        finish_reason = choices[0].get("finish_reason")
        raise PipelineError(
            hold_stage,
            "empty_provider_content",
            f"Provider response message.content is empty (finish_reason={finish_reason!r})",
        )
    content = msg["content"].strip()
    try:
        parsed = loads_strict_json(content)
    except PipelineError:
        raise
    except Exception as exc:
        raise PipelineError(hold_stage, "invalid_json_content", f"Model content is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise PipelineError(hold_stage, "invalid_json_content", "Model JSON content root must be an object")
    return parsed, content


def _compute_actual_charge_usd(
    *,
    provider: str,
    raw_resp: dict[str, Any],
    reported_cost_is_total: bool,
) -> str:
    usage = raw_resp.get("usage")
    if not isinstance(usage, dict):
        return "unknown"

    # Prefer provider-reported exact USD cost when available (e.g., OpenRouter usage.cost)
    if provider == "openrouter" and reported_cost_is_total and usage.get("cost") is not None:
        try:
            c = Decimal(str(usage["cost"]))
            if c.is_finite() and c >= Decimal("0"):
                return format(c.quantize(Decimal("0.000001"), rounding=ROUND_CEILING), "f")
        except (DecimalException, ValueError):
            pass
    # Usage * tariff is not a final charge: cache, reasoning, fees, and billing
    # semantics may differ. In particular, never release exposure on malformed
    # counts or an incomplete cost report. Reconcile later with billing evidence.
    return "unknown"


def _build_user_message(role: str, request_payload: dict[str, Any]) -> str:
    instructions = DRAFT_JSON_SCHEMA_INSTRUCTIONS if role == "draft" else CHECK_JSON_SCHEMA_INSTRUCTIONS
    payload_text = canonical_json_bytes(request_payload).decode("utf-8").rstrip("\n")
    return (
        f"{instructions}\n\n"
        f"{UNTRUSTED_PASSAGE_START}\n"
        f"{payload_text}\n"
        f"{UNTRUSTED_PASSAGE_END}"
    )


def build_live_request(
    *,
    role: str,
    provider: str,
    model_id: str,
    system_prompt: str,
    request_payload: dict[str, Any],
    settings: dict[str, Any],
    settings_sha256: str,
    base_url: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the complete request for independent costing, without I/O or secrets."""
    if not isinstance(settings_sha256, str) or not SAFE_SHA256_RE.fullmatch(settings_sha256):
        raise PipelineError("config_hold", "invalid_settings_sha256", "settings_sha256 must be 64 lowercase hex chars")
    if canonical_sha256(settings) != settings_sha256:
        raise PipelineError("config_hold", "settings_hash_mismatch", "settings_sha256 does not match canonical settings")
    if (role not in ("draft", "check") or settings.get("role") != role
            or settings.get("provider") != provider or settings.get("model_id") != model_id
            or settings.get("tools") != []):
        raise PipelineError("config_hold", "settings_identity_mismatch", "Settings must bind the role, provider, model and absence of tools")
    max_tokens = settings.get("max_tokens")
    if type(max_tokens) is not int or max_tokens <= 0:
        raise PipelineError("config_hold", "invalid_max_tokens", "max_tokens must be a positive integer")
    body: dict[str, Any] = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": _build_user_message(role, request_payload)},
        ],
        "max_tokens": max_tokens,
        "temperature": settings.get("temperature", 0.0),
    }
    if settings.get("seed") is not None:
        body["seed"] = settings["seed"]
    if provider == "openrouter":
        url = f"{(base_url or OPENROUTER_BASE_URL).rstrip('/')}/chat/completions"
        if settings.get("response_format_type") == "json_schema" and role == "draft":
            body["response_format"] = {"type": "json_schema", "json_schema": OPENROUTER_DRAFT_RESPONSE_SCHEMA}
        else:
            body["response_format"] = {"type": "json_object"}
        if settings.get("reasoning") is not None:
            body["reasoning"] = settings["reasoning"]
    elif provider == "deepseek":
        url = f"{(base_url or DEEPSEEK_BASE_URL).rstrip('/')}/chat/completions"
        body["response_format"] = {"type": "json_object"}
        if settings.get("thinking") is not None:
            body["thinking"] = settings["thinking"]
    else:
        raise PipelineError("config_hold", "unsupported_provider", f"Unsupported live provider: {provider!r}")
    return url, deepcopy(body)


def execute_budgeted_live_call(
    *,
    ledger: BudgetLedger,
    private_root: Path,
    candidate_id: str,
    role: str,
    call_kind: str,
    attempt_id: str,
    item_ids: list[str],
    provider: str,
    model_id: str,
    api_key: str,
    system_prompt: str,
    request_payload: dict[str, Any],
    settings: dict[str, Any],
    settings_sha256: str,
    input_usd_per_token: str,
    output_usd_per_token: str,
    cost_contract: dict[str, Any] | None = None,
    cache_hit_usd_per_token: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float = 120.0,
    http_fn: HttpJsonFn | None = None,
) -> tuple[ModelCallResult, dict[str, Any]]:
    """Reserve a reviewed cost ceiling before HTTP and retain unknown exposure.

    cache_hit_usd_per_token is retained for caller compatibility only; tariff-based
    estimates no longer reconcile actual charges. See providers-cost-contract.md.
    """
    hold_stage = "check_hold" if role == "check" else "draft_hold"
    settings = deepcopy(settings)
    cost_contract = deepcopy(cost_contract)
    url, body = build_live_request(
        role=role, provider=provider, model_id=model_id, system_prompt=system_prompt,
        request_payload=request_payload, settings=settings, settings_sha256=settings_sha256, base_url=base_url,
    )
    upper_bound = estimate_call_upper_bound_usd(
        cost_contract=cost_contract, url=url, body=body, settings_sha256=settings_sha256,
        input_usd_per_token=input_usd_per_token,
        output_usd_per_token=output_usd_per_token,
    )
    ledger.summarize()  # Reload durable state; do not resume after a reported bound breach.
    if any(e.get("diagnostic_code") == "provider_cost_bound_exceeded" for e in ledger.entries):
        raise PipelineError("cost_hold", "prior_cost_bound_breach", "This ledger contains a cost-bound breach; independent review is required")

    # 1. Durable reservation BEFORE any network request (C01-F01 / NFR-06)
    ledger.reserve_call(
        attempt_id=attempt_id,
        candidate_id=candidate_id,
        role=role,
        call_kind=call_kind,
        item_ids=item_ids,
        provider=provider,
        model_id=model_id,
        estimated_upper_bound_usd=upper_bound,
        settings_sha256=settings_sha256,
        prompt_sha256=canonical_sha256(system_prompt),
    )
    headers = {"Authorization": f"Bearer {api_key}"}
    if provider == "openrouter":
        headers["X-Title"] = "LitLangLearn-SLP-Unit3"

    # Save private request traffic (NO Authorization header / NO key!)
    traffic_dir = assert_safe_subpath(Path(private_root), Path("runs") / candidate_id / "traffic", hold_stage=hold_stage)
    traffic_dir.mkdir(parents=True, exist_ok=True)
    req_record = {
        "attempt_id": attempt_id,
        "candidate_id": candidate_id,
        "role": role,
        "provider": provider,
        "model_id": model_id,
        "url": url,
        "settings": settings,
        "settings_sha256": settings_sha256,
        "estimated_upper_bound_usd": upper_bound,
        "cost_contract": cost_contract,
        "cost_contract_sha256": canonical_sha256(cost_contract),
        "started_utc": utc_now_iso(),
        "body": body,
    }
    req_path = traffic_dir / f"{attempt_id}.request.json"
    req_sha, _ = write_canonical_json_atomic(req_path, req_record)

    call = http_fn or _default_http_json
    t0 = time.monotonic()
    reconciled = False
    try:
        _check_cost_contract_expiry(cost_contract)
        status, raw_resp, raw_bytes = call(
            url,
            method="POST",
            headers=headers,
            body_obj=body,
            timeout_seconds=timeout_seconds,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        resp_record = {
            "attempt_id": attempt_id,
            "http_status": status,
            "finished_utc": utc_now_iso(),
            "latency_ms": latency_ms,
            "provider_response": raw_resp,
        }
        resp_path = traffic_dir / f"{attempt_id}.response.json"
        resp_file_sha, _ = write_canonical_json_atomic(resp_path, resp_record)

        actual_usd = _compute_actual_charge_usd(
            provider=provider,
            raw_resp=raw_resp,
            reported_cost_is_total=cost_contract["reported_cost_is_total"],
        )
        if actual_usd != "unknown" and Decimal(actual_usd) > Decimal(upper_bound):
            ledger.reconcile_call(attempt_id, outcome="fail", actual_charge_usd=actual_usd,
                                  diagnostic_code="provider_cost_bound_exceeded")
            reconciled = True
            raise PipelineError("cost_hold", "provider_cost_bound_exceeded", "Provider exceeded the reviewed bound; stop and re-review billing evidence")
        if not 200 <= status < 300:
            raise PipelineError(hold_stage, "provider_http_status", "Provider returned a non-success HTTP status")
        parsed_payload, _ = _extract_json_content_from_chat_completion(raw_resp, hold_stage=hold_stage)
        session_id = str(raw_resp.get("id") or f"{provider}-{uuid.uuid4().hex[:12]}")
        returned_model = str(raw_resp.get("model") or model_id)
        usage = raw_resp.get("usage") if isinstance(raw_resp.get("usage"), dict) else None

        ledger.reconcile_call(
            attempt_id,
            outcome="pass",
            actual_charge_usd=actual_usd,
            diagnostic_code="live_call_ok",
        )
        reconciled = True

        result = ModelCallResult(
            response_payload=parsed_payload,
            response_sha256=canonical_sha256(parsed_payload),
            provider=provider,
            model_id=model_id,
            session_id=session_id,
            mode="live",
            usage=usage,
            latency_ms=latency_ms,
            charged_usd=actual_usd,
        )
        meta = {
            "attempt_id": attempt_id,
            "request_path": str(req_path),
            "request_sha256": req_sha,
            "response_path": str(resp_path),
            "response_file_sha256": resp_file_sha,
            "returned_model": returned_model,
            "estimated_upper_bound_usd": upper_bound,
            "cost_contract_sha256": canonical_sha256(cost_contract),
            "charged_usd": actual_usd,
            "latency_ms": latency_ms,
            "usage": usage,
        }
        return result, meta
    except PipelineError as exc:
        if not reconciled:
            # Parse/status failure: retain the full reservation conservatively.
            ledger.reconcile_call(
                attempt_id,
                outcome="fail",
                actual_charge_usd="unknown",
                diagnostic_code=exc.diagnostic_code,
            )
            reconciled = True
        raise
    except Exception as exc:
        if not reconciled:
            is_timeout = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
            ledger.reconcile_call(
                attempt_id,
                outcome="timeout" if is_timeout else "fail",
                actual_charge_usd="unknown",
                diagnostic_code="provider_timeout" if is_timeout else "provider_http_error",
            )
            reconciled = True
        safe_msg = _scrub_secret(str(exc), [api_key])
        raise PipelineError(hold_stage, "provider_call_failed", f"{provider} call {attempt_id} failed: {safe_msg}") from exc
