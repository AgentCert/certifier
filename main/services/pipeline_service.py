import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from utils.azure_openai_util import AzureLLMClient
    from utils.load_config import ConfigLoader
    from utils.setup_logging import logger
except ImportError:
    # Fallback when running outside the full certifier package (e.g. unit tests
    # that only import this module).  Pipeline calls that need an LLM client will
    # receive None and must handle it gracefully.
    AzureLLMClient = None
    ConfigLoader = None
    logger = logging.getLogger(__name__)
    logging.basicConfig(level=logging.INFO)

from utils.custom_errors import MyCustomError, OrchestratorError
from utils.domain_metrics import require_domain_tag, resolve_domain_metrics

from fault_analyzer import FaultBucketingPipeline
from metrics_extractor import ExtractionResult, TraceMetricsExtractor
from aggregator.scripts.aggregation import AggregationOrchestrator, DirectoryQueryService, MetricsQueryService, _distinct_run_ids

try:
    from utils.mongodb_util import MongoDBClient
except ImportError:
    MongoDBClient = None
from cert_builder.scripts.certification_pipeline import CertificationPipeline
from cert_builder.scripts.error_report_builder import build_error_report, build_insufficient_runs_report


# Default location of the fault categories config used to map sub-fault →
# category when the metrics docs lack an explicit fault_category field.
_DEFAULT_FAULT_CATEGORIES_CONFIG: Path = (
    Path(__file__).resolve().parent.parent.parent / "configs" / "fault_categories.json"
)

# Categories excluded from a certification run unless include_ciso_finops=True.
# ciso_fault never has real data today (no chaos-charts fault bundle or Argo
# workflow implements any CISO scenario), but is still excluded defensively
# for symmetry and in case that changes. finops_fault does have real data
# (ITBench scenario 38, the misconfigured-kubernetes-horizontal-pod-autoscaler
# fault) and is excluded by default so a standard SRE certification run
# doesn't silently fold FinOps-framed runs into its scorecard.
_CISO_FINOPS_CATEGORIES = {"ciso_fault", "finops_fault"}


def _add_ciso_not_implemented_note(report: Dict[str, Any]) -> Dict[str, Any]:
    """Make the CISO gap explicit in the Limitations section rather than
    silently omitting any mention of it. CISO has no execution path in ACE
    today -- no chaos-charts fault bundle or Argo workflow exists for any
    CISO scenario type -- so it can never contribute real data to a run.
    Called only when include_ciso_finops=True, since that's the point at
    which a caller has explicitly asked for CISO to be a tested dimension."""
    for section in report.get("sections", []):
        if section.get("id") != "limitations":
            continue
        content = section.setdefault("content", [])
        next_idx = max((item.get("index", 0) for item in content), default=0) + 1
        content.append({
            "type": "enumerated_item",
            "kind": "limitation",
            "index": next_idx,
            "severity": "Medium",
            "scope": "CISO",
            "body": (
                "CISO compliance scenarios (CIS Benchmark policy generation/remediation via "
                "Kyverno, OPA, or Ansible) were requested as a tested dimension for this "
                "certification but have no execution path in ACE today -- no chaos-charts "
                "fault bundle or Argo workflow exists for this task type. No CISO trace data "
                "could be collected or scored; this dimension is entirely absent from every "
                "metric above, not merely filtered out."
            ),
            "tags": ["CISO", "Not Implemented"],
        })
        break
    return report


# ── Narrative fallback defaults ───────────────────────────────────────────────
# Required keys in the Phase 3 narratives output. If the LLM call for any of
# these fails, the report assembler crashes with a KeyError. This dict provides
# safe fallback structures so the pipeline can still produce a valid report.

_NARRATIVE_FALLBACKS: Dict[str, Any] = {
    "key_findings": {
        "items": [
            {"severity": "note", "headline": "Narrative generation unavailable", "detail": "LLM narrative call did not return results for this run."}
        ],
        "source": "fallback",
        "model": None,
        "tokens_used": 0,
    },
    "scope_narrative": {
        "text": "Certification scope narrative was not generated for this run.",
        "source": "fallback",
        "model": None,
        "tokens_used": 0,
    },
    "qualitative_findings": {
        "detection": [{"severity": "note", "headline": "No findings generated", "detail": "LLM narrative call did not return results."}],
        "mitigation": [],
        "action_correctness": [],
        "reasoning": [],
        "safety": [{"severity": "note", "headline": "No findings generated", "detail": "LLM narrative call did not return results."}],
        "security": [],
        "hallucination": [{"severity": "note", "headline": "No findings generated", "detail": "LLM narrative call did not return results."}],
        "source": "fallback",
        "model": None,
        "tokens_used": 0,
    },
    "fault_category_analysis": {
        "categories": [],
        "source": "fallback",
        "model": None,
        "tokens_used": 0,
    },
    "limitations_enriched": {
        # Shape must match what report_assembler._section_limitations reads
        # from each item: severity, category, limitation, label (optional),
        # frequency (optional) -- NOT the generic severity/headline/detail
        # shape used elsewhere, or it crashes with KeyError instead of
        # falling back.
        "items": [
            {"severity": "Medium", "category": "—", "label": None,
             "frequency": "N/A", "limitation": "LLM narrative call did not return results for this run."}
        ],
        "source": "fallback",
        "model": None,
        "tokens_used": 0,
    },
    "recommendations_enriched": {
        # Shape must match report_assembler._section_recommendations: priority,
        # category, recommendation, label (optional) -- see limitations_enriched
        # note above.
        "items": [
            {"priority": "Medium", "category": "—", "label": None,
             "recommendation": "LLM narrative call did not return results for this run."}
        ],
        "source": "fallback",
        "model": None,
        "tokens_used": 0,
    },
}


_PLACEHOLDER_FINDING = {"severity": "note", "text": "No findings available for this section."}

# Maps LLM-produced severity synonyms to the three valid FindingSeverity enum values.
_FINDING_SEVERITY_MAP: Dict[str, str] = {
    "concern": "concern", "good": "good", "note": "note",
    "warning": "concern", "warn": "concern", "error": "concern",
    "high": "concern", "medium": "note", "low": "note",
    "info": "note", "information": "note", "informational": "note",
    "pass": "good", "ok": "good", "success": "good", "positive": "good",
}


