"""Residual C01 acceptance regressions; fixtures only, no network calls."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from slp_pipeline.canonical import PipelineError
from slp_pipeline.check import (
    CHECK_SYSTEM_PROMPT, canonical_sha256, verify_checker_receipt_for_candidate,
    validate_and_build_checker_receipt,
)
from slp_pipeline.ledger import BudgetLedger


class TestIntegrationClosures(unittest.TestCase):
    def test_stale_save_cannot_erase_reservations_or_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.json"
            first, stale = BudgetLedger(path), BudgetLedger(path)
            first.reserve_call(attempt_id="one", candidate_id="a", role="draft",
                               call_kind="initial", item_ids=["i"], provider="fixture",
                               model_id="fixture", estimated_upper_bound_usd="0.60")
            stale.save()
            self.assertEqual(BudgetLedger(path).summarize()["total_exposure_usd"], "0.60")
            first.reconcile_call("one", outcome="pass", actual_charge_usd="0.10")
            stale.save()
            current = BudgetLedger(path).summarize()
            self.assertEqual(current["total_actual_usd"], "0.10")
            self.assertEqual(current["total_calls"], 1)
            self.assertEqual(current["revision"], 2)

    def test_live_receipt_requires_complete_independent_execution_contract(self):
        request = {
            "prompt_sha256": canonical_sha256(CHECK_SYSTEM_PROMPT),
            "payload_sha256": "a" * 64,
            "requested_item_ids": ["i"], "blind_input_sha256s": {"i": "b" * 64},
            "allowed_options_by_item": {"i": ["o"]},
        }
        receipt = validate_and_build_checker_receipt(
            check_request=request, response_payload={"items": [{"item_id": "i",
                "decision": "abstain", "chosen_option_id": None,
                "evidence": "Synthetic contract test only.", "observed_flags": []}]},
            candidate_id="a", candidate_sha256="c" * 64, mode="live",
            code_revision="fixture-code", provider="fixture-provider", model_id="fixture-model",
            session_id="fixture-session", settings_sha256="d" * 64,
        )
        contract = {k: receipt[k] for k in ("provider", "model_id", "settings_sha256", "code_revision", "mode")}
        for bad in (None, {}, {"provider": "fixture-provider"}, dict(contract, model_id=None)):
            with self.subTest(contract=bad):
                with self.assertRaises(PipelineError) as caught:
                    verify_checker_receipt_for_candidate(receipt, request, "a", expected_checker_contract=bad)
                self.assertEqual(caught.exception.diagnostic_code, "missing_live_checker_contract")
        self.assertEqual(len(verify_checker_receipt_for_candidate(
            receipt, request, "a", expected_checker_contract=contract)), 1)
        wrong = dict(contract, model_id="different-model")
        with self.assertRaises(PipelineError) as caught:
            verify_checker_receipt_for_candidate(receipt, request, "a", expected_checker_contract=wrong)
        self.assertEqual(caught.exception.diagnostic_code, "checker_provenance_mismatch")
        malformed = copy.deepcopy(receipt)
        malformed["settings_sha256"] = "not-a-hash"
        with self.assertRaises(PipelineError) as caught:
            verify_checker_receipt_for_candidate(malformed, request, "a", expected_checker_contract=contract)
        self.assertEqual(caught.exception.diagnostic_code, "incomplete_checker_provenance")
