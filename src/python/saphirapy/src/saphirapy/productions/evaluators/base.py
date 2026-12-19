"""What every built-in evaluator offers, so the registry can place any of them on any production.

An evaluator measures one aspect of a finished run (an outcome, the motion, the grasp) and is not
tied to one production class: ``registry.py`` says which production types each one runs on, and
an evaluator that serves several types reads what they have in common.
"""

from __future__ import annotations


class Evaluator:
    """A built-in evaluator: give it the production a case ran, and ``measure()`` it."""

    # What the evaluator measures, and the kind of metrics it reports, for warnings such as
    # "measuring Grasp Success failed (...), so the case reports no grasp metrics".
    MEASURE = "metrics"
    KIND = "built-in"
    # How to compare each metric it can report, in the form of a script's SAPHIRA_METRICS.
    METRIC_DEFINITIONS: dict[str, dict] = {}
    # When True, an exception in measure() becomes a warning and the case keeps its result.
    ERRORS_ARE_WARNINGS = True

    def __init__(self, production):
        self.production = production

    def measure(self) -> tuple[dict[str, float], list[str]]:
        """The metrics this run has, and warnings about the ones it could not measure."""
        raise NotImplementedError


class OutcomeEvaluator(Evaluator):
    """An evaluator that judges a run by its final state, once the run has ended."""

    def unfinished_reason(self) -> str | None:
        """Why the final state can't be judged yet, or None when the run ended."""
        raise NotImplementedError

    def outcome(self):
        """The outcome, with ``as_metrics()``."""
        raise NotImplementedError

    def measure(self) -> tuple[dict[str, float], list[str]]:
        reason = self.unfinished_reason()
        if reason is not None:
            return {}, [reason]
        return self.outcome().as_metrics(), []
