"""Fitting a script's settings to the related production it is swapped into."""

import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

from brom_drake.productions.all import ChemLab1, CircleCalibration1, CornerTracking1, ShelfPlanning1
from brom_drake.productions.catalog import get_production_info

from saphirapy.github_actions_contracts import build_summary
from saphirapy.production_swap import fit_constructor_call
from saphirapy.restage_and_run_production import restage_and_run_one
from saphirapy.restaging import BromRestagingManager


class FitConstructorCallTest(unittest.TestCase):
    def fit(self, arguments, source, target):
        call = ast.parse(f"P({arguments})", mode="eval").body
        notes = fit_constructor_call(call, source, target)
        return ast.unparse(call)[2:-1], notes

    def test_settings(self):
        circle, corner = CircleCalibration1, CornerTracking1
        no_widowx = "the arm is ufactory_uf850: CornerTracking1 does not support trossen_widowx_ai"
        for source, target, given, expected, notes in [
            # The script's arm is kept, even when it is only the default
            (corner, circle, "", "arm='ufactory_uf850'", []),
            (corner, circle, "arm='ufactory_uf850'", "arm='ufactory_uf850'", []),
            (circle, corner, "arm='ufactory_uf850'", "arm='ufactory_uf850'", []),
            # ... unless the other production does not support it
            (circle, corner, "", "", [no_widowx]),
            (circle, corner, "arm='trossen_widowx_ai'", "", [no_widowx]),
            (
                circle,
                corner,
                "start_configuration=[0] * 6, start_offset=0.1",
                "start_offset=0.1",
                [no_widowx, "start_configuration was left out: it was chosen for trossen_widowx_ai"],
            ),
            # An arm the script computes is left alone
            (circle, corner, "arm=ARM", "arm=ARM", []),
            # Settings that only the script's production has
            (
                corner,
                circle,
                "payload_mass=mass, path_plane='horizontal'",
                "path_plane='horizontal', arm='ufactory_uf850'",
                ["payload_mass was left out: CircleCalibration1 has no such setting"],
            ),
            # By position, by an old name, and with settings nobody can see
            (
                circle,
                corner,
                "'ufactory_uf850', None, 0.1, 'horizontal', time_step=0.002",
                "arm='ufactory_uf850', path_plane='horizontal', time_step=0.002",
                [
                    "circle_center was left out: CornerTracking1 has no such setting",
                    "circle_radius was left out: CornerTracking1 has no such setting",
                ],
            ),
            (
                circle,
                corner,
                "arm='ufactory_uf850', circle_plane='horizontal'",
                "arm='ufactory_uf850', path_plane='horizontal'",
                [],
            ),
            (corner, circle, "**settings", "**settings, arm='ufactory_uf850'", []),
            (corner, circle, "*settings", "*settings", []),
            # Productions without an arm setting, and no swap at all
            (
                ChemLab1,
                ShelfPlanning1,
                "table_width=1.0, meshcat_port_number=None",
                "meshcat_port_number=None",
                ["table_width was left out: ShelfPlanning1 has no such setting"],
            ),
            (circle, circle, "circle_radius=0.1", "circle_radius=0.1", []),
        ]:
            with self.subTest(source=source.__name__, given=given):
                self.assertEqual(self.fit(given, source, target), (expected, notes))


SERVO_TRACKER = """
from brom_drake.all import CornerTracking1, PositionCommandTracker

def main():
    production = CornerTracking1(payload_mass=1.0, meshcat_port_number=None)
    tracker = PositionCommandTracker(production.station.controller_plant)
    diagram, context = production.easy_cast_and_build(tracker)
    from pydrake.all import Simulator
    simulator = Simulator(diagram, context)
    simulator.AdvanceTo(production.simulation_duration)
    return production
"""


class SwappedRunsTest(unittest.TestCase):
    def run_in(self, script, target, scenario=None):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "script.py"
            source.write_text(script)
            return restage_and_run_one(source, target, Path(directory), scenario=scenario)

    def test_a_customised_circle_runs_on_the_corners(self):
        script = get_production_info("CircleCalibration1").starter_text()
        changed = script.replace(
            "CircleCalibration1(meshcat", "CircleCalibration1(circle_radius=0.08, meshcat"
        )
        self.assertNotEqual(script, changed)
        result = self.run_in(changed, "CornerTracking1")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("Corner: Peak Contour Error", result["metrics"])
        self.assertEqual(len(result["swap_notes"]), 2)

    def test_a_servo_tracker_keeps_the_arm_it_needs(self):
        """Test a tracker that refuses the circle's default arm, the WidowX AI."""
        result = self.run_in(SERVO_TRACKER, "CircleCalibration1")
        self.assertEqual(result["exit_code"], 0)
        self.assertLess(result["metrics"]["Circle: Peak Wrist Error"], 0.02)
        self.assertEqual(
            result["swap_notes"],
            ["payload_mass was left out: CircleCalibration1 has no such setting"],
        )

    def test_the_scripts_own_production_is_not_changed(self):
        result = self.run_in(SERVO_TRACKER, "CornerTracking1")
        self.assertEqual(result["exit_code"], 0)
        self.assertNotIn("swap_notes", result)


class ScenarioValuesTest(unittest.TestCase):
    """Values of a case replace what the script passes for the same setting."""

    def test_old_names_and_the_two_starts(self):
        manager = BromRestagingManager(output_dir=Path("."))
        for given, values, kept in [
            ("circle_plane='horizontal', laps=2.0", {"path_plane": "vertical"}, "laps=2.0"),
            ("start_offset=0.1, laps=2.0", {"start_configuration": [0.0] * 6}, "laps=2.0"),
            ("start_configuration=q, laps=2.0", {"start_offset": 0.1}, "laps=2.0"),
            ("start_configuration=q", {"start_offset": 0.0}, "start_configuration=q"),
        ]:
            with self.subTest(given=given, values=values):
                tree = ast.parse(
                    "from brom_drake.all import CircleCalibration1\n"
                    f"production = CircleCalibration1({given})\n"
                )
                (reference,) = manager.find_production_instances(tree)
                changed = manager.apply_scenario_in_ast(
                    tree, reference, CircleCalibration1, values
                )
                self.assertIn(f"CircleCalibration1({kept}, **", ast.unparse(changed))


class SummaryTest(unittest.TestCase):
    def test_the_summary_says_what_did_not_carry_over(self):
        with TemporaryDirectory() as directory:
            for name, notes in [("production-B", ["x was left\n out"]), ("production-A", [])]:
                payload = {
                    "production_class": name[-1],
                    "cast_production_name": name,
                    "exit_code": 0,
                    "swap_notes": notes,
                }
                (Path(directory) / f"{name}.json").write_text(json.dumps(payload))
            summary = build_summary(directory)
        self.assertIn(
            "Settings that did not carry over:\n- production-B: x was left out", summary
        )


if __name__ == "__main__":
    unittest.main()
