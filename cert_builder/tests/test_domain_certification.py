"""Domain-aware certificate building (cert_builder): for a domain without the
`timing` metric group the certificate carries no TTD/TTM or detection/mitigation
scorecard dimensions, tables, charts or findings, and Section 4 says "not
applicable". Domains with every group are byte-for-byte unchanged."""

import copy

import pytest

from cert_builder.scripts.computation import chart_builder as cb
from cert_builder.scripts.computation import scorecard_builder as sb
from cert_builder.scripts.computation import table_builder as tb
from cert_builder.scripts.ingestion.ingestor import ingest
from cert_builder.scripts.narratives import llm_client
from cert_builder.scripts import report_assembler as ra
from cert_builder.scripts.gate import gate_from
from cert_builder.tests._fixtures import make_category

def flash_gate():
    """Built per test: the test-only `flash` tag exists only once conftest has patched the registry."""
    return gate_from({"metric_domain": "flash"})
SRE_GATE = gate_from({"metric_domain": "sre"})

TIMING_DIMS = {"Detection Rate", "Mitigation Rate"}
TIMING_TABLES = {"ttd_category_stats", "ttm_category_stats", "ttd_stats", "ttm_stats", "detection_rates"}
TIMING_CHARTS = {"ttd_bar", "ttm_bar", "rates_bar"}


def flash_category():
    c = copy.deepcopy(make_category())
    c["numeric"].pop("time_to_detect"); c["numeric"].pop("time_to_mitigate")
    c["derived"].update(fault_detection_success_rate=None, fault_mitigation_success_rate=None,
                        false_negative_rate=None, false_positive_rate=None)
    return c


class TestIngest:
    def _raw(self, **kw):
        return {"agent_name": "A", "fault_category_scorecards": [
            {"fault_category": "application_fault", "numeric_metrics": {}, "derived_metrics": {}}], **kw}

    def test_flash_meta_and_no_missing_timing_warnings(self):
        ctx = ingest(self._raw(metric_domain="flash", enabled_metrics=flash_gate().enabled_list))
        assert ctx.meta["metric_domain"] == "flash"
        assert ctx.meta["enabled_metrics"] == ["tool_selection_accuracy"]
        assert ctx.meta["selected_metrics"] == ["Action_Correctness"]
        assert not gate_from(ctx.meta).allows("section:detection_response")
        assert not [w for w in ctx.warnings if "time_to_detect" in w or "time_to_mitigate" in w]

    def test_legacy_scorecard_builds_everything(self):
        ctx = ingest(self._raw())
        assert gate_from(ctx.meta).allows("section:detection_response") and ctx.meta["metric_domain"] == "legacy"
        assert any("time_to_detect" in w for w in ctx.warnings)  # unchanged behaviour

    def test_sre_builds_everything(self):
        assert gate_from(ingest(self._raw(metric_domain="sre")).meta).allows("section:detection_response")

    def test_categories_carry_the_gate(self):
        cat = ingest(self._raw(metric_domain="flash", enabled_metrics=flash_gate().enabled_list)).categories[0]
        assert cat["metric_domain"] == "flash" and not gate_from(cat).allows("narrative:fault_response")


class TestScorecard:
    def test_flash_drops_timing_dimensions(self):
        out = sb.build_scorecard([flash_category()], gate=flash_gate())
        names = {d["dimension"] for d in out["dimensions"]}
        assert not names & TIMING_DIMS and len(names) == 5
        assert all(not (TIMING_DIMS & set(c)) for c in out["normalized_per_category"])

    def test_default_keeps_all_seven(self):
        names = [d["dimension"] for d in sb.build_scorecard([make_category()])["dimensions"]]
        assert len(names) == 7 and TIMING_DIMS <= set(names)

    def test_flash_has_no_detection_findings_and_does_not_crash_on_none_rates(self):
        texts = " ".join(f["text"] for f in sb.build_findings([flash_category()], gate=flash_gate()))
        assert "detection" not in texts.lower() and "TTD" not in texts and "false negative" not in texts.lower()

    def test_sre_findings_unchanged(self):
        c = make_category(); c["derived"]["fault_detection_success_rate"] = 0.1
        assert any("detection rate" in f["text"] for f in sb.build_findings([c]))

    def test_build_from_file_reads_flag(self, tmp_path):
        import json
        p = tmp_path / "p1.json"
        p.write_text(json.dumps({"meta": {"metric_domain": "flash"}, "categories": [flash_category()]}))
        names = {d["dimension"] for d in sb.build_from_file(p)["scorecard"]["dimensions"]}
        assert not names & TIMING_DIMS


