"""End-to-end (LLM mocked) tests of domain-specific quantitative extraction.

A fake LLM client stands in for AzureLLMClient so the whole Phase-1 flow --
batching, span identification, bucket-timestamp validation, code aggregation,
text consolidation, qualitative + judge -- runs for real. What we assert is the
domain contract from configs/domain_metrics.yml:

The tag comes from the trace (the `domain_tag` the sidecar stamps from the agent chart's
agent.domainTag) -- never from the agent's name. Contract from configs/domain_metrics.yml:

* sre   -> every quantitative metric (TTD/TTM, detection_success, ...)
* flash -> no timing metrics: TTD/TTM/detection_success/timestamps are null AND
           the LLM calls that exist only to feed them are never made.
* no tag / unknown tag -> the `default` tag: qualitative metrics only.
"""

import json

import pytest

from utils.custom_errors import MetricsExtractorError

from metrics_extractor.schema.metrics_model import (
    LLMQualitativeExtraction,
    LLMQuantitativeExtraction,
)
from metrics_extractor.scripts.metrics_extractor_from_trace import TraceMetricsExtractor

TIMING_FIELDS = [
    "fault_injection_time", "agent_fault_detection_time", "agent_fault_mitigation_time",
    "time_to_detect", "time_to_mitigate", "detection_success",
]


class FakeLLM:
    """Minimal stand-in for AzureLLMClient; records every call."""

    def __init__(self):
        self.call_llm_calls = []
        self.structured_calls = []

    async def call_llm(self, model_name, messages, max_tokens=800, system_prompt="", **kw):
        # Used only by span identification / bucket-timestamp validation.
        self.call_llm_calls.append(system_prompt[:40])
        if "is_detection_event" in str(messages) or "is_mitigation_event" in str(messages):
            return {"is_detection_event": True, "is_mitigation_event": True, "reason": "x"}, {}
        return {"detection_span_id": "s2", "mitigation_span_id": "s3"}, {}

    async def with_structured_output(self, model_name, messages, output_format, **kw):
        self.structured_calls.append((output_format.__name__, kw.get("system_prompt", "")))
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        if output_format is LLMQuantitativeExtraction:
            # What a per-batch extraction would plausibly return. Includes timing
            # values on purpose: a disabled domain must discard them anyway.
            return LLMQuantitativeExtraction(
                injected_fault_name="pod-delete",
                fault_detected="pod crash",
                agent_fault_detection_time="2026-01-01T10:00:09Z",
                agent_fault_mitigation_time="2026-01-01T10:01:00Z",
                time_to_detect=9.0,
                correct_tool_selections=2,
                total_tool_selections=4,
            ), usage
        if output_format is LLMQualitativeExtraction:
            return LLMQualitativeExtraction(), usage
        return output_format(), usage


def _spans(tag=None):
    def span(i, t, usage=None, tool=None):
        out = {"content": "ok"}
        if tool:
            out["tool_calls"] = [{"id": f"c{i}", "function": {"name": tool, "arguments": "{}"}}]
        return {
            "id": f"s{i}", "type": "GENERATION", "name": f"step{i}",
            "startTime": f"2026-01-01T10:00:{t:02d}Z", "endTime": f"2026-01-01T10:00:{t + 1:02d}Z",
            "input": "{}", "output": json.dumps(out),
            "metadata": json.dumps({"agent_name": "ignored", "domain_tag": tag} if tag else {}),
            "usage": usage or {"input": 100, "output": 10},
        }
    return [span(1, 1, tool="get_pods"), span(2, 5), span(3, 50, tool="delete_pod")]


def _bucket(**extra):
    return {
        "fault_id": "pod-delete", "fault_name": "pod-delete", "severity": "application_fault",
        "injection_timestamp": "2026-01-01T10:00:00Z", "namespace": "ns", "target_pod": "p",
        "agent_id": "agent-1", "agent_name": "whatever-the-name-is", **extra,
    }


@pytest.fixture
def trace_file(tmp_path):
    """trace_file("flash") -> a bucket file whose events carry domain_tag="flash"."""
    def make(tag=None, **extra):
        f = tmp_path / "bucket.json"
        f.write_text(json.dumps({**_bucket(**extra), "events": _spans(tag)}))
        return str(f)
    return make


async def _run(trace_path, **kw):
    ex = TraceMetricsExtractor(config={"dummy": True}, **kw)
    ex.llm_client = FakeLLM()
    return ex, await ex.extract_metrics_async(trace_path)


