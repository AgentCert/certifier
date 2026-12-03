"""Phase 0+1 service/API layer for tag-specific metrics.

* POST body: optional ``agent_domain`` (validated, backward compatible)
* worker: forwards it to the pipeline service
* BucketPipelineService.execute_pipeline (bucketing + LLM mocked, everything else
  real): the tag is read from the raw trace's `domain_tag` (stamped by the sidecar from
  the agent chart), stamped on every per-run metrics document, and the quantitative
  block honours it (flash: no TTD/TTM; sre: full set). No tag / unknown tag: the `default`
  tag, i.e. qualitative metrics only.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from main.models.bucket_requests import BucketingExtractionRequest
from main.services import pipeline_service as ps
from main.workers.bucket_task_runner import run_task
from metrics_extractor.scripts.metrics_extractor_from_trace import TraceMetricsExtractor
from metrics_extractor.tests.test_domain_extraction import FakeLLM, _spans


def _req(**over):
    data = {"agent_id": "agent-1", "experiment_id": "exp", "run_id": "run",
            "trace_source": {"type": "file", "file_path": "/tmp/t.json"}}
    data.update(over)
    return BucketingExtractionRequest(**data)


class TestRequestModel:
    def test_optional_and_backward_compatible(self):
        assert _req().agent_domain is None

    @pytest.mark.parametrize("tag", ["flash", "sre", "my-domain", "d.1", "A_b"])
    def test_accepts_tags(self, tag):
        assert _req(agent_domain=tag).agent_domain == tag

    @pytest.mark.parametrize("bad", ["", "-x", "a b", "a/b", "x" * 65, "a;b"])
    def test_rejects_bad_tags(self, bad):
        with pytest.raises(ValidationError):
            _req(agent_domain=bad)


class TestWorkerForwardsTag:
    @pytest.mark.asyncio
    async def test_agent_domain_passed_to_pipeline(self, tmp_path):
        session, trace, pipeline = AsyncMock(), AsyncMock(), AsyncMock()
        trace.acquire_trace.return_value = (tmp_path / "raw.json", 1)
        pipeline.execute_pipeline.return_value = []
        settings = SimpleNamespace(workspace_dir=tmp_path / "ws")
        run_dir = settings.workspace_dir / "agent-1" / "exp" / "fault-bucketing" / "run"
        run_dir.mkdir(parents=True)
        (run_dir / "pipeline_summary.json").write_text('{"bucketing_tokens": {}, "extraction_tokens": {}}')
        await run_task("t", _req(agent_domain="flash"), session, trace, pipeline,
                       asyncio.Semaphore(1), settings, {})
        assert pipeline.execute_pipeline.await_args.kwargs["agent_domain"] == "flash"

    @pytest.mark.asyncio
    async def test_absent_tag_forwards_none(self, tmp_path):
        session, trace, pipeline = AsyncMock(), AsyncMock(), AsyncMock()
        trace.acquire_trace.return_value = (tmp_path / "raw.json", 1)
        pipeline.execute_pipeline.return_value = []
        settings = SimpleNamespace(workspace_dir=tmp_path / "ws")
        run_dir = settings.workspace_dir / "agent-1" / "exp" / "fault-bucketing" / "run"
        run_dir.mkdir(parents=True)
        (run_dir / "pipeline_summary.json").write_text('{"bucketing_tokens": {}, "extraction_tokens": {}}')
        await run_task("t", _req(), session, trace, pipeline, asyncio.Semaphore(1), settings, {})
        assert pipeline.execute_pipeline.await_args.kwargs["agent_domain"] is None


class _FakeBucket:
    fault_name = "pod-delete"

    def __init__(self, events):
        self._d = {
            "fault_id": "pod-delete", "fault_name": "pod-delete", "severity": "application_fault",
            "injection_timestamp": "2026-01-01T10:00:00Z", "namespace": "ns", "target_pod": "p",
            "run_id": "run-1", "experiment_id": "exp-1", "agent_id": "agent-1",
            "agent_name": "ace-local",   # as on a live run: the first name seen is the chaos infra
            "events": events,
        }

    def to_dict(self):
        return dict(self._d)


def _raw_trace(tag):
    """A raw Langfuse trace: infra + agent identities, and (if tagged) the sidecar's domain_tag."""
    evs = [
        {"name": "experiment-triggered", "metadata": json.dumps({"agent_id": "infra-9", "agent_name": "ace-local"})},
        {"name": "llm-call", "metadata": json.dumps(
            {"agent_id": "agent-x", "agent_name": "any-name-at-all", **({"domain_tag": tag} if tag else {})})},
    ]
    return evs


