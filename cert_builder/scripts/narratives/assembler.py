"""
Narrative Assembler — runs all 6 LLM calls, merges into one dict.

Calls 1-5 run concurrently via asyncio.to_thread + gather.
Call 6 runs after Call 5 completes (depends on limitations output).

Output keys: scope_narrative, key_findings, qualitative_findings,
             fault_category_analysis, limitations_enriched,
             recommendations_enriched, fallbacks_used, errors
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from cert_builder.scripts.narratives.scope_narrative_builder import build_scope_narrative
from cert_builder.scripts.narratives.key_findings_builder import build_key_findings
from cert_builder.scripts.narratives.qualitative_builder import build_qualitative_findings
from cert_builder.scripts.narratives.fault_analysis_builder import build_fault_analysis
from cert_builder.scripts.narratives.limitation_builder import build_limitations
from cert_builder.scripts.narratives.recommendation_builder import build_recommendations
from cert_builder.scripts.narratives.fairness_builder import build_fairness_score
from cert_builder.scripts.narratives.llm_client import (
    build_domain_scope_note,
    reset_domain_scope_note,
    set_domain_scope_note,
)


async def _safe_call(phase_id: str, fn, *args) -> tuple[str, dict | None, dict | None]:
    """Run a sync builder in a thread, capturing errors."""
    try:
        output = await asyncio.to_thread(fn, *args)
        return phase_id, output, None
    except Exception as exc:
        print(f"[narrative-assembler] {phase_id} failed: {exc}")
        return phase_id, None, {"phase": phase_id, "error": str(exc)}


class NarrativeAssembler:
    """Assembles all Phase 3 LLM narrative outputs into one dict.

    Args:
        phase1_path: path to phase1 parsed context JSON.
        phase2_path: path to phase2 computed content JSON.
    """

    def __init__(self, phase1_path, phase2_path):
        self.phase1_path = Path(phase1_path)
        self.phase2_path = Path(phase2_path)

    async def assemble(self):
        """Run all 6 LLM calls and merge into a single dict.

        Returns:
            Combined dict with narrative outputs + metadata + phase_3_tokens.
        """
        t0 = time.time()

        phase1 = json.loads(self.phase1_path.read_text(encoding="utf-8"))
        phase2 = json.loads(self.phase2_path.read_text(encoding="utf-8"))

        results = {}
        errors = []
        phase_3_tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

        # Domains without the `timing` metric group get a scope note prepended to
        # every Phase 3 LLM system prompt (no-op for domains with all metrics).
        _scope_token = set_domain_scope_note(build_domain_scope_note(phase1.get("meta") or {}))
        try:
            return await self._run_narratives(phase1, phase2, t0, results, errors, phase_3_tokens)
        finally:
            reset_domain_scope_note(_scope_token)

    async def _run_narratives(self, phase1, phase2, t0, results, errors, phase_3_tokens):
        # Concurrent: Calls 1-6
        outcomes = await asyncio.gather(
            _safe_call("scope_narrative", build_scope_narrative, phase1),
            _safe_call("key_findings", build_key_findings, phase1, phase2),
            _safe_call("qualitative", build_qualitative_findings, phase1, phase2),
            _safe_call("fault_analysis", build_fault_analysis, phase1, phase2),
            _safe_call("limitations", build_limitations, phase1, phase2),
            _safe_call("fairness_score", build_fairness_score, phase1, phase2),
        )

        for phase_id, output, error in outcomes:
            if error:
                errors.append(error)
            elif output:
                results[phase_id] = output
                # Extract tokens from each narrative
                self._accumulate_tokens_from_output(output, phase_3_tokens)
                print(f"[narrative-assembler] After {phase_id}: {phase_3_tokens}")

        # Sequential: Call 6 (depends on limitations output)
        result_limitations = results.get("limitations", {})
        limitations_enriched = result_limitations.get("limitations_enriched", {})

        phase_id, output, error = await _safe_call(
            "recommendations", build_recommendations, phase1, phase2, limitations_enriched
        )
        if error:
            errors.append(error)
        elif output:
            results["recommendations"] = output
            # Extract tokens from recommendations
            self._accumulate_tokens_from_output(output, phase_3_tokens)
            print(f"[narrative-assembler] After recommendations: {phase_3_tokens}")

        # Merge
        merged = {}
        for phase_id, output in results.items():
            merged.update(output)

        # Detect fallback usage
        fallbacks_used = any(
            v.get("source") == "fallback"
            for v in merged.values()
            if isinstance(v, dict) and "source" in v
        )

        merged["fallbacks_used"] = fallbacks_used
        merged["errors"] = errors
        merged["phase_3_tokens"] = phase_3_tokens

        elapsed = time.time() - t0
        print(f"[narrative-assembler] Done in {elapsed:.1f}s")
        print(f"[narrative-assembler] Phase 3 tokens: {phase_3_tokens}")
        return merged

    @staticmethod
    def _accumulate_tokens_from_output(output: dict, phase_3_tokens: dict) -> None:
        """Extract token counts from each narrative object and accumulate totals.
        
        Each output dict has structure: {"narrative_key": {"text": ..., "tokens_used": ..., "input_tokens": ..., "output_tokens": ...}}
        """
        for key, value in output.items():
            if isinstance(value, dict):
                # Try to get separate input/output tokens first
                input_tok = value.get("input_tokens")
                output_tok = value.get("output_tokens")
                if isinstance(input_tok, int) and isinstance(output_tok, int):
                    phase_3_tokens["input_tokens"] += input_tok
                    phase_3_tokens["output_tokens"] += output_tok
                    phase_3_tokens["total_tokens"] += input_tok + output_tok
                else:
                    # Fall back to total_tokens if separate breakdown not available
                    tokens_used = value.get("tokens_used", 0)
                    if isinstance(tokens_used, int):
                        phase_3_tokens["total_tokens"] += tokens_used