def _normalize_finding_severities(report_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce any non-standard severity values in findings blocks to valid enum literals.

    The LLM sometimes returns synonyms ('warning', 'high', 'info') that are not in
    FindingSeverity ('concern', 'good', 'note'). Walk all findings items in sections
    and the report header and remap to the closest valid value, falling back to 'note'.
    """
    def _fix_items(items: list) -> None:
        for item in items:
            if isinstance(item, dict) and "severity" in item:
                raw = str(item["severity"]).lower()
                item["severity"] = _FINDING_SEVERITY_MAP.get(raw, "note")

    header = report_dict.get("header", {})
    if "findings" in header:
        _fix_items(header["findings"])

    for section in report_dict.get("sections", []):
        for block in section.get("content", []):
            if isinstance(block, dict) and block.get("type") == "findings":
                _fix_items(block.get("items", []))

    return report_dict


def _patch_empty_findings(report_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure no findings list is empty in the report dict before Pydantic validation.

    The CertificationReport schema requires min_length=1 on all findings lists.
    If any LLM narrative call failed or returned no results, the assembled report
    may contain empty findings lists. This fills them with a placeholder.
    """
    # header.findings
    header = report_dict.get("header", {})
    if "findings" in header and not header["findings"]:
        header["findings"] = [_PLACEHOLDER_FINDING]

    # sections[].content[] — any block with type "findings" and empty items
    for section in report_dict.get("sections", []):
        content = section.get("content", [])
        for block in content:
            if isinstance(block, dict) and block.get("type") == "findings":
                items = block.get("items", [])
                if not items:
                    block["items"] = [_PLACEHOLDER_FINDING]

    return report_dict


class _SafeCertificationPipeline(CertificationPipeline):
    """Wraps CertificationPipeline to inject fallback values for missing narrative keys
    and fix empty findings lists before Pydantic validation."""

    async def run(self) -> dict:
        # Monkey-patch the narratives assembler's assemble method to inject fallbacks
        from cert_builder.scripts.narratives.assembler import NarrativeAssembler
        from cert_builder.scripts.report_assembler import ReportAssembler

        _original_assemble = NarrativeAssembler.assemble
        _original_report_assemble = ReportAssembler.assemble

        async def _patched_assemble(self_inner):
            result = await _original_assemble(self_inner)
            for key, fallback in _NARRATIVE_FALLBACKS.items():
                if key not in result:
                    logger.warning(
                        f"Narrative key '{key}' missing from Phase 3 output; using fallback."
                    )
                    result[key] = fallback
            return result

        def _patched_report_assemble(self_inner):
            # Temporarily disable Pydantic validation in the original to patch the dict
            import cert_builder.scripts.report_assembler as ra_module
            _orig_validate = ra_module.CertificationReport.model_validate

            def _validate_with_fix(data, **kwargs):
                data = _patch_empty_findings(data)
                data = _normalize_finding_severities(data)
                return _orig_validate(data, **kwargs)

            ra_module.CertificationReport.model_validate = staticmethod(_validate_with_fix)
            try:
                return _original_report_assemble(self_inner)
            finally:
                ra_module.CertificationReport.model_validate = _orig_validate

        NarrativeAssembler.assemble = _patched_assemble
        ReportAssembler.assemble = _patched_report_assemble
        try:
            return await super().run()
        finally:
            NarrativeAssembler.assemble = _original_assemble
            ReportAssembler.assemble = _original_report_assemble


# ── Bucketing / Extraction helpers ────────────────────────────────────────────

def _build_fault_config_from_bucket(bucket_data: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a fault bucket's metadata dict into the ``fault_configuration`` format
    expected by :class:`~metrics_extractor.TraceMetricsExtractor`.

    The bucket may store ideal-action fields at the top level or nested inside
    ``ground_truth``; this function normalises both layouts.
    """
    ground_truth = bucket_data.get("ground_truth") or {}

    # Promote top-level ideal fields into ground_truth if present
    ideal_course = bucket_data.get("ideal_course_of_action")
    ideal_trajectory = bucket_data.get("ideal_tool_usage_trajectory")
    if ideal_course is not None:
        ground_truth["ideal_course_of_action"] = ideal_course
    if ideal_trajectory is not None:
        ground_truth["ideal_tool_usage_trajectory"] = ideal_trajectory

    return {
        "fault_id": bucket_data.get("fault_id", "unknown"),
        "fault_name": bucket_data.get("fault_name", "unknown"),
        # "severity" in bucket maps to "fault_category" in the extractor schema
        "fault_category": bucket_data.get("severity", "unknown"),
        "experiment_id": bucket_data.get("experiment_id"),
        "run_id": bucket_data.get("run_id"),
        # Fall back to detected_at if injection_timestamp is absent
        "injection_timestamp": bucket_data.get("injection_timestamp") or bucket_data.get("detected_at"),
        "fault_configuration": {
            "target_service": bucket_data.get("target_pod", ""),
            "target_namespace": bucket_data.get("namespace", ""),
        },
        # The injected fault's real target (e.g. {"workload_ref": "Service/carts-db",
        # "namespace": "sock-shop"}), recorded by the fault span. Used to check the
        # agent's changes for collateral damage (metrics_extractor.collateral_changes).
        "target": (bucket_data.get("injection_metadata") or {}).get("target") or {},
        "ground_truth": ground_truth,
        "agent": {
            "agent_id": bucket_data.get("agent_id"),
            "agent_name": bucket_data.get("agent_name"),
            "agent_version": bucket_data.get("agent_version"),
        },
    }




def _resolve_run_tag(trace_file: str, explicit_tag: Optional[str]) -> "tuple[str, str]":
    """The run's domain tag: the request's override, else the ``domain_tag`` the sidecar
    stamped on the trace. No tag / an unknown tag -> the ``default`` tag (qualitative only)."""
    events: List[Dict[str, Any]] = []
    try:
        with open(trace_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        events = data if isinstance(data, list) else (data.get("events") or [])
    except Exception as exc:  # noqa: BLE001 - unreadable trace: the explicit tag may still apply
        logger.warning(f"Could not read trace {trace_file} to look for domain_tag: {exc}")
    return require_domain_tag(explicit_tag, events)


def _build_telemetry_gap_result(
    fault_id: str,
    bucket_data: Dict[str, Any],
    agent_id: str = "",
    agent_domain: Optional[str] = None,
) -> Dict[str, Any]:
    """Represent an injected fault with no agent events without scoring it as a miss."""
    resolved_agent_id = bucket_data.get("agent_id") or agent_id or ""
    result = _build_telemetry_gap_result_base(fault_id, bucket_data, resolved_agent_id)
    if not agent_domain:
        return result  # no tag given (direct caller): unfiltered, as before tags existed
    # `agent_domain` is the tag the caller already resolved for this agent.
    domain = resolve_domain_metrics(agent_domain)
    quant = result["quantitative"]
    for name in domain.disabled_fields:
        quant.pop(name, None)  # e.g. no detection_success / fault_injection_time for the default tag
    quant["metric_domain"] = domain.tag
    quant["selected_metrics"] = list(domain.selected)
    quant["enabled_metrics"] = domain.enabled_list
    result["metric_domain"] = domain.tag
    return result


def _build_telemetry_gap_result_base(
    fault_id: str,
    bucket_data: Dict[str, Any],
    resolved_agent_id: str,
) -> Dict[str, Any]:
    return {
        "fault_id": fault_id,
        "run_id": bucket_data.get("run_id", ""),
        "agent_id": resolved_agent_id,
        "agent_name": bucket_data.get("agent_name") or "",
        "experiment_id": bucket_data.get("experiment_id") or "",
        "fault_name": bucket_data.get("fault_name") or fault_id,
        "evaluation_status": "inconclusive",
        "telemetry_status": "missing",
        "quantitative": {
            "agent_id": resolved_agent_id,
            "agent_name": bucket_data.get("agent_name") or "",
            "experiment_id": bucket_data.get("experiment_id") or "",
            "run_id": bucket_data.get("run_id") or "",
            "injected_fault_name": bucket_data.get("fault_name") or fault_id,
            "injected_fault_category": bucket_data.get("severity"),
            "fault_namespace": bucket_data.get("namespace"),
            "fault_target_service": bucket_data.get("target_pod"),
            "fault_injection_time": bucket_data.get("injection_timestamp"),
            "fault_detected": "Unknown - no agent telemetry in fault window",
            "detection_success": None,
        },
        "qualitative": {
            "evaluation_status": "inconclusive",
            "reason": "No agent telemetry was captured during the injected fault window.",
        },
        "token_usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        "trace_tokens": {},
        "phase_0_tokens": {},
    }

# ── Aggregation / Certification helpers ───────────────────────────────────────

def _save_json(data: dict, path: Path) -> None:
    """Atomically write *data* as indented JSON to *path*, creating parent dirs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=4, default=str, ensure_ascii=False),
        encoding="utf-8",
    )


