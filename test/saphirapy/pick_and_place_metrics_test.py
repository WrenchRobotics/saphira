"""The evaluator registry, and the evaluators it places on pick and places (WarehouseLogistics1).

WarehouseLogistics1 gets three evaluators: Placement Success (placement_success_test.py), Grasp
Success, which also judges GraspSelection1 runs, and Planned Motion, whose lengths share their
code with the kinematic motion-planning evaluator. These unit tests use stand-ins; the end-to-end
run of the starter is in placement_success_test.py.
"""

import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
import brom_drake.productions.all as brom_all
from brom_drake.productions.types.pick_and_place.script import PickAndPlaceScriptState as State
from pydrake.math import RigidTransform, RollPitchYaw
from pydrake.common.eigen_geometry import Quaternion

from saphirapy import restage_and_run_production as restage_module
from saphirapy.productions.evaluators import registry
from saphirapy.productions.evaluators.grasp_success import GraspSuccessEvaluator, grasp_errors
from saphirapy.productions.evaluators.offline_kinematic_motion_planning import (
    OfflineKinematicMotionPlanningEvaluator,
)
from saphirapy.productions.evaluators.path_lengths import (
    cartesian_space_length,
    densify,
    joint_space_length,
)
from saphirapy.productions.evaluators.placement_success import PlacementSuccessEvaluator
from saphirapy.productions.evaluators.planned_motion import PlannedMotionEvaluator

# A full run of the WarehouseLogistics1 starter: (time entered, state)
FULL_RUN = [
    (0.0, 0), (0.52, 1), (5.73, 2), (6.73, 3), (7.83, 4), (9.27, 5),
    (17.06, 6), (17.6, 7), (18.7, 8), (19.21, 9),
]


def pose_columns(transforms) -> np.ndarray:
    """Body poses as the watcher logs them: (7, n), position then a scalar-first quaternion."""
    columns = []
    for X in transforms:
        q = X.rotation().ToQuaternion()
        columns.append([*X.translation(), q.w(), q.x(), q.y(), q.z()])
    return np.array(columns).T


def pick_and_place(state_log=FULL_RUN, failed_state=None, watcher=None):
    """A stand-in WarehouseLogistics1 after a run."""
    production = mock.Mock(spec=brom_all.WarehouseLogistics1)
    production.dispenser = SimpleNamespace(state_log=state_log)
    production.failed_state = failed_state
    production.watcher = watcher
    production.station = mock.Mock()
    production.station.get_name.return_value = "UR10e_Station"
    production.conditions = SimpleNamespace(
        gripper_base_body_index=13,
        object_body_index=27,
        X_GripperObject_grasp=RigidTransform([0.0, 0.0, 0.15]),
    )
    return production


def watcher_with(times, gripper_poses, object_poses):
    port_watcher = mock.Mock()
    port_watcher.get_data_dictionary.return_value = {
        "element_13_out": gripper_poses,
        "element_27_out": object_poses,
    }
    port_watcher.get_timing_array.return_value = np.asarray(times)
    watcher = mock.Mock()
    watcher.get_port_watcher.return_value = port_watcher
    return watcher


class RegistryTest(unittest.TestCase):
    def test_pick_and_place_gets_placement_grasp_and_planned_motion(self):
        production = mock.Mock(spec=brom_all.WarehouseLogistics1)
        self.assertEqual(
            registry.evaluators_for(production),
            [PlacementSuccessEvaluator, GraspSuccessEvaluator, PlannedMotionEvaluator],
        )

    def test_grasp_success_is_shared_with_grasp_selection(self):
        production = mock.Mock(spec=brom_all.GraspSelection1)
        self.assertEqual(registry.evaluators_for(production), [GraspSuccessEvaluator])

    def test_motion_planning_productions_keep_the_kinematic_evaluator(self):
        for production_class in (brom_all.ChemLab1, brom_all.ShelfPlanning1):
            with self.subTest(production_class.__name__):
                production = mock.Mock(spec=production_class)
                self.assertEqual(
                    registry.evaluators_for(production), [OfflineKinematicMotionPlanningEvaluator]
                )

    def test_no_production_gets_no_evaluators(self):
        self.assertEqual(registry.evaluators_for(None), [])

    def test_a_shared_metric_name_means_the_same_everywhere(self):
        seen = {}
        for evaluator, _ in registry.EVALUATORS:
            for name, definition in evaluator.METRIC_DEFINITIONS.items():
                if name in seen:
                    self.assertEqual(definition, seen[name], name)
                seen[name] = definition
        self.assertEqual(restage_module.BUILTIN_METRIC_DEFINITIONS, seen)

    def test_one_failing_evaluator_costs_only_its_own_metrics(self):
        class Broken(PlannedMotionEvaluator):
            def measure(self):
                raise RuntimeError("no plan")

        class Fine(PlacementSuccessEvaluator):
            def measure(self):
                return {"Placement Success": 1.0}, []

        evaluators = ((Broken, (brom_all.WarehouseLogistics1,)), (Fine, (brom_all.WarehouseLogistics1,)))
        warnings = []
        with mock.patch.object(registry, "EVALUATORS", evaluators), mock.patch(
            "traceback.print_exc"
        ):
            values = restage_module._collect_additional_metrics(
                mock.Mock(spec=brom_all.WarehouseLogistics1), warnings
            )

        self.assertEqual(values, {"Placement Success": 1.0})
        self.assertEqual(
            warnings,
            [
                "measuring the planned motions failed (RuntimeError: no plan), so the case "
                "reports no motion metrics"
            ],
        )

    def test_the_kinematic_evaluator_still_fails_the_case(self):
        class Broken(OfflineKinematicMotionPlanningEvaluator):
            def __init__(self, production):
                self.production = production

            def measure(self):
                raise RuntimeError("no watcher files")

        evaluators = ((Broken, (brom_all.KinematicMotionPlanningProduction,)),)
        with mock.patch.object(registry, "EVALUATORS", evaluators):
            with self.assertRaises(RuntimeError):
                restage_module._collect_additional_metrics(mock.Mock(spec=brom_all.ChemLab1), [])