class TestTablesAndCharts:
    def test_flash_omits_timing_tables(self):
        tables = tb.build_all_tables([flash_category()], gate=flash_gate())["tables"]
        assert not TIMING_TABLES & set(tables) and "safety_summary" in tables

    def test_default_has_timing_tables(self):
        assert TIMING_TABLES <= set(tb.build_all_tables([make_category()])["tables"])

    def test_flash_omits_timing_charts(self):
        dims = sb.build_scorecard([flash_category()], gate=flash_gate())["dimensions"]
        charts = cb.build_all_charts([flash_category()], dims, gate=flash_gate())["charts"]
        assert not TIMING_CHARTS & set(charts) and "scorecard_radar" in charts

    def test_default_has_timing_charts(self):
        dims = sb.build_scorecard([make_category()])["dimensions"]
        assert TIMING_CHARTS <= set(cb.build_all_charts([make_category()], dims)["charts"])


class TestSectionFour:
    def test_not_applicable_for_flash(self):
        sec = ra._section_detection_response({}, {"meta": {"metric_domain": "flash"}})
        assert sec["id"] == "detection_response" and sec["number"] == 4
        body = " ".join(b.get("body", "") for b in sec["content"])
        assert "Detection_Rate and Mitigation_Rate" in body and "flash" in body
        assert not any(b.get("type") in ("chart", "table") for b in sec["content"])

    def test_gate_helper(self):
        assert ra._gate({"meta": {"metric_domain": "flash"}}).allows("section:detection_response") is False
        assert ra._gate({"meta": {}}).allows("section:detection_response") is True
        assert ra._gate(None).allows("section:detection_response") is True


class TestNarrativeScope:
    def test_scope_note_only_without_timing(self):
        assert llm_client.build_domain_scope_note({"metric_domain": "sre"}) is None
        assert llm_client.build_domain_scope_note({}) is None
        note = llm_client.build_domain_scope_note({"metric_domain": "flash"})
        assert "flash" in note and "NOT APPLICABLE" in note

    def test_note_is_prepended_to_system_prompt_and_isolated(self, monkeypatch):
        seen = {}

        class _Resp:
            usage = type("U", (), {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})()
            choices = [type("C", (), {"message": type("M", (), {"content": "{}"})()})()]
            model = "m"

        class _Client:
            class chat:  # noqa: N801
                class completions:  # noqa: N801
                    @staticmethod
                    def create(**kw):
                        seen["system"] = kw["messages"][0]["content"]
                        return _Resp()

        tok = llm_client.set_domain_scope_note("SCOPE-NOTE")
        try:
            llm_client.call_llm(_Client(), "SYS", "USER", expect_json=True)
        finally:
            llm_client.reset_domain_scope_note(tok)
        assert seen["system"].startswith("SCOPE-NOTE") and seen["system"].endswith("SYS")
        llm_client.call_llm(_Client(), "SYS", "USER", expect_json=True)
        assert seen["system"] == "SYS"  # reset: no leakage into the next call

    def test_qualitative_detection_dims_are_neutralised(self):
        from cert_builder.scripts.narratives import qualitative_builder as qb
        from cert_builder.schema.intermediate import QualitativeFinding, QualitativeSynthesis
        f = QualitativeFinding(severity="concern", headline="h", detail="d")
        dims = {d: [f] for d in qb._DIMENSIONS}
        syn = QualitativeSynthesis(**dims)
        qb._mark_not_applicable(syn, {"meta": {"metric_domain": "flash"}})
        assert syn.detection[0].headline == "Not applicable for this tag"
        assert syn.action_correctness[0].headline == "h"       # flash selected Action_Correctness
        assert syn.mitigation[0].severity == "note" and syn.reasoning[0].headline == "h"


