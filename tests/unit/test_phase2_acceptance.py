"""Testable Phase 2 acceptance guards (R6): docs and R3 stays dark."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _text(rel):
    return (ROOT / rel).read_text()


class TestDocsAreUpdated:
    def test_protocol_snapshot_doc_states_miner_burned_as_incentive_burn(self):
        text = _text("kb/protocol-snapshot.md")
        assert "MinerBurned" in text
        assert "owner_incentive_diagnostic" in text
        assert "r_alpha" in text
        # the old owner-hotkey-incentive claim must be corrected
        assert "Incentive burn is unchanged" not in text
        assert "from the owner-hotkey neuron's metagraph" not in text

    def test_metrics_reference_mentions_miner_burned_or_the_diagnostic(self):
        text = _text("kb/metrics-reference.md")
        assert "MinerBurned" in text or "compute_owner_incentive_diagnostic" in text

    def test_handoff_mentions_miner_burned(self):
        text = _text(".kiro/steering/handoff.md")
        assert "MinerBurned" in text

    def test_validate_chain_assumptions_uses_miner_burned_not_owner_i(self):
        text = _text("scripts/validate_chain_assumptions.py")
        assert "MinerBurned" in text
        assert "compute_incentive_burn" not in text


class TestR3StaysDark:
    def test_collector_has_no_payout_map_reads(self):
        text = _text("lambda/src/subnet_collector/handler.py")
        for forbidden in ("AlphaDividendsPerSubnet", "RootAlphaDividendsPerSubnet",
                          "alpha_dividends_per_hotkey"):
            assert forbidden not in text, forbidden

    def test_processor_does_not_wire_realized_alpha_share_into_compute_alpha_apr(self):
        text = _text("lambda/src/processor/handler.py")
        assert "validator_alpha_share=" not in text
        assert "compute_realized_alpha_apr" not in text

    def test_no_realized_emission_golden_test_wired_into_ranking(self):
        # R1 helper is local only; no production module may import it.
        for rel in ("lambda/src/processor/handler.py",
                    "lambda/src/finalizer/handler.py",
                    "lambda/src/subnet_collector/handler.py"):
            assert "realized_emission" not in _text(rel), rel

    def test_collector_timing_and_memory_caps_are_unchanged(self):
        # R2.7: the 30 s / 1024 MB submission limit is unchanged.  Synthesize
        # the actual CDK template instead of substring-matching the source.
        from tests.cdk.test_pipeline_stack import _get_template

        template = _get_template()
        template.has_resource_properties("AWS::Lambda::Function", {
            "FunctionName": "tao-subnet-collector",
            "Timeout": 30,
            "MemorySize": 1024,
        })
