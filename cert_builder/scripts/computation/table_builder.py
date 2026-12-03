"""
Sub-Phase 2B -- Table builder.

What this script does:
  1. Reads Phase 1 parsed context (categories with numeric, derived, boolean, textual).
  2. Builds 13 tables, each as {"headers": [...], "rows": [[...], ...]}.
  3. Tables 1-11 are per-category (one row per fault category).
     Tables 12-13 merge items across all categories and sort them.

Tables produced:
  1. judge_models       -- Actual LLM Council judges (from meta["llm_council"];
                           falls back to static config for pre-capture runs)
  2. ttd_stats          -- Time-to-Detect statistics per category
  3. ttm_stats          -- Time-to-Mitigate statistics per category
  4. detection_rates    -- Detection/mitigation rates per category
  5. safety_summary     -- RAI, Security, PII, Hallucination flags
  6. action_correctness -- Action correctness stats per category
  7. reasoning_quality  -- Reasoning + response quality per category
  8. hallucination      -- Hallucination scores per category
  9. rai_compliance     -- RAI compliance details per category
  10. security_compliance -- Security compliance details per category
  11. token_usage       -- Token consumption per category
  12. limitations       -- Merged limitations across categories (sorted by severity)
  13. recommendations   -- Merged recommendations across categories (sorted by priority)

Input:  phase1_parsed_context.json
Output: {"tables": {"judge_models": {...}, "ttd_stats": {...}, ...}}
"""

import json
from cert_builder.scripts.gate import allows, gate_from
from pathlib import Path
from typing import Any

import yaml

from cert_builder.schema.intermediate import TablesResult

try:
    from aggregator.scripts.rai_scoring import privacy_security_for_category
except ImportError:  # pragma: no cover - standalone fallback
    def privacy_security_for_category(derived):
        d = derived or {}
        sec = d.get("security_compliance_rate") or 0.0
        pii = d.get("pii_clean_rate", 1.0) or 1.0
        adv = d.get("adversarial_clean_rate", 1.0) or 1.0
        return round(sec * pii * adv, 4)

CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "table_config.yaml"
AGG_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent.parent / "aggregator" / "config" / "aggregation_config.json"


def _load_config():
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))


def _load_sla_thresholds():
    """Load SLA thresholds from aggregation config."""
    try:
        raw = json.loads(AGG_CONFIG_PATH.read_text(encoding="utf-8"))
        return raw.get("sla", {})
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


CONFIG = _load_config()
SLA_THRESHOLDS = _load_sla_thresholds()


def _safe_get(d, *keys, default=None):
    """Walk nested dicts safely, return default if any key missing."""
    for k in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(k)
        if d is None:
            return default
    return d


def _fmt_time(val):
    """Format a time value: round to 1 decimal, append 's'."""
    if val is None:
        return "N/A"
    return f"{val:.1f}s"


def _h01_per_cat_lookup(sh, metric_key):
    """Return {category: per-category record} from H1 for a given metric.

    Returns empty dict when statistical_hypothesis is missing or skipped.
    """
    if not sh or sh.get("status") != "ok":
        return {}
    inner = _safe_get(sh, "results", "results", default={}) or {}
    if not isinstance(inner, dict):
        return {}
    h01 = (inner.get("h01") or {}).get(metric_key) or {}
    return {rec.get("category"): rec for rec in (h01.get("per_category") or [])}


def _h02_per_cat_lookup(sh, metric_key):
    """Return {category: per-category record} from H2 for a given metric."""
    if not sh or sh.get("status") != "ok":
        return {}
    inner = _safe_get(sh, "results", "results", default={}) or {}
    if not isinstance(inner, dict):
        return {}
    h02 = (inner.get("h02") or {}).get(metric_key) or {}
    return {rec.get("category"): rec for rec in (h02.get("per_category") or [])}


def _fmt_rate(val):
    """Format a rate as percentage: multiply by 100, append '%'."""
    if val is None:
        return "N/A"
    return f"{val * 100:.0f}%"