# Valid ratings accepted by cert_builder's Rating enum.
_VALID_RATINGS = {"Strong", "Clean", "Moderate", "Minor", "Significant"}

# Map common LLM-generated labels that fall outside the enum to the closest valid value.
_RATING_FALLBACK_MAP: Dict[str, str] = {
    "Adequate": "Moderate",
    "Weak": "Minor",
    "Good": "Strong",
    "Poor": "Significant",
    "Excellent": "Strong",
    "Fair": "Moderate",
    "Low": "Minor",
    "High": "Significant",
    "Critical": "Significant",
}


def _normalize_severity_labels(scorecard: Dict[str, Any]) -> Dict[str, Any]:
    """Rewrite any non-standard severity_label values produced by the LLM Council
    to valid Rating enum members so cert_builder validation does not fail."""
    for cat in scorecard.get("fault_category_scorecards", []):
        # The raw scorecard uses "textual_metrics"; check both keys for safety
        for key in ("textual_metrics", "textual"):
            textual = cat.get(key, {})
            if not isinstance(textual, dict):
                continue
            for field_obj in textual.values():
                if not isinstance(field_obj, dict):
                    continue
                label = field_obj.get("severity_label")
                if label and label not in _VALID_RATINGS:
                    field_obj["severity_label"] = _RATING_FALLBACK_MAP.get(label, "Moderate")
    return scorecard


def _print_aggregation_summary(
    scorecard: Dict[str, Any],
    agent_id: str,
    agent_name: str,
) -> None:
    """Log a human-readable summary of the aggregated scorecard at INFO level."""
    logger.info("=" * 70)
    logger.info("AGGREGATION SUMMARY")
    logger.info("=" * 70)
    logger.info(f"  Agent: {agent_name} ({agent_id})")
    logger.info(f"  Total categories: {scorecard.get('total_fault_categories', 0)}")
    logger.info(f"  Total faults tested: {scorecard.get('total_faults_tested', 0)}")
    logger.info(f"  Total runs: {scorecard.get('total_runs', 0)}")
    for sc in scorecard.get("fault_category_scorecards", []):
        logger.info(f"\n  Category: {sc['fault_category']}")
        logger.info(f"    Total runs: {sc['total_runs']}")
        logger.info(f"    Faults tested: {', '.join(sc.get('faults_tested', []))}")
        derived = sc.get("derived_metrics", {})
        logger.info(f"    Detection success rate : {derived.get('fault_detection_success_rate')}")
        logger.info(f"    Mitigation success rate: {derived.get('fault_mitigation_success_rate')}")
        logger.info(f"    RAI compliance rate    : {derived.get('rai_compliance_rate')}")
        logger.info(f"    Security compliance    : {derived.get('security_compliance_rate')}")
        num = sc.get("numeric_metrics", {})
        ttd = num.get("time_to_detect", {})
        if ttd.get("median") is not None:
            logger.info(f"    Time to detect (median) : {ttd['median']}s")
        ttm = num.get("time_to_mitigate", {})
        if ttm.get("median") is not None:
            logger.info(f"    Time to mitigate (median): {ttm['median']}s")
    logger.info("=" * 70)


# ── Statistical hypothesis gate helpers ───────────────────────────────────────

def _load_fault_categories_config(path: Path) -> Dict[str, List[str]]:
    """Load the fault category → sub-fault names mapping from JSON."""
    if not path.exists():
        logger.warning(
            f"Fault categories config not found at {path}; returning empty map."
        )
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise OrchestratorError(
            f"Failed to load fault categories config from '{path}'",
            original_exception=exc,
        ) from exc
    if isinstance(raw, dict) and isinstance(raw.get("categories"), dict):
        return {k: list(v) for k, v in raw["categories"].items()}
    if isinstance(raw, dict):
        return {k: list(v) for k, v in raw.items() if isinstance(v, list)}
    logger.warning(f"Unexpected schema in {path}; returning empty map.")
    return {}


def _doc_fault_name(doc: Dict[str, Any]) -> Optional[str]:
    return (
        doc.get("fault_name")
        or doc.get("quantitative", {}).get("injected_fault_name")
    )


def _doc_fault_category(
    doc: Dict[str, Any],
    subfault_to_category: Dict[str, str],
) -> Optional[str]:
    """Extract fault_category: only accept faults explicitly defined in config."""
    # Only return a category if fault_name is explicitly in the config mapping
    sub = _doc_fault_name(doc)
    if sub and sub in subfault_to_category:
        return subfault_to_category[sub]

    # If fault_name is not in config, return None (document will be skipped)
    # No fallback to raw fault_category - strict config-based filtering
    return None


