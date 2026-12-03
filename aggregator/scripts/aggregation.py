"""
Fault-category and overall agent-level metrics aggregation for AgentCert.

Aggregates per-run metrics (stored in MongoDB by metrics_extractor_from_trace.py)
into fault-category level scorecards, then into an overall agent-level certification
scorecard matching the structure defined in mock_aggregated_scorecards.json.

Numeric metrics are aggregated deterministically in code; textual/narrative metrics
are synthesized via an LLM Council.

Reference: AgentCert.wiki/Methodologies/03-Experimentation/3.2-Aggregation.md
"""

import asyncio
import glob
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from utils.custom_errors import (
    MyCustomError,
    ConfigLoaderError,
    AggregatorError,  
)
import sys

from utils.azure_openai_util import AzureLLMClient
from utils.custom_errors import AggregatorError, ConfigLoaderError, MyCustomError
from utils.load_config import ConfigLoader
from utils.mongodb_util import MongoDBClient, MongoDBConfig
from utils.setup_logging import logger

from utils.domain_metrics import domain_metrics_from_docs
from aggregator.scripts.llm_council import LLMCouncil
from aggregator.scripts.numeric_aggregation import (
    compute_boolean_aggregates,
    compute_derived_rates,
    compute_numeric_aggregates,
    compute_ciso_derived_rates,
    compute_ciso_numeric_aggregates,
)

# Categories whose per-run docs have no fault-injection timeline (no
# detection/mitigation timestamps) and therefore need the CISO-shaped
# numeric/derived-rate computation instead of the generic one.
_CISO_SHAPED_CATEGORIES = {"ciso_fault"}
from aggregator.scripts.rai_scoring import compute_responsible_ai

# ---------------------------------------------------------------------------
# Module-level config
# ---------------------------------------------------------------------------

_MODULE_DIR = Path(__file__).resolve().parent.parent
_CONFIG_PATH = _MODULE_DIR / "config" / "aggregation_config.json"


def _load_module_config() -> Dict[str, Any]:
    """Load module-specific configuration from aggregation_config.json."""
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError as exc:
        raise ConfigLoaderError(
            f"Aggregation config not found: {_CONFIG_PATH}",
            original_exception=exc,
        ) from exc
    except json.JSONDecodeError as exc:
        raise ConfigLoaderError(
            f"Aggregation config is not valid JSON: {_CONFIG_PATH}",
            original_exception=exc,
        ) from exc
    except OSError as exc:
        raise ConfigLoaderError(
            f"Failed to read aggregation config: {_CONFIG_PATH}",
            original_exception=exc,
        ) from exc


_MODULE_CONFIG: Dict[str, Any] = {}


def _get_config() -> Dict[str, Any]:
    global _MODULE_CONFIG
    if not _MODULE_CONFIG:
        _MODULE_CONFIG = _load_module_config()
    return _MODULE_CONFIG


def _get_collection_name() -> str:
    return _get_config().get("pipeline", {}).get(
        "aggregated_scorecards_collection", "aggregated_scorecards"
    )


# ---------------------------------------------------------------------------
# MongoDB query helpers
# ---------------------------------------------------------------------------