class GraspErrorsTest(unittest.TestCase):
    def test_it_matches_rigid_transforms(self):
        rng = np.random.default_rng(7)
        X_grasp = RigidTransform(RollPitchYaw(0.1, -0.2, 0.3), [0.01, -0.02, 0.15])
        grippers, objects, expected = [], [], []
        for _ in range(20):
            X_WG = RigidTransform(RollPitchYaw(*rng.uniform(-3, 3, 3)), rng.uniform(-1, 1, 3))
            X_slip = RigidTransform(RollPitchYaw(*rng.uniform(-0.2, 0.2, 3)), rng.uniform(-0.03, 0.03, 3))
            X_WO = X_WG @ X_grasp @ X_slip
            grippers.append(X_WG)
            objects.append(X_WO)
            X_GO = X_WG.inverse() @ X_WO
            expected.append(
                (
                    np.linalg.norm(X_GO.translation() - X_grasp.translation()),
                    abs((X_grasp.rotation().inverse() @ X_GO.rotation()).ToAngleAxis().angle()),
                )
            )

        distance, angle = grasp_errors(pose_columns(grippers), pose_columns(objects), X_grasp)

        np.testing.assert_allclose(distance, [d for d, _ in expected], atol=1e-9)
        np.testing.assert_allclose(angle, [a for _, a in expected], atol=1e-7)


class PickAndPlaceGraspSuccessTest(unittest.TestCase):
    def measure(self, production):
        return GraspSuccessEvaluator(production).measure()

    def test_reaching_the_release_is_a_success(self):
        values, _ = self.measure(pick_and_place())
        self.assertEqual(values["Grasp Success"], 1.0)

    def test_a_failure_during_the_carry_is_a_miss(self):
        for state in (State.kGraspClosing, State.kPostGrasp, State.kPrePlace, State.kPlace):
            with self.subTest(state.name):
                log = [entry for entry in FULL_RUN if entry[1] <= state.value] + [(12.0, 10)]
                values, _ = self.measure(pick_and_place(state_log=log, failed_state=state))
                self.assertEqual(values["Grasp Success"], 0.0)

    def test_a_failure_before_the_grasp_is_not_judged(self):
        log = FULL_RUN[:2] + [(5.0, 10)]
        values, warnings = self.measure(pick_and_place(state_log=log, failed_state=State.kPreGrasp))
        self.assertNotIn("Grasp Success", values)
        self.assertIn("failed in kPreGrasp, before the object was grasped", warnings[0])

    def test_a_run_stopped_before_the_place_is_not_judged(self):
        values, warnings = self.measure(pick_and_place(state_log=FULL_RUN[:6]))
        self.assertNotIn("Grasp Success", values)
        self.assertIn("had not reached the place", warnings[0])

    def test_slip_is_the_largest_during_the_carry_only(self):
        X_grasp = RigidTransform([0.0, 0.0, 0.15])
        times = [7.0, 8.0, 12.0, 17.5, 18.0]
        # 5 cm before the lift and 9 cm after the place are outside the carry; 2 cm is inside.
        offsets = [0.05, 0.0, 0.02, 0.01, 0.09]
        grippers = [RigidTransform([0.3, 0.0, 1.0])] * len(times)
        objects = [X_WG @ X_grasp @ RigidTransform([offset, 0.0, 0.0]) for X_WG, offset in zip(grippers, offsets)]
        watcher = watcher_with(times, pose_columns(grippers), pose_columns(objects))

        values, warnings = self.measure(pick_and_place(watcher=watcher))

        self.assertAlmostEqual(values["Max Slip During Carry"], 0.02)
        self.assertAlmostEqual(values["Max Turn During Carry"], 0.0, places=6)
        self.assertEqual(warnings, [])
        watcher.get_port_watcher.assert_called_once_with(
            system_name="UR10e_Station", port_name="body_poses"
        )

    def test_no_watcher_is_a_warning(self):
        values, warnings = self.measure(pick_and_place(watcher=None))
        self.assertNotIn("Max Slip During Carry", values)
        self.assertIn("no watcher", warnings[-1])

    def test_never_lifting_the_object_is_a_warning(self):
        log = FULL_RUN[:3] + [(6.0, 10)]
        watcher = watcher_with([0.0], pose_columns([RigidTransform()]), pose_columns([RigidTransform()]))
        values, warnings = self.measure(
            pick_and_place(state_log=log, failed_state=State.kGrasp, watcher=watcher)
        )
        self.assertNotIn("Max Slip During Carry", values)
        self.assertIn("never lifted the object", warnings[-1])