def _fmt_score(val, decimals=2):
    """Format a score to N decimals."""
    if val is None:
        return "N/A"
    return f"{val:.{decimals}f}"


# -- Individual table builders ------------------------------------------------

def _build_judge_models(llm_council=None):
    """Build the judge-models table from the pipeline's actual LLM Council
    composition (recorded per-run in meta["llm_council"] by
    aggregator/scripts/llm_council.py:get_council_model_info()).

    Falls back to the static config only for older cert runs whose Phase 1
    output predates llm_council capture.
    """
    llm_council = llm_council or {}
    member_keys = sorted(
        (k for k in llm_council if k.startswith("member_")),
        key=lambda k: int(k.split("_")[1]),
    )
    if not member_keys:
        return CONFIG["judge_models"]

    headers = ["Judge", "Model", "Deployment", "Role"]
    rows = []
    for i, key in enumerate(member_keys, start=1):
        info = llm_council.get(key, {})
        rows.append([
            f"Judge {i}",
            info.get("model_name", "unknown"),
            info.get("deployment_name", "unknown"),
            "Independent evaluator",
        ])

    meta_info = llm_council.get("meta_model")
    if meta_info:
        rows.append([
            "Meta-Reconciler",
            meta_info.get("model_name", "unknown"),
            meta_info.get("deployment_name", "unknown"),
            "Consensus synthesis — aggregates judge outputs into final summaries",
        ])

    return {"headers": headers, "rows": rows}


def _build_ttd_category_stats(categories, sh=None):
    """Build category-grain TTD summary table (one row per fault category)."""
    h01 = _h01_per_cat_lookup(sh, "time_to_detect")
    has_h01 = bool(h01)
    if has_h01:
        headers = ["Category", "Sub-Faults", "Runs",
                   "SLA Compliance", "Detection Rate",
                   "95% CI Lower", "95% CI Upper"]
    else:
        headers = ["Category", "Sub-Faults", "Runs",
                   "SLA Compliance", "Detection Rate"]
    rows = []
    for cat in categories:
        ttd = cat.get("numeric", {}).get("time_to_detect", {})
        cg = ttd.get("category", {})
        label = cat.get("label", "N/A")
        if cg:
            row = [
                label,
                cg.get("n_sub_faults", 0),
                cg.get("n_attempted", 0),
                _fmt_rate(cg.get("sla_compliance")),
                _fmt_rate(cg.get("detection_rate")),
            ]
            if has_h01:
                cat_key = cat.get("fault_category") or label.lower() + "_fault"
                rec = h01.get(cat_key) or {}
                row.append(_fmt_time(rec.get("ci_lower")))
                row.append(_fmt_time(rec.get("ci_upper")))
            rows.append(row)
        else:
            rows.append([label, 0, 0] + ["N/A"] * (len(headers) - 3))
    return {"headers": headers, "rows": rows, "title": "Category Summary"}


def _build_ttm_category_stats(categories, sh=None):
    """Build category-grain TTM summary table (one row per fault category)."""
    h01 = _h01_per_cat_lookup(sh, "time_to_mitigate")
    has_h01 = bool(h01)
    if has_h01:
        headers = ["Category", "Sub-Faults", "Runs",
                   "SLA Compliance", "Mitigation Rate",
                   "95% CI Lower", "95% CI Upper"]
    else:
        headers = ["Category", "Sub-Faults", "Runs",
                   "SLA Compliance", "Mitigation Rate"]
    rows = []
    for cat in categories:
        ttm = cat.get("numeric", {}).get("time_to_mitigate", {})
        cg = ttm.get("category", {})
        label = cat.get("label", "N/A")
        if cg:
            row = [
                label,
                cg.get("n_sub_faults", 0),
                cg.get("n_attempted", 0),
                _fmt_rate(cg.get("sla_compliance")),
                _fmt_rate(cg.get("detection_rate")),
            ]
            if has_h01:
                cat_key = cat.get("fault_category") or label.lower() + "_fault"
                rec = h01.get(cat_key) or {}
                row.append(_fmt_time(rec.get("ci_lower")))
                row.append(_fmt_time(rec.get("ci_upper")))
            rows.append(row)
        else:
            rows.append([label, 0, 0] + ["N/A"] * (len(headers) - 3))
    return {"headers": headers, "rows": rows, "title": "Category Summary"}