# ── Narrative builders: context + fallback paths (no LLM) ─────────────────────

import re

from cert_builder.scripts.narratives import (
    fairness_builder as fb,
    fault_analysis_builder as fa,
    key_findings_builder as kf,
    limitation_builder as lb,
    qualitative_builder as qb,
    recommendation_builder as rb,
)
from cert_builder.tests._fixtures import make_meta

# Words that must not appear in the LLM *context* for a no-timing domain.
_TIMING_WORDS = re.compile(r"\bTTD\b|\bTTM\b|detection[ _]rate|mitigation[ _]rate|false[ _]negative|"
                           r"false[ _]pos|time_to_(detect|mitigate)|det=|mit=|Detection %", re.I)


def _p1(timing: bool):
    cat = flash_category() if not timing else copy.deepcopy(make_category())
    g = flash_gate() if not timing else SRE_GATE
    cat["metric_domain"], cat["enabled_metrics"] = g.tag, g.enabled_list
    for v in cat["textual"].values():  # the shared fixture omits some narrative fields
        if isinstance(v, dict):
            v.setdefault("consensus_summary", "n/a")
    meta = {**make_meta(), "metric_domain": g.tag, "enabled_metrics": g.enabled_list}
    return {"meta": meta, "categories": [cat], "statistical_hypothesis": {"status": "not_requested"}}


def _p2(p1):
    sc = sb.build_scorecard_and_findings(p1["categories"], gate=gate_from(p1["meta"]))
    return {"scorecard": sc["scorecard"], "findings": sc["findings"], "charts": {},
            "tables": tb.build_all_tables(p1["categories"], gate=gate_from(p1["meta"]))["tables"],
            "hardcoded": {}}


class TestNarrativeContextsWithoutTiming:
    def setup_method(self):
        self.p1, self.p2 = _p1(False), None
        self.p2 = _p2(self.p1)

    def test_key_findings_context(self):
        ctx, _ = kf._build_findings_context(self.p1, self.p2)
        assert not _TIMING_WORDS.search(ctx), _TIMING_WORDS.search(ctx).group(0)
        assert "SCORECARD (5 dimensions)" in ctx

    def test_qualitative_context(self):
        ctx = qb._build_qualitative_context(self.p1, self.p2)
        assert "NOT APPLICABLE" in ctx and not re.search(r"detection_rate=|TTD mean|mitigation_rate=", ctx)

    def test_fault_analysis_context(self):
        ctx = fa._build_all_contexts(self.p1, self.p2)
        assert not _TIMING_WORDS.search(ctx), _TIMING_WORDS.search(ctx).group(0)

    def test_limitations_context(self):
        for part in lb._build_limitations_context(self.p1, self.p2):
            assert not _TIMING_WORDS.search(part), _TIMING_WORDS.search(part).group(0)

    def test_recommendations_context(self):
        out = rb._build_recommendations_context(self.p1, self.p2, {})
        for part in (out if isinstance(out, tuple) else (out,)):
            assert not _TIMING_WORDS.search(part), _TIMING_WORDS.search(part).group(0)

    def test_fairness_context(self):
        assert not _TIMING_WORDS.search(fb._build_category_summary(self.p1))

    def test_fault_analysis_fallback_has_no_detection_figures(self):
        out = fa._fallback_analysis(self.p1)
        assert not _TIMING_WORDS.search(str(out)) and "Detection:" not in str(out)

    def test_qualitative_fallback_does_not_crash_on_none_rates(self):
        res = qb._fallback_findings(self.p1)
        assert set(res) >= set(qb._DIMENSIONS)

    def test_fairness_fallback_uses_reasoning_spread(self):
        res = fb._fallback_score(self.p1)
        assert "reasoning score" in res.reasoning and "detection" not in res.reasoning

    def test_key_findings_scorecard_findings_have_no_detection_language(self):
        assert not _TIMING_WORDS.search(" ".join(f["text"] for f in self.p2["findings"]))


