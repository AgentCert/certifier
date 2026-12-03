"""Agent tag → certificate metrics: the single gate.

The agent's chart carries a ``domainTag`` (e.g. ``sre``); the sidecar stamps it on
every LLM call, so it is in the Langfuse trace. ``configs/domain_metrics.yml`` lists, per
tag, the metrics its certificate shows (e.g. ``sre: [Detection_Rate, Mitigation_Rate,
Action_Correctness, Quality, RAI, Privacy]``). This module:

* finds the tag and validates it                :func:`require_domain_tag`
* turns the tag's list into the enabled data    :func:`resolve_domain_metrics`
* answers "may item X be built?"                :meth:`DomainMetrics.allows`

Tag present and known → the run passes the gate with that tag's metrics. No tag (or an unknown
one) → the run gets the ``default`` tag, which selects no quantitative metric: only the
always-on (qualitative / RAI / Privacy) certificate is produced. A metric name that is not
recognised inside a tag's list is a configuration error and is rejected. Later phases rebuild
the gate from the ``enabled_metrics`` stamped on each per-run document, so they stay correct if
the YAML is edited afterwards; documents that predate tags (no stamp) are read unfiltered.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

import yaml

logger = logging.getLogger(__name__)

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent.parent / "configs" / "domain_metrics.yml"

# Used only if the YAML cannot be read at all: no filtering is applied.
_FALLBACK_REGISTRY: Dict[str, Any] = {
    "default_domain": "sre",
    "selectable_metrics": {},
    "always_on_metrics": [],
    "domains": {"sre": []},
    "artifacts": {},
    "_fallback_all_fields": True,
}

_registry_cache: Dict[str, Dict[str, Any]] = {}


@dataclass(frozen=True)
class DomainMetrics:
    """The gate for one run: which selectable data (and the items built from it) are on."""

    tag: str
    # The selectable metrics the tag listed, e.g. ("Action_Correctness",).
    selected: Tuple[str, ...]
    # Data fields that are on / that the registry can switch off (managed).
    enabled_fields: FrozenSet[str]
    managed_fields: FrozenSet[str]
    # item key -> data it requires (see `artifacts:` in the YAML)
    requirements: Dict[str, Tuple[str, ...]] = field(default_factory=dict, compare=False)
    # True when the registry could not be loaded: nothing is filtered.
    unfiltered: bool = False

    # ── the gate ────────────────────────────────────────────────────────────
    def allows(self, item: str) -> bool:
        """May the pipeline item ``item`` (e.g. ``"table:ttd_stats"``) be built?

        True if all the data the item requires is enabled. Items the registry
        does not list are always allowed.
        """
        if self.unfiltered:
            return True
        needed = self.requirements.get(item)
        if not needed:
            return True
        return all(self.is_enabled(f) for f in needed)

    def allows_any(self, *items: str) -> bool:
        return any(self.allows(i) for i in items)

    def is_enabled(self, field_name: str) -> bool:
        """True unless ``field_name`` is data the registry can switch off and this tag did not select."""
        if self.unfiltered:
            return True
        return field_name not in self.disabled_fields

    @property
    def disabled_fields(self) -> FrozenSet[str]:
        return self.managed_fields - self.enabled_fields

    @property
    def enabled_list(self) -> List[str]:
        """The enabled data stamped on stored documents (the gate, rebuilt from it later)."""
        return sorted(self.enabled_fields)


# ── registry loading ────────────────────────────────────────────────────────

def load_registry(path: Optional[Path] = None, *, use_cache: bool = True) -> Dict[str, Any]:
    """Load (and cache) the domain-metrics registry YAML."""
    p = Path(path) if path else DEFAULT_REGISTRY_PATH
    key = str(p)
    if use_cache and key in _registry_cache:
        return _registry_cache[key]
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        if not isinstance(data, dict) or "domains" not in data:
            raise ValueError("registry must be a mapping with a 'domains' key")
    except Exception as exc:  # fail-open, see module docstring
        logger.warning(
            "domain_metrics: could not load %s (%s); falling back to ALL metrics.", p, exc
        )
        data = dict(_FALLBACK_REGISTRY)
    if use_cache:
        _registry_cache[key] = data
    return data


def clear_registry_cache() -> None:
    _registry_cache.clear()


def _normalise(name: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


# ── finding the tag ─────────────────────────────────────────────────────────

def domain_tag_from_events(events: List[Dict[str, Any]]) -> Optional[str]:
    """The ``domain_tag`` the sidecar stamped on the trace's events (most common wins)."""
    import ast

    counts: Dict[str, int] = {}

    def visit(d: Any) -> None:
        if isinstance(d, dict):
            tag = d.get("domain_tag")
            if isinstance(tag, str) and tag.strip():
                counts[tag.strip()] = counts.get(tag.strip(), 0) + 1
            for v in d.values():
                visit(v)
        elif isinstance(d, list):
            for v in d:
                visit(v)

    for ev in events or []:
        for fld in ("input", "metadata", "output"):
            raw = ev.get(fld)
            if isinstance(raw, str):
                parsed = None
                for loader in (json.loads, ast.literal_eval):
                    try:
                        parsed = loader(raw)
                        break
                    except Exception:  # noqa: BLE001 - best-effort parse
                        continue
                raw = parsed
            visit(raw)
    return max(counts, key=counts.get) if counts else None