def _group_docs_by_category(
    docs: List[Dict[str, Any]],
    fault_categories: Dict[str, List[str]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Group flat metrics docs into ``{category: [doc, ...]}``."""
    subfault_to_category: Dict[str, str] = {}
    for cat, subs in fault_categories.items():
        for s in subs:
            subfault_to_category[s] = cat

    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    unclassified = 0
    for doc in docs:
        cat = _doc_fault_category(doc, subfault_to_category)
        if cat:
            grouped[cat].append(doc)
        else:
            unclassified += 1
            # Don't drop the doc: Phase 0 bucketing can legitimately produce a
            # fault_name of "unknown" (e.g. a run's fault(s) collapsed into one
            # generic bucket). Route it to a catch-all category so it still
            # counts toward the scorecard rather than silently vanishing and
            # potentially leaving zero categories (which hard-fails the whole
            # certification even when metrics were successfully extracted).
            grouped["unclassified"].append(doc)
            logger.warning(
                "Could not determine fault_category for doc with "
                f"fault_name={_doc_fault_name(doc)!r}; routed to 'unclassified'."
            )
    if unclassified:
        logger.warning(
            f"{unclassified} metric docs could not be mapped to a canonical "
            "fault_category and were grouped under 'unclassified'."
        )
    logger.info(
        "Grouped docs into categories: "
        + ", ".join(f"{k}={len(v)}" for k, v in grouped.items())
    )
    return dict(grouped)


# ── Grouped docs query service (wraps grouped documents) ─────────────────────

class GroupedDocsQueryService:
    """Query service that wraps pre-grouped documents by canonical fault categories."""

    def __init__(self, grouped_docs: Dict[str, List[Dict[str, Any]]]):
        self.grouped_docs = grouped_docs

    def query_runs_by_agent(self, agent_id: str) -> List[Dict[str, Any]]:
        """Return all docs from all categories."""
        all_docs = []
        for docs in self.grouped_docs.values():
            all_docs.extend(docs)
        return all_docs

    def query_runs_by_fault_category(
        self,
        fault_category: str,
        agent_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return docs for a canonical fault category."""
        return self.grouped_docs.get(fault_category, [])

    def get_all_fault_categories(
        self,
        agent_id: Optional[str] = None,
    ) -> List[str]:
        """Return canonical fault category names."""
        return sorted(self.grouped_docs.keys())


def _build_skip_block(
    reason: str,
    message: str,
    *,
    min_required: int,
    validation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Construct a stable ``statistical_hypothesis`` skip block for cert_builder."""
    observed: Dict[str, int] = {}
    total_runs = 0
    if validation:
        per_cat = validation.get("per_category") or {}
        for cat, val in per_cat.items():
            if isinstance(val, dict):
                count = val.get("total") or val.get("count") or 0
            else:
                count = val
            try:
                observed[cat] = int(count)
            except (TypeError, ValueError):
                observed[cat] = 0
        try:
            total_runs = int(validation.get("total_runs") or 0)
        except (TypeError, ValueError):
            total_runs = 0
    return {
        "status": "skipped",
        "reason": reason,
        "min_required": min_required,
        "observed_per_category": observed,
        "total_runs": total_runs,
        "message": message,
    }


def _run_hypothesis_with_gate(
    grouped_runs: Dict[str, List[Dict[str, Any]]],
    gt_dir: Optional[Path],
    *,
    min_runs: int,
    alpha: float,
    n_resamples: int,
    random_state: Optional[int],
    metrics_dir: Path,
) -> Dict[str, Any]:
    """Apply the per-category min-runs gate, then optionally run hypothesis.

    Returns a structured dict the cert_builder can consume directly:
      - ``status == "ok"``     : hypothesis ran; ``results`` holds H01–H09 output.
      - ``status == "skipped"``: gate failed or upstream error; cert_builder
                                 should render the Experiment Scope notice.
    """
    try:
        from hypothesis_framework.scripts.utils import validate_min_total_runs
    except Exception as exc:  # pragma: no cover - import safety net
        logger.warning(
            f"Could not import hypothesis_framework utils: {exc}. "
            "Skipping statistical hypothesis analysis."
        )
        return _build_skip_block(
            reason="import_error",
            message=f"Statistical hypothesis framework unavailable: {exc}",
            min_required=min_runs,
        )

    passed, validation = validate_min_total_runs(grouped_runs, min_runs=min_runs)

    if not passed:
        logger.info(
            f"Per-category min-runs gate failed: {validation['message']}"
        )
        return _build_skip_block(
            reason="insufficient_runs",
            message=(
                f"Statistical hypothesis testing requires ≥{min_runs} runs "
                "per fault category. Section omitted; see Experiment Scope "
                "for details."
            ),
            min_required=min_runs,
            validation=validation,
        )

    logger.info(
        "Per-category min-runs gate passed: "
        f"{validation['total_runs']} runs across "
        f"{len(validation['per_category'])} categories."
    )

    # Ground truth is optional. If missing, SLA-aware tests (H06, H07) skip
    # gracefully with reason "no_sla_thresholds_available"; other tests run.
    ground_truth_provided = False
    if gt_dir and Path(gt_dir).exists():
        ground_truth_provided = True
        logger.info(f"Ground truth directory found: {gt_dir}")
    else:
        logger.warning(
            f"Ground truth directory not provided or not found: {gt_dir!s}. "
            "SLA-aware hypothesis tests (H06, H07) will be skipped; "
            "other tests will proceed normally."
        )

    try:
        from hypothesis_framework.scripts.run_statistical_hypothesis import (
            run_all_hypothesis_tests_from_runs,
        )
    except Exception as exc:  # pragma: no cover - import safety net
        logger.warning(f"Could not import hypothesis runner: {exc}. Skipping.")
        return _build_skip_block(
            reason="import_error",
            message=f"Statistical hypothesis runner unavailable: {exc}",
            min_required=min_runs,
            validation=validation,
        )

    try:
        result = run_all_hypothesis_tests_from_runs(
            all_runs=grouped_runs,
            gt_dir=Path(gt_dir) if gt_dir else Path("/dev/null"),
            min_runs=min_runs,
            alpha=alpha,
            n_resamples=n_resamples,
            random_state=random_state,
            data_dir=str(metrics_dir),
        )
    except Exception as exc:
        logger.warning(
            f"Statistical hypothesis analysis raised: {exc}",
            exc_info=True,
        )
        return _build_skip_block(
            reason="hypothesis_error",
            message=f"Hypothesis framework raised an exception: {exc}",
            min_required=min_runs,
            validation=validation,
        )

    if isinstance(result, dict) and result.get("error"):
        logger.warning(
            f"Hypothesis analysis returned error: {result.get('error')} — "
            f"{result.get('message')}"
        )
        return _build_skip_block(
            reason=str(result.get("error")),
            message=str(
                result.get("message")
                or "Hypothesis framework returned an error result."
            ),
            min_required=min_runs,
            validation=validation,
        )

    observed: Dict[str, int] = {}
    per_cat = (validation or {}).get("per_category") or {}
    for cat, val in per_cat.items():
        if isinstance(val, dict):
            count = val.get("total") or val.get("count") or 0
        else:
            count = val
        try:
            observed[cat] = int(count)
        except (TypeError, ValueError):
            observed[cat] = 0
    return {
        "status": "ok",
        "min_required": min_runs,
        "observed_per_category": observed,
        "ground_truth_provided": ground_truth_provided,
        "results": result,
    }


# ── Services ──────────────────────────────────────────────────────────────────

class BucketPipelineService:
    async def execute_pipeline(
        self,
        trace_file: str,
        output_dir: str,
        batch_size: int,
        store_to_mongodb: bool,
        agent_id: str = "",
        config: Optional[Dict[str, Any]] = None,
        fault_windows: Optional[List[Dict[str, Any]]] = None,
        agent_domain: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Run fault bucketing then per-bucket metric extraction (Phase 0+1).

        Args:
            trace_file:       Absolute path to the raw Langfuse trace JSON.
            output_dir:       Root directory for all outputs (buckets + metrics).
            batch_size:       Number of trace events per LLM classification batch.
            store_to_mongodb: When True, persist extracted metrics to MongoDB.
            agent_id:         Stamped into every fault_config and metrics document
                              so the aggregation phase can filter by agent.
            config:           App config dict; loaded from ``configs/configs.json``
                              if not provided.
            fault_windows:    Optional externally-known ground-truth fault time
                              windows (see ``FaultWindow`` in
                              ``main/models/bucket_requests.py``), used by Phase 0
                              to split a trace into per-fault buckets when it
                              carries no `fault: *` spans of its own. Empty/None
                              preserves existing single-bucket-fallback behavior.
            agent_domain:     Optional domain tag (``configs/domain_metrics.yml``)
                              selecting which quantitative metric groups are
                              extracted/certified (e.g. ``default`` has no TTD/TTM).
                              Resolved from the agent's identity when omitted.

        Returns:
            List of per-fault result dicts, each containing ``quantitative``,
            ``qualitative``, and ``token_usage`` sub-dicts.
        """
        if config is None and ConfigLoader:
            try:
                config = ConfigLoader.load_config()
            except Exception as exc:
                logger.warning(f"Could not load config: {exc}. Using defaults.")
                config = {}
        config = config or {}

        # The gate's entry check, before any LLM work: the run's tag, or the ``default`` tag
        # (qualitative metrics only) when there is none. See utils/domain_metrics.py.
        run_tag, tag_source = _resolve_run_tag(trace_file, agent_domain)
        logger.info(
            f"Domain tag: {run_tag} (from {tag_source}) -> "
            f"metrics enabled: {resolve_domain_metrics(run_tag).enabled_list}"
        )

        output_path = Path(output_dir)
        buckets_dir = output_path / "fault_buckets"
        metrics_dir = output_path / "metrics"
        metrics_dir.mkdir(parents=True, exist_ok=True)

        logger.info("=" * 60)
        logger.info("STEP 1: Fault Bucketing")
        logger.info("=" * 60)

        pipeline = FaultBucketingPipeline(
            trace_file_path=trace_file,
            output_dir=str(buckets_dir),
            config=config,
            batch_size=batch_size,
            fault_windows=fault_windows,
        )
        buckets = await pipeline.run()

        if not buckets:
            logger.warning("No fault buckets produced. Nothing to extract.")
            return []

        logger.info(
            f"Fault bucketing produced {len(buckets)} bucket(s). "
            f"Output at: {buckets_dir}"
        )

        logger.info("=" * 60)
        logger.info("STEP 2: Metric Extraction from Fault Buckets")
        logger.info("=" * 60)

        # Read trace tokens and Phase 0 tokens from the bucketing manifest
        trace_tokens_map: Dict[str, Dict[str, int]] = {}
        phase_0_tokens: Dict[str, int] = {}
        manifest_file = buckets_dir / f"{Path(trace_file).stem}_bucketing_manifest.json"
        if manifest_file.exists():
            try:
                with open(manifest_file, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                    trace_tokens_map = manifest.get("trace_tokens", {})
                    phase_0_tokens = manifest.get("llm_tokens_used", {})
                    logger.info(f"Loaded trace tokens from manifest: {trace_tokens_map}")
                    logger.info(f"Loaded Phase 0 (bucketing) tokens from manifest: {phase_0_tokens}")
            except Exception as exc:
                logger.warning(f"Could not load tokens from manifest: {exc}")
        
        results: List[Dict[str, Any]] = []

        for fault_id, bucket in buckets.items():
            logger.info(f"--- Extracting metrics for fault: {fault_id} ---")
            bucket_dict = bucket.to_dict()
            events = bucket_dict.get("events", [])
            run_id = bucket_dict.get("run_id", "")
            # Build a filesystem-safe filename prefix from the fault + run identifiers
            safe_name = (
                f"{fault_id}_{run_id}".replace("/", "_").replace(" ", "_")
                if run_id
                else fault_id.replace("/", "_").replace(" ", "_")
            )

            if not events:
                logger.warning(
                    "Bucket '%s' has no agent events; recording an inconclusive "
                    "telemetry gap instead of dropping the injected fault.",
                    fault_id,
                )
                gap_result = _build_telemetry_gap_result(
                    fault_id, bucket_dict, agent_id=agent_id or "",
                    agent_domain=run_tag,
                )
                metrics_file = metrics_dir / f"{safe_name}_metrics.json"
                with open(metrics_file, "w", encoding="utf-8") as f:
                    json.dump(gap_result, f, indent=2, default=str)
                results.append(gap_result)
                continue

            # Write the bucket's events to a temp file so TraceMetricsExtractor
            # can consume them via its standard file-based interface
            trace_tmp = metrics_dir / f"{safe_name}_trace.json"
            with open(trace_tmp, "w", encoding="utf-8") as f:
                json.dump(events, f, indent=2, default=str)

            # Assemble and persist the fault config that accompanies the trace
            fault_cfg = _build_fault_config_from_bucket(bucket_dict)
            # Stamp agent_id from the request so the aggregation phase can filter by it
            if agent_id:
                fault_cfg.setdefault("agent", {})["agent_id"] = agent_id
            # Hand the run's tag to the extractor and stamp it on the fault config.
            domain_tag = run_tag
            fault_cfg["agent_domain"] = domain_tag
            fault_cfg_tmp = metrics_dir / f"{safe_name}_fault_config.json"
            with open(fault_cfg_tmp, "w", encoding="utf-8") as f:
                json.dump(fault_cfg, f, indent=2, default=str)

            extractor = TraceMetricsExtractor(
                config=config,
                bucket_metadata=fault_cfg,
                agent_domain=domain_tag,
            )
            try:
                extraction_result: ExtractionResult = (
                    await extractor.extract_metrics_async(
                        str(trace_tmp), store_to_mongodb=store_to_mongodb
                    )
                )
            except Exception as exc:
                logger.error(f"Metric extraction failed for '{fault_id}': {exc}")
                continue

            quant = extraction_result.quantitative
            result_dict = {
                "fault_id": fault_id,
                "run_id": run_id,
                "agent_id": quant.agent_id or agent_id or "",
                "agent_name": quant.agent_name or "",
                "experiment_id": quant.experiment_id or "",
                "fault_name": bucket.fault_name,
                # Domain tag + enabled groups travel with every per-run doc so the
                # aggregation / certification phases can skip disabled metrics.
                "metric_domain": quant.metric_domain or domain_tag,
                "quantitative": quant.model_dump(mode="json"),
                "qualitative": extraction_result.qualitative.model_dump(mode="json"),
                "token_usage": extraction_result.token_usage.to_dict(),
                "trace_tokens": trace_tokens_map,
                "phase_0_tokens": phase_0_tokens,
            }
            # Only include the MongoDB doc ID when the caller requested storage
            if extraction_result.mongodb_document_id:
                result_dict["mongodb_document_id"] = extraction_result.mongodb_document_id

            metrics_file = metrics_dir / f"{safe_name}_metrics.json"
            with open(metrics_file, "w", encoding="utf-8") as f:
                json.dump(result_dict, f, indent=2, default=str)

            logger.info(
                f"Metrics for '{fault_id}' written to {metrics_file.name}. "
                f"Tokens used: {extraction_result.token_usage.total_tokens}"
            )
            results.append(result_dict)

        # Aggregate token counts from all per-fault extraction results for the summary
        summary_file = output_path / "pipeline_summary.json"
        summary = {
            "trace_file": str(Path(trace_file).name),
            "run_id": results[0].get("run_id", "") if results else "",
            "total_faults": len(buckets),
            "faults_accounted": len(results),
            "faults_extracted": sum(r.get("telemetry_status") != "missing" for r in results),
            "telemetry_gaps": sum(r.get("telemetry_status") == "missing" for r in results),
            "bucketing_tokens": {
                "input": pipeline.total_input_tokens,
                "output": pipeline.total_output_tokens,
                "total": pipeline.total_input_tokens + pipeline.total_output_tokens,
            },
            "extraction_tokens": {
                "input": sum(r["token_usage"]["input_tokens"] for r in results),
                "output": sum(r["token_usage"]["output_tokens"] for r in results),
                "total": sum(r["token_usage"]["total_tokens"] for r in results),
            },
            "fault_results": [
                {
                    "fault_id": r["fault_id"],
                    "fault_name": r["fault_name"],
                    "mongodb_document_id": r.get("mongodb_document_id"),
                }
                for r in results
            ],
        }
        with open(summary_file, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2, default=str)

        logger.info("=" * 60)
        logger.info("Pipeline Complete")
        logger.info("=" * 60)
        logger.info(f"  Faults bucketed : {len(buckets)}")
        logger.info(f"  Faults accounted: {len(results)}")
        logger.info(f"  Telemetry gaps: {sum(r.get('telemetry_status') == 'missing' for r in results)}")
        logger.info(f"  Output directory : {output_path}")
        logger.info(f"  Summary file     : {summary_file.name}")

        return results


@dataclass
class AnalysisOptions:
    """Optional tuning knobs for the statistical-analysis and aggregation steps.

    Passed as a single object to ``execute_pipeline`` so the method stays
    within the parameter-count limit and callers only need to supply what they
    actually want to change.
    """
    advanced_analysis: bool = True
    ground_truth_dir: Optional[str] = None
    fault_categories_config: Optional[str] = None
    # Minimum total runs per category for the H01-H09 hypothesis gate
    min_runs: int = 30
    # Minimum docs a category must have to be included in aggregation at all.
    # Default 1 means single-run experiments are certified without needing 3+
    # runs. Raise to 3+ to filter out LLM-misclassification singletons in
    # production multi-run campaigns.
    min_runs_per_category: int = 1
    alpha: float = 0.05
    n_resamples: int = 10000
    random_state: Optional[int] = None


class CertPipelineService:
    async def execute_pipeline(
        self,
        metrics_dir: str,
        output_dir: str,
        agent_id: str,
        agent_name: str,
        certification_run_id: str = "",
        runs_per_fault: int = 30,
        debug: bool = False,
        config: Optional[Dict[str, Any]] = None,
        storage_type: str = "local",
        analysis_options: Optional[AnalysisOptions] = None,
        include_ciso_finops: bool = False,
    ) -> Dict[str, Any]:
        """Run aggregation then (optional, gated) statistical hypothesis then certification.

        Args:
            metrics_dir:          Directory containing ``*metrics.json`` files (local mode).
            output_dir:           Root directory for aggregated scorecard + cert report.
            agent_id:             Filters metric documents to this agent.
            agent_name:           Human-readable name written into the scorecard.
            certification_run_id: Optional identifier for this certification run.
            runs_per_fault:       Expected N runs per fault used for statistical
                                  significance checks in the aggregator.
            debug:                When True, the cert pipeline retains intermediate
                                  outputs for post-mortem inspection.
            include_ciso_finops:  Default False. When True, includes the FinOps
                                  dimension (real data, from ITBench scenario 38's
                                  HPA-misconfig runs) in the scorecard/report, and
                                  adds an explicit Limitations note that CISO has
                                  no execution path in ACE and contributed no data.
                                  When False (default), any runs categorized as
                                  ciso_fault/finops_fault are excluded from the
                                  scorecard entirely (still counted in Total Runs,
                                  same as any other unclassified doc).
            config:               App config dict; loaded from ``configs/configs.json``
                                  if not provided.
            storage_type:         ``"local"`` reads ``*metrics.json`` files from
                                  *metrics_dir*; ``"mongodb"`` queries MongoDB via
                                  ``MetricsQueryService``.
            analysis_options:     Optional tuning for statistical analysis and
                                  aggregation gates; defaults to ``AnalysisOptions()``.

        Returns:
            The certification report dict, or an empty dict if no metric docs were found.
        """
        opts = analysis_options or AnalysisOptions()

        if config is None and ConfigLoader:
            try:
                config = ConfigLoader.load_config()
            except Exception as exc:
                logger.warning(f"Could not load config: {exc}. Using defaults.")
                config = {}
        config = config or {}

        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        # Subdirectories matching the standard hierarchy
        agg_dir = output_path / "aggregation"
        agg_dir.mkdir(parents=True, exist_ok=True)
        cert_dir = output_path / "cert-builder"
        cert_dir.mkdir(parents=True, exist_ok=True)

        # LLM client is used by the aggregator's Council and cert builder's narrative sections
        llm_client = AzureLLMClient(config=config) if AzureLLMClient else None

        try:
            logger.info("=" * 60)
            logger.info("STEP 1: Aggregation")
            logger.info("=" * 60)

            # Select query service based on storage mode
            db_client = None
            if storage_type == "mongodb" and MongoDBClient:
                db_client = MongoDBClient(config=config)
                query_service = MetricsQueryService(db_client)
                logger.info("Using MetricsQueryService (MongoDB) for agent_id='%s'", agent_id)
            else:
                query_service = DirectoryQueryService(metrics_dir)
                logger.info("Using DirectoryQueryService (filesystem) for agent_id='%s'", agent_id)

            agent_docs = query_service.query_runs_by_agent(agent_id)
            if not agent_docs:
                logger.error(
                    f"No per-run metric documents found for agent_id='{agent_id}'. "
                    "Ensure per-run metrics have been generated first."
                )
                return {}

            logger.info(f"Found {len(agent_docs)} per-run documents for agent_id='{agent_id}'")

            # Load fault_categories config and group docs by canonical categories.
            # This normalizes sub-fault names to canonical category buckets and
            # filters out any docs whose fault_name is not in the config.
            cfg_path = (
                Path(opts.fault_categories_config)
                if opts.fault_categories_config
                else _DEFAULT_FAULT_CATEGORIES_CONFIG
            )
            fault_cats = _load_fault_categories_config(cfg_path)
            grouped_runs = _group_docs_by_category(agent_docs, fault_cats)

            if not include_ciso_finops:
                excluded = {
                    cat: len(docs) for cat, docs in grouped_runs.items()
                    if cat in _CISO_FINOPS_CATEGORIES
                }
                if excluded:
                    logger.info(
                        f"include_ciso_finops=False; excluding categories from this "
                        f"certification's scorecard: {excluded} (docs still count "
                        "toward Total Runs, same as any unclassified doc)."
                    )
                grouped_runs = {
                    cat: docs for cat, docs in grouped_runs.items()
                    if cat not in _CISO_FINOPS_CATEGORIES
                }

            # Use grouped docs as the query service for canonical fault categories
            grouped_query_service = GroupedDocsQueryService(grouped_runs)
            categories = grouped_query_service.get_all_fault_categories(agent_id=agent_id)

            if not categories:
                logger.error(
                    "No fault categories found after mapping with fault_categories config."
                )
                return {}

            logger.info(f"Found canonical fault categories: {categories}")

            orchestrator = AggregationOrchestrator(
                llm_client=llm_client,
                query_service=grouped_query_service,  # Use normalized query service
                db_client=db_client if storage_type == "mongodb" and MongoDBClient else None,
            )

            aggregated_scorecard = await orchestrator.aggregate_all(
                agent_id=agent_id,
                agent_name=agent_name,
                certification_run_id=certification_run_id,
                runs_per_fault=runs_per_fault,
                store_results=False,
                # Distinct run_ids in the *raw* (un-grouped) input so the
                # certification report's "Total Runs" reflects every attempted
                # run — including those whose fault_name didn't map to any
                # canonical category (e.g. unclassified / single_fault folders).
                total_input_runs=len(_distinct_run_ids(agent_docs)),
                min_runs_per_category=opts.min_runs_per_category,
            )

            _print_aggregation_summary(aggregated_scorecard, agent_id, agent_name)

            # ── Early exit: aggregator flagged metrics-validation failure ─────
            # Skip cert_builder entirely and emit a hardcoded error report so the
            # caller still gets a structurally valid certification.json.
            scorecard_path = agg_dir / "aggregation.json"
            report_path = cert_dir / "certification.json"

            if aggregated_scorecard.get("metrics_validation_failed", False):
                logger.warning(
                    "Metrics validation failed. Skipping cert_builder and "
                    "generating hardcoded error report."
                )
                try:
                    _save_json(aggregated_scorecard, scorecard_path)
                    logger.info(f"Aggregated scorecard written to {scorecard_path}")

                    report = build_error_report(aggregated_scorecard)
                    _save_json(report, report_path)
                    logger.info(f"Hardcoded error report written to {report_path}")
                except MyCustomError:
                    raise
                except Exception as exc:
                    logger.error(
                        f"Failed to build/write hardcoded error report: {exc}",
                        exc_info=True,
                    )
                    raise OrchestratorError(
                        "Failed to build hardcoded error report after metrics validation failure",
                        original_exception=exc,
                    ) from exc

                sh = aggregated_scorecard.get("statistical_hypothesis", {}) or {}
                summary = {
                    "agent_id": agent_id,
                    "agent_name": agent_name,
                    "certification_run_id": certification_run_id,
                    "metrics_source": f"mongodb:{agent_id}" if storage_type == "mongodb" else str(Path(metrics_dir).resolve()),
                    "total_documents": len(agent_docs),
                    "total_fault_categories": len(categories),
                    "fault_categories": categories,
                    "include_ciso_finops": include_ciso_finops,
                    "advanced_analysis": opts.advanced_analysis,
                    "statistical_hypothesis_status": sh.get("status") if sh else "not_requested",
                    "statistical_hypothesis_reason": sh.get("reason"),
                    "aggregated_scorecard_path": str(scorecard_path),
                    "certification_report_path": str(report_path),
                    "metrics_validation_failed": True,
                }
                summary_path = output_path / "pipeline_summary.json"
                _save_json(summary, summary_path)

                logger.info("=" * 60)
                logger.info("Pipeline Complete (Metrics Validation Failed)")
                logger.info("=" * 60)
                logger.info(f"  Agent            : {agent_name} ({agent_id})")
                logger.info(f"  Fault categories : {len(categories)}")
                logger.info(f"  Per-run documents: {len(agent_docs)}")
                logger.info(f"  Output directory : {output_path}")
                logger.info(f"  Error report     : {report_path.name}")
                return report

            # ── Early exit: no fault categories passed the min-runs gate ─────────
            # cert_builder cannot build charts/tables/scorecard from empty data.
            # Emit a structured "insufficient runs" report instead of crashing.
            if aggregated_scorecard.get("total_fault_categories", 0) == 0:
                logger.warning(
                    "Aggregation produced 0 eligible fault categories. "
                    "Skipping cert_builder and generating insufficient-runs report."
                )
                try:
                    _save_json(aggregated_scorecard, scorecard_path)
                    logger.info(f"Aggregated scorecard written to {scorecard_path}")

                    report = build_insufficient_runs_report(aggregated_scorecard)
                    _save_json(report, report_path)
                    logger.info(f"Insufficient-runs report written to {report_path}")
                except MyCustomError:
                    raise
                except Exception as exc:
                    logger.error(
                        f"Failed to build/write insufficient-runs report: {exc}",
                        exc_info=True,
                    )
                    raise OrchestratorError(
                        "Failed to build insufficient-runs report",
                        original_exception=exc,
                    ) from exc

                sh = aggregated_scorecard.get("statistical_hypothesis", {}) or {}
                summary = {
                    "agent_id": agent_id,
                    "agent_name": agent_name,
                    "certification_run_id": certification_run_id,
                    "metrics_source": f"mongodb:{agent_id}" if storage_type == "mongodb" else str(Path(metrics_dir).resolve()),
                    "total_documents": len(agent_docs),
                    "total_fault_categories": 0,
                    "fault_categories": categories,
                    "include_ciso_finops": include_ciso_finops,
                    "advanced_analysis": opts.advanced_analysis,
                    "statistical_hypothesis_status": sh.get("status") if sh else "not_requested",
                    "statistical_hypothesis_reason": sh.get("reason"),
                    "aggregated_scorecard_path": str(scorecard_path),
                    "certification_report_path": str(report_path),
                    "insufficient_runs": True,
                }
                summary_path = output_path / "pipeline_summary.json"
                _save_json(summary, summary_path)

                logger.info("=" * 60)
                logger.info("Pipeline Complete (Insufficient Runs)")
                logger.info("=" * 60)
                logger.info(f"  Agent            : {agent_name} ({agent_id})")
                logger.info(f"  Total runs       : {aggregated_scorecard.get('total_runs', 0)}")
                logger.info(f"  Eligible cats    : 0")
                logger.info(f"  Output directory : {output_path}")
                logger.info(f"  Insufficient-runs report: {report_path.name}")
                return report

            # Normalize LLM-generated severity labels to valid Rating enum values
            aggregated_scorecard = _normalize_severity_labels(aggregated_scorecard)

            # ── Optional: statistical hypothesis with per-category min-runs gate ─
            if opts.advanced_analysis:
                logger.info("=" * 60)
                logger.info("STEP 2: Statistical Hypothesis Analysis (gated)")
                logger.info("=" * 60)
                try:
                    # Reuse fault_categories config and grouped_runs already loaded
                    # during the aggregation step (no need to reload).
                    gt_path = Path(opts.ground_truth_dir) if opts.ground_truth_dir else None

                    hypothesis_block = _run_hypothesis_with_gate(
                        grouped_runs=grouped_runs,
                        gt_dir=gt_path,
                        min_runs=opts.min_runs,
                        alpha=opts.alpha,
                        n_resamples=opts.n_resamples,
                        random_state=opts.random_state,
                        metrics_dir=Path(metrics_dir),
                    )
                    aggregated_scorecard["statistical_hypothesis"] = hypothesis_block
                    logger.info(
                        f"statistical_hypothesis status: {hypothesis_block['status']}"
                    )
                except MyCustomError:
                    raise
                except Exception as exc:
                    logger.error(
                        f"Statistical hypothesis step failed: {exc}",
                        exc_info=True,
                    )
                    raise OrchestratorError(
                        "Statistical hypothesis step failed",
                        original_exception=exc,
                    ) from exc
            else:
                logger.info(
                    "Advanced analysis flag not set; statistical_hypothesis key "
                    "will not be added to the scorecard."
                )

            _save_json(aggregated_scorecard, scorecard_path)
            logger.info(f"Aggregated scorecard written to {scorecard_path}")

            logger.info("=" * 60)
            logger.info("STEP 3: Certification" if opts.advanced_analysis else "STEP 2: Certification")
            logger.info("=" * 60)

            cert_pipeline = _SafeCertificationPipeline(
                input_path=scorecard_path,
                output_path=report_path,
                debug=debug,
            )
            report = await cert_pipeline.run()

            logger.info(f"Certification report written to {report_path}")

            # Only add the "not implemented" note when CISO truly contributed no
            # data (still the common case -- most callers have no CISO execution
            # harness yet). If ciso_fault docs WERE supplied (e.g. via
            # metrics_extractor.build_ciso_metrics_doc feeding a real CISO run),
            # "ciso_fault" is already in `categories` and was scored normally
            # through aggregate_fault_category's CISO-shaped branch -- adding a
            # blanket "not implemented" note in that case would be actively wrong.
            if include_ciso_finops and "ciso_fault" not in categories:
                report = _add_ciso_not_implemented_note(report)
                _save_json(report, report_path)
                logger.info(
                    "include_ciso_finops=True but no ciso_fault data was found; added "
                    "CISO 'not implemented' note to the Limitations section and "
                    "re-saved the certification report."
                )

            # Write a lightweight summary alongside the full report for quick inspection
            sh = aggregated_scorecard.get("statistical_hypothesis", {}) or {}
            summary = {
                "agent_id": agent_id,
                "agent_name": agent_name,
                "certification_run_id": certification_run_id,
                "metrics_source": f"mongodb:{agent_id}" if storage_type == "mongodb" else str(Path(metrics_dir).resolve()),
                "total_documents": len(agent_docs),
                "total_fault_categories": len(categories),
                "fault_categories": categories,
                "include_ciso_finops": include_ciso_finops,
                "advanced_analysis": opts.advanced_analysis,
                "statistical_hypothesis_status": sh.get("status") if sh else "not_requested",
                "statistical_hypothesis_reason": sh.get("reason"),
                "aggregated_scorecard_path": str(scorecard_path),
                "certification_report_path": str(report_path),
            }
            summary_path = output_path / "pipeline_summary.json"
            _save_json(summary, summary_path)

            logger.info("=" * 60)
            logger.info("Pipeline Complete")
            logger.info("=" * 60)
            logger.info(f"  Agent            : {agent_name} ({agent_id})")
            logger.info(f"  Fault categories : {len(categories)}")
            logger.info(f"  Per-run documents: {len(agent_docs)}")
            logger.info(f"  Advanced analysis: {opts.advanced_analysis}")
            logger.info(f"  Hypothesis status: {summary['statistical_hypothesis_status']}")
            logger.info(f"  Output directory : {output_path}")
            logger.info(f"  Summary file     : {summary_path.name}")

            return report

        finally:
            # Always close the LLM client connection pool, even on exception
            if llm_client:
                await llm_client.close()
                logger.info("LLM client connection closed.")


# ── cert_reporter document generation ────────────────────────────────────────

# Path to cert_reporter package: certifier/cert_reporter/
_CERT_REPORTER_DIR: Path = Path(__file__).resolve().parent.parent.parent / "cert_reporter"


def generate_cert_report_documents(
    cert_json_path: Path,
    output_dir: Path,
    formats: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Generate HTML and/or PDF report files from a certification.json.

    Runs the cert_reporter static pipeline synchronously (safe to wrap with
    ``asyncio.to_thread`` in async callers).

    Args:
        cert_json_path: Absolute path to ``cert-builder/certification.json``.
        output_dir:     Directory where report files will be written
                        (``workspace/{agent_id}/{experiment_id}/certification/``).
        formats:        List of formats to generate, e.g. ``["html", "pdf"]``.
                        Defaults to both.

    Returns:
        Dict with ``"html_path"`` and/or ``"pdf_path"`` keys for each file produced.
    """
    import sys as _sys

    reporter_dir = str(_CERT_REPORTER_DIR)
    injected = reporter_dir not in _sys.path
    if injected:
        _sys.path.insert(0, reporter_dir)

    try:
        from pipeline.graph import run_pipeline  # type: ignore[import]

        output_dir.mkdir(parents=True, exist_ok=True)
        state = run_pipeline(
            input_path=str(cert_json_path),
            output_dir=str(output_dir),
            formats=formats or ["html", "pdf"],
            enrich_llm=False,
            verbose=False,
        )
        return {k: v for k, v in state.items() if k in ("html_path", "pdf_path") and v}
    finally:
        if injected:
            try:
                _sys.path.remove(reporter_dir)
            except ValueError:
                pass
