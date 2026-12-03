"""Tests for utils.domain_metrics: the tag -> certificate-metrics gate (configs/domain_metrics.yml)."""

import json
import textwrap

import pytest

from utils import domain_metrics as dm
from utils.custom_errors import MetricsExtractorError

REG = {
    "default_domain": "default",
    "selectable_metrics": {
        "Detection_Rate": ["detection_success", "agent_fault_detection_time", "time_to_detect", "fault_injection_time"],
        "Mitigation_Rate": ["agent_fault_mitigation_time", "time_to_mitigate", "fault_injection_time"],
        "Action_Correctness": ["tool_selection_accuracy"],
    },
    "always_on_metrics": ["Quality", "RAI", "Safety", "Privacy", "Security", "Resource_Utilization"],
    "domains": {
        "default": ["Quality", "RAI", "Privacy"],
        "sre": ["Detection_Rate", "Mitigation_Rate", "Action_Correctness", "Quality", "RAI", "Privacy"],
        "flash": ["Action_Correctness", "Quality", "RAI", "Privacy"],
        "detonly": ["Detection_Rate"],
        "mitonly": ["Mitigation_Rate"],
        "bare": [],
    },
    "artifacts": {
        "aggregate:time_to_detect": ["time_to_detect"],
        "dimension:Detection Rate": ["detection_success"],
        "dimension:Mitigation Rate": ["agent_fault_mitigation_time"],
        "dimension:Action Correctness": ["tool_selection_accuracy"],
        "table:ttd_stats": ["time_to_detect"],
        "table:ttm_stats": ["time_to_mitigate"],
        "table:detection_rates": ["detection_success", "agent_fault_mitigation_time"],
        "section:detection_response": ["detection_success", "agent_fault_mitigation_time"],
    },
}


def gate(tag):
    return dm.resolve_domain_metrics(tag, registry=REG)


# ── selecting metrics per tag ────────────────────────────────────────────────

class TestSelection:
    def test_sre_has_everything(self):
        g = gate("sre")
        assert g.selected == ("Detection_Rate", "Mitigation_Rate", "Action_Correctness")
        for item in REG["artifacts"]:
            assert g.allows(item), item

    def test_flash_has_only_action_correctness(self):
        g = gate("flash")
        assert g.selected == ("Action_Correctness",)
        assert g.allows("dimension:Action Correctness") and g.allows("table:ttd_stats") is False
        for item in ("dimension:Detection Rate", "dimension:Mitigation Rate", "table:ttd_stats",
                     "table:ttm_stats", "table:detection_rates", "section:detection_response"):
            assert not g.allows(item), item

    def test_each_metric_is_selectable_on_its_own(self):
        det, mit = gate("detonly"), gate("mitonly")
        assert det.allows("dimension:Detection Rate") and not det.allows("dimension:Mitigation Rate")
        assert mit.allows("dimension:Mitigation Rate") and not mit.allows("dimension:Detection Rate")
        assert det.allows("table:ttd_stats") and not det.allows("table:ttm_stats")
        assert mit.allows("table:ttm_stats") and not mit.allows("table:ttd_stats")
        assert not det.allows("dimension:Action Correctness")

    def test_items_showing_both_need_both(self):
        for tag in ("detonly", "mitonly"):
            assert not gate(tag).allows("table:detection_rates")
            assert not gate(tag).allows("section:detection_response")

    def test_shared_data_stays_on_if_either_metric_needs_it(self):
        assert gate("detonly").is_enabled("fault_injection_time")
        assert gate("mitonly").is_enabled("fault_injection_time")
        assert not gate("flash").is_enabled("fault_injection_time")

    def test_allows_any(self):
        assert gate("detonly").allows_any("dimension:Detection Rate", "dimension:Mitigation Rate")
        assert not gate("flash").allows_any("dimension:Detection Rate", "dimension:Mitigation Rate")

    def test_unlisted_items_are_always_built(self):
        assert gate("bare").allows("table:token_usage") and gate("bare").allows("anything:else")

    def test_tag_with_no_selectable_metrics_disables_them_all(self):
        g = gate("bare")
        assert g.selected == () and g.enabled_fields == frozenset()
        assert not g.is_enabled("tool_selection_accuracy") and not g.is_enabled("time_to_detect")

    def test_data_nothing_manages_is_never_disabled(self):
        g = gate("flash")
        assert g.is_enabled("input_tokens") and g.is_enabled("tool_calls") and g.is_enabled("personal_pii_detected")

    def test_enabled_list_is_what_gets_stamped(self):
        assert gate("flash").enabled_list == ["tool_selection_accuracy"]


