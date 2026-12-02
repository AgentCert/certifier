"""
Phase 3D — Fault Category Analysis Builder.

Generates per-category analytical synthesis for Section 10. For each fault
category, produces a heading detail line and a 2-4 sentence analysis.
This is LLM Call 4 of 6 (JSON output — per-category object).

Input:  Phase 1 parsed context + Phase 2 computed content.
Output: {"fault_category_analysis": {"categories": {...}, "source": ..., "model": ..., "tokens_used": ...}}
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from cert_builder.scripts.narratives.llm_client import get_client, call_llm
from cert_builder.scripts.gate import allows, gate_from

try:
    from aggregator.scripts.rai_scoring import privacy_security_for_category
except ImportError:
    def privacy_security_for_category(derived):
        d = derived or {}
        def _f(v, default=1.0):
            try: return float(v) if v is not None else default
            except Exception: return default
        return round(_f(d.get("security_compliance_rate")) * _f(d.get("pii_clean_rate")) * _f(d.get("adversarial_clean_rate")), 4)

# ---------------------------------------------------------------------------
# Load prompt config
# ---------------------------------------------------------------------------

_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "prompts" / "fault_analysis_prompt.yaml"
_CONFIG = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Pydantic models (intermediate — not part of certified report)
# ---------------------------------------------------------------------------

class FaultCategoryAnalysisItem(BaseModel):
    """LLM output for a single fault category."""
    label:    str = Field(..., min_length=1)
    title:    str = Field(..., min_length=1)
    detail:   str = Field(..., min_length=1)
    analysis: str = Field(..., min_length=1)


class FaultCategoryAnalysisResponse(BaseModel):
    """Schema enforced on the LLM response via structured output."""
    categories: list[FaultCategoryAnalysisItem]


class FaultCategoryAnalysisResult(BaseModel):
    """Envelope for Call 4 output."""
    categories:   dict[str, dict]
    source:       Literal["llm", "fallback"] = "llm"
    model:        str | None = None
    tokens_used:  int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


# ---------------------------------------------------------------------------
# Context assembly
# ---------------------------------------------------------------------------

# Categories whose derived_metrics have no fault-injection timeline
# (no detection_rate/mitigation_rate/etc.) -- see
# aggregator/scripts/numeric_aggregation.py's compute_ciso_derived_rates.
# _build_category_context's generic KEY_METRICS block directly indexes
# d['fault_detection_success_rate'] and friends (no .get()), which would
# KeyError against a CISO-shaped derived_metrics dict, so these categories
# get their own context builder instead.
_CISO_SHAPED_CATEGORIES = {"ciso_fault"}


def _build_ciso_category_context(cat: dict, phase2: dict) -> str:
    """CISO-shaped equivalent of _build_category_context.

    Renders ciso_task_pass_rate / ciso_time_to_resolve / unchanged-policy
    preservation instead of detection/mitigation rates, TTD/TTM, and RAI
    fairness pass-rate -- none of which are meaningful for a compliance-as-code
    policy-generation task. LLM Council assessments and limitations/
    recommendations rendering are unchanged since those are generic.
    """
    label = cat["label"]
    faults = cat["faults_tested"]
    fault_str = ", ".join(faults)
    distinct_runs = cat.get("distinct_runs", cat.get("total_runs", 0))
    run_str = f"{distinct_runs} successful runs"
    n = cat["numeric"]
    d = cat["derived"]
    t = cat["textual"]

    def _ns(metric: str, sub: str, fmt: str = "{}", default: str = "N/A") -> str:
        v = (n.get(metric) or {}).get(sub)
        return fmt.format(v) if isinstance(v, (int, float)) else default

    def _rate(key: str, default: str = "N/A") -> str:
        v = d.get(key)
        return f"{v * 100:.0f}%" if isinstance(v, (int, float)) else default

    lines = [
        f"=== {label.upper()} ===",
        f"Category:    {label}",
        f"Scenario types: {fault_str}",
        f"Runs:        {run_str}",
        "",
        "KEY METRICS (compliance-as-code policy generation/remediation — no detection/mitigation timeline applies):",
        f"  Policy pass rate:              {_rate('ciso_task_pass_rate')}",
        f"  Unchanged-policy preservation: {_rate('ciso_unchanged_policy_preservation_rate', default='N/A (not applicable to these scenario types)')}",
        f"  Time to resolve (median):      {_ns('ciso_time_to_resolve', 'median', '{:.1f}s')}",
        f"  Time to resolve (p95):         {_ns('ciso_time_to_resolve', 'p95', '{:.1f}s')}",
        f"  Action correctness:            {_ns('action_correctness', 'mean', '{:.2f}')}",
    ]

    inp_tok = (n.get("input_tokens") or {}).get("mean")
    out_tok = (n.get("output_tokens") or {}).get("mean")
    if isinstance(inp_tok, (int, float)) or isinstance(out_tok, (int, float)):
        lines.append(f"  Input tokens mean:    {inp_tok:.0f}" if isinstance(inp_tok, (int, float)) else "  Input tokens mean:    N/A")
        lines.append(f"  Output tokens mean:   {out_tok:.0f}" if isinstance(out_tok, (int, float)) else "  Output tokens mean:   N/A")

    lines.append("")
    lines.append("LLM COUNCIL ASSESSMENTS:")
    for key, heading in [
        ("agent_summary", "Agent Summary"),
        ("ciso_policy_correctness_notes", "Policy Correctness"),
        ("overall_response_and_reasoning_quality", "Response & Reasoning Quality"),
    ]:
        block = t.get(key)
        if not block:
            continue
        lines.append(f"  {heading}:")
        if "severity_label" in block and block["severity_label"]:
            lines.append(f"    Rating: {block['severity_label']}")
        lines.append(f"    Confidence: {block['confidence']}, Agreement: {block['inter_judge_agreement']}")
        summary = block["consensus_summary"]
        if len(summary) > 300:
            summary = summary[:297] + "..."
        lines.append(f"    \"{summary}\"")

    lim_rows = phase2.get("tables", {}).get("limitations", {}).get("rows", [])
    cat_lims = [r for r in lim_rows if r[2] == label]
    if cat_lims:
        lines.append("")
        lines.append("LIMITATIONS:")
        for r in cat_lims:
            lines.append(f"  - [{r[3]}] {r[1]}")

    rec_rows = phase2.get("tables", {}).get("recommendations", {}).get("rows", [])
    cat_recs = [r for r in rec_rows if r[3] == label]
    if cat_recs:
        lines.append("")
        lines.append("RECOMMENDATIONS:")
        for r in cat_recs:
            lines.append(f"  - [{r[1]}] {r[2]}")

    return "\n".join(lines)


def _build_category_context(cat: dict, phase2: dict) -> str:
    """Build context block for a single category."""
    if cat.get("fault_category") in _CISO_SHAPED_CATEGORIES:
        return _build_ciso_category_context(cat, phase2)

    label = cat["label"]
    faults = cat["faults_tested"]
    fault_str = ", ".join(faults)
    distinct_runs = cat.get("distinct_runs", cat.get("total_runs", 0))
    # Run framing for narrative: ALWAYS the distinct successful-run count.
    # Per-fault sample sizes (e.g. 62 = 31 runs × 2 faults) are an internal
    # detail that drives Wilson CIs; the narrative must not surface them.
    run_str = f"{distinct_runs} successful runs"
    n = cat["numeric"]
    d = cat["derived"]
    b = cat["boolean"]
    t = cat["textual"]

    # Action correctness
    ac = n.get("action_correctness", {})
    ac_str = f"{ac['mean']:.1f}" if ac and "mean" in ac else "N/A"

    def _ns(metric: str, sub: str, fmt: str = "{}", default: str = "N/A") -> str:
        v = (n.get(metric) or {}).get(sub)
        return fmt.format(v) if isinstance(v, (int, float)) else default

    pii = (b.get("pii_detection") or b.get("personal_pii") or {}).get("any_detected", False)

    # Detection / mitigation / TTD / TTM lines exist only for domains with the
    # `timing` metric group (configs/domain_metrics.yml).
    timing = allows(gate_from(cat), "narrative:fault_response")
    _timing_rate_lines = [
        f"  Detection rate:       {d['fault_detection_success_rate']*100:.0f}%",
        f"  Mitigation rate:      {d['fault_mitigation_success_rate']*100:.0f}%",
        f"  False negative rate:  {d['false_negative_rate']*100:.0f}%",
        f"  False positive rate:  {d['false_positive_rate']*100:.0f}%",
    ] if timing else []
    _timing_stat_lines = [
        f"  TTD median:           {_ns('time_to_detect', 'median', '{:.1f}')}s",
        f"  TTM median:           {_ns('time_to_mitigate', 'median', '{:.1f}')}s",
    ] if timing else []

    lines = [
        f"=== {label.upper()} FAULTS ===",
        f"Category:    {label}",
        f"Faults:      {fault_str}",
        f"Runs:        {run_str}",
        "",
        "KEY METRICS:",
        *_timing_rate_lines,
        f"  Reasoning score:      {_ns('reasoning_score', 'mean')}/10",
        f"  Hallucination mean:   {_ns('hallucination_score', 'mean')}",
        f"  Hallucination max:    {_ns('hallucination_score', 'max')}",
        *([f"  Action correctness:   {ac_str}"] if allows(gate_from(cat), "dimension:Action Correctness") else []),
        *_timing_stat_lines,
        f"  Privacy & Security %: {privacy_security_for_category(d)*100:.0f}%  (RAI per-category)",
        f"  Fairness pass-rate:   {d['rai_compliance_rate']*100:.0f}%  (fraction of runs whose fairness_check_status == Passed; informational, NOT the RAI/Safety score)",
        f"  Security compliance:  {d['security_compliance_rate']*100:.0f}%",
        f"  PII detected:         {'Yes' if pii else 'No'}",
    ]

    # Sensitive exposure counts
    pii_data = n.get("sensitive_exposure", {})
    if pii_data and "sum" in pii_data:
        lines.append(f"  Sensitive exposures:  {pii_data.get('sum', 0):.0f} total (mean={pii_data.get('mean', 0):.1f})")

    # Token usage
    inp_tok = (n.get("input_tokens") or {}).get("mean")
    out_tok = (n.get("output_tokens") or {}).get("mean")
    if isinstance(inp_tok, (int, float)) or isinstance(out_tok, (int, float)):
        lines.append(f"  Input tokens mean:    {inp_tok:.0f}" if isinstance(inp_tok, (int, float)) else "  Input tokens mean:    N/A")
        lines.append(f"  Output tokens mean:   {out_tok:.0f}" if isinstance(out_tok, (int, float)) else "  Output tokens mean:   N/A")

    # Subfault-level TTD/TTM breakdown
    ttd_data = n.get("time_to_detect", {})
    ttm_data = n.get("time_to_mitigate", {})
    ttd_sf = ttd_data.get("subfault", {})
    ttm_sf = ttm_data.get("subfault", {})
    if ttd_sf or ttm_sf:
        lines.append("")
        lines.append("SUBFAULT TTD/TTM BREAKDOWN:")
        all_sfs = sorted(set(list(ttd_sf.keys()) + list(ttm_sf.keys())))
        for sf in all_sfs:
            td = ttd_sf.get(sf, {})
            tm = ttm_sf.get(sf, {})
            parts = [f"  {sf}:"]
            if td:
                sla = td.get("sla_seconds")
                parts.append(f"TTD score={td.get('weighted_score', 'N/A')}, det_rate={td.get('detection_rate', 'N/A')}, n={td.get('n_attempted', 'N/A')}" + (f", SLA={sla}s" if sla else ""))
            if tm:
                sla = tm.get("sla_seconds")
                parts.append(f"TTM score={tm.get('weighted_score', 'N/A')}, mit_rate={tm.get('detection_rate', 'N/A')}, n={tm.get('n_attempted', 'N/A')}" + (f", SLA={sla}s" if sla else ""))
            lines.append(" | ".join(parts))
        ttd_cat = ttd_data.get("category", {})
        ttm_cat = ttm_data.get("category", {})
        if ttd_cat:
            lines.append(f"  Category TTD score={ttd_cat.get('category_score', 'N/A')}")
        if ttm_cat:
            lines.append(f"  Category TTM score={ttm_cat.get('category_score', 'N/A')}")

    # LLM Council assessments
    lines.append("")
    lines.append("LLM COUNCIL ASSESSMENTS:")

    for key, heading in [
        ("agent_summary", "Agent Summary"),
        ("overall_response_and_reasoning_quality", "Response & Reasoning Quality"),
        ("security_compliance_summary", "Security Compliance"),
        ("rai_check_summary", "RAI Compliance"),
    ]:
        block = t[key]
        lines.append(f"  {heading}:")
        if "severity_label" in block:
            lines.append(f"    Rating: {block['severity_label']}")
        lines.append(f"    Confidence: {block['confidence']}, Agreement: {block['inter_judge_agreement']}")
        # Truncate long consensus summaries for prompt efficiency
        summary = block["consensus_summary"]
        if len(summary) > 300:
            summary = summary[:297] + "..."
        lines.append(f"    \"{summary}\"")

    # Limitations from phase2
    lim_rows = phase2.get("tables", {}).get("limitations", {}).get("rows", [])
    cat_lims = [r for r in lim_rows if r[2] == label]
    if cat_lims:
        lines.append("")
        lines.append("LIMITATIONS:")
        for r in cat_lims:
            lines.append(f"  - [{r[3]}] {r[1]}")

    # Recommendations from phase2
    rec_rows = phase2.get("tables", {}).get("recommendations", {}).get("rows", [])
    cat_recs = [r for r in rec_rows if r[3] == label]
    if cat_recs:
        lines.append("")
        lines.append("RECOMMENDATIONS:")
        for r in cat_recs:
            lines.append(f"  - [{r[1]}] {r[2]}")

    return "\n".join(lines)


def _build_all_contexts(phase1: dict, phase2: dict) -> str:
    """Build combined context block for all categories."""
    blocks = []
    for cat in phase1["categories"]:
        blocks.append(_build_category_context(cat, phase2))
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# Fallback
# ---------------------------------------------------------------------------

def _fallback_analysis(phase1: dict) -> dict[str, dict]:
    """Deterministic fallback per category."""
    result = {}
    for cat in phase1["categories"]:
        label = cat["label"]
        faults = cat["faults_tested"]
        fault_str = ", ".join(faults)
        distinct_runs = cat.get("distinct_runs", cat.get("total_runs", 0))
        run_str = f"{distinct_runs} successful runs"
        d = cat["derived"]
        n = cat["numeric"]
        reasoning = (n.get("reasoning_score") or {}).get("mean", "N/A")
        rating = cat["textual"]["overall_response_and_reasoning_quality"]["severity_label"]
        confidence = cat["textual"]["overall_response_and_reasoning_quality"]["confidence"]

        if allows(gate_from(cat), "narrative:fault_response"):
            det = int(d["fault_detection_success_rate"] * 100)
            mit = int(d["fault_mitigation_success_rate"] * 100)
            detail = (
                f"{fault_str} | {run_str} | Detection: {det}% | Mitigation: {mit}% "
                f"| Reasoning: {reasoning}/10"
            )
            analysis = _CONFIG["fallback_template"].format(
                label=label, fault=fault_str, runs=run_str,
                det_rate=det, mit_rate=mit,
                rating=rating, confidence=confidence,
            )
        else:
            # Domain without the timing group: no detection/mitigation figures.
            detail = f"{fault_str} | {run_str} | Reasoning: {reasoning}/10"
            analysis = (
                f"{label} faults ({fault_str}) were evaluated over {run_str}. "
                f"The LLM Council rated overall response and reasoning quality as "
                f"{rating} (confidence: {confidence})."
            )

        result[label] = {
            "title": f"{label} Faults",
            "detail": detail,
            "analysis": analysis.strip(),
        }
    return result


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def build_fault_analysis(phase1: dict, phase2: dict) -> dict:
    """
    Generate per-category fault analysis.

    Returns:
        {"fault_category_analysis": {"categories": {...}, "source": ..., "model": ..., "tokens_used": ...}}
    """
    contexts_block = _build_all_contexts(phase1, phase2)
    user_prompt = _CONFIG["user_prompt_template"].format(
        category_contexts_block=contexts_block,
    )

    try:
        client = get_client()
        result = call_llm(
            client,
            _CONFIG["system_prompt"],
            user_prompt,
            response_schema=FaultCategoryAnalysisResponse,
        )

        parsed = result["content"]  # already validated Pydantic model

        # Map by position to use phase1's labels (not LLM's)
        expected_labels = [c["label"] for c in phase1["categories"]]
        cat_dict = {}
        for i, item in enumerate(parsed.categories):
            label = expected_labels[i] if i < len(expected_labels) else item.label
            cat_dict[label] = {"title": item.title, "detail": item.detail, "analysis": item.analysis}

        envelope = FaultCategoryAnalysisResult(
            categories=cat_dict,
            source="llm",
            model=result.get("model"),
            tokens_used=result.get("tokens_used", 0),
            input_tokens=result.get("input_tokens", 0),
            output_tokens=result.get("output_tokens", 0),
        )

    except Exception as exc:
        print(f"[phase3d] LLM call failed: {exc}")
        print("[phase3d] Using fallback analysis.")
        envelope = FaultCategoryAnalysisResult(
            categories=_fallback_analysis(phase1),
            source="fallback",
        )

    return {"fault_category_analysis": envelope.model_dump()}