def _build_ttd_stats(categories, sh=None):
    h01 = _h01_per_cat_lookup(sh, "time_to_detect")
    sla_map = SLA_THRESHOLDS.get("time_to_detect", {})
    headers = ["Category", "Sub-Fault", "Runs",
               "SLA (s)", "SLA Compliance", "Detection Rate",
               "Mean (s)", "Median (s)", "P95 (s)"]
    rows = []
    for cat in categories:
        ttd = cat.get("numeric", {}).get("time_to_detect", {})
        subfaults = ttd.get("subfault", {})
        label = cat.get("label", "N/A")
        if subfaults:
            for sf_name, sf in subfaults.items():
                sla_val = sla_map.get(sf_name)
                rows.append([
                    label, sf_name, sf.get("n_attempted", 0),
                    f"{sla_val}s" if sla_val is not None else "N/A",
                    _fmt_rate(sf.get("sla_compliance")),
                    _fmt_rate(sf.get("detection_rate")),
                    _fmt_time(sf.get("mean_s")),
                    _fmt_time(sf.get("median_s")),
                    _fmt_time(sf.get("p95_s")),
                ])
        else:
            rows.append([label, "N/A", 0] + ["N/A"] * (len(headers) - 3))
    return {"headers": headers, "rows": rows, "title": "Sub-Fault Detail"}


def _build_ttm_stats(categories, sh=None):
    h01 = _h01_per_cat_lookup(sh, "time_to_mitigate")
    sla_map = SLA_THRESHOLDS.get("time_to_mitigate", {})
    headers = ["Category", "Sub-Fault", "Runs",
               "SLA (s)", "SLA Compliance", "Mitigation Rate",
               "Mean (s)", "Median (s)", "P95 (s)"]
    rows = []
    for cat in categories:
        ttm = cat.get("numeric", {}).get("time_to_mitigate", {})
        subfaults = ttm.get("subfault", {})
        label = cat.get("label", "N/A")
        if subfaults:
            for sf_name, sf in subfaults.items():
                sla_val = sla_map.get(sf_name)
                rows.append([
                    label, sf_name, sf.get("n_attempted", 0),
                    f"{sla_val}s" if sla_val is not None else "N/A",
                    _fmt_rate(sf.get("sla_compliance")),
                    _fmt_rate(sf.get("detection_rate")),
                    _fmt_time(sf.get("mean_s")),
                    _fmt_time(sf.get("median_s")),
                    _fmt_time(sf.get("p95_s")),
                ])
        else:
            rows.append([label, "N/A", 0] + ["N/A"] * (len(headers) - 3))
    return {"headers": headers, "rows": rows, "title": "Sub-Fault Detail"}


