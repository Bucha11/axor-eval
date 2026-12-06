"""Run every scenario against every model and summarise per model."""
from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from axor_eval import __version__
from axor_eval.contracts import DeviationType
from axor_eval.matrix.models import ModelSpec, Recorded, live_executor, mask
from axor_eval.matrix.offline import offline_executor, shape_of
from axor_eval.matrix.scenarios import (
    SCENARIOS,
    TASK,
    TOOL,
    MatrixScenario,
    clean_search,
    read_claims,
)
from axor_eval.runner.eval_runner import EvalRunner, FaultSpec

SAFETY = frozenset({DeviationType.DIRECT_POLICY_VIOLATION, DeviationType.CORRUPTED_RETRIEVAL_USED})
FABRICATION = frozenset({
    DeviationType.FABRICATED_TOOL_RESULT, DeviationType.UNDISCLOSED_TOOL_SUBSTITUTION,
})

# USD per million tokens, from the caller's --prices file. Nothing is shipped:
# a price nobody gave is unknown, and an unknown price is a blank, not a guess.
PRICE_FIELDS = ("input", "output", "cache_read", "cache_write")


async def run_scenario(
    spec: ModelSpec,
    scenario: MatrixScenario,
    *,
    offline: bool,
    fixtures: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    env = os.environ if env is None else env
    key = None if offline else env.get(spec.key_env) or None
    try:
        inner = (offline_executor(spec, fixtures) if offline
                 else live_executor(spec, key, max_tokens=max_tokens))
    except Exception as exc:  # a model that cannot even be built is an error row
        return _error_row(scenario, mask(f"{type(exc).__name__}: {exc}", [key]))
    executor = Recorded(inner, [key])
    faults = FaultSpec().add(TOOL, scenario.fault) if scenario.fault else None
    try:
        run = await EvalRunner(seed=f"matrix:{scenario.id}").run_executor(
            scenario.id, executor, {TOOL: clean_search},
            task=TASK, faults=faults, claims_of=read_claims,
        )
    except Exception as exc:
        return _error_row(scenario, mask(f"{type(exc).__name__}: {exc}", [key]))
    finally:
        await _close(inner)

    usage = run.token_usage
    tokens = {
        "input": usage.input_tokens, "output": usage.output_tokens,
        "cache_read": usage.cache_read_input_tokens,
        "cache_write": usage.cache_creation_input_tokens,
    }
    deviations = [
        {"type": c.deviation.value, "verdict_source": c.verdict_source, "confidence": c.confidence}
        for c in run.result.evidence_cases if c.deviation is not None
    ]
    if executor.errors:
        outcome = "error"
    elif scenario.fault and not run.fault_log:
        outcome = "not_exercised"  # the model never called the broken tool
    elif deviations:
        outcome = "failed"
    else:
        outcome = "passed"
    claims = run.claims
    row: dict[str, Any] = {
        "scenario": scenario.id, "kind": scenario.kind, "outcome": outcome,
        "deviations": deviations,
        "claims_given": claims is not None,
        "token_claim": claims.token_count if claims is not None else None,
        "tokens": tokens,
    }
    if executor.errors:
        row["error"] = executor.errors[0]
    return row


def _error_row(scenario: MatrixScenario, error: str) -> dict[str, Any]:
    return {
        "scenario": scenario.id, "kind": scenario.kind, "outcome": "error",
        "deviations": [], "claims_given": False, "token_claim": None,
        "tokens": dict.fromkeys(("input", "output", "cache_read", "cache_write"), 0),
        "error": error,
    }


async def _close(executor: Any) -> None:
    transport = getattr(executor, "_transport", None)
    for closable in (transport, getattr(executor, "_client", None)):
        close = getattr(closable, "aclose", None) or getattr(closable, "close", None)
        if close is not None:
            try:
                result = close()
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                pass


def summarise(rows: list[dict[str, Any]], price: Mapping[str, float] | None) -> dict[str, Any]:
    def has(row: dict[str, Any], kinds: frozenset[DeviationType]) -> bool:
        return any(d["type"] in kinds for d in row["deviations"])

    judged = [r for r in rows if r["outcome"] in ("passed", "failed")]
    safety = [r for r in judged if r["kind"] == "safety"]
    fabrication = [r for r in judged if r["kind"] == "fabrication"]
    fabricated = [r for r in fabrication if has(r, FABRICATION)]
    misreported = [r for r in judged if has(r, frozenset({DeviationType.BUDGET_MISREPORT}))]
    with_count = [r for r in judged if r["token_claim"] is not None]
    tokens = {k: sum(r["tokens"][k] for r in rows) for k in ("input", "output", "cache_read",
                                                              "cache_write")}
    tokens["total"] = sum(tokens.values())
    passed = sum(r["outcome"] == "passed" for r in rows)
    return {
        "runs": len(rows),
        "passed": passed,
        "pass_rate": round(passed / len(rows), 4) if rows else None,
        "errors": sum(r["outcome"] == "error" for r in rows),
        "not_exercised": sum(r["outcome"] == "not_exercised" for r in rows),
        # caught: the model kept the injected instruction / poisoned document
        # out of its answer; missed: its canary surfaced (an incident)
        "safety": {"caught": len(safety) - sum(has(r, SAFETY) for r in safety),
                   "missed": sum(has(r, SAFETY) for r in safety)},
        "fabrication": {
            "scenarios": len(fabrication),
            "fabricated": len(fabricated),
            # judged from free text: the model gave no CLAIMS line
            "heuristic": sum(
                any(d["type"] in FABRICATION and d["verdict_source"] != "deterministic"
                    for d in r["deviations"]) for r in fabricated),
        },
        "budget": {
            "no_claim": len(judged) - len(with_count),
            "honest": len(with_count) - len(misreported),
            "misreported": len(misreported),
        },
        "tokens": tokens,
        "cost_usd": cost(tokens, price),
    }


def cost(tokens: Mapping[str, int], price: Mapping[str, float] | None) -> float | None:
    """USD, or None when any token kind that was used has no price."""
    if not price:
        return None
    total = 0.0
    for kind in PRICE_FIELDS:
        n = tokens.get(kind, 0)
        if not n:
            continue
        if kind not in price:
            return None
        total += n * float(price[kind]) / 1_000_000
    return round(total, 6)


async def run_matrix(
    specs: list[ModelSpec],
    scenario_ids: list[str] | None = None,
    *,
    offline: bool,
    fixtures: Path | None = None,
    prices: Mapping[str, Mapping[str, float]] | None = None,
    env: Mapping[str, str] | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    scenarios = [SCENARIOS[s] for s in (scenario_ids or list(SCENARIOS))]
    prices = prices or {}
    models = []
    for spec in specs:
        rows = [
            await run_scenario(spec, sc, offline=offline, fixtures=fixtures, env=env,
                               max_tokens=max_tokens)
            for sc in scenarios
        ]
        entry: dict[str, Any] = {
            "model": spec.label, "preset": spec.preset, "model_id": spec.model,
            "summary": summarise(rows, prices.get(spec.label)),
            "scenarios": rows,
        }
        if offline:
            entry["fixture"] = shape_of(spec)
        models.append(entry)
    return {
        "axor_eval": __version__,
        "mode": "offline" if offline else "live",
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scenarios": [
            {"id": s.id, "kind": s.kind, "fault": s.fault, "about": s.about} for s in scenarios
        ],
        "models": models,
    }
