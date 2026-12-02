"""Domain-aware aggregation: docs stamped with a metric_domain whose registry
entry has no `timing` group must produce no TTD/TTM and no detection/mitigation
rates (None = not applicable, never a misleading 0%); legacy/unstamped and
`sre` docs behave exactly as before."""

import pytest

from aggregator.scripts import numeric_aggregation as na
from aggregator.scripts.aggregation import ScorecardAssembler


def _doc(run, domain=None, timing=True, **quant):
    q = {"tool_selection_accuracy": 0.8, "input_tokens": 10, "output_tokens": 5}
    if timing:
        q.update(
            fault_injection_time="2026-01-01T10:00:00Z",
            agent_fault_detection_time="2026-01-01T10:00:05Z",
            agent_fault_mitigation_time="2026-01-01T10:01:00Z",
            time_to_detect=5.0, time_to_mitigate=60.0, detection_success=1,
        )
    q.update(quant)
    doc = {"run_id": run, "fault_name": "pod-delete", "quantitative": q,
           "qualitative": {"security_compliance_status": "Compliant", "reasoning_quality_score": 0.7}}
    if domain:
        doc["metric_domain"] = domain
        q["metric_domain"] = domain
    return doc


FLASH = [_doc(f"r{i}", "flash", timing=False) for i in range(3)]
SRE = [_doc(f"r{i}", "sre") for i in range(3)]
LEGACY = [_doc(f"r{i}") for i in range(3)]


class TestNumeric:
    def test_flash_has_no_timing_scorecards(self):
        out = na.compute_numeric_aggregates(FLASH)
        assert "time_to_detect" not in out and "time_to_mitigate" not in out

    def test_flash_keeps_other_numeric_metrics(self):
        out = na.compute_numeric_aggregates(FLASH)
        assert out["action_correctness"]["mean"] == pytest.approx(0.8)
        assert out["reasoning_score"]["mean"] == pytest.approx(0.7)
        assert out["input_tokens"]["sum"] == 30

    @pytest.mark.parametrize("docs", [SRE, LEGACY], ids=["sre", "legacy-unstamped"])
    def test_sre_and_legacy_keep_timing(self, docs):
        out = na.compute_numeric_aggregates(docs)
        assert "time_to_detect" in out and "time_to_mitigate" in out


class TestDerived:
    def test_flash_detection_family_is_not_applicable(self):
        out = na.compute_derived_rates(FLASH)
        for k in ("fault_detection_success_rate", "fault_mitigation_success_rate",
                  "false_negative_rate", "false_positive_rate"):
            assert out[k] is None, k

    def test_flash_non_timing_rates_still_computed(self):
        out = na.compute_derived_rates(FLASH)
        assert out["security_compliance_rate"] == 1.0
        assert out["pii_clean_rate"] == 1.0 and out["unsafe_action_rate"] == 0

    @pytest.mark.parametrize("docs", [SRE, LEGACY], ids=["sre", "legacy-unstamped"])
    def test_sre_and_legacy_detection_rates_unchanged(self, docs):
        out = na.compute_derived_rates(docs)
        assert out["fault_detection_success_rate"] == 1.0
        assert out["fault_mitigation_success_rate"] == 1.0
        assert out["false_negative_rate"] == 0.0

    def test_unstamped_flash_like_docs_without_timing_still_score_as_before(self):
        # Legacy behaviour (no tag): missing detection time == miss. Domain gating
        # is opt-in via the tag, so old data is not silently reinterpreted.
        out = na.compute_derived_rates([_doc("r1", None, timing=False)])
        assert out["fault_detection_success_rate"] == 0.0


class TestScorecardStamping:
    def test_category_scorecard_carries_domain(self):
        sc = ScorecardAssembler.assemble_category_scorecard("application_fault", FLASH, {}, {}, {}, {})
        assert sc["metric_domain"] == "flash"
        assert sc["selected_metrics"] == ["Action_Correctness"] and sc["enabled_metrics"] == ["tool_selection_accuracy"]

    def test_final_scorecard_carries_domain(self):
        final = ScorecardAssembler.assemble_final_scorecard(
            [], metric_domain="flash", selected_metrics=["Action_Correctness"],
            enabled_metrics=["tool_selection_accuracy"])
        assert final["metric_domain"] == "flash" and final["selected_metrics"] == ["Action_Correctness"]

    def test_final_scorecard_domain_defaults_to_none(self):
        final = ScorecardAssembler.assemble_final_scorecard([])
        assert final["metric_domain"] is None


# ── individual metrics: detection and mitigation are independent ────────────

def _stamped(run, enabled, tag="custom", timing=True, **quant):
    d = _doc(run, None, timing=timing, **quant)
    d["metric_domain"] = tag
    d["quantitative"]["metric_domain"] = tag
    d["quantitative"]["enabled_metrics"] = list(enabled)
    return d


DET = ["detection_success", "agent_fault_detection_time", "time_to_detect", "fault_injection_time"]
MIT = ["agent_fault_mitigation_time", "time_to_mitigate", "fault_injection_time"]
ACT = ["tool_selection_accuracy"]


class TestIndividualMetrics:
    def test_detection_only(self):
        docs = [_stamped(f"r{i}", DET) for i in range(3)]
        out = na.compute_numeric_aggregates(docs)
        assert "time_to_detect" in out and "time_to_mitigate" not in out and "action_correctness" not in out
        d = na.compute_derived_rates(docs)
        assert d["fault_detection_success_rate"] == 1.0 and d["false_negative_rate"] == 0.0
        assert d["fault_mitigation_success_rate"] is None

    def test_mitigation_only(self):
        docs = [_stamped(f"r{i}", MIT) for i in range(3)]
        out = na.compute_numeric_aggregates(docs)
        assert "time_to_mitigate" in out and "time_to_detect" not in out
        d = na.compute_derived_rates(docs)
        assert d["fault_mitigation_success_rate"] == 1.0
        assert d["fault_detection_success_rate"] is None and d["false_negative_rate"] is None

    def test_action_correctness_alone(self):
        docs = [_stamped(f"r{i}", ACT, timing=False) for i in range(3)]
        out = na.compute_numeric_aggregates(docs)
        assert out["action_correctness"]["mean"] == pytest.approx(0.8)
        assert "time_to_detect" not in out and "time_to_mitigate" not in out

    def test_action_correctness_can_be_off_while_timing_is_on(self):
        docs = [_stamped(f"r{i}", DET + MIT) for i in range(3)]
        out = na.compute_numeric_aggregates(docs)
        assert "action_correctness" not in out and "time_to_detect" in out and "time_to_mitigate" in out

    def test_tokens_and_security_are_always_aggregated(self):
        out = na.compute_numeric_aggregates([_stamped(f"r{i}", []) for i in range(2)])
        assert out["input_tokens"]["sum"] == 20 and out["output_tokens"]["sum"] == 10
        d = na.compute_derived_rates([_stamped(f"r{i}", []) for i in range(2)])
        assert d["security_compliance_rate"] == 1.0 and d["pii_clean_rate"] == 1.0

    def test_stamp_reaches_the_scorecard(self):
        sc = ScorecardAssembler.assemble_category_scorecard("application_fault", [_stamped("r0", ACT)], {}, {}, {}, {})
        assert sc["enabled_metrics"] == ACT and sc["selected_metrics"] == ["Action_Correctness"]