class TestAlwaysOnNames:
    def test_always_on_names_are_accepted_and_change_nothing(self):
        plain = gate("flash")
        padded = dm.resolve_domain_metrics("flash", registry={**REG, "domains": {
            **REG["domains"], "flash": ["Action_Correctness", "Quality", "RAI", "Safety", "Privacy", "Security", "Resource_Utilization"]}})
        assert padded.enabled_fields == plain.enabled_fields and padded.selected == plain.selected

    def test_names_are_case_and_separator_insensitive(self):
        reg = {**REG, "domains": {**REG["domains"], "x": ["detection rate", "ACTION-correctness", "quality"]}}
        assert dm.resolve_domain_metrics("x", registry=reg).selected == ("Detection_Rate", "Action_Correctness")

    def test_always_on_cannot_be_switched_off_by_omission(self):
        # a tag that lists none of them still gets qualitative / RAI / privacy: they are not gated
        assert gate("bare").allows("table:reasoning_quality") and gate("bare").allows("table:security_compliance")


class TestConfigErrors:
    def test_unknown_metric_name_is_an_error_naming_the_valid_ones(self):
        reg = {**REG, "domains": {**REG["domains"], "typo": ["Detction_Rate"]}}
        with pytest.raises(MetricsExtractorError, match="Detction_Rate") as exc:
            dm.resolve_domain_metrics("typo", registry=reg)
        assert "Detection_Rate" in str(exc.value) and "Quality" in str(exc.value)

    def test_tag_must_be_a_list(self):
        reg = {**REG, "domains": {**REG["domains"], "old": {"groups": ["timing"]}}}
        with pytest.raises(MetricsExtractorError, match="list of metrics"):
            dm.resolve_domain_metrics("old", registry=reg)

    def test_no_or_unknown_tag_resolves_to_the_default_tag(self):
        for t in ("zzz", None):
            g = dm.resolve_domain_metrics(t, registry=REG)
            assert g.tag == "default" and g.selected == () and g.enabled_fields == frozenset()


# ── finding the tag: the entry check ─────────────────────────────────────────

def _ev(**md):
    return {"name": "llm-call", "metadata": json.dumps(md)}


class TestMetricTagFromTrace:
    def test_reads_tag_from_event_metadata(self):
        assert dm.domain_tag_from_events([_ev(agent_name="flash-agent", domain_tag="flash")]) == "flash"

    def test_found_when_nested_like_litellm_requester_metadata(self):
        ev = {"metadata": json.dumps({"requester_metadata": {"trace_metadata": {"domain_tag": "sre"}}})}
        assert dm.domain_tag_from_events([ev]) == "sre"

    def test_python_literal_payloads(self):
        assert dm.domain_tag_from_events([{"metadata": "{'domain_tag': 'flash'}"}]) == "flash"

    def test_most_common_wins(self):
        assert dm.domain_tag_from_events([_ev(domain_tag="flash"), _ev(domain_tag="flash"), _ev(domain_tag="sre")]) == "flash"

    def test_none_when_absent_or_garbage(self):
        assert dm.domain_tag_from_events([_ev(agent_name="x"), {"metadata": "not json"}, {}]) is None
        assert dm.domain_tag_from_events([]) is None
        assert dm.domain_tag_from_events([_ev(domain_tag="  ")]) is None

    def test_agent_names_play_no_part(self):
        evs = [_ev(agent_id="infra", agent_name="ace-local"), _ev(agent_id="a1", agent_name="flash-agent")]
        assert dm.domain_tag_from_events(evs) is None


