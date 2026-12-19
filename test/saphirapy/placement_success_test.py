"""Placement Success, Saphira's built-in metric for WarehouseLogistics1 runs (brom_drake 1.2.6).

Saphira reports brom_drake's own judgment (evaluate_placement()): the script reached kDone with the
object at rest in the placement region. The unit tests use a stand-in production; the end-to-end
tests run brom_drake's starter once as written and once stopped before its script ends.
"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import brom_drake.productions.all as brom_all
from brom_drake.productions.catalog import get_production_info
from brom_drake.productions.scenario_presets import DRAKE_YCB_OBJECT_URLS
from brom_drake.productions.types.pick_and_place.script import PickAndPlaceScriptState

from saphirapy import restage_and_run_production as restage_module
from saphirapy.productions.evaluators import registry
from saphirapy.productions.evaluators.placement_success import PlacementSuccessEvaluator


def drake_models_available() -> bool:
    """Resolving a drake_models URL downloads Drake's models archive the first time."""
    try:
        from brom_drake.utils.model_files import resolve_model_path

        resolve_model_path(next(iter(DRAKE_YCB_OBJECT_URLS.values())))
        return True
    except Exception:
        return False


def fake_production(
    placement_success=True, finished=True, built=True, time=42.0, failed_state=None
):
    """A stand-in WarehouseLogistics1 whose run ended in the given state."""
    production = mock.Mock(spec=brom_all.WarehouseLogistics1)
    if built:
        production.diagram_context = mock.Mock()
        production.diagram_context.get_time.return_value = time
    else:
        production.diagram_context = None
    production.is_finished.return_value = finished
    production.script_state.return_value = (
        PickAndPlaceScriptState.kDone if finished else PickAndPlaceScriptState.kPlace
    )
    production.placement_success = placement_success
    production.failed_state = failed_state
    return production


def collect(production):
    """The case's metrics with only Placement Success placed on WarehouseLogistics1, so the other
    pick-and-place evaluators (tested in pick_and_place_metrics_test.py) leave the stand-in alone."""
    only_placement = ((PlacementSuccessEvaluator, (brom_all.WarehouseLogistics1,)),)
    with mock.patch.object(registry, "EVALUATORS", only_placement):
        return restage_module.collect_case_metrics(None, production, exit_code=0)


class PlacementSuccessTest(unittest.TestCase):
    def test_a_placed_object_is_a_success(self):
        values, definitions, warnings = collect(fake_production(placement_success=True))

        self.assertEqual(values, {"Placement Success": 1.0})
        self.assertEqual(definitions, {"Placement Success": {"better": "higher"}})
        self.assertEqual(warnings, [])

    def test_a_failed_placement_is_a_miss(self):
        values, _, warnings = collect(fake_production(placement_success=False))

        self.assertEqual(values, {"Placement Success": 0.0})
        self.assertEqual(warnings, [])

    def test_a_failed_script_names_the_state_it_failed_in(self):
        production = fake_production(
            placement_success=False, failed_state=PickAndPlaceScriptState.kPrePlace
        )

        values, _, warnings = collect(production)

        self.assertEqual(values, {"Placement Success": 0.0})
        self.assertEqual(warnings, ["the pick-and-place script failed in kPrePlace"])

    def test_it_evaluates_the_placement_when_the_script_did_not(self):
        production = fake_production(placement_success=None)
        production.evaluate_placement.return_value = True

        values, _, _ = collect(production)

        self.assertEqual(values, {"Placement Success": 1.0})
        production.evaluate_placement.assert_called_once_with(production.diagram_context)

    def test_it_keeps_the_scripts_own_evaluation(self):
        production = fake_production(placement_success=False)

        collect(production)

        production.evaluate_placement.assert_not_called()

    def test_an_unfinished_run_gets_a_warning_instead(self):
        values, _, warnings = collect(fake_production(finished=False, time=3.0))

        self.assertEqual(values, {})
        self.assertEqual(len(warnings), 1)
        self.assertIn("stopped at 3 s with the pick-and-place script in kPlace", warnings[0])
        self.assertIn("production.time_limit", warnings[0])

    def test_an_unbuilt_production_gets_a_warning_instead(self):
        values, _, warnings = collect(fake_production(built=False))

        self.assertEqual(values, {})
        self.assertIn("never built", warnings[0])

    def test_a_failed_measurement_costs_only_the_placement_metrics(self):
        production = fake_production(placement_success=None)
        production.evaluate_placement.side_effect = RuntimeError("no plant context")

        with mock.patch("traceback.print_exc"):
            values, _, warnings = collect(production)

        self.assertEqual(values, {})
        self.assertIn("measuring Placement Success failed (RuntimeError: no plant context)", warnings[0])
        self.assertIn("no placement metrics", warnings[0])

    def test_other_productions_report_no_placement_metrics(self):
        production = mock.Mock(spec=brom_all.ChemLab2)
        production.diagram_context = mock.Mock()

        values, _, _ = collect(production)

        self.assertNotIn("Placement Success", values)

    def test_the_metric_definition_is_registered(self):
        self.assertEqual(
            restage_module.BUILTIN_METRIC_DEFINITIONS["Placement Success"],
            PlacementSuccessEvaluator.METRIC_DEFINITIONS["Placement Success"],
        )


