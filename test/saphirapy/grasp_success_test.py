"""Grasp Success, Saphira's built-in metric for GraspSelection1 runs (brom_drake 1.2.1).

A run is a success when the object ends slower than 0.05 m/s and within 0.05 m of the grasp point
(the midpoint of the gripper's finger pads). The unit tests use a stand-in production; the
end-to-end tests run the YCB fixture once held and once with the gripper left open.
"""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import brom_drake.productions.all as brom_all
import numpy as np
from brom_drake.productions.scenario_presets import DRAKE_YCB_OBJECT_URLS
from pydrake.multibody.math import SpatialVelocity

from saphirapy import restage_and_run_production as restage_module
from saphirapy.productions.evaluators.grasp_success import (
    MAX_HELD_DISTANCE,
    MAX_HELD_SPEED,
    GraspSuccessEvaluator,
)

GRASP_DEMO = (
    Path(__file__).resolve().parents[1] / "data" / "grasp_selection_test" / "ycb_grasp_demo.py"
)
GRASP_METRICS = ["Grasp Success", "Final Object Speed", "Final Object Distance From Gripper"]


def drake_models_available() -> bool:
    """Resolving a drake_models URL downloads Drake's models archive the first time."""
    try:
        from brom_drake.utils.model_files import resolve_model_path

        resolve_model_path(next(iter(DRAKE_YCB_OBJECT_URLS.values())))
        return True
    except Exception:
        return False


def fake_production(
    object_position=(0.0, 0.0, 0.5),
    object_velocity=(0.0, 0.0, 0.0),
    grasp_point=(0.0, 0.0, 0.5),
    time=5.5,
    total_time=5.5,
    built=True,
):
    """A stand-in GraspSelection1 whose run ended in the given state."""
    production = mock.Mock(spec=brom_all.GraspSelection1)
    production.config = mock.Mock()
    production.config.script.total_time.return_value = total_time
    if built:
        production.diagram_context = mock.Mock()
        production.diagram_context.get_time.return_value = time
    else:
        production.diagram_context = None
    production.calc_object_center_of_mass_in_world.return_value = np.array(object_position)
    production.calc_object_spatial_velocity_in_world.return_value = SpatialVelocity(
        w=np.array([0.0, 0.0, 3.0]), v=np.array(object_velocity)
    )
    production.calc_grasp_point_in_world.return_value = np.array(grasp_point)
    return production


def collect(production):
    return restage_module.collect_case_metrics(None, production, exit_code=0)