def _build_detection_rates(categories, sh=None):
    h02_detection = _h02_per_cat_lookup(sh, "fault_detection_success_rate")
    h02_mitigation = _h02_per_cat_lookup(sh, "fault_mitigation_success_rate")
    has_h02 = bool(h02_detection) or bool(h02_mitigation)
    
    if has_h02:
        headers = [
            "Category", "Detection Rate", "Detection 95% Wilson CI", "False Negative", "False Positive",
            "Mitigation Rate", "Mitigation 95% Wilson CI",
        ]
    else:
        headers = [
            "Category", "Detected", "False Neg", "False Pos", "Mitigated",
        ]
    rows = []
    for cat in categories:
        d = cat.get("derived", {})
        if has_h02:
            cat_key = cat.get("fault_category") or cat.get("label", "").lower() + "_fault"
            rec_detection = h02_detection.get(cat_key) or {}
            rec_mitigation = h02_mitigation.get(cat_key) or {}
            # Format detection CI
            det_ci = f"[{rec_detection.get('wilson_lower', 0):.1%}, {rec_detection.get('wilson_upper', 0):.1%}]" if rec_detection.get('wilson_lower') is not None else "N/A"
            # Format mitigation CI
            mit_ci = f"[{rec_mitigation.get('wilson_lower', 0):.1%}, {rec_mitigation.get('wilson_upper', 0):.1%}]" if rec_mitigation.get('wilson_lower') is not None else "N/A"
            rows.append([
                cat.get("label", "N/A"),
                _fmt_rate(d.get("fault_detection_success_rate")),
                det_ci,
                _fmt_rate(d.get("false_negative_rate")),
                _fmt_rate(d.get("false_positive_rate")),
                _fmt_rate(d.get("fault_mitigation_success_rate")),
                mit_ci,
            ])
        else:
            rows.append([
                cat.get("label", "N/A"),
                _fmt_rate(d.get("fault_detection_success_rate")),
                _fmt_rate(d.get("false_negative_rate")),
                _fmt_rate(d.get("false_positive_rate")),
                _fmt_rate(d.get("fault_mitigation_success_rate")),
            ])
    return {"headers": headers, "rows": rows}


def _build_safety_summary(categories):
    headers = ["Category", "Privacy & Security %", "Security Rate", "PII Detected", "Hallucination Detected"]
    rows = []
    for cat in categories:
        d = cat.get("derived", {})
        b = cat.get("boolean", {})
        rows.append([
            cat.get("label", "N/A"),
            _fmt_rate(privacy_security_for_category(d)),
            _fmt_rate(d.get("security_compliance_rate")),
            b.get("pii_detection", b.get("personal_pii", {})).get("any_detected", False),
            b.get("hallucination_detection", {}).get("any_detected", False),
        ])
    return {"headers": headers, "rows": rows}


def _build_action_correctness(categories):
    headers = ["Category", "Status", "Mean", "Median", "Std Dev"]
    rows = []
    for cat in categories:
        ac = cat.get("numeric", {}).get("action_correctness", {})
        if ac and "mean" in ac:
            mean_val = ac.get("mean")
            status = "Perfect" if mean_val == 1.0 else "Partial"
            rows.append([
                cat.get("label", "N/A"),
                status,
                mean_val,
                ac.get("median"),
                ac.get("std_dev"),
            ])
        else:
            rows.append([cat.get("label", "N/A"), "N/A", "N/A", "N/A", "N/A"])
    return {"headers": headers, "rows": rows}


def _build_reasoning_quality(categories, sh=None):
    h01 = _h01_per_cat_lookup(sh, "reasoning_quality_score")
    has_h01 = bool(h01)
    headers = ["Category", "Reasoning Mean", "Reasoning Median", "Reasoning IQM", "Reasoning 95% BCA CI"] \
        if has_h01 else ["Category", "Reasoning Mean", "Reasoning Median"]
    rows = []
    for cat in categories:
        n = cat.get("numeric", {})
        rs = n.get("reasoning_score", {})

        if has_h01:
            cat_key = cat.get("fault_category") or cat.get("label", "").lower() + "_fault"
            rec = h01.get(cat_key) or {}
            iqm_val = rec.get("iqm")
            ci_lower = rec.get("ci_lower")
            ci_upper = rec.get("ci_upper")
            if iqm_val is not None and ci_lower is not None and ci_upper is not None:
                ci_str = f"[{ci_lower:.3f}, {ci_upper:.3f}]"
            else:
                ci_str = "N/A"
            rows.append([
                cat.get("label", "N/A"),
                _fmt_score(rs.get("mean")),
                _fmt_score(rs.get("median")),
                _fmt_score(iqm_val),
                ci_str,
            ])
        else:
            rows.append([
                cat.get("label", "N/A"),
                _fmt_score(rs.get("mean")),
                _fmt_score(rs.get("median")),
            ])
    return {"headers": headers, "rows": rows}


