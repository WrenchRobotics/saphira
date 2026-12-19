"""Planned motion: the metrics of the paths a production planned before it simulated.

Productions that plan every motion up front keep the plan (WarehouseLogistics1's ``motion_plan``,
brom_drake 1.2.6 and later): each moving state's joint-space waypoints, how long planning took, the
smallest clearance from the scene along each long move, and how far a held object tilts during the
carry. These metrics are read from that plan, so they are reported even when the simulation stops
early. Lengths use ``path_lengths``, as the kinematic motion-planning evaluator does, so "Joint
Space Length of Plan" and "Cartesian Space Length of Plan" compare across productions.
"""

from __future__ import annotations

import numpy as np
from brom_drake.productions.types.pick_and_place.script import PickAndPlaceScriptState as State

from saphirapy.productions.evaluators.base import Evaluator
from saphirapy.productions.evaluators.path_lengths import (
    cartesian_space_length,
    densify,
    joint_space_length,
)

# The long moves, which the planning algorithms plan; the other moves are short straight lines.
LONG_MOVES = {"Approach": State.kPreGrasp, "Carry": State.kPrePlace}


class PlannedMotionEvaluator(Evaluator):
    """Metrics of a production's kept motion plan."""

    MEASURE = "the planned motions"
    KIND = "motion"
    METRIC_DEFINITIONS = {
        "Planning Time": {"better": "lower", "unit": "s"},
        "Joint Space Length of Plan": {"better": "lower", "unit": "rad"},
        "Joint Space Length of Approach": {"better": "lower", "unit": "rad"},
        "Joint Space Length of Carry": {"better": "lower", "unit": "rad"},
        # Of the gripper's base, following each joint-space segment.
        "Cartesian Space Length of Plan": {"better": "lower", "unit": "m"},
        # The smallest of the long moves' clearances. brom_drake caps it at 5 cm.
        "Minimum Path Clearance": {"better": "higher", "unit": "m"},
        "Carry Tilt": {"better": "lower", "unit": "rad"},
    }

    def measure(self) -> tuple[dict[str, float], list[str]]:
        plan = getattr(self.production, "motion_plan", None)
        if plan is None:
            return {}, [
                "the production planned no motions (easy_cast_and_build() did not finish), so "
                "the planned-motion metrics were not measured"
            ]

        paths = [np.asarray(path, dtype=float) for path in plan.paths.values()]
        metrics = {
            "Planning Time": float(plan.planning_time),
            "Joint Space Length of Plan": sum(joint_space_length(path) for path in paths),
            "Carry Tilt": float(plan.carry_tilt),
        }
        for name, state in LONG_MOVES.items():
            if state in plan.paths:
                metrics[f"Joint Space Length of {name}"] = joint_space_length(plan.paths[state])
        if plan.path_clearance:
            metrics["Minimum Path Clearance"] = float(min(plan.path_clearance.values()))
        metrics["Cartesian Space Length of Plan"] = sum(
            cartesian_space_length(densify(path), self._gripper_position) for path in paths
        )
        return metrics, []

    def _gripper_position(self, configuration: np.ndarray) -> np.ndarray:
        return np.asarray(self.production.gripper_pose(configuration).translation())