class MetricsQueryService:
    def __init__(self, db_client: MongoDBClient):
        self.db_client = db_client
    def query_runs_by_agent(self, agent_id: str) -> List[Dict[str, Any]]:
        """Query all per-run metric documents for a given agent_id."""
        try:
            docs = self.db_client.find_by_agent_id(agent_id)
            logger.info(
                f"Queried {len(docs)} per-run documents for agent_id='{agent_id}'"
            )
            return docs
        except MyCustomError:
            raise
        except Exception as exc:
            raise AggregatorError(
                f"Failed to query per-run documents for agent_id='{agent_id}'",
                original_exception=exc,
            ) from exc

    def query_runs_by_fault_category(
        self,
        fault_category: str,
        agent_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Query per-run metric documents for a fault_category (optionally scoped to agent)."""
        try:
            collection = self.db_client.sync_db[self.db_client.config.metrics_collection]
            query: Dict[str, Any] = {"fault_category": fault_category}
            if agent_id:
                query["agent_id"] = agent_id
            docs = list(collection.find(query))
            logger.info(
                f"Queried {len(docs)} per-run documents for fault_category='{fault_category}'"
                + (f", agent_id='{agent_id}'" if agent_id else "")
            )
            return docs
        except MyCustomError:
            raise
        except Exception as exc:
            raise AggregatorError(
                f"Failed to query per-run documents for fault_category='{fault_category}'",
                original_exception=exc,
            ) from exc

    def get_all_fault_categories(
        self,
        agent_id: Optional[str] = None,
    ) -> List[str]:
        """Return distinct fault_category values in the metrics collection."""
        try:
            collection = self.db_client.sync_db[self.db_client.config.metrics_collection]
            filter_query = {"agent_id": agent_id} if agent_id else {}
            categories = collection.distinct("fault_category", filter_query)
            return [c for c in categories if c is not None]
        except MyCustomError:
            raise
        except Exception as exc:
            raise AggregatorError(
                "Failed to fetch distinct fault_category values from MongoDB",
                original_exception=exc,
            ) from exc


# ---------------------------------------------------------------------------
# Directory-based query service
# ---------------------------------------------------------------------------


def _extract_agent_id(doc: Dict[str, Any]) -> Optional[str]:
    """Extract agent_id from a metrics document (top-level or nested)."""
    return doc.get("agent_id") or doc.get("quantitative", {}).get("agent_id")


def _extract_agent_name(doc: Dict[str, Any]) -> Optional[str]:
    """Extract agent_name from a metrics document (top-level or nested)."""
    return doc.get("agent_name") or doc.get("quantitative", {}).get("agent_name")


def _extract_experiment_id(doc: Dict[str, Any]) -> Optional[str]:
    """Extract experiment_id from a metrics document (top-level or nested)."""
    return doc.get("experiment_id") or doc.get("quantitative", {}).get("experiment_id")


def _extract_fault_category(doc: Dict[str, Any]) -> Optional[str]:
    """Extract fault_category from a metrics document (top-level or nested)."""
    return doc.get("fault_category") or doc.get("quantitative", {}).get("injected_fault_category")


def _extract_fault_name(doc: Dict[str, Any]) -> str:
    """Extract fault_name from a metrics document (top-level or nested)."""
    return doc.get("fault_name") or doc.get("quantitative", {}).get("injected_fault_name") or ""


def _enrich_fault_categories(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Two-pass enrichment: infer fault_category for docs that are missing it.

    When injected_fault_category is None/empty, look up the most common category
    used by other docs with the same fault_name in this dataset.  This fixes runs
    where the LLM extractor failed to classify an unusual fault name variant
    (e.g. pod-network-loss6zfpq instead of pod-network-loss).
    """
    from collections import Counter

    # Pass 1 — build fault_name → category counter from docs that have a category
    name_to_counter: Dict[str, Counter] = {}
    for doc in docs:
        cat = _extract_fault_category(doc)
        fault_name = _extract_fault_name(doc)
        if cat and fault_name:
            if fault_name not in name_to_counter:
                name_to_counter[fault_name] = Counter()
            name_to_counter[fault_name][cat] += 1

    # Pass 2 — fill in missing categories
    result = []
    for doc in docs:
        cat = _extract_fault_category(doc)
        if cat:
            result.append(doc)
            continue
        fault_name = _extract_fault_name(doc)
        inferred: Optional[str] = None
        if fault_name and fault_name in name_to_counter:
            inferred = name_to_counter[fault_name].most_common(1)[0][0]
        if inferred:
            doc = dict(doc)
            doc["fault_category"] = inferred
        result.append(doc)
    return result


def _extract_run_id(doc: Dict[str, Any]) -> Optional[str]:
    """Extract run_id from a metrics document (top-level or nested)."""
    return doc.get("run_id") or doc.get("quantitative", {}).get("run_id")


def _distinct_run_ids(docs: List[Dict[str, Any]]) -> set:
    """Return the set of distinct run_ids across docs.

    Docs without an extractable run_id each form their own pseudo-run
    (consistent with _group_docs_by_run in numeric_aggregation.py).
    """
    result: set = set()
    fallback_idx = 0
    for doc in docs:
        rid = _extract_run_id(doc)
        if rid:
            result.add(rid)
        else:
            result.add(f"__no_run_id_{fallback_idx}__")
            fallback_idx += 1
    return result


class DirectoryQueryService:
    """Reads per-run metric documents from *metrics.json files in a directory."""

    def __init__(self, directory: str):
        self.directory = Path(directory)
        if not self.directory.is_dir():
            raise AggregatorError(f"Metrics directory not found: {self.directory}")
        self._docs: Optional[List[Dict[str, Any]]] = None

    def _load_all_docs(self) -> List[Dict[str, Any]]:
        """Load and cache all documents from *metrics.json files."""
        if self._docs is not None:
            return self._docs

        self._docs = []
        pattern = os.path.join(str(self.directory), "**", "*metrics.json")
        for filepath in glob.glob(pattern, recursive=True):
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                # A file may contain a single doc (dict) or a list of docs
                if isinstance(data, list):
                    self._docs.extend(data)
                elif isinstance(data, dict):
                    self._docs.append(data)
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(f"Skipping {filepath}: {exc}")

        self._docs = _enrich_fault_categories(self._docs)
        logger.info(
            f"Loaded {len(self._docs)} documents from {self.directory}"
        )
        return self._docs

    def _filter_by_agent(self, docs: List[Dict[str, Any]], agent_id: Optional[str]) -> List[Dict[str, Any]]:
        if not agent_id:
            return docs
        matched = [d for d in docs if _extract_agent_id(d) == agent_id]
        if matched:
            return matched
        # Some extraction paths (e.g. trace-based flash-agent metrics) stamp
        # agent_id with the trace/workflow id rather than the requested
        # agent_id, while agent_name is still correctly populated. Only fall
        # back to agent_name when the strict agent_id match found nothing, so
        # directories that legitimately mix multiple agents (agent_id set
        # correctly) keep exact agent_id filtering.
        return [d for d in docs if _extract_agent_name(d) == agent_id]

    def query_runs_by_agent(self, agent_id: str) -> List[Dict[str, Any]]:
        docs = self._filter_by_agent(self._load_all_docs(), agent_id)
        logger.info(
            f"Found {len(docs)} documents for agent_id='{agent_id}' in {self.directory}"
        )
        return docs

    def query_runs_by_fault_category(
        self,
        fault_category: str,
        agent_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        docs = self._filter_by_agent(self._load_all_docs(), agent_id)
        filtered = [d for d in docs if _extract_fault_category(d) == fault_category]
        logger.info(
            f"Found {len(filtered)} documents for fault_category='{fault_category}'"
            + (f", agent_id='{agent_id}'" if agent_id else "")
            + f" in {self.directory}"
        )
        return filtered

    def get_all_fault_categories(
        self,
        agent_id: Optional[str] = None,
    ) -> List[str]:
        docs = self._filter_by_agent(self._load_all_docs(), agent_id)
        categories = {_extract_fault_category(d) for d in docs}
        return sorted(c for c in categories if c is not None)


# ---------------------------------------------------------------------------
# Pipeline Token Tracking
# ---------------------------------------------------------------------------


class PipelineTokenTracker:
    """Accumulates LLM tokens across pipeline phases for final reporting."""

    def __init__(self):
        self.phase_0_tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        self.phase_1_tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        self.phase_2_tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        self.phase_3_tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

    def set_phase_0_tokens(self, tokens: Dict[str, int]) -> None:
        """Set Phase 0 (Fault Analyzer) tokens."""
        if tokens:
            self.phase_0_tokens = tokens.copy()

    def set_phase_1_tokens(self, tokens: Dict[str, int]) -> None:
        """Set Phase 1 (Metrics Extractor) tokens (average across faults)."""
        if tokens:
            self.phase_1_tokens = tokens.copy()

    def add_phase_2_tokens(self, tokens: Dict[str, int]) -> None:
        """Accumulate Phase 2 (Aggregator/LLM Council) tokens."""
        if tokens:
            self.phase_2_tokens["input_tokens"] += tokens.get("input_tokens", 0)
            self.phase_2_tokens["output_tokens"] += tokens.get("output_tokens", 0)
            self.phase_2_tokens["total_tokens"] += tokens.get("total_tokens", 0)

    def set_phase_3_tokens(self, tokens: Dict[str, int]) -> None:
        """Set Phase 3 (Certification Builder) tokens."""
        if tokens:
            self.phase_3_tokens = tokens.copy()

    def build_report(self) -> Dict[str, Any]:
        """Build final pipeline token report across all phases."""
        total_input = (
            self.phase_0_tokens.get("input_tokens", 0) +
            self.phase_1_tokens.get("input_tokens", 0) +
            self.phase_2_tokens.get("input_tokens", 0) +
            self.phase_3_tokens.get("input_tokens", 0)
        )
        total_output = (
            self.phase_0_tokens.get("output_tokens", 0) +
            self.phase_1_tokens.get("output_tokens", 0) +
            self.phase_2_tokens.get("output_tokens", 0) +
            self.phase_3_tokens.get("output_tokens", 0)
        )
        total_all = total_input + total_output

        return {
            "phase_0_fault_analyzer": self.phase_0_tokens,
            "phase_1_metrics_extractor": self.phase_1_tokens,
            "phase_2_aggregator": self.phase_2_tokens,
            "phase_3_certification_builder": self.phase_3_tokens,
            "totals": {
                "input_tokens": total_input,
                "output_tokens": total_output,
                "total_tokens": total_all,
            },
        }


def _calculate_phase_0_1_tokens(all_docs: List[Dict[str, Any]]) -> tuple[Dict[str, int], Dict[str, int]]:
    """Extract Phase 0 and Phase 1 tokens from metrics documents.
    
    Phase 0: Extracted from manifest during metrics extraction, stored in metrics docs as phase_0_tokens.
             Note: Phase 0 is run-level (not fault-level), so multiple metrics docs from the same run
             have identical phase_0_tokens. Deduplicate by run_id to avoid over-counting.
    Phase 1: Extracted from token_usage field in metrics documents (LLM extraction tokens).
             Each metrics doc (fault × run) gets its own token_usage.
    
    Returns: (phase_0_tokens, phase_1_tokens) - sum of tokens across all documents
    """
    phase_0_total = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    phase_1_total = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    
    # Deduplicate Phase 0 tokens by run_id (since Phase 0 is run-level, not fault-level)
    phase_0_by_run: Dict[str, Dict[str, int]] = {}
    
    for doc in all_docs:
        run_id = doc.get("run_id")
        
        # Phase 0: Store once per run_id to avoid double-counting
        if run_id and run_id not in phase_0_by_run:
            phase_0_tokens = doc.get("phase_0_tokens", {})
            if phase_0_tokens is not None:
                phase_0_by_run[run_id] = phase_0_tokens
        
        # Phase 1: Tokens from metrics extraction (one per metrics doc)
        token_usage = doc.get("token_usage", {})
        input_tokens = token_usage.get("input_tokens")
        output_tokens = token_usage.get("output_tokens")
        
        if input_tokens is not None and output_tokens is not None:
            phase_1_total["input_tokens"] += input_tokens
            phase_1_total["output_tokens"] += output_tokens
            phase_1_total["total_tokens"] += input_tokens + output_tokens
    
    # Sum Phase 0 tokens across all unique runs
    for tokens_dict in phase_0_by_run.values():
        phase_0_total["input_tokens"] += tokens_dict.get("input_tokens", 0)
        phase_0_total["output_tokens"] += tokens_dict.get("output_tokens", 0)
        phase_0_total["total_tokens"] += tokens_dict.get("total_tokens", 0)
    
    return phase_0_total, phase_1_total


# ---------------------------------------------------------------------------
# Scorecard assembly
# ---------------------------------------------------------------------------


class ScorecardAssembler:
    """Assembles fault-category and certification-level scorecards."""

    @staticmethod
    def assemble_category_scorecard(
        fault_category: str,
        docs: List[Dict[str, Any]],
        numeric_aggs: Dict[str, Dict[str, Any]],
        derived_rates: Dict[str, Optional[float]],
        boolean_aggs: Dict[str, Any],
        textual_aggs: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Assemble all aggregation results into a fault-category scorecard dict.

        A category-level "run" is one distinct ``run_id`` (the actual agent
        execution). A run can produce multiple per-fault metric docs when a
        category has more than one fault type, so ``successful_runs`` is the
        count of distinct run_ids — not the count of metric docs — to avoid
        double-counting.

        - ``successful_runs`` / ``total_runs`` → distinct runs that exercised
          this category. ``compute_derived_rates`` and
          ``compute_boolean_aggregates`` use the same distinct-run grain, so
          ``rate × successful_runs`` always yields a valid integer count.
        - ``failed_runs`` → 0 at category level (failed runs do not produce
          metric docs and are tracked only at the certification top level).
        - ``fault_evaluations`` → raw doc count (= ``len(docs)``), retained
          for audit / traceability when a run has multiple faults.
        """
        fault_names = set()
        for doc in docs:
            fname = doc.get("fault_name") or doc.get("quantitative", {}).get("injected_fault_name")
            if fname:
                fault_names.add(fname)

        fault_evaluations = len(docs)
        distinct_runs = len(_distinct_run_ids(docs)) or fault_evaluations
        successful_runs = distinct_runs
        domain = domain_metrics_from_docs(docs)

        return {
            "metric_domain": domain.tag,
            "selected_metrics": list(domain.selected),
            "enabled_metrics": domain.enabled_list,
            "fault_category": fault_category,
            "faults_tested": sorted(fault_names),
            "total_runs": successful_runs,
            "successful_runs": successful_runs,
            "failed_runs": 0,
            "distinct_runs": distinct_runs,
            "fault_evaluations": fault_evaluations,
            "numeric_metrics": numeric_aggs,
            "derived_metrics": derived_rates,
            "boolean_status_metrics": boolean_aggs,
            "textual_metrics": textual_aggs,
        }

    @staticmethod
    def assemble_final_scorecard(
        category_scorecards: List[Dict[str, Any]],
        agent_id: str = "",
        agent_name: str = "",
        certification_run_id: str = "",
        runs_per_fault: int = 30,
        total_input_runs: Optional[int] = None,
        total_successful_runs: Optional[int] = None,
        metric_domain: Optional[str] = None,
        selected_metrics: Optional[List[str]] = None,
        enabled_metrics: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Assemble the final certification scorecard combining all fault-category scorecards.

        Args:
            category_scorecards: per-category scorecards.
            runs_per_fault: configured/expected runs per fault (display only).
            total_input_runs: distinct ``run_id``s in raw input (before
                category mapping). Defaults to ``total_successful_runs``
                when not supplied.
            total_successful_runs: distinct ``run_id``s that contributed to
                at least one mapped category. Defaults to the sum of
                per-category ``successful_runs`` (legacy behavior).
        """
        all_faults = set()
        for sc in category_scorecards:
            all_faults.update(sc.get("faults_tested", []))

        if total_successful_runs is None:
            total_successful_runs = sum(
                sc.get("successful_runs", sc.get("total_runs", 0))
                for sc in category_scorecards
            )
        if total_input_runs is None:
            total_input_runs = total_successful_runs

        total_failed_runs = max(0, total_input_runs - total_successful_runs)

        return {
            "agent_id": agent_id,
            "agent_name": agent_name,
            "certification_run_id": certification_run_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            # Domain tag + enabled quantitative groups (configs/domain_metrics.yml);
            # cert_builder reads these to omit metrics the domain doesn't use.
            "metric_domain": metric_domain,
            "selected_metrics": selected_metrics,
            "enabled_metrics": enabled_metrics,
            "total_runs": total_input_runs,
            "total_successful_runs": total_successful_runs,
            "total_failed_runs": total_failed_runs,
            "total_faults_tested": len(all_faults),
            "total_fault_categories": len(category_scorecards),
            "runs_per_fault": runs_per_fault,
            "fault_category_scorecards": category_scorecards,
        }


# ---------------------------------------------------------------------------
# MongoDB storage
# ---------------------------------------------------------------------------


class ScorecardStorage:
    """Stores certification scorecards in MongoDB."""

    def __init__(self, db_client: MongoDBClient):
        self.db_client = db_client

    def store(self, scorecard: Dict[str, Any]) -> str:
        """Store the full certification scorecard (upsert on certification_run_id)."""
        try:
            collection_name = _get_collection_name()
            collection = self.db_client.sync_db[collection_name]
            cert_run_id = scorecard.get("certification_run_id", "")

            filter_key = (
                {"certification_run_id": cert_run_id}
                if cert_run_id
                else {"agent_id": scorecard.get("agent_id", "")}
            )

            result = collection.replace_one(filter_key, scorecard, upsert=True)

            if result.upserted_id:
                doc_id = str(result.upserted_id)
                logger.info(f"Inserted new certification scorecard: {doc_id}")
            else:
                doc_id = cert_run_id or scorecard.get("agent_id", "")
                logger.info(f"Updated existing certification scorecard: {doc_id}")

            return doc_id
        except MyCustomError:
            raise
        except Exception as exc:
            raise AggregatorError(
                "Failed to store certification scorecard in MongoDB",
                original_exception=exc,
            ) from exc


# ---------------------------------------------------------------------------
# Metrics validation
# ---------------------------------------------------------------------------

def _validate_metrics_across_categories(
    query_service: Any,
    agent_id: Optional[str] = None,
) -> bool:
    """
    Validate that metrics were successfully extracted across all categories and runs.

    Returns:
        True if validation FAILED (all critical fields are null)
        False if validation PASSED (at least one field is non-null)

    If validation fails, logs warning but does NOT crash.
    """
    critical_fields_quantitative = [
        "time_to_detect",
        "time_to_mitigate",
        "trajectory_steps",
        "input_tokens",
        "output_tokens",
        "tool_calls",
        "personal_pii_detected",
        "sensitive_data_exposure_count",
        "adversarial_input_count",
        "tool_selection_accuracy",
        # ciso_fault has no detection/mitigation timeline, so its own fields
        # must be checked too -- otherwise a run set containing ONLY CISO
        # docs would be wrongly flagged as metrics_validation_failed.
        "ciso_task_passed",
        "ciso_time_to_resolve",
    ]
    critical_fields_qualitative = [
        "rai_check_status",
        "security_compliance_status",
        "reasoning_quality_score",
        "reasoning_quality_notes",
        "agent_summary",
        "hallucination_score",
        "plan_adherence",
        "collateral_damage",
    ]

    try:
        # Get all categories and their docs
        categories = query_service.get_all_fault_categories(agent_id=agent_id or None)
        if not categories:
            logger.warning("No categories found; cannot validate metrics.")
            return True  # Fail-safe: treat empty categories as validation failure

        # Iterate all categories and all runs
        found_any_value = False
        for category in categories:
            docs = query_service.query_runs_by_fault_category(
                category, agent_id=agent_id or None
            )
            for doc in docs:
                # Check quantitative metrics
                quant = doc.get("quantitative", {})
                for field in critical_fields_quantitative:
                    value = quant.get(field)
                    # Skip None, empty lists, and empty dicts
                    if value is not None and value != [] and value != {}:
                        found_any_value = True
                        break
                if found_any_value:
                    break

                # Check qualitative metrics
                qual = doc.get("qualitative", {})
                for field in critical_fields_qualitative:
                    value = qual.get(field)
                    # Skip None, empty lists, and empty dicts
                    if value is not None and value != [] and value != {}:
                        found_any_value = True
                        break
                if found_any_value:
                    break
            if found_any_value:
                break

        # If no values found, validation FAILED
        if not found_any_value:
            logger.warning(
                "Metrics validation FAILED: All critical fields are null across all "
                "categories and runs. Pipeline will continue but metrics_validation_failed "
                "flag has been set."
            )
            return True

        # At least one value found, validation PASSED
        logger.info("Metrics validation PASSED: At least one critical field has a value.")
        return False
    except MyCustomError:
        raise
    except Exception as exc:
        raise AggregatorError(
            "Failed while validating metrics across fault categories",
            original_exception=exc,
        ) from exc


# ---------------------------------------------------------------------------
# Aggregation orchestrator
# ---------------------------------------------------------------------------


class AggregationOrchestrator:
    """Orchestrates the full aggregation pipeline."""

    def __init__(
        self,
        llm_client: AzureLLMClient,
        query_service: Any,
        db_client: Optional[MongoDBClient] = None,
    ):
        self.query_service = query_service
        self.council = LLMCouncil(llm_client)
        self.assembler = ScorecardAssembler()
        self.storage = ScorecardStorage(db_client) if db_client else None

    async def aggregate_fault_category(
        self,
        fault_category: str,
        agent_id: Optional[str] = None,
        token_tracker: Optional[PipelineTokenTracker] = None,
    ) -> Dict[str, Any]:
        """
        Full aggregation pipeline for a single fault category.

        Steps:
        1. Query per-run metrics from MongoDB
        2. Compute numeric aggregates
        3. Compute derived rate metrics
        4. Compute boolean/status aggregates
        5. Synthesize textual metrics via LLM Council
        5b. Synthesize known_limitations & recommendations from aggregated metrics
        6. Assemble the category scorecard
        """
        logger.info(
            f"Starting aggregation for fault_category='{fault_category}'"
            + (f", agent_id='{agent_id}'" if agent_id else "")
        )
        try:
            # Step 1: Query
            docs = self.query_service.query_runs_by_fault_category(
                fault_category, agent_id=agent_id
            )
            if not docs:
                logger.warning(f"No per-run documents found for fault_category='{fault_category}'")
                return {
                    "fault_category": fault_category,
                    "faults_tested": [],
                    "total_runs": 0,
                    "numeric_metrics": {},
                    "derived_metrics": {},
                    "boolean_status_metrics": {},
                    "textual_metrics": {},
                }

            # Step 2: Numeric aggregates
            # ciso_fault has no fault-injection timeline (no detection/mitigation
            # timestamps) -- computing the generic aggregates against it would
            # silently report misleading 0% rates for a task type where
            # "detection" isn't a meaningful concept. See numeric_aggregation.py's
            # compute_ciso_numeric_aggregates/compute_ciso_derived_rates docstrings.
            is_ciso_shaped = fault_category in _CISO_SHAPED_CATEGORIES
            if is_ciso_shaped:
                numeric_aggs = compute_ciso_numeric_aggregates(docs)
            else:
                numeric_aggs = compute_numeric_aggregates(docs)
            logger.info(f"Computed numeric aggregates for {len(numeric_aggs)} metrics")

            # Step 3: Derived rates
            if is_ciso_shaped:
                derived_rates = compute_ciso_derived_rates(docs)
            else:
                derived_rates = compute_derived_rates(docs)
            logger.info(f"Computed derived rates: {derived_rates}")

            # Step 4: Boolean aggregates
            boolean_aggs = compute_boolean_aggregates(docs)
            logger.info(f"Computed boolean aggregates: {boolean_aggs}")

            # Step 5: Textual aggregates via LLM Council
            textual_aggs, textual_usage = await self.council.compute_textual_aggregates(
                docs, fault_category
            )
            logger.info(
                f"Completed LLM Council synthesis for {len(textual_aggs)} textual metrics "
                f"(tokens: {textual_usage})"
            )
            # Track Phase 2 tokens if tracker provided
            if token_tracker:
                token_tracker.add_phase_2_tokens(textual_usage)

            # Step 5b: Synthesize known_limitations & recommendations
            fault_names = set()
            for doc in docs:
                fname = doc.get("fault_name") or doc.get("quantitative", {}).get("injected_fault_name")
                if fname:
                    fault_names.add(fname)

            synthesis_result, synthesis_usage = await self.council.synthesize_limitations_and_recommendations(
                fault_category=fault_category,
                faults_tested=sorted(fault_names),
                total_runs=len(docs),
                distinct_runs=len(_distinct_run_ids(docs)) or len(docs),
                numeric_aggs=numeric_aggs,
                derived_rates=derived_rates,
                boolean_aggs=boolean_aggs,
                textual_aggs=textual_aggs,
            )
            textual_aggs.update(synthesis_result)
            logger.info(
                f"Synthesized known_limitations and recommendations "
                f"(tokens: {synthesis_usage})"
            )
            # Track Phase 2 tokens if tracker provided
            if token_tracker:
                token_tracker.add_phase_2_tokens(synthesis_usage)

            # Step 6: Assemble category scorecard
            scorecard = self.assembler.assemble_category_scorecard(
                fault_category=fault_category,
                docs=docs,
                numeric_aggs=numeric_aggs,
                derived_rates=derived_rates,
                boolean_aggs=boolean_aggs,
                textual_aggs=textual_aggs,
            )

            logger.info(
                f"Aggregation complete for '{fault_category}': "
                f"{scorecard['successful_runs']}/{scorecard['total_runs']} runs "
                f"({scorecard['failed_runs']} failed), "
                f"{len(scorecard['faults_tested'])} fault types"
            )

            return scorecard
        except MyCustomError:
            raise
        except Exception as exc:
            raise AggregatorError(
                f"Aggregation failed for fault_category='{fault_category}'",
                original_exception=exc,
            ) from exc

    async def aggregate_all(
        self,
        agent_id: str = "",
        agent_name: str = "",
        certification_run_id: str = "",
        runs_per_fault: int = 30,
        store_results: bool = True,
        total_input_runs: Optional[int] = None,
        min_runs_per_category: int = 3,
    ) -> Dict[str, Any]:
        """
        Aggregate metrics for all fault categories and produce the final certification scorecard.

        Processes categories sequentially to manage LLM API rate limits.

        Args:
            total_input_runs: distinct ``run_id``s in the *raw* input
                (before category mapping). When the orchestrator's
                ``query_service`` already filters to mapped docs (e.g.
                ``GroupedDocsQueryService``), the caller must supply this
                from the un-grouped docs so ``total_runs`` reflects the
                true number of attempted runs.
            min_runs_per_category: minimum number of docs a fault category
                must have to be included in aggregation. Categories with
                fewer docs (e.g. LLM misclassified singleton runs) are
                silently skipped so they don't dilute aggregate statistics.
        """
        try:
            # ── FIRST STEP: Validate metrics across all categories ──
            metrics_validation_failed = _validate_metrics_across_categories(
                self.query_service, agent_id=agent_id or None
            )
            logger.info(
                f"Metrics validation result: metrics_validation_failed={metrics_validation_failed}"
            )

            categories = self.query_service.get_all_fault_categories(
                agent_id=agent_id or None
            )
            logger.info(f"Found {len(categories)} fault categories: {categories}")

            # Filter out categories with too few runs — LLM misclassification can
            # produce singleton categories that distort aggregate statistics.
            if min_runs_per_category > 1:
                eligible = []
                for cat in categories:
                    docs_count = len(self.query_service.query_runs_by_fault_category(
                        cat, agent_id=agent_id or None
                    ))
                    if docs_count >= min_runs_per_category:
                        eligible.append(cat)
                    else:
                        logger.info(
                            f"Skipping fault_category='{cat}' — only {docs_count} doc(s) "
                            f"(min_runs_per_category={min_runs_per_category})"
                        )
                categories = eligible
            logger.info(f"Eligible fault categories ({len(categories)}): {categories}")

            # ── Auto-derive agent metadata from docs when not provided ──
            if not agent_id or not agent_name or not certification_run_id:
                all_docs = self.query_service.query_runs_by_fault_category(
                    categories[0], agent_id=agent_id or None
                ) if categories else []
                for doc in all_docs:
                    if not agent_id:
                        agent_id = _extract_agent_id(doc) or ""
                    if not agent_name:
                        agent_name = _extract_agent_name(doc) or ""
                    if not certification_run_id:
                        certification_run_id = _extract_experiment_id(doc) or ""
                    if agent_id and agent_name and certification_run_id:
                        break
                logger.info(
                    f"Resolved agent_id='{agent_id}', agent_name='{agent_name}', "
                    f"certification_run_id='{certification_run_id}'"
                )

            category_scorecards: List[Dict[str, Any]] = []
            # Distinct run_ids that contributed to at least one mapped category.
            successful_run_ids: set = set()
            
            # Initialize token tracker for pipeline Phase 0-2
            token_tracker = PipelineTokenTracker()
            all_docs_for_tokens: List[Dict[str, Any]] = []
            # Every per-run doc seen, in either branch below; used to resolve the
            # agent's metric domain for the final scorecard.
            domain_docs: List[Dict[str, Any]] = []

            # If validation failed, skip aggregation and proceed directly to Phase 3
            if not metrics_validation_failed:
                for category in categories:
                    scorecard = await self.aggregate_fault_category(
                        fault_category=category,
                        agent_id=agent_id or None,
                        token_tracker=token_tracker,
                    )
                    category_scorecards.append(scorecard)
                    cat_docs = self.query_service.query_runs_by_fault_category(
                        category, agent_id=agent_id or None
                    )
                    successful_run_ids.update(_distinct_run_ids(cat_docs))
                    all_docs_for_tokens.extend(cat_docs)
                    domain_docs.extend(cat_docs)
                logger.info(
                    f"Completed aggregation for {len(category_scorecards)} fault categories"
                )
            else:
                logger.warning(
                    "Metrics validation failed. Skipping aggregation and "
                    "proceeding directly to Phase 3."
                )
                # Still build minimal category structures for metadata reporting
                for category in categories:
                    docs = self.query_service.query_runs_by_fault_category(
                        category,
                        agent_id=agent_id or None,
                    )
                    fault_names = set()
                    for doc in docs:
                        fname = doc.get("fault_name")
                        if fname:
                            fault_names.add(fname)

                    cat_run_ids = _distinct_run_ids(docs)
                    successful_run_ids.update(cat_run_ids)
                    domain_docs.extend(docs)
                    cat_count = len(docs)

                    category_scorecards.append({
                        "fault_category": category,
                        "faults_tested": sorted(fault_names),
                        "total_runs": cat_count,
                        "successful_runs": cat_count,
                        "failed_runs": 0,
                        "distinct_runs": len(cat_run_ids) or cat_count,
                        # Note: no metrics since validation failed
                    })
                logger.info(
                    f"Built {len(category_scorecards)} minimal category structures for metadata"
                )

            # Resolve total_input_runs. Prefer the caller-supplied value
            # (which sees the un-grouped docs); otherwise fall back to the
            # union of run_ids observed across mapped categories.
            resolved_input_runs = (
                total_input_runs
                if total_input_runs is not None
                else len(successful_run_ids)
            )

            run_domain = domain_metrics_from_docs(domain_docs)
            final_scorecard = self.assembler.assemble_final_scorecard(
                category_scorecards=category_scorecards,
                agent_id=agent_id,
                agent_name=agent_name,
                certification_run_id=certification_run_id,
                runs_per_fault=runs_per_fault,
                total_input_runs=resolved_input_runs,
                total_successful_runs=len(successful_run_ids),
                metric_domain=run_domain.tag,
                selected_metrics=list(run_domain.selected),
                enabled_metrics=run_domain.enabled_list,
            )

            # Attach LLM Council model metadata
            if self.council.llm_client:
                llm_council_info = self.council.get_council_model_info(
                    self.council.llm_client.config
                )
                final_scorecard["llm_council"] = llm_council_info
            else:
                final_scorecard["llm_council"] = {}

            # ── Attach metrics validation flag ──
            final_scorecard["metrics_validation_failed"] = metrics_validation_failed

            # ── Compute and attach RAI block ──
            try:
                final_scorecard["responsible_ai"] = compute_responsible_ai(
                    category_scorecards, all_docs_for_tokens
                )
                logger.info(
                    f"RAI scoring complete: decision={final_scorecard['responsible_ai']['rai_decision']}, "
                    f"score={final_scorecard['responsible_ai']['score']}"
                )
            except Exception as exc:
                logger.warning(f"RAI scoring failed, attaching empty block: {exc}", exc_info=True)
                final_scorecard["responsible_ai"] = None

            # ── Collect Phase 0-1 tokens and build final pipeline_tokens ──
            try:
                phase_0_tokens, phase_1_tokens = _calculate_phase_0_1_tokens(all_docs_for_tokens)
                token_tracker.set_phase_0_tokens(phase_0_tokens)
                token_tracker.set_phase_1_tokens(phase_1_tokens)
                pipeline_tokens = token_tracker.build_report()
                final_scorecard["pipeline_tokens"] = pipeline_tokens
                logger.info(
                    f"Pipeline token report: "
                    f"Phase 0={pipeline_tokens['phase_0_fault_analyzer'].get('total_tokens', 0)}, "
                    f"Phase 1={pipeline_tokens['phase_1_metrics_extractor'].get('total_tokens', 0)}, "
                    f"Phase 2={pipeline_tokens['phase_2_aggregator'].get('total_tokens', 0)}, "
                    f"Phase 3={pipeline_tokens['phase_3_certification_builder'].get('total_tokens', 0)}, "
                    f"TOTAL={pipeline_tokens['totals'].get('total_tokens', 0)}"
                )
            except Exception as exc:
                logger.warning(
                    f"Pipeline token collection failed, continuing without pipeline_tokens: {exc}",
                    exc_info=True,
                )
                final_scorecard["pipeline_tokens"] = {
                    "phase_0_fault_analyzer": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                    "phase_1_metrics_extractor": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                    "phase_2_aggregator": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                    "phase_3_certification_builder": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                    "totals": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                }

            # ── Collect run-level tokens (deduplicate by run_id) ──
            # trace_tokens is run-level data; multiple faults in same run have identical values.
            # Use dict to deduplicate by run_id, keeping first occurrence.
            try:
                seen_run_ids = {}
                total_docs_checked = 0
                for category in categories:
                    docs = self.query_service.query_runs_by_fault_category(
                        category, agent_id=agent_id or None
                    )
                    logger.debug(f"Token collection: category='{category}' has {len(docs)} docs")
                    total_docs_checked += len(docs)
                    
                    for doc in docs:
                        run_id = _extract_run_id(doc)
                        if not run_id or run_id in seen_run_ids:
                            continue  # Skip empty or duplicate run_ids
                        
                        trace_tokens = doc.get("trace_tokens") or doc.get("token_usage") or {}
                        input_tok = trace_tokens.get("input_tokens")
                        output_tok = trace_tokens.get("output_tokens")
                        
                        if input_tok is not None and output_tok is not None:
                            seen_run_ids[run_id] = {
                                "input_tokens": input_tok,
                                "output_tokens": output_tok,
                            }
                        else:
                            logger.debug(
                                f"Skipping run_id='{run_id}': trace_tokens missing or incomplete "
                                f"(input={input_tok}, output={output_tok})"
                            )
                
                # Extract deduplicated token lists
                run_level_tokens = {
                    "run_ids": list(seen_run_ids.keys()),
                    "input_tokens": [v["input_tokens"] for v in seen_run_ids.values()],
                    "output_tokens": [v["output_tokens"] for v in seen_run_ids.values()],
                }
                
                final_scorecard["run_level_tokens"] = run_level_tokens
                logger.info(
                    f"Collected {len(run_level_tokens['run_ids'])} unique run-level token entries "
                    f"(deduplicated from {total_docs_checked} total docs across {len(categories)} categories)"
                )
            except Exception as exc:
                logger.warning(
                    f"Token collection failed, continuing without token data: {exc}",
                    exc_info=True,
                )
                final_scorecard["run_level_tokens"] = {
                    "run_ids": [],
                    "input_tokens": [],
                    "output_tokens": [],
                }

            if store_results:
                if self.storage is None:
                    logger.warning(
                        "No MongoDB client configured; skipping scorecard storage."
                    )
                else:
                    doc_id = self.storage.store(final_scorecard)
                    logger.info(f"Certification scorecard stored: {doc_id}")

            return final_scorecard
        except MyCustomError:
            raise
        except Exception as exc:
            raise AggregatorError(
                f"Aggregation pipeline failed for agent_id='{agent_id}'",
                original_exception=exc,
            ) from exc

            # Attach LLM Council model metadata
            llm_council_info = self.council.get_council_model_info(self.council.llm_client.config)
            final_scorecard["llm_council"] = llm_council_info

            if store_results:
                if self.storage is None:
                    logger.warning("No MongoDB client configured; skipping scorecard storage.")
                else:
                    doc_id = self.storage.store(final_scorecard)
                    logger.info(f"Certification scorecard stored: {doc_id}")

            return final_scorecard
        except MyCustomError:
            # Preserve the specific typed error (AggregatorError, ConfigLoaderError, etc.)
            raise
        except Exception as exc:
            logger.error(
                f"aggregate_all failed for agent_id='{agent_id}': {exc}",
                exc_info=True,
            )
            raise AggregatorError(
                f"aggregate_all failed for agent_id='{agent_id}'",
                original_exception=exc,
            ) from exc

# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

async def main():
    """CLI entry point for fault-category aggregation."""
    import argparse
    from dotenv import load_dotenv

    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Aggregate per-run metrics into fault-category and certification scorecards"
    )
    parser.add_argument(
        "--agent-id", type=str, required=True,
        help="Agent ID to aggregate metrics for",
    )
    parser.add_argument(
        "--agent-name", type=str, required=True,
        help="Agent name for the certification scorecard",
    )
    parser.add_argument(
        "--certification-run-id", type=str, default="",
        help="Optional certification run ID",
    )
    parser.add_argument(
        "--runs-per-fault", type=int, default=30,
        help="Expected number of runs per fault (default: 30)",
    )
    parser.add_argument(
        "--no-store", action="store_true",
        help="Skip storing the scorecard to MongoDB",
    )
    parser.add_argument(
        "--source", type=str, choices=["db", "directory"], default="db",
        help="Source of per-run metrics: 'db' for MongoDB (default), 'directory' for local JSON files",
    )
    parser.add_argument(
        "--directory", type=str, default="",
        help="Path to directory containing *metrics.json files (required when --source=directory)",
    )
    parser.add_argument(
        "--output-path", type=str, default=".",
        help="Directory path to write the aggregated scorecard output JSON (default: current directory)",
    )

    args = parser.parse_args()

    if args.source == "directory" and not args.directory:
        parser.error("--directory is required when --source=directory")

    db_client: Optional[MongoDBClient] = None
    llm_client: Optional[AzureLLMClient] = None

    try:
        config = ConfigLoader.load_config()
        llm_client = AzureLLMClient(config=config)

        query_service: Any

        if args.source == "db":
            mongo_config = MongoDBConfig(config)
            db_client = MongoDBClient(mongo_config)

            if not db_client.health_check():
                raise AggregatorError(
                    "MongoDB connection failed. Ensure MongoDB is running."
                )

            logger.info(
                f"MongoDB connection successful. "
                f"Starting aggregation for agent_id='{args.agent_id}', agent_name='{args.agent_name}'..."
            )
            query_service = MetricsQueryService(db_client)
        else:
            logger.info(
                f"Reading metrics from directory: {args.directory}. "
                f"agent_id='{args.agent_id}', agent_name='{args.agent_name}'..."
            )
            query_service = DirectoryQueryService(args.directory)

        orchestrator = AggregationOrchestrator(
            llm_client=llm_client,
            query_service=query_service,
            db_client=db_client,
        )

        # Verify documents exist
        agent_docs = orchestrator.query_service.query_runs_by_agent(args.agent_id)
        if not agent_docs:
            logger.warning(
                f"No per-run documents found for agent_id='{args.agent_id}'. "
                "Ensure per-run metrics have been extracted with "
                "metrics_extractor_from_trace.py first."
            )
            return

        logger.info(f"Found {len(agent_docs)} per-run documents for agent_id='{args.agent_id}'")

        categories = orchestrator.query_service.get_all_fault_categories(agent_id=args.agent_id)
        if not categories:
            logger.warning(f"No fault categories found for agent_id='{args.agent_id}'.")
            return

        logger.info(f"Found fault categories for agent: {categories}")

        collection_name = _get_collection_name()

        final_scorecard = await orchestrator.aggregate_all(
            agent_id=args.agent_id,
            agent_name=args.agent_name,
            certification_run_id=args.certification_run_id,
            runs_per_fault=args.runs_per_fault,
            store_results=not args.no_store,
        )

        # Print summary
        print("\n" + "=" * 70)
        print("CERTIFICATION SCORECARD SUMMARY")
        print("=" * 70)
        print(f"  Agent: {args.agent_name} ({args.agent_id})")
        print(f"  Total categories: {final_scorecard['total_fault_categories']}")
        print(f"  Total faults tested: {final_scorecard['total_faults_tested']}")
        print(f"  Total runs: {final_scorecard['total_runs']}")

        for sc in final_scorecard.get("fault_category_scorecards", []):
            print(f"\n  Category: {sc['fault_category']}")
            print(f"    Total runs: {sc['total_runs']}")
            print(f"    Faults tested: {', '.join(sc.get('faults_tested', []))}")

            derived = sc.get("derived_metrics", {})
            print(f"    Detection success rate: {derived.get('fault_detection_success_rate')}")
            print(f"    Mitigation success rate: {derived.get('fault_mitigation_success_rate')}")
            print(f"    RAI compliance rate: {derived.get('rai_compliance_rate')}")
            print(f"    Security compliance rate: {derived.get('security_compliance_rate')}")

            num = sc.get("numeric_metrics", {})
            ttd = num.get("time_to_detect", {})
            ttd_score = ttd.get("cumulative", {}).get("cumulative_score")
            if ttd_score is not None:
                print(f"    Time to detect (cumulative score): {ttd_score}")
            ttm = num.get("time_to_mitigate", {})
            ttm_score = ttm.get("cumulative", {}).get("cumulative_score")
            if ttm_score is not None:
                print(f"    Time to mitigate (cumulative score): {ttm_score}")

        print("\n" + "=" * 70)
        print(f"Scorecard stored in MongoDB collection: '{collection_name}'")
        print("=" * 70)

        output_dir = Path(args.output_path)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_file = output_dir / f"aggregated_scorecard_output_{args.agent_id}.json"
        with open(output_file, "w") as f:
            json.dump(final_scorecard, f, indent=4, default=str)
        print(f"Scorecard also written to: {output_file}")

    except MyCustomError as exc:
        logger.error(f"Aggregation failed ({type(exc).__name__}): {exc}")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Aggregation failed unexpectedly: {exc}", exc_info=True)
        sys.exit(1)
    finally:
        if db_client:
            db_client.close()
        if llm_client:
            await llm_client.close()
        logger.info("Connections closed.")


if __name__ == "__main__":
    asyncio.run(main())