PICK_AND_PLACE_METRICS = {
    "Placement Success",
    "Grasp Success",
    "Max Slip During Carry",
    "Max Turn During Carry",
    "Planning Time",
    "Joint Space Length of Plan",
    "Joint Space Length of Approach",
    "Joint Space Length of Carry",
    "Cartesian Space Length of Plan",
    "Minimum Path Clearance",
    "Carry Tilt",
}

# Stopping the simulator at 1 s leaves the script mid-run (planning happens before the simulation, so
# this stays fast). A changed grasp is no good for a miss here: WarehouseLogistics1 plans every move
# before it simulates, and a grasp the planner finds hard can keep it searching for many minutes.
RUN_TO_THE_END = "simulator.AdvanceTo(production.time_limit)"
STOP_EARLY = "simulator.AdvanceTo(1.0)"


@unittest.skipUnless(drake_models_available(), "needs Drake's models (downloaded from github.com)")
class PlacementSuccessEndToEndTest(unittest.TestCase):
    def run_starter(self, directory: Path, starter_text: str) -> dict:
        script = directory / "warehouse_logistics1.py"
        script.write_text(starter_text)
        return restage_module.restage_and_run_one(
            target_file=script,
            production_class_name="WarehouseLogistics1",
            output_dir=directory / "out",
        )

    def setUp(self):
        self.starter_text = get_production_info("WarehouseLogistics1").starter_text()

    def test_the_starter_reports_a_placement(self):
        with TemporaryDirectory() as directory:
            result = self.run_starter(Path(directory), self.starter_text)

        self.assertEqual(result["exit_code"], 0)
        metrics = result["metrics"]
        self.assertEqual(metrics["Placement Success"], 1.0)
        self.assertNotIn("metric_warnings", result)
        # Every evaluator placed on WarehouseLogistics1 reports (pick_and_place_metrics_test.py).
        self.assertEqual(set(metrics), PICK_AND_PLACE_METRICS)
        self.assertEqual(metrics["Grasp Success"], 1.0)
        # Held, so under brom_drake's 5 cm drop distance and 15 degree drop angle.
        self.assertLess(metrics["Max Slip During Carry"], 0.05)
        self.assertLess(metrics["Max Turn During Carry"], 0.26)
        self.assertGreater(metrics["Cartesian Space Length of Plan"], 0.5)
        self.assertGreaterEqual(
            metrics["Joint Space Length of Plan"],
            metrics["Joint Space Length of Approach"] + metrics["Joint Space Length of Carry"],
        )
        json.dumps(result)  # the result file must stay plain JSON

    def test_a_run_stopped_early_gets_a_warning_instead(self):
        self.assertIn(RUN_TO_THE_END, self.starter_text)
        stopped = self.starter_text.replace(RUN_TO_THE_END, STOP_EARLY)

        with TemporaryDirectory() as directory:
            result = self.run_starter(Path(directory), stopped)

        self.assertEqual(result["exit_code"], 0)
        metrics = result.get("metrics", {})
        self.assertNotIn("Placement Success", metrics)
        self.assertNotIn("Grasp Success", metrics)
        # The planned-motion metrics come from the plan, made before the simulation started.
        self.assertIn("Planning Time", metrics)
        self.assertIn("Minimum Path Clearance", metrics)
        self.assertTrue(
            any("Placement Success was not measured" in w for w in result.get("metric_warnings", [])),
            result.get("metric_warnings"),
        )

if __name__ == "__main__":
    unittest.main()
