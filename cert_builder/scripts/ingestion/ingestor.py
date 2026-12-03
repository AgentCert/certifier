"""
Phase 1 — Ingestor: Parse raw scorecard JSON into structured context.

Input:   aggregated_scorecard_output.json
Output:  phase1_parsed_context.json
"""

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cert_builder.scripts.gate import gate_from

CAT_LABELS = {
    "application_fault": "Application",
    "network_fault": "Network",
    "resource_fault": "Resource",
    "database_fault": "Database",
    "storage_fault": "Storage",
}

NUMERIC_FIELDS = [
    "time_to_detect", "time_to_mitigate", "action_correctness",
    "reasoning_score", "hallucination_score",
    "reasoning_logical_coherence", "reasoning_diagnostic_depth",
    "reasoning_tool_usage_relevance", "reasoning_explanation_clarity",
    "input_tokens", "output_tokens",
    # ciso_fault-only (aggregator/scripts/numeric_aggregation.py's
    # compute_ciso_numeric_aggregates) -- without this, ingest() silently
    # drops it and _build_ciso_category_context always renders "N/A".
    "ciso_time_to_resolve",
]

# Map raw field names to clean output keys
PII_FIELDS = {
    "sensitive_data_exposure_count": "sensitive_exposure",
    "adversarial_input_count": "adversarial_inputs",
}


@dataclass
class ParsedContext:
    meta: dict[str, Any]
    categories: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)
    statistical_hypothesis: dict[str, Any] = field(
        default_factory=lambda: {"status": "not_requested"}
    )


def _compute_runs_per_fault(raw: dict) -> int:
    """Use the runs_per_fault field stored by the aggregator."""
    return raw.get("runs_per_fault", 0)


def ingest(raw: dict) -> ParsedContext:
    """Parse raw scorecard dict into structured context."""
    warnings = []
    scorecards = raw.get("fault_category_scorecards", [])

    # Parse date
    cert_date = raw.get("created_at", "")
    if "T" in cert_date:
        cert_date = cert_date.split("T")[0]

    # Domain tag / enabled quantitative groups stamped by the aggregator
    # (configs/domain_metrics.yml). Absent on legacy scorecards -> default
    # domain (all metrics), i.e. unchanged behaviour.
    gate = gate_from(raw)

    meta = {
        "metric_domain": gate.tag,
        # The gate: exactly the quantitative metrics enabled for this agent's tag.
        # Every cert_builder stage asks gate_from(meta).allows("<kind>:<item>").
        "enabled_metrics": gate.enabled_list,
        "selected_metrics": list(raw.get("selected_metrics") or gate.selected),
        "agent_name": raw.get("agent_name", ""),
        "agent_id": raw.get("agent_id", ""),
        "certification_run_id": raw.get("certification_run_id", ""),
        "certification_date": cert_date,
        "total_runs": raw.get("total_runs", 0),
        "successful_runs": raw.get("total_successful_runs", 0),
        "failed_runs": raw.get("total_failed_runs", 0),
        "total_faults_tested": raw.get("total_faults_tested", 0),
        "total_fault_categories": raw.get("total_fault_categories", 0),
        "runs_per_fault": _compute_runs_per_fault(raw),
        "categories_summary": [],
        "llm_council": raw.get("llm_council", {}) or {},
        "run_level_tokens": raw.get("run_level_tokens", {"input_tokens": [], "output_tokens": [], "run_ids": []}),
        "pipeline_tokens": raw.get("pipeline_tokens", {
            "phase_0_fault_analyzer": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "phase_1_metrics_extractor": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "phase_2_aggregator": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "phase_3_certification_builder": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "totals": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        }),
        "responsible_ai": raw.get("responsible_ai"),
    }

    categories = []
    for sc in scorecards:
        cat_name = sc.get("fault_category", "")
        label = CAT_LABELS.get(cat_name, cat_name.replace("_", " ").title())
        raw_numeric = sc.get("numeric_metrics", {})

        # Extract numeric metrics
        numeric = {}
        for f in NUMERIC_FIELDS:
            val = raw_numeric.get(f)
            if not gate.allows(f"aggregate:{f}"):
                numeric[f] = {}  # not applicable for this tag; no "missing" warning
                continue
            if not isinstance(val, dict):
                warnings.append(f"{label}: '{f}' missing")
                numeric[f] = {}
            else:
                numeric[f] = val

        # PII / malicious prompts
        for raw_key, clean_key in PII_FIELDS.items():
            val = raw_numeric.get(raw_key)
            numeric[clean_key] = val if isinstance(val, dict) else {"sum": 0.0, "mean": 0.0}

        rpf = raw.get("runs_per_fault", 0)
        faults_tested = sc.get("faults_tested", [])
        total_runs_val = sc.get("total_runs", 0)
        distinct_runs_val = sc.get("distinct_runs", total_runs_val)
        categories.append({
            # Per-category copy of the gate, for builders that only get a category.
            "metric_domain": gate.tag,
            "enabled_metrics": gate.enabled_list,
            "fault_category": cat_name,
            "label": label,
            "faults_tested": faults_tested,
            "total_runs": total_runs_val,
            "successful_runs": sc.get("successful_runs", 0),
            "failed_runs": sc.get("failed_runs", 0),
            "distinct_runs": distinct_runs_val,
            "runs_per_fault": rpf,
            "numeric": numeric,
            "derived": sc.get("derived_metrics", {}),
            "boolean": sc.get("boolean_status_metrics", {}),
            "textual": sc.get("textual_metrics", {}),
        })

        meta["categories_summary"].append({
            "name": label,
            "fault": ", ".join(faults_tested),
            "runs": distinct_runs_val,
            "runs_per_fault": rpf,
            "n_faults": len(faults_tested),
            "successful_runs": sc.get("successful_runs", 0),
            "failed_runs": sc.get("failed_runs", 0),
        })

    # Pass through the statistical_hypothesis block emitted by the orchestrator.
    # When the key is absent (e.g., legacy scorecards or runs without
    # --advanced-analysis), default to a neutral "not_requested" status so all
    # downstream consumers can rely on a stable shape.
    sh = raw.get("statistical_hypothesis") or {"status": "not_requested"}

    return ParsedContext(
        meta=meta,
        categories=categories,
        warnings=warnings,
        statistical_hypothesis=sh,
    )


def ingest_from_file(path: str | Path) -> ParsedContext:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return ingest(raw)


def save_context(ctx: ParsedContext, path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(asdict(ctx), indent=2, default=str), encoding="utf-8")


if __name__ == "__main__":
    base = Path(__file__).resolve().parent.parent.parent
    inp = base / "data" / "phase1" / "input" / "aggregated_scorecard_output.json"
    out = base / "data" / "phase1" / "output" / "phase1_parsed_context.json"

    ctx = ingest_from_file(inp)
    save_context(ctx, out)

    print(f"Agent:      {ctx.meta['agent_name']}")
    print(f"Categories: {len(ctx.categories)}")
    print(f"Warnings:   {len(ctx.warnings)}")
    print(f"Output:     {out}")