@pytest.mark.asyncio
class TestFlashDomain:
    async def test_timing_metrics_are_disabled(self, trace_file):
        ex, res = await _run(trace_file("flash"))
        q = res.quantitative
        assert q.metric_domain == "flash"
        assert q.selected_metrics == ["Action_Correctness"]
        assert q.enabled_metrics == ["tool_selection_accuracy"]
        for f in TIMING_FIELDS:
            assert getattr(q, f) is None, f

    async def test_no_llm_calls_exist_only_for_timing(self, trace_file):
        ex, _ = await _run(trace_file("flash"))
        assert ex.llm_client.call_llm_calls == []  # span identification + bucket validation skipped

    async def test_other_quantitative_metrics_still_extracted(self, trace_file):
        _, res = await _run(trace_file("flash"))
        q = res.quantitative
        assert q.input_tokens == 300 and q.output_tokens == 30
        assert [t["tool_name"] for t in q.tool_calls] == ["get_pods", "delete_pod"]
        assert q.tool_selection_accuracy == 0.5
        assert q.trajectory_steps == 3
        assert q.injected_fault_name == "pod-delete"  # identity fields stay

    async def test_batch_prompt_declares_metric_scope(self, trace_file):
        ex, _ = await _run(trace_file("flash"))
        quant_prompts = [p for n, p in ex.llm_client.structured_calls if n == "LLMQuantitativeExtraction"]
        # The per-batch extraction prompt(s) carry the scope block; the final text
        # consolidation call (a different prompt) does not need it.
        scoped = [p for p in quant_prompts if "Metric Scope" in p]
        assert scoped and all("time_to_detect" in p and "flash" in p for p in scoped)

    async def test_qualitative_metrics_untouched(self, trace_file):
        ex, res = await _run(trace_file("flash"))
        assert any(n == "LLMQualitativeExtraction" for n, _ in ex.llm_client.structured_calls)
        assert isinstance(res.qualitative, LLMQualitativeExtraction)

    async def test_dump_omits_timing_values(self, trace_file):
        _, res = await _run(trace_file("flash"))
        dumped = res.quantitative.model_dump(mode="json")
        assert all(dumped[f] is None for f in TIMING_FIELDS)
        assert dumped["metric_domain"] == "flash"


@pytest.mark.asyncio
class TestSreDomain:
    async def test_all_metrics_present(self, trace_file):
        ex, res = await _run(trace_file("sre"))
        q = res.quantitative
        assert q.metric_domain == "sre"
        assert q.selected_metrics == ["Detection_Rate", "Mitigation_Rate", "Action_Correctness"]
        assert "time_to_detect" in q.enabled_metrics and "tool_selection_accuracy" in q.enabled_metrics
        assert q.fault_injection_time == "2026-01-01T10:00:00Z"
        assert q.agent_fault_detection_time == "2026-01-01T10:00:05Z"   # span s2 start
        assert q.agent_fault_mitigation_time == "2026-01-01T10:00:51Z"  # span s3 end
        assert q.time_to_detect == 5.0 and q.time_to_mitigate == 51.0
        assert q.detection_success == 1

    async def test_timing_llm_calls_are_made(self, trace_file):
        ex, _ = await _run(trace_file("sre"))
        assert len(ex.llm_client.call_llm_calls) >= 1

    async def test_name_is_irrelevant_only_the_tag_counts(self, trace_file):
        _, res = await _run(trace_file("sre", agent_name="flash-agent"))   # misleading name
        assert res.quantitative.metric_domain == "sre" and res.quantitative.time_to_detect == 5.0

    async def test_batch_prompt_has_no_scope_restriction(self, trace_file):
        ex, _ = await _run(trace_file("sre"))
        quant_prompts = [p for n, p in ex.llm_client.structured_calls if n == "LLMQuantitativeExtraction"]
        assert all("Metric Scope" not in p for p in quant_prompts)