@pytest.fixture
def run_service(monkeypatch, tmp_path):
    async def go(tag, agent_domain=None, events=None):
        events = _spans() if events is None else events
        (tmp_path / "raw.json").write_text(json.dumps(_raw_trace(tag)))
        bucketing_calls = []
        go.bucketing_calls = bucketing_calls

        class _FakeBucketing:
            total_input_tokens = total_output_tokens = 0
            def __init__(self, **kw): bucketing_calls.append(kw)
            async def run(self): return {"pod-delete": _FakeBucket(events)}

        class _Extractor(TraceMetricsExtractor):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.llm_client = FakeLLM()

        monkeypatch.setattr(ps, "FaultBucketingPipeline", _FakeBucketing)
        monkeypatch.setattr(ps, "TraceMetricsExtractor", _Extractor)
        out = tmp_path / "out"
        results = await ps.BucketPipelineService().execute_pipeline(
            trace_file=str(tmp_path / "raw.json"), output_dir=str(out), batch_size=5,
            store_to_mongodb=False, agent_id="agent-1", config={"x": 1}, agent_domain=agent_domain)
        files = sorted((out / "metrics").glob("*_metrics.json"))
        return results, [json.loads(f.read_text()) for f in files]
    return go


TIMING = ["time_to_detect", "time_to_mitigate", "detection_success",
          "agent_fault_detection_time", "agent_fault_mitigation_time", "fault_injection_time"]


@pytest.mark.asyncio
class TestExecutePipelineTags:
    async def test_flash_tag_from_trace(self, run_service):
        results, files = await run_service("flash")
        doc = files[0]
        assert results[0]["metric_domain"] == "flash" and doc["metric_domain"] == "flash"
        assert doc["quantitative"]["metric_domain"] == "flash"
        assert all(doc["quantitative"][f] is None for f in TIMING)
        assert doc["quantitative"]["input_tokens"] == 300
        assert "time_to_detect" not in doc["quantitative"]["enabled_metrics"]

    async def test_sre_tag_from_trace(self, run_service):
        _, files = await run_service("sre")
        q = files[0]["quantitative"]
        assert files[0]["metric_domain"] == "sre" and q["time_to_detect"] == 5.0 and q["detection_success"] == 1
        assert "time_to_detect" in q["enabled_metrics"]

    async def test_names_and_ids_in_the_trace_play_no_part(self, run_service):
        # bucket agent_name is "ace-local", trace names are arbitrary: only domain_tag decides
        _, files = await run_service("flash")
        assert files[0]["metric_domain"] == "flash"

    async def test_explicit_request_tag_overrides_the_trace(self, run_service):
        _, files = await run_service("sre", agent_domain="flash")
        assert files[0]["metric_domain"] == "flash" and files[0]["quantitative"]["time_to_detect"] is None

    async def test_explicit_tag_works_for_traces_without_one(self, run_service):
        _, files = await run_service(None, agent_domain="flash")
        assert files[0]["metric_domain"] == "flash"

    async def test_telemetry_gap_doc_honours_the_tag(self, run_service):
        _, files = await run_service("flash", events=[])
        doc = files[0]
        assert doc["telemetry_status"] == "missing" and doc["metric_domain"] == "flash"
        assert "detection_success" not in doc["quantitative"] and "fault_injection_time" not in doc["quantitative"]
        assert "enabled_metrics" in doc["quantitative"]

    async def test_telemetry_gap_doc_sre_keeps_timing_fields(self, run_service):
        _, files = await run_service("sre", events=[])
        q = files[0]["quantitative"]
        assert q["metric_domain"] == "sre" and "detection_success" in q and q["fault_injection_time"]


@pytest.mark.asyncio
class TestRunsWithoutATagAreCertifiedQualitativeOnly:
    async def test_no_tag_gets_the_default_tag(self, run_service):
        results, files = await run_service(None)
        doc = files[0]
        assert results[0]["metric_domain"] == "default" and doc["metric_domain"] == "default"
        q = doc["quantitative"]
        assert q["enabled_metrics"] == [] and q["selected_metrics"] == []
        assert all(q[f] is None for f in TIMING) and q["tool_selection_accuracy"] is None
        assert q["input_tokens"] == 300                     # always-on data is still collected

    async def test_unknown_tag_is_treated_like_no_tag(self, run_service):
        _, files = await run_service("bank")
        assert files[0]["metric_domain"] == "default" and files[0]["quantitative"]["time_to_detect"] is None

    async def test_no_tag_still_runs_bucketing(self, run_service):
        await run_service(None)
        assert len(run_service.bucketing_calls) == 1

    async def test_telemetry_gap_doc_for_a_default_run(self, run_service):
        _, files = await run_service(None, events=[])
        doc = files[0]
        assert doc["metric_domain"] == "default" and "detection_success" not in doc["quantitative"]

    async def test_unreadable_trace_without_explicit_tag_gets_default(self, tmp_path):
        assert ps._resolve_run_tag(str(tmp_path / "nope.json"), None) == ("default", "default")

    async def test_unreadable_trace_with_explicit_tag_is_fine(self, tmp_path):
        assert ps._resolve_run_tag(str(tmp_path / "nope.json"), "flash") == ("flash", "request")