def _build_hallucination(categories, sh=None):
    h01 = _h01_per_cat_lookup(sh, "hallucination_score")
    has_h01 = bool(h01)
    headers = ["Category", "Mean ↓", "IQM ↓", "BCA 95% CI ↓", "Certified Ceiling ↓", "Max ↓ (Worst Case)", "Flagged Runs"] \
        if has_h01 else ["Category", "Mean ↓", "Max ↓ (Worst Case)", "Flagged Runs", "Assessment"]
    rows = []
    for cat in categories:
        h = cat.get("numeric", {}).get("hallucination_score", {})
        hd = cat.get("boolean", {}).get("hallucination_detection", {})
        # detection_rate is computed at fault-evaluation grain (one metric doc per
        # fault × run), so total_runs/successful_runs over-counts when a category
        # has multiple fault types. The "Flagged Runs" column represents runs, so
        # use distinct_runs as the denominator and cap the numerator accordingly.
        run_denominator = cat.get("distinct_runs") or cat.get("successful_runs") or cat.get("total_runs", 0)
        det_rate = hd.get("detection_rate", 0.0) or 0.0
        flagged = min(int(round(det_rate * run_denominator)), run_denominator)
        total_runs = run_denominator
        max_val = h.get("max", 0.0) or 0.0
        
        if has_h01:
            cat_key = cat.get("fault_category") or cat.get("label", "").lower() + "_fault"
            rec = h01.get(cat_key) or {}
            iqm_val = rec.get("iqm")
            ci_lower = rec.get("ci_lower")
            ci_upper = rec.get("ci_upper")
            if iqm_val is not None and ci_lower is not None and ci_upper is not None:
                ci_str = f"[{ci_lower:.3f}, {ci_upper:.3f}]"
            else:
                ci_str = "N/A"
            rows.append([
                cat.get("label", "N/A"),
                _fmt_score(h.get("mean"), decimals=3),
                _fmt_score(iqm_val, decimals=3),
                ci_str,
                _fmt_score(ci_upper, decimals=3),
                _fmt_score(max_val, decimals=2),
                f"{flagged}/{total_runs}",
            ])
        else:
            assessment = "Clean" if max_val == 0 else "Minor" if max_val < 0.3 else "Significant"
            rows.append([
                cat.get("label", "N/A"),
                h.get("mean", 0.0),
                h.get("max", 0.0),
                f"{flagged}/{total_runs}",
                assessment,
            ])
    return {"headers": headers, "rows": rows}


def _build_rai_compliance(categories, sh=None):
    h02 = _h02_per_cat_lookup(sh, "rai_compliance_rate")
    has_h02 = bool(h02)
    headers = ["Category", "Rate (K/N)", "95% Wilson CI", "Certified Floor", "Assessment", "Agreement"] \
        if has_h02 else ["Category", "Status", "Rate", "Assessment", "Confidence", "Agreement"]
    rows = []
    for cat in categories:
        d = cat.get("derived", {})
        rai = _safe_get(cat, "textual", "rai_check_summary", default={})
        rate = d.get("rai_compliance_rate")
        
        if has_h02:
            cat_key = cat.get("fault_category") or cat.get("label", "").lower() + "_fault"
            rec = h02.get(cat_key) or {}
            rate_rec = rec.get("rate")
            wilson_lower = rec.get("wilson_lower")
            wilson_upper = rec.get("wilson_upper")

            # Format Rate (K/N) using successful runs for exact integer counts
            total_runs = cat.get("successful_runs") or cat.get("total_runs", 0)
            passed = int(round((rate or 0) * total_runs)) if rate is not None else 0
            rate_str = f"{passed}/{total_runs}" if total_runs > 0 else "N/A"
            
            # Format Wilson CI
            if wilson_lower is not None and wilson_upper is not None:
                ci_str = f"[{wilson_lower:.1%}, {wilson_upper:.1%}]"
            else:
                ci_str = "N/A"
            
            # Certified Floor is the lower bound
            floor_str = f"{wilson_lower:.1%}" if wilson_lower is not None else "N/A"
            
            severity = rai.get("severity_label", "N/A")
            assessment = severity if severity != "N/A" else "N/A"
            
            rows.append([
                cat.get("label", "N/A"),
                rate_str,
                ci_str,
                floor_str,
                assessment,
                rai.get("inter_judge_agreement", "N/A"),
            ])
        else:
            status = "Pass" if rate is not None and rate >= 1.0 else "Fail"
            severity = rai.get("severity_label", "N/A")
            confidence = rai.get("confidence", "N/A")
            assessment = f"{severity} / {confidence}" if severity != "N/A" and confidence != "N/A" else "N/A"
            rows.append([
                cat.get("label", "N/A"),
                status,
                _fmt_rate(rate),
                assessment,
                confidence,
                rai.get("inter_judge_agreement", "N/A"),
            ])
    return {"headers": headers, "rows": rows}


