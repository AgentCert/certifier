"""The certificate-side view of the single metric gate (utils/domain_metrics).

Every Phase-2/3 builder asks ``gate.allows("<kind>:<name>")`` before building an
item; which metric each item needs is declared once, in ``configs/domain_metrics.yml``
(``artifacts:``). No builder knows about particular agents or metric groups.
"""

from __future__ import annotations

from typing import Any, Optional

from utils.domain_metrics import DomainMetrics, domain_metrics_from_meta, unfiltered_gate


def gate_from(obj: Optional[dict]) -> DomainMetrics:
    """Gate for a Phase-1 ``meta`` dict, a category dict, or a raw scorecard.

    Reads the stamped ``enabled_metrics`` (+ ``metric_domain``); legacy input with
    neither predates tags: unfiltered, i.e. every item is built (unchanged behaviour).
    """
    obj = obj or {}
    if obj.get("enabled_metrics") is not None or obj.get("metric_domain"):
        return domain_metrics_from_meta(obj)
    return unfiltered_gate()


def allows(gate: Optional[DomainMetrics], item: str) -> bool:
    """``gate.allows`` that treats ``None`` (no gate supplied) as "build everything"."""
    return True if gate is None else gate.allows(item)