class PlannedMotionTest(unittest.TestCase):
    def production_with_plan(self):
        production = mock.Mock(spec=brom_all.WarehouseLogistics1)
        production.motion_plan = SimpleNamespace(
            planning_time=0.5,
            carry_tilt=0.02,
            paths={
                State.kPreGrasp: np.array([[0.0, 0.0], [0.3, 0.4], [0.3, 1.4]]),
                State.kGrasp: np.array([[0.3, 1.4], [0.3, 1.5]]),
                State.kPrePlace: np.array([[0.3, 1.5], [1.5, 1.5]]),
            },
            path_clearance={State.kPreGrasp: 0.05, State.kPrePlace: 0.004},
        )
        # The gripper's position: the configuration itself, in a plane.
        production.gripper_pose.side_effect = lambda q: RigidTransform([q[0], q[1], 0.0])
        return production

    def test_metrics_come_from_the_plan(self):
        values, warnings = PlannedMotionEvaluator(self.production_with_plan()).measure()

        self.assertEqual(warnings, [])
        self.assertAlmostEqual(values["Planning Time"], 0.5)
        self.assertAlmostEqual(values["Carry Tilt"], 0.02)
        self.assertAlmostEqual(values["Joint Space Length of Approach"], 1.5)
        self.assertAlmostEqual(values["Joint Space Length of Carry"], 1.2)
        self.assertAlmostEqual(values["Joint Space Length of Plan"], 2.8)
        self.assertAlmostEqual(values["Minimum Path Clearance"], 0.004)
        # With the gripper at the configuration, Cartesian length equals joint length.
        self.assertAlmostEqual(values["Cartesian Space Length of Plan"], 2.8)

    def test_no_plan_is_a_warning(self):
        production = mock.Mock(spec=brom_all.WarehouseLogistics1)
        production.motion_plan = None
        values, warnings = PlannedMotionEvaluator(production).measure()
        self.assertEqual(values, {})
        self.assertIn("planned no motions", warnings[0])


class PathLengthsTest(unittest.TestCase):
    def test_joint_space_length(self):
        self.assertAlmostEqual(joint_space_length(np.array([[0, 0], [3, 4], [3, 5]])), 6.0)
        self.assertEqual(joint_space_length(np.array([[1, 2]])), 0.0)

    def test_cartesian_length_follows_the_frame(self):
        configurations = np.array([[0.0], [np.pi / 2], [np.pi]])
        on_a_circle = lambda q: np.array([np.cos(q[0]), np.sin(q[0]), 0.0])
        self.assertAlmostEqual(cartesian_space_length(configurations, on_a_circle), 2 * np.sqrt(2))
        # Followed in small steps, it approaches the half circle's length.
        self.assertAlmostEqual(
            cartesian_space_length(densify(configurations, step=0.001), on_a_circle), np.pi, places=5
        )

    def test_densify_keeps_the_waypoints_and_its_steps_are_small(self):
        path = np.array([[0.0, 0.0], [0.1, 0.0], [0.1, -0.05]])
        samples = densify(path, step=0.02)
        np.testing.assert_allclose(samples[0], path[0])
        np.testing.assert_allclose(samples[-1], path[-1])
        self.assertTrue(any(np.allclose(sample, path[1]) for sample in samples))
        self.assertLessEqual(np.max(np.abs(np.diff(samples, axis=0))), 0.02 + 1e-12)


if __name__ == "__main__":
    unittest.main()