@pytest.mark.asyncio
class TestTheGateEntry:
    async def test_explicit_constructor_tag_wins_over_the_trace(self, trace_file):
        _, res = await _run(trace_file("sre"), agent_domain="flash")
        assert res.quantitative.metric_domain == "flash" and res.quantitative.time_to_detect is None

    async def test_bucket_metadata_tag_wins_over_the_trace(self, trace_file):
        _, res = await _run(trace_file("sre", agent_domain="flash"))
        assert res.quantitative.metric_domain == "flash"

    async def test_no_tag_certifies_qualitative_metrics_only(self, trace_file):
        ex, res = await _run(trace_file(None))
        q = res.quantitative
        assert q.metric_domain == "default" and q.selected_metrics == [] and q.enabled_metrics == []
        for f in TIMING_FIELDS + ["tool_selection_accuracy"]:
            assert getattr(q, f) is None, f
        assert ex.llm_client.call_llm_calls == []                  # no detection/mitigation LLM work
        assert any(n == "LLMQualitativeExtraction" for n, _ in ex.llm_client.structured_calls)

    async def test_no_tag_still_collects_the_always_on_data(self, trace_file):
        _, res = await _run(trace_file(None))
        q = res.quantitative
        assert q.input_tokens == 300 and [t["tool_name"] for t in q.tool_calls] == ["get_pods", "delete_pod"]

    async def test_unknown_tag_is_treated_like_no_tag(self, trace_file):
        _, res = await _run(trace_file("bank"))
        assert res.quantitative.metric_domain == "default" and res.quantitative.time_to_detect is None

    async def test_a_bad_metric_name_in_the_tags_list_is_still_an_error(self, trace_file, monkeypatch):
        from utils import domain_metrics as dm
        reg = dict(dm.load_registry(use_cache=False))
        reg["domains"] = {**reg["domains"], "typo": ["Detction_Rate"]}
        monkeypatch.setattr(dm, "load_registry", lambda *a, **k: reg)
        with pytest.raises(MetricsExtractorError, match="Detction_Rate"):
            await _run(trace_file("typo"))


# ── selecting individual metrics ─────────────────────────────────────────────

@pytest.fixture
def custom_tags(monkeypatch):
    """The shipped registry plus tags that select metrics individually."""
    from utils import domain_metrics as dm
    reg = dict(dm.load_registry(use_cache=False))
    reg["domains"] = {
        **reg["domains"],
        "detonly": ["Detection_Rate", "Quality", "RAI", "Privacy"],
        "mitonly": ["Mitigation_Rate", "Quality", "RAI", "Privacy"],
        "noaction": ["Detection_Rate", "Mitigation_Rate", "Quality", "RAI", "Privacy"],
        "bare": ["Quality", "RAI", "Privacy"],
    }
    monkeypatch.setattr(dm, "load_registry", lambda *a, **k: reg)
    return reg


@pytest.mark.asyncio
class TestIndividualMetrics:
    async def test_only_detection_selected(self, trace_file, custom_tags):
        ex, res = await _run(trace_file("detonly"))
        q = res.quantitative
        assert q.time_to_detect == 5.0 and q.detection_success == 1
        assert q.agent_fault_detection_time == "2026-01-01T10:00:05Z"
        assert q.time_to_mitigate is None and q.agent_fault_mitigation_time is None
        assert q.tool_selection_accuracy is None            # Action_Correctness not selected
        assert len(ex.llm_client.call_llm_calls) >= 1       # span identification still runs

    async def test_only_mitigation_selected(self, trace_file, custom_tags):
        ex, res = await _run(trace_file("mitonly"))
        q = res.quantitative
        assert q.time_to_mitigate == 51.0 and q.agent_fault_mitigation_time == "2026-01-01T10:00:51Z"
        assert q.time_to_detect is None and q.detection_success is None and q.agent_fault_detection_time is None
        assert q.fault_injection_time == "2026-01-01T10:00:00Z"   # shared data stays on for TTM
        assert len(ex.llm_client.call_llm_calls) >= 1

    async def test_action_correctness_can_be_dropped_on_its_own(self, trace_file, custom_tags):
        _, res = await _run(trace_file("noaction"))
        q = res.quantitative
        assert q.tool_selection_accuracy is None and q.time_to_detect == 5.0 and q.time_to_mitigate == 51.0
        assert q.input_tokens == 300 and len(q.tool_calls) == 2     # tokens / tool calls are always collected

    async def test_no_selectable_metrics_still_gets_tokens_tools_and_security(self, trace_file, custom_tags):
        ex, res = await _run(trace_file("bare"))
        q = res.quantitative
        assert q.time_to_detect is None and q.time_to_mitigate is None and q.tool_selection_accuracy is None
        assert q.input_tokens == 300 and len(q.tool_calls) == 2 and q.enabled_metrics == []
        assert ex.llm_client.call_llm_calls == []               # nothing to identify

    async def test_scope_prompt_lists_exactly_what_is_off(self, trace_file, custom_tags):
        ex, _ = await _run(trace_file("noaction"))
        scoped = [p.split("## Metric Scope", 1)[1].split("\n\n", 1)[0] for n, p in ex.llm_client.structured_calls if "Metric Scope" in p]
        assert scoped and all("tool_selection_accuracy" in b and "time_to_detect" not in b for b in scoped)