class GraspSuccessTest(unittest.TestCase):
    def test_a_held_object_is_a_success(self):
        values, definitions, warnings = collect(
            fake_production(object_position=(0.0, 0.03, 0.5), object_velocity=(0.0, 0.0, 0.001))
        )

        self.assertEqual(values["Grasp Success"], 1.0)
        self.assertAlmostEqual(values["Final Object Speed"], 0.001)
        self.assertAlmostEqual(values["Final Object Distance From Gripper"], 0.03)
        self.assertEqual(list(values), GRASP_METRICS)
        self.assertEqual(
            definitions,
            {name: GraspSuccessEvaluator.METRIC_DEFINITIONS[name] for name in GRASP_METRICS},
        )
        self.assertEqual(warnings, [])

    def test_a_falling_object_is_a_miss(self):
        values, _, _ = collect(
            fake_production(object_position=(0.0, 0.0, 0.0), object_velocity=(0.0, 0.0, -0.18))
        )

        self.assertEqual(values["Grasp Success"], 0.0)
        self.assertAlmostEqual(values["Final Object Speed"], 0.18)

    def test_a_dropped_object_at_rest_is_still_a_miss(self):
        # With a long enough drop phase the floor stops, so only the distance shows the miss.
        values, _, _ = collect(fake_production(object_position=(0.0, 0.0, 0.0)))

        self.assertEqual(values["Final Object Speed"], 0.0)
        self.assertEqual(values["Grasp Success"], 0.0)

    def test_a_held_but_moving_object_is_a_miss(self):
        values, _, _ = collect(fake_production(object_velocity=(0.0, 0.2, 0.0)))

        self.assertEqual(values["Grasp Success"], 0.0)

    def test_speed_ignores_the_object_spinning(self):
        # The stand-in's angular velocity is 3 rad/s; only the linear speed counts.
        values, _, _ = collect(fake_production())

        self.assertEqual(values["Final Object Speed"], 0.0)
        self.assertEqual(values["Grasp Success"], 1.0)

    def test_the_thresholds_are_inclusive(self):
        values, _, _ = collect(
            fake_production(
                object_position=(0.0, MAX_HELD_DISTANCE, 0.5),
                object_velocity=(MAX_HELD_SPEED, 0.0, 0.0),
            )
        )

        self.assertEqual(values["Grasp Success"], 1.0)

    def test_an_unfinished_run_gets_a_warning_instead(self):
        values, definitions, warnings = collect(fake_production(time=3.0, total_time=5.5))

        self.assertEqual((values, definitions), ({}, {}))
        self.assertEqual(len(warnings), 1)
        self.assertIn("stopped at 3 s, before the script's total_time() of 5.5 s", warnings[0])

    def test_an_unbuilt_production_gets_a_warning_instead(self):
        values, _, warnings = collect(fake_production(built=False))

        self.assertEqual(values, {})
        self.assertIn("never built", warnings[0])

    def test_a_failed_measurement_costs_only_the_grasp_metrics(self):
        production = fake_production()
        production.calc_grasp_point_in_world.side_effect = RuntimeError("no pads")

        with mock.patch("traceback.print_exc"):
            values, _, warnings = collect(production)

        self.assertEqual(values, {})
        self.assertIn("measuring Grasp Success failed (RuntimeError: no pads)", warnings[0])

    def test_the_script_can_refine_or_replace_them(self):
        module = mock.Mock(
            spec=["saphira_metrics", "SAPHIRA_METRICS"],
            saphira_metrics=lambda production: {"Grasp Success": 0.5},
            SAPHIRA_METRICS={"Final Object Speed": {"better": "lower", "tolerance": 0.01}},
        )

        values, definitions, warnings = restage_module.collect_case_metrics(
            module, fake_production(), exit_code=0
        )

        self.assertEqual(values["Grasp Success"], 0.5)
        self.assertEqual(definitions["Final Object Speed"]["tolerance"], 0.01)
        self.assertIn("replaces Saphira's built-in metric", warnings[0])

    def test_other_productions_report_no_grasp_metrics(self):
        values, definitions, warnings = collect(object())

        self.assertEqual((values, definitions, warnings), ({}, {}, []))


@unittest.skipUnless(drake_models_available(), "Drake's drake_models package could not be downloaded")
class GraspSuccessEndToEndTest(unittest.TestCase):
    """The YCB fixture (1 s drop) run as a real case, held and with the gripper left open."""

    def run_case(self, scenario=None):
        with TemporaryDirectory() as tmpdir:
            return restage_module.restage_and_run_one(
                GRASP_DEMO, "GraspSelection1", Path(tmpdir), scenario=scenario
            )

    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_held_grasp_reports_success(self):
        result = self.run_case()

        self.assertEqual(result["exit_code"], 0)
        metrics = result["metrics"]
        self.assertEqual(metrics["Grasp Success"], 1.0, json.dumps(metrics))
        self.assertLess(metrics["Final Object Distance From Gripper"], MAX_HELD_DISTANCE)
        self.assertLess(metrics["Final Object Speed"], MAX_HELD_SPEED)
        self.assertEqual(
            {name: result["metric_definitions"][name] for name in GRASP_METRICS},
            {name: GraspSuccessEvaluator.METRIC_DEFINITIONS[name] for name in GRASP_METRICS},
        )
        self.assertNotIn("metric_warnings", result)

    def test_an_open_gripper_reports_a_miss(self):
        result = self.run_case({"grasp_gripper_command": [0.0]})

        metrics = result["metrics"]
        self.assertEqual(metrics["Grasp Success"], 0.0, json.dumps(metrics))
        # Measured at 0.23 m and 0.38 m/s: both checks catch it on their own.
        self.assertGreater(metrics["Final Object Distance From Gripper"], 0.1)
        self.assertGreater(metrics["Final Object Speed"], 0.1)


if __name__ == "__main__":
    unittest.main()