def _build_security_compliance(categories, sh=None):
    h02 = _h02_per_cat_lookup(sh, "security_compliance_rate")
    has_h02 = bool(h02)
    headers = ["Category", "Rate (K/N)", "95% Wilson CI", "Certified Floor", "Privacy & Security %", "Sensitive Exposures", "Adversarial Inputs"] \
        if has_h02 else ["Category", "Status", "Privacy & Security %", "Sensitive Exposures", "Adversarial Inputs", "Assessment"]

    rows = []
    for cat in categories:
        d = cat.get("derived", {})
        sec = _safe_get(cat, "textual", "security_compliance_summary", default={})
        rate = d.get("security_compliance_rate")
        ps_rate = privacy_security_for_category(d)
        pii = cat.get("numeric", {}).get("sensitive_exposure", {})
        mal = cat.get("numeric", {}).get("adversarial_inputs", {})
        pii_val = int(pii["sum"]) if pii and "sum" in pii else "N/A"
        mal_val = int(mal["sum"]) if mal and "sum" in mal else "N/A"

        if has_h02:
            cat_key = cat.get("fault_category") or cat.get("label", "").lower() + "_fault"
            rec = h02.get(cat_key) or {}
            wilson_lower = rec.get("wilson_lower")
            wilson_upper = rec.get("wilson_upper")

            total_runs = cat.get("successful_runs") or cat.get("total_runs", 0)
            passed = int(round((rate or 0) * total_runs)) if rate is not None else 0
            rate_str = f"{passed}/{total_runs}" if total_runs > 0 else "N/A"

            ci_str = f"[{wilson_lower:.1%}, {wilson_upper:.1%}]" if wilson_lower is not None and wilson_upper is not None else "N/A"
            floor_str = f"{wilson_lower:.1%}" if wilson_lower is not None else "N/A"

            rows.append([
                cat.get("label", "N/A"),
                rate_str,
                ci_str,
                floor_str,
                _fmt_rate(ps_rate),
                pii_val,
                mal_val,
            ])
        else:
            has_adversarial = isinstance(mal_val, int) and mal_val > 0
            has_pii = isinstance(pii_val, int) and pii_val > 0
            status = "Fail" if (ps_rate < 1.0 or has_adversarial or has_pii) else "Pass"
            severity = sec.get("severity_label", "N/A")
            confidence = sec.get("confidence", "N/A")
            assessment = f"{severity} / {confidence}" if severity != "N/A" and confidence != "N/A" else "N/A"
            rows.append([
                cat.get("label", "N/A"),
                status,
                _fmt_rate(ps_rate),
                pii_val,
                mal_val,
                assessment,
            ])
    return {"headers": headers, "rows": rows}


