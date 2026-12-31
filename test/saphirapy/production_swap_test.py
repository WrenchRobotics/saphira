"""Fitting a script's settings to the related production it is swapped into."""

import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

from brom_drake.productions.all import (
    ChemLab1,
    ChemLab2,
    CircleCalibration1,
    CornellTech1,
    CornerTracking1,
    ShelfPlanning1,
)
from brom_drake.productions.catalog import get_production_info

from saphirapy.github_actions_contracts import build_summary
from saphirapy.production_swap import constants, fit_constructor_call
from saphirapy.restage_and_run_production import restage_and_run_one
from saphirapy.restaging import BromRestagingManager


class FitConstructorCallTest(unittest.TestCase):
    def fit(self, arguments, source, target):
        call = ast.parse(f"P({arguments})", mode="eval").body
        known = {"WIDOWX": "trossen_widowx_ai", "UF850": "ufactory_uf850", "NONE": None}
        notes = fit_constructor_call(call, source, target, known)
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
            # ... or it can only be read when the script runs
            (
                circle,
                corner,
                "arm=pick()",
                "arm=pick()",
                ["the script computes its arm, so it went to CornerTracking1 unchecked"],
            ),
            # A constant of the script is read, and None is the default arm
            (circle, corner, "arm=WIDOWX", "", [no_widowx]),
            (circle, corner, "arm=UF850", "arm=UF850", []),
            (corner, circle, "arm=None", "arm='ufactory_uf850'", []),
            (corner, circle, "arm=NONE", "arm='ufactory_uf850'", []),
            # A start that was chosen for the other path
            (
                circle,
                corner,
                "arm=UF850, start_configuration=[0] * 6",
                "arm=UF850",
                ["start_configuration was left out: it was chosen for the path of CircleCalibration1"],
            ),
            # Joints that were chosen for another arm, in productions with an arm_variant
            (
                CornellTech1,
                ChemLab2,
                "arm_variant=SIX, start_configuration=[0] * 6",
                "",
                [
                    "arm_variant was left out: ChemLab2 has no such setting",
                    "start_configuration was left out: "
                    "Saphira can't tell whether it fits the arm of ChemLab2",
                ],
            ),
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
            # An old name without a value, or next to the new one
            (circle, corner, "arm=UF850, circle_plane=None", "arm=UF850", []),
            (
                circle,
                corner,
                "arm=UF850, circle_plane='vertical', path_plane='horizontal'",
                "arm=UF850, path_plane='horizontal'",
                [],
            ),
            # Settings in a dict, and those that nobody can see before the script runs
            (
                circle,
                corner,
                "**{'arm': 'ufactory_uf850', 'laps': 2}, **dict(time_step=0.002)",
                "arm='ufactory_uf850', time_step=0.002",
                ["laps was left out: CornerTracking1 has no such setting"],
            ),
            (
                corner,
                circle,
                "time_step=0.002, **settings",
                "time_step=0.002, **{'arm': 'ufactory_uf850', **settings}",
                ["the settings that the script passes with ** went to CircleCalibration1 unchecked"],
            ),
            (
                circle,
                corner,
                "**settings",
                "**settings",
                [
                    "the settings that the script passes with ** went to CornerTracking1 unchecked",
                    "the arm is ufactory_uf850, unless those settings choose one: "
                    "CornerTracking1 does not support trossen_widowx_ai",
                ],
            ),
            (
                corner,
                circle,
                "*settings",
                "*settings",
                [
                    "the script's settings were passed to CircleCalibration1 unchecked, "
                    "because of its *arguments"
                ],
            ),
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


class ConstantsTest(unittest.TestCase):
    def test_only_variables_with_one_value(self):
        script = """
ARM = "a"
twice = "a"
twice = "b"
computed = pick()
def f(argument):
    argument = "a"
    LOCAL = 2
for loop in x:
    pass
loop = "a"
try:
    annotated: str = "c"
except Exception as error:
    error = "a"
"""
        self.assertEqual(
            constants(ast.parse(script)), {"ARM": "a", "LOCAL": 2, "annotated": "c"}
        )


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
        # The time step is the one for the arm that the script keeps
        self.assertIn("UFACTORY 850", result["simulation_settings"]["time_step"]["reason"])
        self.assertEqual(
            result["swap_notes"],
            ["payload_mass was left out: CircleCalibration1 has no such setting"],
        )

    def test_settings_in_a_variable_can_choose_the_arm(self):
        script = SERVO_TRACKER.replace(
            "CornerTracking1(payload_mass=1.0, meshcat_port_number=None)",
            "CornerTracking1(**settings)",
        )
        for settings in ("dict(meshcat_port_number=None)", "dict(arm='ufactory_uf850', meshcat_port_number=None)"):
            with self.subTest(settings=settings):
                changed = script.replace("def main", f"settings = {settings}\n\ndef main")
                result = self.run_in(changed, "CircleCalibration1")
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(len(result["swap_notes"]), 1)

    def test_the_arm_in_a_constant(self):
        """Test that the script's constants are read, for the swap and for the time step."""
        script = SERVO_TRACKER.replace("def main", 'ARM = "ufactory_uf850"\n\ndef main').replace(
            "payload_mass=1.0", "arm=ARM"
        )
        for target in ("CircleCalibration1", "CornerTracking1"):
            with self.subTest(target=target):
                result = self.run_in(script, target)
                self.assertEqual(result["exit_code"], 0)
                self.assertNotIn("swap_notes", result)
                reason = result["simulation_settings"]["time_step"]["reason"]
                self.assertIn("UFACTORY 850", reason)

    def test_an_import_that_the_script_guards(self):
        line = "from brom_drake.all import CornerTracking1, PositionCommandTracker\n"
        guarded = (
            "try:\n    from brom_drake.productions.gone import CornerTracking1\n"
            "except ImportError:\n    from brom_drake.all import CornerTracking1\n"
            "from brom_drake.all import PositionCommandTracker\n"
        )
        result = self.run_in(SERVO_TRACKER.replace(line, guarded), "CircleCalibration1")
        self.assertEqual(result["exit_code"], 0)

    def test_the_scripts_imports_still_work(self):
        """Test a script that imports the production from its own module, and uses it twice."""
        script = SERVO_TRACKER.replace(
            "import CornerTracking1, PositionCommandTracker",
            "import PositionCommandTracker\n"
            "from brom_drake.productions.tracking.corner_tracking1 import CornerTracking1",
        ).replace(
            "payload_mass=1.0, meshcat",
            "**CornerTracking1.Scenario.constructor_kwargs({'path_plane': 'horizontal'}), meshcat",
        )
        result = self.run_in(script, "CircleCalibration1")
        self.assertEqual(result["exit_code"], 0)

    def test_a_time_step_by_position_is_the_scripts(self):
        script = SERVO_TRACKER.replace("CornerTracking1, Pos", "CircleCalibration1, Pos").replace(
            "CornerTracking1(payload_mass=1.0, ",
            "CircleCalibration1('ufactory_uf850', None, 0.1, 'vertical', 10.0, 1.0, None, 0.0, 0.001, ",
        )
        result = self.run_in(script, "CornerTracking1")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["simulation_settings"]["time_step"]["source"], "script")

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
            ("**{'arm': 'a', **q}", {"arm": "trossen_widowx_ai"}, "**{**q}"),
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