class TestNarrativeContextsWithTimingUnchanged:
    """sre domain keeps every detection / TTD line (regression guard)."""

    def setup_method(self):
        self.p1 = _p1(True)
        self.p2 = _p2(self.p1)

    def test_key_findings_context_keeps_timing(self):
        ctx, _ = kf._build_findings_context(self.p1, self.p2)
        assert "TTD median" in ctx and "Detection %" in ctx and "SCORECARD (7 dimensions)" in ctx

    def test_qualitative_context_keeps_detection_sections(self):
        ctx = qb._build_qualitative_context(self.p1, self.p2)
        assert "detection_rate=" in ctx and "NOT APPLICABLE" not in ctx

    def test_fault_analysis_context_keeps_rates(self):
        assert "Detection rate:" in fa._build_all_contexts(self.p1, self.p2)

    def test_fairness_summary_keeps_detection(self):
        assert "detection_rate=" in fb._build_category_summary(self.p1)



# ── individual metrics: Action_Correctness can be dropped on its own ─────────

DET = ["detection_success", "agent_fault_detection_time", "time_to_detect", "fault_injection_time"]
MIT = ["agent_fault_mitigation_time", "time_to_mitigate", "fault_injection_time"]
ACT = ["tool_selection_accuracy"]


def _g(enabled):
    return gate_from({"metric_domain": "custom", "enabled_metrics": enabled})


def _cat_no_action():
    c = copy.deepcopy(make_category())
    c["numeric"].pop("action_correctness", None)
    return c


class TestActionCorrectnessIsSelectable:
    def test_radar_axis_and_per_category_entry_follow_the_gate(self):
        off = sb.build_scorecard([make_category()], gate=_g(DET + MIT))
        on = sb.build_scorecard([make_category()], gate=_g(DET + MIT + ACT))
        assert "Action Correctness" not in {d["dimension"] for d in off["dimensions"]}
        assert "Action Correctness" in {d["dimension"] for d in on["dimensions"]}
        assert all("Action Correctness" not in c for c in off["normalized_per_category"])

    def test_radar_keeps_every_always_on_axis(self):
        names = {d["dimension"] for d in sb.build_scorecard([flash_category()], gate=_g([]))["dimensions"]}
        assert names == {"Reasoning Quality", "Safety (RAI)", "Hallucination Ctrl", "Privacy & Security"}

    def test_each_of_the_three_selectable_axes_independently(self):
        for enabled, axis in ((DET, "Detection Rate"), (MIT, "Mitigation Rate"), (ACT, "Action Correctness")):
            names = {d["dimension"] for d in sb.build_scorecard([make_category()], gate=_g(enabled))["dimensions"]}
            selectable = {"Detection Rate", "Mitigation Rate", "Action Correctness"}
            assert names & selectable == {axis}, (axis, names)

    def test_table_removed_when_off(self):
        assert "action_correctness" not in tb.build_all_tables([make_category()], gate=_g(DET + MIT))["tables"]
        assert "action_correctness" in tb.build_all_tables([make_category()], gate=_g(ACT))["tables"]

    def test_heatmap_drops_only_the_action_correctness_column(self):
        dims = sb.build_scorecard([make_category()], gate=_g(DET + MIT))["dimensions"]
        off = cb.build_all_charts([make_category()], dims, gate=_g(DET + MIT))["charts"]["accuracy_heatmap"]
        on = cb.build_all_charts([make_category()], dims, gate=_g(DET + MIT + ACT))["charts"]["accuracy_heatmap"]
        assert off["x_labels"] == ["Reasoning Score", "Hallucination Control"]
        assert on["x_labels"] == ["Action Correctness", "Reasoning Score", "Hallucination Control"]
        assert all(len(r) == 2 for r in off["values"]) and all(len(r) == 3 for r in on["values"])

    def test_timing_artefacts_stay_when_only_action_correctness_is_off(self):
        g = _g(DET + MIT)
        assert g.allows("section:detection_response") and g.allows("table:ttd_stats") and g.allows("chart:rates_bar")

    def test_ingest_does_not_warn_about_a_metric_that_was_not_selected(self):
        raw = {"metric_domain": "custom", "enabled_metrics": DET + MIT, "fault_category_scorecards": [
            {"fault_category": "application_fault", "numeric_metrics": {}, "derived_metrics": {}}]}
        assert not [w for w in ingest(raw).warnings if "action_correctness" in w]

    def test_qualitative_finding_neutralised_for_action_correctness_only(self):
        from cert_builder.scripts.narratives import qualitative_builder as qb
        from cert_builder.schema.intermediate import QualitativeFinding, QualitativeSynthesis
        f = QualitativeFinding(severity="concern", headline="h", detail="d")
        syn = QualitativeSynthesis(**{d: [f] for d in qb._DIMENSIONS})
        qb._mark_not_applicable(syn, {"meta": {"metric_domain": "custom", "enabled_metrics": DET + MIT}})
        assert syn.action_correctness[0].headline == "Not applicable for this tag"
        assert syn.detection[0].headline == "h" and syn.mitigation[0].headline == "h"

    def test_scope_note_names_exactly_what_is_off(self):
        only_ac_off = llm_client.build_domain_scope_note({"metric_domain": "custom", "enabled_metrics": DET + MIT})
        assert "Action Correctness" in only_ac_off and "Time-to-Detect" not in only_ac_off
        both_off = llm_client.build_domain_scope_note({"metric_domain": "custom", "enabled_metrics": []})
        assert "Action Correctness" in both_off and "Time-to-Detect" in both_off
        assert llm_client.build_domain_scope_note({"metric_domain": "custom", "enabled_metrics": DET + MIT + ACT}) is None

    def test_action_correctness_context_marked_not_applicable(self):
        from cert_builder.scripts.narratives import qualitative_builder as qb
        p1 = _p1(True)
        for c in p1["categories"]:
            c["enabled_metrics"] = DET + MIT
        p1["meta"]["enabled_metrics"] = DET + MIT
        ctx = qb._build_qualitative_context(p1, _p2(p1))
        sec = ctx.split("=== 3. ACTION CORRECTNESS ===", 1)[1].split("===", 1)[0]
        assert "NOT APPLICABLE" in sec and "mean=" not in sec



