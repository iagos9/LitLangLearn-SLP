"""C02 cost-bound regressions. All prices/evidence/transports are synthetic."""
from copy import deepcopy
from decimal import Decimal, localcontext
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from slp_pipeline.canonical import PipelineError, canonical_sha256
from slp_pipeline.ledger import BudgetLedger
from slp_pipeline.providers import (
    build_live_execution_settings, build_live_request, estimate_call_upper_bound_usd,
    execute_budgeted_live_call,
)
from test_providers import synthetic_cost_contract


class TestProviderCostBounds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="slp-cost-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ledger = BudgetLedger(self.root / "ledger.json")
        settings, sha = build_live_execution_settings(
            role="draft", provider="openrouter", model_id="synthetic-model",
            max_tokens=2048, temperature=0.2, response_format_type="json_schema",
            reasoning_config={"max_tokens": 4096},
        )
        self.kw = dict(
            ledger=self.ledger, private_root=self.root, candidate_id="synthetic-candidate",
            role="draft", call_kind="initial", attempt_id="synthetic-1", item_ids=["item-1"],
            provider="openrouter", model_id="synthetic-model", api_key="synthetic-secret-never-log",
            system_prompt="Synthetic system prompt", request_payload={"items": ["漢字🙂 x!" * 100]},
            settings=settings, settings_sha256=sha,
            input_usd_per_token="0.000001", output_usd_per_token="0.000002",
        )
        self.contract = synthetic_cost_contract(**{
            k: self.kw[k] for k in ("settings", "settings_sha256", "system_prompt", "request_payload",
                                    "input_usd_per_token", "output_usd_per_token")
        })
        # (100000 * .000001 + (2048 + 4096) * .000002) * 1.25 + .001
        self.expected_bound = Decimal("0.141360")
        self.transport = Mock(return_value=self.response({"cost": "0.01"}))

    @staticmethod
    def response(usage, content='{"items": []}', status=200):
        return status, {"id": "synthetic-response", "model": "synthetic-model", "usage": usage,
                        "choices": [{"message": {"content": content}, "finish_reason": "stop"}]}, b"{}"

    def execute(self, **overrides):
        args = dict(self.kw, cost_contract=self.contract, http_fn=self.transport)
        args.update(overrides)
        return execute_budgeted_live_call(**args)

    def bound(self, contract=None):
        url, body = build_live_request(**{
            k: self.kw[k] for k in ("role", "provider", "model_id", "system_prompt", "request_payload",
                                    "settings", "settings_sha256")
        })
        return estimate_call_upper_bound_usd(
            cost_contract=self.contract if contract is None else contract,
            url=url, body=body, settings_sha256=self.kw["settings_sha256"],
            input_usd_per_token=self.kw["input_usd_per_token"],
            output_usd_per_token=self.kw["output_usd_per_token"],
        )

    def assert_no_call_hold(self, code=None, **overrides):
        with self.assertRaises(PipelineError) as cm:
            self.execute(**overrides)
        if code:
            self.assertEqual(cm.exception.diagnostic_code, code)
        self.transport.assert_not_called()
        self.assertEqual(self.ledger.summarize()["total_calls"], 0)

    def test_missing_contract_blocks_legacy_caller_before_reservation(self):
        self.assert_no_call_hold("missing_cost_contract", cost_contract=None)

    def test_contract_covers_schema_reasoning_fees_and_durable_reservation(self):
        def post(url, **kwargs):
            body = kwargs["body_obj"]
            self.assertEqual(body["response_format"]["type"], "json_schema")
            self.assertEqual(body["reasoning"], {"max_tokens": 4096})
            self.assertEqual(canonical_sha256({"url": url, "body": body}), self.contract["request_sha256"])
            snap = BudgetLedger(self.root / "ledger.json").summarize()
            self.assertEqual(Decimal(snap["total_exposure_usd"]), self.expected_bound)
            return self.response({"cost": "0.0100001"})
        result, meta = self.execute(http_fn=post)
        self.assertEqual(Decimal(meta["estimated_upper_bound_usd"]), self.expected_bound)
        self.assertEqual(result.charged_usd, "0.010001")
        saved = json.loads(Path(meta["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["cost_contract"], self.contract)
        self.assertEqual(meta["cost_contract_sha256"], canonical_sha256(self.contract))
        self.assertEqual(self.ledger.entries[0]["settings_sha256"], self.kw["settings_sha256"])

    def test_bound_rounds_up_independently_of_decimal_context(self):
        contract = dict(self.contract, fixed_fee_usd="0.001000000001")
        with localcontext() as ctx:
            ctx.prec = 6
            self.assertEqual(self.bound(contract), "0.141361")

    def test_invalid_contract_numbers_evidence_and_expiry_fail_closed(self):
        bad_fields = {
            "max_input_tokens": [True, -1, 0, 3.5, "1000", 10**10, None],
            "max_billable_output_tokens": [True, -1, 0, 2047, None],
            "input_usd_per_token": ["NaN", "Infinity", "-1", True, "0.0000001", "1e10000"],
            "output_usd_per_token": ["sNaN", "-Infinity", None],
            "fee_multiplier": ["0.99", "NaN", "-2", True],
            "fixed_fee_usd": ["-1", "Infinity", None],
            "evidence_ref": ["", "  ", None],
            "evidence_sha256": ["", "x" * 64, None],
            "valid_until_utc": ["2000-01-01T00:00:00Z", "2099-01-01T00:00:00", "bad", None],
            "reported_cost_is_total": [1, "true", None],
        }
        for field, values in bad_fields.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assert_no_call_hold(cost_contract=dict(self.contract, **{field: value}))
        for field in self.contract:
            with self.subTest(missing=field):
                c = dict(self.contract)
                del c[field]
                self.assert_no_call_hold("invalid_cost_contract", cost_contract=c)

    def test_request_or_settings_changes_invalidate_contract(self):
        for changes in (
            {"system_prompt": "different"}, {"request_payload": {"items": ["different"]}},
            {"base_url": "https://synthetic.invalid"},
        ):
            with self.subTest(changes=changes):
                self.assert_no_call_hold("cost_contract_mismatch", **changes)
        settings = deepcopy(self.kw["settings"])
        settings["reasoning"] = {"max_tokens": 10000}
        self.assert_no_call_hold("cost_contract_mismatch", settings=settings, settings_sha256=canonical_sha256(settings))
        with patch("slp_pipeline.providers.OPENROUTER_DRAFT_RESPONSE_SCHEMA", {"changed": True}):
            self.assert_no_call_hold("cost_contract_mismatch")

    def test_invalid_identity_or_max_tokens_block_before_reserving(self):
        self.assert_no_call_hold("settings_identity_mismatch", provider="deepseek")
        self.assert_no_call_hold("settings_identity_mismatch", model_id="different")
        for bad in [True, "2048", 0, -1]:
            settings = dict(self.kw["settings"], max_tokens=bad)
            self.assert_no_call_hold("invalid_max_tokens", settings=settings, settings_sha256=canonical_sha256(settings))

    def test_exact_remaining_cap_passes_and_one_microdollar_over_blocks(self):
        self.ledger.reserve_call(attempt_id="prior", candidate_id="prior", role="check", call_kind="initial",
                                 item_ids=["prior"], provider="synthetic", model_id="synthetic",
                                 estimated_upper_bound_usd="0.858641")
        with self.assertRaises(PipelineError) as cm:
            self.execute()
        self.assertEqual(cm.exception.diagnostic_code, "aggregate_cap_exceeded")
        self.transport.assert_not_called()
        self.ledger.reconcile_call("prior", outcome="pass", actual_charge_usd="0.858640")
        self.execute()
        self.transport.assert_called_once()

    def test_unknown_cost_retains_full_reservation_and_blocks_later_over_cap(self):
        self.transport.return_value = self.response({"prompt_tokens": 1, "completion_tokens": 1})
        result, _ = self.execute()
        self.assertEqual(result.charged_usd, "unknown")
        self.assertEqual(Decimal(self.ledger.summarize()["total_exposure_usd"]), self.expected_bound)
        # A different candidate still shares the same USD1 ledger.
        expensive = dict(self.contract, fixed_fee_usd="0.9")
        with self.assertRaises(PipelineError) as cm:
            self.execute(candidate_id="second", attempt_id="second", cost_contract=expensive)
        self.assertEqual(cm.exception.diagnostic_code, "aggregate_cap_exceeded")
        self.transport.assert_called_once()

    def test_malformed_or_incomplete_cost_never_releases_exposure(self):
        for cost in [True, -1, "NaN", "Infinity", "oops", None]:
            with self.subTest(cost=cost):
                self.transport.return_value = self.response({"cost": cost, "prompt_tokens": -1,
                                                           "completion_tokens": True, "prompt_cache_hit_tokens": 9999})
                ledger = BudgetLedger(self.root / f"malformed-{str(cost)}.json")
                result, _ = self.execute(ledger=ledger)
                self.assertEqual(result.charged_usd, "unknown")
                self.assertEqual(Decimal(ledger.summarize()["total_exposure_usd"]), self.expected_bound)
        self.transport.return_value = self.response({"cost": "0"})
        result, _ = self.execute(cost_contract=dict(self.contract, reported_cost_is_total=False))
        self.assertEqual(result.charged_usd, "unknown")

    def test_timeout_parse_http_and_disk_failures_retain_exposure(self):
        cases = [TimeoutError("synthetic-secret-never-log"), RuntimeError("HTTP unavailable"),
                 self.response({"cost": "0.01"}, content="not JSON"),
                 self.response({"cost": "0.01"}, status=503)]
        for i, case in enumerate(cases):
            with self.subTest(case=i):
                ledger = BudgetLedger(self.root / f"failure-{i}.json")
                self.transport.side_effect = case if isinstance(case, Exception) else None
                if not isinstance(case, Exception):
                    self.transport.return_value = case
                with self.assertRaises(PipelineError) as cm:
                    self.execute(ledger=ledger)
                self.assertNotIn(self.kw["api_key"], str(cm.exception))
                self.assertEqual(Decimal(ledger.summarize()["total_exposure_usd"]), self.expected_bound)
        self.transport.reset_mock(side_effect=True)
        with patch("slp_pipeline.providers.write_canonical_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.execute()
        self.transport.assert_not_called()
        self.assertEqual(Decimal(self.ledger.summarize()["total_exposure_usd"]), self.expected_bound)

    def test_bound_breach_records_full_charge_and_stops_this_and_next_call(self):
        self.transport.return_value = self.response({"cost": "0.2"})
        with self.assertRaises(PipelineError) as cm:
            self.execute()
        self.assertEqual(cm.exception.diagnostic_code, "provider_cost_bound_exceeded")
        self.assertEqual(Decimal(self.ledger.summarize()["known_charges_usd"]), Decimal("0.2"))
        with self.assertRaises(PipelineError) as cm:
            self.execute(attempt_id="next", item_ids=["item-2"])
        self.assertEqual(cm.exception.diagnostic_code, "prior_cost_bound_breach")
        self.transport.assert_called_once()

    def test_expiry_after_reservation_still_prevents_http(self):
        with patch("slp_pipeline.providers._check_cost_contract_expiry", side_effect=[
            None, PipelineError("cost_hold", "expired_cost_contract", "synthetic expiry"),
        ]):
            with self.assertRaises(PipelineError) as cm:
                self.execute()
        self.assertEqual(cm.exception.diagnostic_code, "expired_cost_contract")
        self.transport.assert_not_called()
        self.assertEqual(Decimal(self.ledger.summarize()["total_exposure_usd"]), self.expected_bound)

    def test_failed_reservation_never_reaches_transport(self):
        with patch.object(self.ledger, "reserve_call", side_effect=OSError("synthetic write failure")):
            with self.assertRaises(OSError):
                self.execute()
        self.transport.assert_not_called()
        self.assertEqual(self.ledger.summarize()["total_calls"], 0)

    def test_deepseek_tariff_estimate_cannot_release_exposure(self):
        settings, sha = build_live_execution_settings(
            role="check", provider="deepseek", model_id="synthetic-deepseek",
            max_tokens=2048, temperature=0, response_format_type="json_object",
            thinking_config={"type": "enabled"},
        )
        contract = synthetic_cost_contract(
            settings=settings, settings_sha256=sha, system_prompt=self.kw["system_prompt"],
            request_payload=self.kw["request_payload"], input_usd_per_token=self.kw["input_usd_per_token"],
            output_usd_per_token=self.kw["output_usd_per_token"],
        )
        self.transport.return_value = self.response({"prompt_tokens": 100, "completion_tokens": 50,
                                                   "prompt_cache_hit_tokens": 100, "prompt_cache_miss_tokens": 0})
        result, _ = self.execute(role="check", provider="deepseek", model_id="synthetic-deepseek",
                                 settings=settings, settings_sha256=sha, cost_contract=contract,
                                 cache_hit_usd_per_token="0")
        self.assertEqual(result.charged_usd, "unknown")
        self.assertEqual(Decimal(self.ledger.summarize()["total_exposure_usd"]), self.expected_bound)

    def test_zero_cost_requires_explicit_complete_cost_report(self):
        self.transport.return_value = self.response({"cost": "0"})
        result, _ = self.execute()
        self.assertEqual(result.charged_usd, "0.000000")
        self.assertEqual(Decimal(self.ledger.summarize()["total_exposure_usd"]), Decimal("0"))


if __name__ == "__main__":
    unittest.main()
