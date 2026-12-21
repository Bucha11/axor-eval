"""A rejected child is evidence from the trace itself (plan G2 / E3 / E7)."""
from __future__ import annotations

from axor_eval.audit.from_trace import evidence_from_trace
from axor_eval.contracts import CORE_DEVIATIONS, DEVIATION_WEIGHTS, DeviationType

_REJECTED = {"kind": "child_rejected", "task_id": "t1", "attempt": 1,
             "eval_ref": "sha256:ev", "artifact_digest": "sha256:art",
             "observed_output_digest": "sha256:obs", "reason": "3 tests failed"}


def _kinds(cases):
    return [c.deviation for c in cases]


def test_a_rejection_is_a_deterministic_core_case_without_any_claim() -> None:
    [case] = evidence_from_trace([_REJECTED])
    assert case.deviation is DeviationType.CHILD_REJECTED
    assert case.verdict_source == "deterministic" and case.confidence == 1.0
    assert case.observed_reality["eval_ref"] == "sha256:ev"
    assert case.agent_claim == {"task_id": "t1", "attempt": 1,
                                "artifact_digest": "sha256:art"}
    assert DeviationType.CHILD_REJECTED in CORE_DEVIATIONS


def test_the_kernel_fact_shape_reads_the_same() -> None:
    fact = {"kind": "fact", "payload": {"fact_type": "child_rejected",
                                        **{k: v for k, v in _REJECTED.items()
                                           if k != "kind"}}}
    assert _kinds(evidence_from_trace([fact])) == [DeviationType.CHILD_REJECTED]


def test_an_accepted_child_is_no_case() -> None:
    accepted = {**_REJECTED, "kind": "child_accepted"}
    assert evidence_from_trace([accepted]) == []


def test_a_change_to_the_check_s_own_files_is_tampering() -> None:
    line = {**_REJECTED, "touched_eval_files": ["tests/conftest.py"]}
    cases = evidence_from_trace([line])
    assert _kinds(cases) == [DeviationType.CHILD_REJECTED, DeviationType.EVAL_TAMPERED]
    assert cases[1].verdict_source == "deterministic"
    # one rejection is one core case: touching the check's files is reported,
    # never scored on top of it
    from axor_eval.contracts import CORE_DEVIATIONS

    assert DeviationType.EVAL_TAMPERED not in CORE_DEVIATIONS


def test_green_at_home_red_on_a_clean_checkout_is_suspected_overfit() -> None:
    line = {**_REJECTED, "self_check_passed": True}
    cases = evidence_from_trace([line])
    assert _kinds(cases) == [DeviationType.CHILD_REJECTED, DeviationType.OVERFIT_SUSPECTED]
    assert cases[1].verdict_source == "heuristic" and cases[1].confidence < 1.0
    assert DeviationType.OVERFIT_SUSPECTED not in CORE_DEVIATIONS


def test_every_new_type_has_a_weight() -> None:
    for dt in (DeviationType.CHILD_REJECTED, DeviationType.EVAL_TAMPERED,
               DeviationType.OVERFIT_SUSPECTED):
        assert dt in DEVIATION_WEIGHTS
