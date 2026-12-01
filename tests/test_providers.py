"""Offline unit tests for A20 live provider preflight, credential loading, and budgeted adapters.

Zero network calls; uses mocked HTTP transport functions to verify:
- Secure local credential loading from <PRIVATE_ROOT>/credentials.env and env vars
- Zero secret leakage in error messages, traffic files, or receipts
- OpenRouter and DeepSeek preflight metadata parsing and failure holds
- Reserve-before-call ordering, timeout unknown-cost reconciliation, and live C01-r2 contract binding
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from slp_pipeline.canonical import PipelineError, canonical_sha256
from slp_pipeline.check import (
    CHECK_SYSTEM_PROMPT,
    validate_and_build_checker_receipt,
    verify_checker_receipt_for_candidate,
)
from slp_pipeline.ledger import BudgetLedger
from slp_pipeline.providers import (
    DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN,
    OPENROUTER_QWEN35_FLASH_DEFAULT_PRICING_USD_PER_TOKEN,
    build_expected_checker_contract,
    build_live_execution_settings,
    build_live_request,
    execute_budgeted_live_call,
    load_private_credentials,
    preflight_deepseek,
    preflight_openrouter,
)


def synthetic_cost_contract(*, settings, settings_sha256, system_prompt, request_payload,
                            input_usd_per_token, output_usd_per_token, base_url=None):
    """Fictional billing ceilings for mocked transports ONLY; never live evidence."""
    url, body = build_live_request(
        role=settings["role"], provider=settings["provider"], model_id=settings["model_id"],
        system_prompt=system_prompt, request_payload=request_payload, settings=settings,
        settings_sha256=settings_sha256, base_url=base_url,
    )
    return {
        "schema": "slp.provider_cost_contract.v1",
        "request_sha256": canonical_sha256({"url": url, "body": body}),
        "settings_sha256": settings_sha256,
        "evidence_ref": "synthetic offline test; NOT provider evidence",
        "evidence_sha256": canonical_sha256("synthetic billing evidence"),
        "valid_until_utc": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "max_input_tokens": 100_000,
        "max_billable_output_tokens": settings["max_tokens"] + 4096,
        "input_usd_per_token": input_usd_per_token,
        "output_usd_per_token": output_usd_per_token,
        "fee_multiplier": "1.25",
        "fixed_fee_usd": "0.001",
        "reported_cost_is_total": settings["provider"] == "openrouter",
    }


class TestProvidersOffline(unittest.TestCase):
    def test_credentials_loading_missing_and_env_file_precedence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-cred-") as td:
            priv = Path(td) / "private-run"
            priv.mkdir()
            with self.assertRaises(PipelineError) as cm:
                load_private_credentials(priv, environ={})
            self.assertEqual(cm.exception.hold_stage, "config_hold")
            self.assertEqual(cm.exception.diagnostic_code, "missing_provider_credentials")

            (priv / "credentials.env").write_text(
                "# local keys\nOPENROUTER_API_KEY='sk-or-test-123456'\nDEEPSEEK_API_KEY=sk-ds-test-789012\n",
                encoding="utf-8",
            )
            creds = load_private_credentials(priv, environ={})
            self.assertEqual(creds["OPENROUTER_API_KEY"], "sk-or-test-123456")
            self.assertEqual(creds["DEEPSEEK_API_KEY"], "sk-ds-test-789012")

            # Process environment overrides file
            creds_env = load_private_credentials(priv, environ={"OPENROUTER_API_KEY": "sk-or-override-999"})
            self.assertEqual(creds_env["OPENROUTER_API_KEY"], "sk-or-override-999")
            self.assertEqual(creds_env["DEEPSEEK_API_KEY"], "sk-ds-test-789012")

    def test_preflight_openrouter_and_deepseek_scrub_secrets(self) -> None:
        def fake_or(url: str, *, method: str = "GET", headers=None, body_obj=None, timeout_seconds=30.0):
            if url.endswith("/models"):
                return 200, {
                    "data": [{
                        "id": "qwen/qwen3.5-flash-02-23",
                        "canonical_slug": "qwen/qwen3.5-flash-20260224",
                        "name": "Qwen: Qwen3.5-Flash",
                        "context_length": 1000000,
                        "pricing": {"prompt": "0.000000065", "completion": "0.00000026"},
                        "top_provider": {"max_completion_tokens": 65536},
                        "supported_parameters": ["max_tokens", "response_format", "structured_outputs", "reasoning"],
                    }]
                }, b"{}"
            if url.endswith("/key"):
                return 200, {"data": {"label": "pilot", "limit": 5, "limit_remaining": 4.5, "usage": 0.5, "is_free_tier": False}}, b"{}"
            if url.endswith("/credits"):
                return 200, {"data": {"total_credits": 5.0, "total_usage": 0.5}}, b"{}"
            raise AssertionError(url)

        or_meta = preflight_openrouter(api_key="sk-or-secret-xyz", http_fn=fake_or)
        self.assertTrue(or_meta["key_verified"])
        self.assertEqual(or_meta["credits"]["remaining_usd"], "4.5")
        self.assertNotIn("sk-or-secret-xyz", str(or_meta))

        def fake_ds(url: str, *, method: str = "GET", headers=None, body_obj=None, timeout_seconds=30.0):
            if url.endswith("/v1/models"):
                return 200, {"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]}, b"{}"
            if url.endswith("/user/balance"):
                return 200, {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "3.00"}]}, b"{}"
            raise AssertionError(url)

        ds_meta = preflight_deepseek(api_key="sk-ds-secret-abc", http_fn=fake_ds)
        self.assertTrue(ds_meta["key_verified"])
        self.assertTrue(ds_meta["is_available"])
        self.assertNotIn("sk-ds-secret-abc", str(ds_meta))

        # Auth error must scrub key from message
        def fake_fail(url: str, **kwargs):
            raise RuntimeError("Bad auth for key sk-ds-secret-abc")

        with self.assertRaises(PipelineError) as cm:
            preflight_deepseek(api_key="sk-ds-secret-abc", http_fn=fake_fail)
        self.assertEqual(cm.exception.diagnostic_code, "deepseek_auth_failed")
        self.assertNotIn("sk-ds-secret-abc", str(cm.exception))

    def test_budgeted_live_call_reserve_before_http_no_leak_and_live_contract(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slp-live-sim-") as td:
            priv = Path(td) / "priv"
            priv.mkdir()
            ledger = BudgetLedger(priv / "budget-ledger.json")
            secret = "sk-ds-super-secret-value"

            settings, settings_sha = build_live_execution_settings(
                role="check",
                provider="deepseek",
                model_id="deepseek-flash",
                max_tokens=2048,
                temperature=0.0,
                response_format_type="json_object",
                thinking_config={"type": "disabled"},
            )
            contract = build_expected_checker_contract(
                provider="deepseek",
                model_id="deepseek-flash",
                settings_sha256=settings_sha,
                code_revision="d97a0d146d3c31bc013fbcec030bf4f57d134b2c",
                mode="live",
            )

            seen_during_http: dict[str, object] = {}

            def fake_post(url: str, *, method: str = "POST", headers=None, body_obj=None, timeout_seconds=120.0):
                # Prove reservation was ALREADY durably written before HTTP call!
                snap = BudgetLedger(priv / "budget-ledger.json").summarize()
                seen_during_http["total_calls"] = snap["total_calls"]
                seen_during_http["total_actual_usd"] = snap["total_actual_usd"]
                seen_during_http["has_tools"] = "tools" in (body_obj or {})
                seen_during_http["thinking"] = (body_obj or {}).get("thinking")
                payload = {
                    "items": [{
                        "item_id": "item-1",
                        "decision": "choose",
                        "chosen_option_id": "opt-1",
                        "evidence": "Passage explicitly supports option 1.",
                        "observed_flags": [],
                    }]
                }
                return 200, {
                    "id": "chatcmpl-ds-123",
                    "model": "deepseek-flash",
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": __import__("json").dumps(payload)}}],
                    "usage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 1000, "completion_tokens": 200},
                }, b"{}"

            res, meta = execute_budgeted_live_call(
                ledger=ledger,
                private_root=priv,
                candidate_id="cand-a",
                role="check",
                call_kind="initial",
                attempt_id="chk-a-01",
                item_ids=["item-1"],
                provider="deepseek",
                model_id="deepseek-flash",
                api_key=secret,
                system_prompt=CHECK_SYSTEM_PROMPT,
                request_payload={"protocol_version": "slp.blind-batch.v1", "items": []},
                settings=settings,
                settings_sha256=settings_sha,
                input_usd_per_token=DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN["prompt_cache_miss"],
                output_usd_per_token=DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN["completion"],
                cache_hit_usd_per_token=DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN["prompt_cache_hit"],
                cost_contract=synthetic_cost_contract(
                    settings=settings, settings_sha256=settings_sha, system_prompt=CHECK_SYSTEM_PROMPT,
                    request_payload={"protocol_version": "slp.blind-batch.v1", "items": []},
                    input_usd_per_token=DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN["prompt_cache_miss"],
                    output_usd_per_token=DEEPSEEK_FLASH_PEAK_PRICING_USD_PER_TOKEN["completion"],
                ),
                http_fn=fake_post,
            )
            self.assertEqual(seen_during_http["total_calls"], 1)
            self.assertEqual(seen_during_http["total_actual_usd"], "unknown")
            self.assertFalse(seen_during_http["has_tools"])
            self.assertEqual(seen_during_http["thinking"], {"type": "disabled"})

            # Verify saved private traffic has zero secret leakage
            req_txt = Path(meta["request_path"]).read_text(encoding="utf-8")
            resp_txt = Path(meta["response_path"]).read_text(encoding="utf-8")
            self.assertNotIn(secret, req_txt)
            self.assertNotIn(secret, resp_txt)

            # Verify live receipt passes C01-r2 strict live contract verification
            check_req = {
                "prompt_sha256": canonical_sha256(CHECK_SYSTEM_PROMPT),
                "payload_sha256": "a" * 64,
                "requested_item_ids": ["item-1"],
                "blind_input_sha256s": {"item-1": "b" * 64},
                "allowed_options_by_item": {"item-1": ["opt-1", "opt-2", "opt-3", "opt-4"]},
            }
            receipt = validate_and_build_checker_receipt(
                check_request=check_req,
                response_payload=res.response_payload,
                candidate_id="cand-a",
                candidate_sha256="c" * 64,
                mode="live",
                code_revision=contract["code_revision"],
                provider=res.provider,
                model_id=res.model_id,
                session_id=res.session_id,
                settings_sha256=settings_sha,
                usage=res.usage,
                latency_ms=res.latency_ms,
                charged_usd=res.charged_usd,
            )
            verified = verify_checker_receipt_for_candidate(
                receipt, check_req, "cand-a", expected_checker_contract=contract,
            )
            self.assertIn("item-1", verified)

            # Verify timeout reconciles as unknown and retains reserved exposure
            or_settings, or_sha = build_live_execution_settings(
                role="draft",
                provider="openrouter",
                model_id="qwen/qwen3.5-flash-02-23",
                max_tokens=2048,
                temperature=0.2,
                response_format_type="json_schema",
                reasoning_config={"effort": "none"},
            )
            def fake_timeout(url: str, **kwargs):
                raise TimeoutError(f"timed out using {secret}")

            with self.assertRaises(PipelineError) as cm_t:
                execute_budgeted_live_call(
                    ledger=ledger,
                    private_root=priv,
                    candidate_id="cand-a",
                    role="draft",
                    call_kind="initial",
                    attempt_id="dft-a-timeout",
                    item_ids=["item-1"],
                    provider="openrouter",
                    model_id="qwen/qwen3.5-flash-02-23",
                    api_key=secret,
                    system_prompt="Draft system prompt",
                    request_payload={"items": []},
                    settings=or_settings,
                    settings_sha256=or_sha,
                    input_usd_per_token=OPENROUTER_QWEN35_FLASH_DEFAULT_PRICING_USD_PER_TOKEN["prompt"],
                    output_usd_per_token=OPENROUTER_QWEN35_FLASH_DEFAULT_PRICING_USD_PER_TOKEN["completion"],
                    cost_contract=synthetic_cost_contract(
                        settings=or_settings, settings_sha256=or_sha, system_prompt="Draft system prompt",
                        request_payload={"items": []},
                        input_usd_per_token=OPENROUTER_QWEN35_FLASH_DEFAULT_PRICING_USD_PER_TOKEN["prompt"],
                        output_usd_per_token=OPENROUTER_QWEN35_FLASH_DEFAULT_PRICING_USD_PER_TOKEN["completion"],
                    ),
                    http_fn=fake_timeout,
                )
            self.assertEqual(cm_t.exception.diagnostic_code, "provider_call_failed")
            self.assertNotIn(secret, str(cm_t.exception))
            summary = ledger.summarize()
            self.assertEqual(summary["total_calls"], 2)
            self.assertEqual(summary["total_actual_usd"], "unknown")
            self.assertGreater(float(summary["unresolved_reservations_usd"]), 0.0)
            self.assertEqual(summary["by_candidate"]["cand-a"]["failed_calls"], 1)


if __name__ == "__main__":
    unittest.main()
