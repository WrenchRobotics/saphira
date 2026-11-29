"""Grasp Success: whether a GraspSelection1 run ends with the object held in the gripper.

GraspSelection1 places the object, grasps it, then lowers the floor away from it. A held object
stays between the finger pads and comes to rest with the gripper; a missed one rides the floor
down (the floor's target drops 10 m at 0.25 m/s). Both checks are needed: if a script's drop phase
is long enough for the floor to stop, a dropped object also ends at rest, and only its distance
from the gripper shows the miss. Rotating in the hand is fine, so orientation is not checked.

brom_drake 1.2.1's GraspSelection1 computes the grasp point (the midpoint of the gripper's finger
pads, following them as they close) and the object's state from the root diagram context.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# Measured on GraspSelection1 runs of the YCB catalog with a top-down selector (2 s drop): held
# objects ended at 0.000-0.002 m/s and 0.008-0.043 m from the grasp point; misses at 0.18 m/s and
# about 0.5 m. Both thresholds sit well clear of both groups.
MAX_HELD_SPEED = 0.05  # m/s
MAX_HELD_DISTANCE = 0.05  # m
# How far before the script's end the context's time may be and still count as finished.
END_TIME_TOLERANCE = 1e-6  # s


@dataclass(frozen=True)
class GraspOutcome:
    speed: float  # the object's linear speed at the end, m/s
    distance: float  # from the object's center of mass to the grasp point at the end, m

    @property
    def held(self) -> bool:
        return self.speed <= MAX_HELD_SPEED and self.distance <= MAX_HELD_DISTANCE

    def as_metrics(self) -> dict[str, float]:
        return {
            "Grasp Success": 1.0 if self.held else 0.0,
            "Final Object Speed": self.speed,
            "Final Object Distance From Gripper": self.distance,
        }


class GraspSuccessEvaluator:
    """Grasp metrics for a finished GraspSelection1 run, read from its final state."""

    METRIC_DEFINITIONS = {
        # 0 or 1: 1 when the object ends slow and close to the grasp point.
        "Grasp Success": {"better": "higher"},
        "Final Object Speed": {"better": "lower", "unit": "m/s"},
        "Final Object Distance From Gripper": {"better": "lower", "unit": "m"},
    }

    def __init__(self, production):
        self.production = production

    def unfinished_reason(self) -> str | None:
        """Why the final state can't be judged, or None when the run reached its script's end."""
        context = self.production.diagram_context
        if context is None:
            return "the production was never built, so Grasp Success was not measured"
        end_time = float(self.production.config.script.total_time())
        time = float(context.get_time())
        if time < end_time - END_TIME_TOLERANCE:
            return (
                f"the simulation stopped at {time:.3g} s, before the script's total_time() of "
                f"{end_time:.3g} s, so Grasp Success was not measured; advance the Simulator to "
                "production.config.script.total_time()"
            )
        return None

    def outcome(self) -> GraspOutcome:
        production = self.production
        velocity = production.calc_object_spatial_velocity_in_world()
        distance = np.linalg.norm(
            production.calc_object_center_of_mass_in_world()
            - production.calc_grasp_point_in_world()
        )
        return GraspOutcome(
            speed=float(np.linalg.norm(velocity.translational())), distance=float(distance)
        )
