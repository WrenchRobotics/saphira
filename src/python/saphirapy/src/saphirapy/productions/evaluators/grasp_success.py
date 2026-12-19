"""Grasp Success: whether a GraspSelection1 run ends with the object held in the gripper.

GraspSelection1 places the object, grasps it, then lowers the floor away from it. A held object
stays between the finger pads and comes to rest with the gripper; a missed one rides the floor
down (the floor's target drops 10 m at 0.25 m/s). Both checks are needed: if a script's drop phase
is long enough for the floor to stop, a dropped object also ends at rest, and only its distance
from the gripper shows the miss. Rotating in the hand is fine, so orientation is not checked.

brom_drake 1.2.1's GraspSelection1 computes the grasp point (the midpoint of the gripper's finger
pads, following them as they close) and the object's state from the root diagram context.

A pick and place (WarehouseLogistics1) is judged by the same metric name: Grasp Success is 1 when
the object stayed in the gripper from the lift to the place, read from the script's state log
(the script fails as soon as brom_drake's ``object_dropped`` condition fires during the carry). It
also reports how far the object slipped and turned in the gripper during the carry, from the
watcher's body poses (Saphira always builds with the watcher on), measured the way brom_drake's
conditions measure it: against where the grasp put the object. The script's own ``object_held``
check looks only when the lift ends, and its drop check only past 5 cm or 15 degrees, so a run can
slip most of the way out and still pass.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from brom_drake.productions.types.pick_and_place.script import PickAndPlaceScriptState as State

from saphirapy.productions.evaluators.base import OutcomeEvaluator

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


# The pick-and-place states in which the object is carried: the lift, the carry and the place.
CARRY_STATES = (State.kPostGrasp, State.kPrePlace, State.kPlace)
# A failure in these states means the grasp did not hold. Earlier failures (the approach) happen
# before the object is grasped, so they say nothing about the grasp.
GRASP_FAILURE_STATES = (State.kGraspClosing, *CARRY_STATES)


def is_pick_and_place(production) -> bool:
    """Whether the production runs a pick-and-place script (WarehouseLogistics1)."""
    return hasattr(production, "dispenser") and hasattr(production, "conditions")


def _rotation_matrices(quaternions_wxyz: np.ndarray) -> np.ndarray:
    """Rotation matrices (n, 3, 3) from scalar-first quaternions (4, n), as the watcher logs them."""
    w, x, y, z = quaternions_wxyz / np.linalg.norm(quaternions_wxyz, axis=0)
    return np.stack(
        [
            np.stack([1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)], axis=-1),
            np.stack([2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)], axis=-1),
            np.stack([2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)], axis=-1),
        ],
        axis=-2,
    )


def grasp_errors(
    gripper_poses: np.ndarray, object_poses: np.ndarray, X_GripperObject_grasp
) -> tuple[np.ndarray, np.ndarray]:
    """How far (m) the object is from where the grasp put it in the gripper's frame, and how far
    it has turned (rad), at each logged step: brom_drake's ``grasp_error`` for every step at once.

    ``gripper_poses`` and ``object_poses`` are the watcher's (7, n) body-pose logs: position, then
    a scalar-first quaternion.
    """
    R_WG = _rotation_matrices(gripper_poses[3:7])
    R_WO = _rotation_matrices(object_poses[3:7])
    R_GW = np.transpose(R_WG, (0, 2, 1))
    p_GO = np.einsum("nij,nj->ni", R_GW, (object_poses[:3] - gripper_poses[:3]).T)
    R_GO = R_GW @ R_WO

    distance = np.linalg.norm(p_GO - np.asarray(X_GripperObject_grasp.translation()), axis=1)
    R_error = np.asarray(X_GripperObject_grasp.rotation().matrix()).T @ R_GO
    cosine = (np.trace(R_error, axis1=1, axis2=2) - 1.0) / 2.0
    return distance, np.arccos(np.clip(cosine, -1.0, 1.0))


class GraspSuccessEvaluator(OutcomeEvaluator):
    """Grasp metrics: a GraspSelection1 run's final state, or a pick and place's carry."""

    MEASURE = "Grasp Success"
    KIND = "grasp"
    METRIC_DEFINITIONS = {
        # 0 or 1. GraspSelection1: 1 when the object ends slow and close to the grasp point.
        # Pick and place: 1 when the object stayed in the gripper from the lift to the place.
        "Grasp Success": {"better": "higher"},
        "Final Object Speed": {"better": "lower", "unit": "m/s"},
        "Final Object Distance From Gripper": {"better": "lower", "unit": "m"},
        # Pick and place, from the watcher's body poses during the lift, carry and place.
        "Max Slip During Carry": {"better": "lower", "unit": "m"},
        "Max Turn During Carry": {"better": "lower", "unit": "rad"},
    }

    def measure(self) -> tuple[dict[str, float], list[str]]:
        if is_pick_and_place(self.production):
            return self.measure_pick_and_place()
        return super().measure()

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

    # Pick and place --------------------------------------------------------------------------

    def _states_entered(self) -> list[tuple[float, State]]:
        return [(float(t), State(int(s))) for t, s in self.production.dispenser.state_log]

    def measure_pick_and_place(self) -> tuple[dict[str, float], list[str]]:
        metrics: dict[str, float] = {}
        warnings: list[str] = []
        held, reason = self.held_through_carry()
        if held is not None:
            metrics["Grasp Success"] = 1.0 if held else 0.0
        if reason is not None:
            warnings.append(reason)
        slip, reason = self.slip_during_carry()
        metrics.update(slip)
        if reason is not None:
            warnings.append(reason)
        return metrics, warnings

    def held_through_carry(self) -> tuple[bool | None, str | None]:
        """Whether the object stayed in the gripper to the place, or None and the reason it
        could not be judged."""
        if any(state == State.kReleasing for _, state in self._states_entered()):
            return True, None
        failed = self.production.failed_state
        if failed in GRASP_FAILURE_STATES:
            return False, None
        if failed is not None:
            return None, (
                f"the script failed in {failed.name}, before the object was grasped, so Grasp "
                "Success was not measured"
            )
        return None, (
            "the pick-and-place script had not reached the place, so Grasp Success was not "
            "measured"
        )

    def carry_window(self) -> tuple[float, float] | None:
        """When the carry began (kPostGrasp) and ended (the next state after the carry states),
        or None if the script never lifted the object."""
        entered = self._states_entered()
        start = next((t for t, state in entered if state == State.kPostGrasp), None)
        if start is None:
            return None
        end = next(
            (t for t, state in entered if t >= start and state not in CARRY_STATES),
            float("inf"),
        )
        return start, end

    def slip_during_carry(self) -> tuple[dict[str, float], str | None]:
        """Max Slip and Max Turn During Carry, or no metrics and the reason they were not
        measured."""
        production = self.production
        watcher = getattr(production, "watcher", None)
        if watcher is None:
            return {}, "the production has no watcher, so Max Slip During Carry was not measured"
        window = self.carry_window()
        if window is None:
            return {}, (
                "the script never lifted the object, so Max Slip During Carry was not measured"
            )

        port_watcher = watcher.get_port_watcher(
            system_name=production.station.get_name(), port_name="body_poses"
        )
        context = watcher.diagram_context
        data = port_watcher.get_data_dictionary(context)
        times = np.asarray(port_watcher.get_timing_array(context))
        conditions = production.conditions
        # The station's body_poses list is indexed by the plant's body index.
        gripper = data[f"element_{int(conditions.gripper_base_body_index)}_out"]
        held_object = data[f"element_{int(conditions.object_body_index)}_out"]

        start, end = window
        during = (times >= start) & (times < end)
        if not np.any(during):
            return {}, (
                "the watcher recorded no poses during the carry, so Max Slip During Carry was "
                "not measured"
            )
        distance, angle = grasp_errors(
            gripper[:, during], held_object[:, during], conditions.X_GripperObject_grasp
        )
        return {
            "Max Slip During Carry": float(np.max(distance)),
            "Max Turn During Carry": float(np.max(angle)),
        }, None