def require_domain_tag(
    explicit_tag: Optional[str],
    events: List[Dict[str, Any]],
    registry: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """The run's tag as ``(tag, source)`` — the gate's entry check.

    Source is ``request`` (explicit override), ``trace`` (stamped by the sidecar from the
    agent chart's ``agent.domainTag``) or ``default``. No tag, or a tag not defined under
    ``domains:``, resolves to the default tag (qualitative metrics only) with a warning.
    A bad metric name inside the resolved tag's list raises.
    """
    reg = registry or load_registry()
    domains = reg.get("domains") or {}
    default = reg.get("default_domain") or "default"
    raw, source = (explicit_tag, "request") if explicit_tag else (domain_tag_from_events(events), "trace")
    if not raw:
        logger.warning(
            "domain_metrics: no domain tag for this run (the trace carries no 'domain_tag' and none was "
            "given) -> certifying with the %r tag: qualitative metrics only. Set agent.domainTag in the "
            "agent's chart to certify quantitative metrics.", default,
        )
        tag, source = default, "default"
    else:
        tag = _normalise(raw)
        if tag not in domains:
            logger.warning(
                "domain_metrics: unknown domain tag %r (known: %s) -> certifying with the %r tag: "
                "qualitative metrics only. Define it under 'domains:' in configs/domain_metrics.yml.",
                raw, sorted(domains), default,
            )
            tag, source = default, "default"
    resolve_domain_metrics(tag, reg)   # a bad metric name in the tag's list fails here, up front
    return tag, source


# ── metric selection ────────────────────────────────────────────────────────

def _canon(name: Any) -> str:
    """``Detection_Rate`` == ``detection rate`` == ``Detection-Rate``."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _build(tag: str, selected: Tuple[str, ...], enabled: Iterable[str], reg: Dict[str, Any]) -> DomainMetrics:
    managed: set = set()
    for needs in (reg.get("selectable_metrics") or {}).values():
        managed |= {str(f) for f in (needs or [])}
    requirements = {
        str(k): tuple(str(f) for f in (v or []))
        for k, v in (reg.get("artifacts") or {}).items()
    }
    return DomainMetrics(
        tag=tag,
        selected=selected,
        enabled_fields=frozenset(set(enabled) & managed),
        managed_fields=frozenset(managed),
        requirements=requirements,
        unfiltered=bool(reg.get("_fallback_all_fields")),
    )


def resolve_domain_metrics(
    tag: Optional[str] = None, registry: Optional[Dict[str, Any]] = None
) -> DomainMetrics:
    """Resolve a tag to its enabled data (no / unknown tag → the default tag: qualitative only).

    A tag's list may only contain selectable metrics (``Detection_Rate`` …) and always-on
    names (``Quality``, ``RAI``, ``Privacy`` …, accepted but without effect); anything else
    is a configuration error.
    """
    from utils.custom_errors import MetricsExtractorError

    reg = registry or load_registry()
    domains = reg.get("domains") or {}
    default = reg.get("default_domain") or "default"

    t = _normalise(tag) if tag else default
    if t not in domains:
        logger.warning("domain_metrics: unknown domain %r; using the %r tag.", tag, default)
        t = default

    names = domains.get(t)
    if not isinstance(names, list):
        raise MetricsExtractorError(
            f"Tag {t!r} in configs/domain_metrics.yml must be a list of metrics, e.g. "
            f"[Action_Correctness, Quality, RAI, Privacy]."
        )
    selectable = {_canon(k): k for k in (reg.get("selectable_metrics") or {})}
    always_on = {_canon(k) for k in (reg.get("always_on_metrics") or [])}
    selected: List[str] = []
    for n in names:
        c = _canon(n)
        if c in selectable:
            if selectable[c] not in selected:
                selected.append(selectable[c])
        elif c not in always_on:
            raise MetricsExtractorError(
                f"Unknown metric {n!r} for tag {t!r} in configs/domain_metrics.yml. "
                f"Selectable: {sorted(selectable.values())}; always on (accepted): {sorted(reg.get('always_on_metrics') or [])}."
            )
    enabled: set = set()
    for name in selected:
        enabled |= {str(f) for f in (reg["selectable_metrics"][name] or [])}
    return _build(t, tuple(selected), enabled, reg)


def domain_metrics_from_enabled(
    tag: Optional[str], enabled: Iterable[str], registry: Optional[Dict[str, Any]] = None
) -> DomainMetrics:
    """Rebuild the gate from the ``enabled_metrics`` list stamped on a stored doc."""
    reg = registry or load_registry()
    enabled = set(enabled)
    selected = tuple(
        name for name, needs in (reg.get("selectable_metrics") or {}).items()
        if needs and {str(f) for f in needs} <= enabled
    )
    return _build(_normalise(tag) if tag else (reg.get("default_domain") or "default"), selected, enabled, reg)


def unfiltered_gate(registry: Optional[Dict[str, Any]] = None) -> DomainMetrics:
    """Every metric on: for documents / scorecards written before tags existed (no stamp at all),
    so old stored data keeps its meaning."""
    reg = registry or load_registry()
    selectable = reg.get("selectable_metrics") or {}
    enabled: set = set()
    for needs in selectable.values():
        enabled |= {str(f) for f in (needs or [])}
    g = _build("legacy", tuple(selectable), enabled, reg)
    return DomainMetrics(tag=g.tag, selected=g.selected, enabled_fields=g.enabled_fields,
                         managed_fields=g.managed_fields, requirements=g.requirements, unfiltered=True)


# ── stored-document helpers (aggregation / certificate read the stamp) ──────

def _quant(doc: Dict[str, Any]) -> Dict[str, Any]:
    return doc.get("quantitative") or {}


def domain_tag_from_docs(docs: List[Dict[str, Any]]) -> Optional[str]:
    """The tag stamped on per-run docs (majority wins); ``None`` for legacy docs."""
    counts: Dict[str, int] = {}
    for doc in docs or []:
        tag = doc.get("metric_domain") or _quant(doc).get("metric_domain")
        if tag:
            counts[str(tag)] = counts.get(str(tag), 0) + 1
    if not counts:
        return None
    if len(counts) > 1:
        logger.warning("domain_metrics: mixed domain tags across docs %s; using the most common.", counts)
    return max(counts, key=counts.get)


def domain_metrics_from_docs(docs: List[Dict[str, Any]]) -> DomainMetrics:
    """Gate for a set of per-run docs.

    Prefers the ``enabled_metrics`` list stamped at extraction time, then the stamped
    tag. Documents with neither predate tags: unfiltered (every metric), as before.
    """
    tag = domain_tag_from_docs(docs)
    for doc in docs or []:
        stamped = _quant(doc).get("enabled_metrics")
        if stamped is None:
            stamped = doc.get("enabled_metrics")
        if stamped is not None:
            return domain_metrics_from_enabled(tag, stamped)
    return resolve_domain_metrics(tag) if tag else unfiltered_gate()


def domain_metrics_from_meta(meta: Dict[str, Any]) -> DomainMetrics:
    """Gate for a certificate run, from the aggregation scorecard / Phase-1 ``meta``."""
    stamped = (meta or {}).get("enabled_metrics")
    tag = (meta or {}).get("metric_domain")
    if stamped is not None:
        return domain_metrics_from_enabled(tag, stamped)
    return resolve_domain_metrics(tag) if tag else unfiltered_gate()