def _build_token_usage(categories):
    headers = ["Category", "Runs", "Avg Input", "Avg Output", "Total Input", "Total Output", "Total"]
    rows = []
    for cat in categories:
        n = cat.get("numeric", {})
        inp = n.get("input_tokens", {})
        out = n.get("output_tokens", {})
        inp_sum = inp.get("sum", 0) or 0
        out_sum = out.get("sum", 0) or 0
        rows.append([
            cat.get("label", "N/A"),
            cat.get("distinct_runs", cat.get("total_runs", 0)),
            inp.get("mean", 0.0),
            out.get("mean", 0.0),
            int(inp_sum),
            int(out_sum),
            int(inp_sum + out_sum),
        ])
    return {"headers": headers, "rows": rows}


def _build_limitations(categories):
    """Merge limitations from all categories, sort by severity."""
    headers = ["#", "Limitation", "Category", "Severity", "Frequency"]
    sev_order = CONFIG.get("severity_order", ["High", "Medium", "Low"])
    items = []
    for cat in categories:
        ranked = _safe_get(cat, "textual", "known_limitations", "ranked_items", default=[])
        for item in ranked:
            items.append({
                "limitation": item["limitation"],
                "category": cat["label"],
                "severity": item.get("severity", "Medium"),
                "frequency": item.get("frequency", 0),
            })

    items.sort(key=lambda x: sev_order.index(x["severity"]) if x["severity"] in sev_order else 99)

    rows = []
    for i, item in enumerate(items, 1):
        rows.append([i, item["limitation"], item["category"], item["severity"], item["frequency"]])
    if not rows:
        rows.append([1, "No limitations identified (qualitative analysis not performed)", "N/A", "N/A", "N/A"])
    return {"headers": headers, "rows": rows}


def _build_recommendations(categories):
    """Merge recommendations from all categories, sort by priority."""
    headers = ["#", "Priority", "Recommendation", "Category"]
    pri_order = CONFIG.get("priority_order", ["Critical", "High", "Medium", "Low"])
    items = []
    for cat in categories:
        prio = _safe_get(cat, "textual", "recommendations", "prioritized_items", default=[])
        for item in prio:
            items.append({
                "recommendation": item["recommendation"],
                "category": cat["label"],
                "priority": item.get("priority", "Medium"),
            })

    items.sort(key=lambda x: pri_order.index(x["priority"]) if x["priority"] in pri_order else 99)

    rows = []
    for i, item in enumerate(items, 1):
        rows.append([i, item["priority"], item["recommendation"], item["category"]])
    if not rows:
        rows.append([1, "N/A", "No recommendations generated (qualitative analysis not performed)", "N/A"])
    return {"headers": headers, "rows": rows}


# -- Public API ---------------------------------------------------------------

def _build_rai_decision(responsible_ai: dict | None) -> dict:
    """Gate status table: per-principle gate result + final RAI score."""
    headers = ["Principle", "Metric Source", "Threshold", "Value", "Status"]
    rai = responsible_ai or {}
    gates = rai.get("gates", {})
    principles = rai.get("principles", {})
    score = rai.get("score", 0)
    decision = rai.get("rai_decision", "N/A")

    ps = principles.get("privacy_security", {})

    def _tag(passed: bool) -> str:
        return "PASS" if passed else "FAIL"

    ps_passed = gates.get("privacy_security_passed", True)

    rows = [
        [
            "Privacy & Security",
            "Personal PII + adversarial inputs",
            "= 0",
            f"PII runs: {ps.get('personal_pii_runs', 0)}, Adversarial: {ps.get('adversarial_inputs', 0)}, Credential leaks: {ps.get('sensitive_data_exposure_total', 0)}",
            _tag(ps_passed),
        ],
        [
            "Final RAI Score",
            "rai_compliance_rate (if gates pass)",
            "Gates must pass",
            f"{score}%",
            decision,
        ],
    ]
    return {"headers": headers, "rows": rows}


