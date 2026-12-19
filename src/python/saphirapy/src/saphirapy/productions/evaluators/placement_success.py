"""Placement Success: whether a WarehouseLogistics1 run ends with the object placed.

WarehouseLogistics1 (brom_drake 1.2.6 and later) runs a pick-and-place script: grasp the object in
the tote, carry it to the shelf rack and release it in the placement region. brom_drake judges the
result itself: ``evaluate_placement()`` sets ``placement_success`` to True when the script reached
``kDone`` and the object is at rest inside the placement region. Saphira reports that judgment
rather than its own, so a script and its Saphira report never disagree.

A run only has a result once the script has ended (``is_finished()``): it failed (``kFailed``,
when a state timed out or the object left the gripper during the carry), or it reached ``kDone``
and the object came to rest. A script that stops the simulator earlier gets a warning instead.
"""

from __future__ import annotations

from dataclasses import dataclass

from saphirapy.productions.evaluators.base import OutcomeEvaluator


@dataclass(frozen=True)
class PlacementOutcome:
    placed: bool

    def as_metrics(self) -> dict[str, float]:
        return {"Placement Success": 1.0 if self.placed else 0.0}


class PlacementSuccessEvaluator(OutcomeEvaluator):
    """Placement metrics for a finished WarehouseLogistics1 run, read from its final state."""

    MEASURE = "Placement Success"
    KIND = "placement"
    METRIC_DEFINITIONS = {
        # 0 or 1: 1 when the script reached kDone with the object at rest in the placement region.
        "Placement Success": {"better": "higher"},
    }

    def measure(self) -> tuple[dict[str, float], list[str]]:
        metrics, warnings = super().measure()
        failed = getattr(self.production, "failed_state", None)
        if failed is not None:
            # Say where a failed run stopped, which Placement Success alone does not.
            warnings.append(f"the pick-and-place script failed in {failed.name}")
        return metrics, warnings

    def unfinished_reason(self) -> str | None:
        """Why the final state can't be judged, or None when the pick-and-place script ended."""
        context = self.production.diagram_context
        if context is None:
            return "the production was never built, so Placement Success was not measured"
        if not self.production.is_finished(context):
            state = self.production.script_state(context)
            return (
                f"the simulation stopped at {float(context.get_time()):.3g} s with the "
                f"pick-and-place script in {state.name}, so Placement Success was not measured; "
                "call production.add_termination_monitor(simulator), then advance the Simulator "
                "to production.time_limit"
            )
        return None

    def outcome(self) -> PlacementOutcome:
        production = self.production
        placed = production.placement_success
        if placed is None:
            # The script did not call evaluate_placement() itself.
            placed = production.evaluate_placement(production.diagram_context)
        return PlacementOutcome(placed=bool(placed))