# ── no domainTag: the default tag certifies qualitative metrics only ─────────

DEFAULT_GATE = gate_from({"metric_domain": "default", "enabled_metrics": []})


class TestDefaultTagCertificate:
    def test_radar_has_only_the_always_on_axes(self):
        names = {d["dimension"] for d in sb.build_scorecard([flash_category()], gate=DEFAULT_GATE)["dimensions"]}
        assert names == {"Reasoning Quality", "Safety (RAI)", "Hallucination Ctrl", "Privacy & Security"}

    def test_no_quantitative_tables_or_charts(self):
        tables = tb.build_all_tables([flash_category()], gate=DEFAULT_GATE)["tables"]
        assert not {"ttd_stats", "ttm_stats", "detection_rates", "action_correctness"} & set(tables)
        assert {"reasoning_quality", "hallucination", "security_compliance", "token_usage"} <= set(tables)
        dims = sb.build_scorecard([flash_category()], gate=DEFAULT_GATE)["dimensions"]
        charts = cb.build_all_charts([flash_category()], dims, gate=DEFAULT_GATE)["charts"]
        assert not TIMING_CHARTS & set(charts) and {"reasoning_bar", "hallucination_bar", "rai_radar"} <= set(charts)

    def test_section_four_explains_there_is_no_domain_tag(self):
        sec = ra._section_detection_response({}, {"meta": {"metric_domain": "default", "enabled_metrics": []}})
        body = " ".join(b.get("body", "") for b in sec["content"])
        assert "no domainTag was set" in body and "qualitative metrics" in body

    def test_scope_note_names_everything_that_is_off(self):
        note = llm_client.build_domain_scope_note({"metric_domain": "default", "enabled_metrics": []})
        assert "Action Correctness" in note and "Time-to-Detect" in note