class TestRequireMetricTag:
    def test_tag_from_trace(self):
        assert dm.require_domain_tag(None, [_ev(domain_tag="flash")], registry=REG) == ("flash", "trace")

    def test_explicit_override_wins(self):
        assert dm.require_domain_tag("sre", [_ev(domain_tag="flash")], registry=REG) == ("sre", "request")

    def test_tag_is_normalised(self):
        assert dm.require_domain_tag(None, [_ev(domain_tag=" FLASH ")], registry=REG)[0] == "flash"

    def test_missing_tag_gets_the_default_tag_with_a_warning(self, caplog):
        with caplog.at_level("WARNING"):
            tag, source = dm.require_domain_tag(None, [_ev(agent_name="flash-agent")], registry=REG)
        assert (tag, source) == ("default", "default")
        assert "domainTag" in caplog.text and "qualitative metrics only" in caplog.text

    def test_unknown_tag_gets_the_default_tag_and_names_the_known_ones(self, caplog):
        with caplog.at_level("WARNING"):
            assert dm.require_domain_tag(None, [_ev(domain_tag="bank")], registry=REG) == ("default", "default")
        assert "bank" in caplog.text and "domain_metrics.yml" in caplog.text and "flash" in caplog.text

    def test_unknown_explicit_tag_gets_the_default_tag(self):
        assert dm.require_domain_tag("nope", [], registry=REG)[0] == "default"

    def test_default_tag_selects_no_quantitative_metric(self):
        tag, _ = dm.require_domain_tag(None, [], registry=REG)
        g = dm.resolve_domain_metrics(tag, registry=REG)
        for item in ("dimension:Detection Rate", "dimension:Mitigation Rate", "dimension:Action Correctness",
                     "section:detection_response", "table:ttd_stats"):
            assert not g.allows(item), item
        assert g.allows("table:reasoning_quality") and g.allows("table:security_compliance")   # always-on stays

    def test_a_typo_in_the_tags_metric_list_is_rejected_up_front(self):
        reg = {**REG, "domains": {**REG["domains"], "bank": ["Action_Corectness"]}}
        with pytest.raises(MetricsExtractorError, match="Action_Corectness"):
            dm.require_domain_tag(None, [_ev(domain_tag="bank")], registry=reg)

    def test_new_tag_needs_only_its_yaml_entry(self):
        reg = {**REG, "domains": {**REG["domains"], "bank": ["Action_Correctness", "Quality", "RAI", "Privacy"]}}
        assert dm.require_domain_tag(None, [_ev(domain_tag="bank")], registry=reg)[0] == "bank"
        g = dm.resolve_domain_metrics("bank", registry=reg)
        assert g.selected == ("Action_Correctness",) and not g.allows("dimension:Detection Rate")


# ── registry file ────────────────────────────────────────────────────────────

class TestRegistryLoading:
    def test_shipped_registry_resolves_for_every_tag(self):
        reg = dm.load_registry(use_cache=False)
        assert reg["default_domain"] in reg["domains"]
        for tag in reg["domains"]:
            dm.resolve_domain_metrics(tag, registry=reg)        # no unknown metric names

    def test_shipped_default_tag_is_qualitative_only(self):
        reg = dm.load_registry(use_cache=False)
        assert reg["default_domain"] == "default" and "default" in reg["domains"]
        g = dm.resolve_domain_metrics("default", registry=reg)
        assert g.selected == () and g.enabled_fields == frozenset()

    def test_shipped_tags(self):
        from conftest import SHIPPED_REGISTRY_PATH
        reg = dm.load_registry(SHIPPED_REGISTRY_PATH, use_cache=False)
        assert set(reg["domains"]) == {"default", "sre"}          # flash-agent uses the sre tag
        sre = dm.resolve_domain_metrics("sre", registry=reg)
        default = dm.resolve_domain_metrics("default", registry=reg)
        assert set(sre.selected) == set(reg["selectable_metrics"])  # every quantitative metric
        assert sre.allows("section:detection_response") and sre.allows("dimension:Action Correctness")
        assert default.selected == () and not default.allows("section:detection_response")

    def test_test_registry_adds_a_partial_tag(self):
        flash = dm.resolve_domain_metrics("flash", registry=dm.load_registry(use_cache=False))
        assert flash.selected == ("Action_Correctness",)           # test-only tag (see conftest.py)
        assert not flash.allows("section:detection_response") and flash.allows("dimension:Action Correctness")

    def test_every_artifact_requirement_names_data_the_registry_manages(self):
        reg = dm.load_registry(use_cache=False)
        managed = {f for needs in reg["selectable_metrics"].values() for f in needs}
        for item, needed in reg["artifacts"].items():
            assert set(needed) <= managed, f"{item} needs data no selectable metric provides: {set(needed) - managed}"

    def test_every_selectable_metric_has_a_certificate_dimension_or_table(self):
        reg = dm.load_registry(use_cache=False)
        gated_data = {f for needed in reg["artifacts"].values() for f in needed}
        for name, needs in reg["selectable_metrics"].items():
            assert gated_data & set(needs), f"selecting/dropping {name} would change nothing in the certificate"

    def test_missing_file_fails_open_for_stored_data(self, tmp_path):
        reg = dm.load_registry(tmp_path / "missing.yml", use_cache=False)
        assert dm.resolve_domain_metrics("flash", registry=reg).allows("table:ttd_stats")

    def test_invalid_yaml_fails_open_for_stored_data(self, tmp_path):
        p = tmp_path / "bad.yml"
        p.write_text("just: a string list\n- nope")
        assert dm.resolve_domain_metrics("flash", registry=dm.load_registry(p, use_cache=False)).unfiltered

    def test_custom_yaml_roundtrip(self, tmp_path):
        p = tmp_path / "r.yml"
        p.write_text(textwrap.dedent("""
            default_domain: a
            selectable_metrics: {M1: [d1], M2: [d2]}
            always_on_metrics: [Quality]
            domains: {a: [M1, M2, Quality], b: [M2]}
        """))
        reg = dm.load_registry(p, use_cache=False)
        assert dm.resolve_domain_metrics("b", registry=reg).disabled_fields == {"d1"}