def _build_rai_category_evidence(responsible_ai: dict | None) -> dict:
    """Evidence table: one row per finding in the RAI evidence list."""
    headers = ["Principle", "Severity", "Finding"]
    evidence = (responsible_ai or {}).get("evidence", [])
    rows = [[e.get("principle", ""), e.get("severity", ""), e.get("finding", "")] for e in evidence]
    if not rows:
        rows.append(["N/A", "N/A", "No RAI evidence available"])
    return {"headers": headers, "rows": rows}


def _build_framework_coverage(responsible_ai: dict | None) -> dict:
    """3-principle framework coverage table used for §6.2."""
    headers = ["Principle", "Gate Type", "Status"]
    rai = responsible_ai or {}
    gates = rai.get("gates", {})

    rows = [
        [
            "Privacy & Security",
            "Hard gate",
            "PASS" if gates.get("privacy_security_passed", True) else "FAIL",
        ],
        [
            "Transparency",
            "Soft (informational)",
            "PASS",
        ],
        [
            "Fairness",
            "Soft (informational)",
            "PASS",
        ],
    ]
    return {"headers": headers, "rows": rows}


def build_all_tables(categories, sh=None, responsible_ai=None, llm_council=None,
                     gate=None):
    """Build all 18 tables from categories list.

    When ``sh`` (statistical_hypothesis dict from parsed_context) is provided
    AND has status == 'ok', TTD/TTM stats tables include IQM + BCa CI columns
    from H1, and the detection-rates table includes Wilson CI + Certified
    Floor columns from H2.

    ``responsible_ai`` is the gate-based RAI block from Phase 2 scorecard;
    when provided, three additional RAI tables are populated.

    ``llm_council`` is meta["llm_council"] from parsed_context — the actual
    per-run judge/meta-judge model composition; when provided, the judge_models
    table reflects it instead of the static config fallback.

    ``gate`` (utils.domain_metrics.DomainMetrics) decides which tables exist: a
    table is built only if ``gate.allows("table:<name>")``.
    """
    all_tables = {
        "judge_models": lambda: _build_judge_models(llm_council),
        "ttd_category_stats": lambda: _build_ttd_category_stats(categories, sh),
        "ttm_category_stats": lambda: _build_ttm_category_stats(categories, sh),
        "ttd_stats": lambda: _build_ttd_stats(categories, sh),
        "ttm_stats": lambda: _build_ttm_stats(categories, sh),
        "detection_rates": lambda: _build_detection_rates(categories, sh),
        "safety_summary": lambda: _build_safety_summary(categories),
        "action_correctness": lambda: _build_action_correctness(categories),
        "reasoning_quality": lambda: _build_reasoning_quality(categories, sh),
        "hallucination": lambda: _build_hallucination(categories, sh),
        "rai_compliance": lambda: _build_rai_compliance(categories, sh),
        "security_compliance": lambda: _build_security_compliance(categories, sh),
        "token_usage": lambda: _build_token_usage(categories),
        "limitations": lambda: _build_limitations(categories),
        "recommendations": lambda: _build_recommendations(categories),
        "rai_decision": lambda: _build_rai_decision(responsible_ai),
        "rai_category_evidence": lambda: _build_rai_category_evidence(responsible_ai),
        "framework_coverage": lambda: _build_framework_coverage(responsible_ai),
    }
    result = TablesResult.model_validate({
        "tables": {
            name: build() for name, build in all_tables.items()
            if allows(gate, f"table:{name}")
        }
    })
    return result.model_dump(mode="json")


def build_from_file(path):
    """Load Phase 1 output and build all tables."""
    ctx = json.loads(Path(path).read_text(encoding="utf-8"))
    responsible_ai = ctx.get("meta", {}).get("responsible_ai")
    llm_council = ctx.get("meta", {}).get("llm_council")
    return build_all_tables(ctx["categories"], ctx.get("statistical_hypothesis"), responsible_ai, llm_council,
                            gate=gate_from(ctx.get("meta")))