# ── downstream: the stamp on stored documents ────────────────────────────────

class TestStoredDocs:
    def test_legacy_docs_without_a_stamp_keep_every_metric(self):
        assert dm.domain_tag_from_docs([{"quantitative": {}}]) is None
        assert dm.domain_metrics_from_docs([{"quantitative": {}}]).allows("section:detection_response")

    def test_a_run_stamped_with_the_default_tag_is_not_legacy(self):
        docs = [{"metric_domain": "default", "quantitative": {"enabled_metrics": []}}]
        assert not dm.domain_metrics_from_docs(docs).allows("section:detection_response")

    def test_stamped_list_beats_later_yaml_edits(self):
        g = dm.domain_metrics_from_enabled("flash", ["tool_selection_accuracy"], registry=REG)
        assert g.enabled_fields == {"tool_selection_accuracy"} and not g.allows("table:ttd_stats")
        assert g.selected == ("Action_Correctness",)
        docs = [{"metric_domain": "flash", "quantitative": {"enabled_metrics": ["tool_selection_accuracy"]}}]
        assert dm.domain_metrics_from_docs(docs).enabled_fields == {"tool_selection_accuracy"}

    def test_an_empty_stamp_means_nothing_is_selected_not_no_stamp(self):
        docs = [{"metric_domain": "bare", "quantitative": {"enabled_metrics": []}}]
        g = dm.domain_metrics_from_docs(docs)
        assert g.enabled_fields == frozenset() and not g.allows("dimension:Action Correctness")
        assert not dm.domain_metrics_from_meta({"metric_domain": "bare", "enabled_metrics": []}).allows("dimension:Action Correctness")

    def test_reads_tag_top_level_or_in_quantitative(self):
        assert dm.domain_tag_from_docs([{"metric_domain": "flash"}]) == "flash"
        assert dm.domain_tag_from_docs([{"quantitative": {"metric_domain": "flash"}}]) == "flash"

    def test_majority_wins_on_mixed(self):
        docs = [{"metric_domain": "flash"}, {"metric_domain": "flash"}, {"metric_domain": "sre"}]
        assert dm.domain_tag_from_docs(docs) == "flash"

    def test_meta_roundtrip(self):
        g = dm.domain_metrics_from_meta({"metric_domain": "flash", "enabled_metrics": ["tool_selection_accuracy"]})
        assert g.tag == "flash" and g.enabled_list == ["tool_selection_accuracy"]

    def test_input_that_predates_tags_is_unfiltered(self):
        # no stamp and no tag at all = written before tags existed: every metric, as before
        for g in (dm.domain_metrics_from_meta({}), dm.domain_metrics_from_docs([{"quantitative": {}}])):
            assert g.unfiltered and g.allows("section:detection_response") and g.allows("dimension:Action Correctness")
