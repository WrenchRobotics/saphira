"""
End-to-end casts by role on brom_drake's own starters: ARMOUR and brom_drake's servo replace
the default tracker, and the swapped script runs.

ARMOUR's need brom-robust-tracking-ideas, and are skipped otherwise.
"""

import ast
import importlib.util
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

from brom_drake.productions.catalog import get_production_info

from saphirapy.github_actions_contracts import find_alternative_actors_for_production, make_swap
from saphirapy.restage_and_run_production import restage_and_run_one
from saphirapy.restaging import BromRestagingManager
from saphirapy.syntax_tree.cast_member_option import CastMemberOption

needs_armour = unittest.skipUnless(
    importlib.util.find_spec("brom_robust_tracking_ideas") is not None,
    "needs brom-robust-tracking-ideas",
)


def swap_tracker(production_name: str, directory: Path, performer: str) -> Path:
    """Writes the production's starter with ``performer`` cast as its tracker."""
    starter = directory / f"{production_name.lower()}_starter.py"
    starter.write_text(get_production_info(production_name).starter_text())
    actors = find_alternative_actors_for_production(starter)
    tracker = next(a for a in actors if a["role"] == "JointTrajectoryTracker")
    # The default tracker is offered only where the starter does not cast it already (through
    # make_tracker): CornerTracking1's sends position commands
    names = [alt["name"] for alt in tracker["alternatives"]]
    assert ("inverse_dynamics" in names) == (production_name == "CornerTracking1"), names
    option = next(alt for alt in tracker["alternatives"] if alt["name"] == performer)
    manager = BromRestagingManager(output_dir=directory)
    tree = ast.parse(starter.read_text())
    target = manager.find_cast_targets(tree)[tracker["cast_call_index"]]
    tree = manager.replace_cast_target_in_ast(tree, target, CastMemberOption(**option))
    swapped = directory / f"{starter.stem}_{performer}.py"
    swapped.write_text(ast.unparse(tree))
    return swapped


class RoleCastProductionsTest(unittest.TestCase):
    def run_swapped(self, production_name: str, performer: str = "armour"):
        with TemporaryDirectory() as tmp:
            swapped = swap_tracker(production_name, Path(tmp), performer)
            text = swapped.read_text()
            self.assertIn(
                f"load_performer_factory('JointTrajectoryTracker', '{performer}')", text
            )
            namespace = runpy.run_path(str(swapped), run_name="swapped")
            production = namespace["main"]()
            performers = [type(p).__name__ for p in production.performers]
            expected = {"armour": "RobustTrackingArmController"}
            self.assertIn(expected.get(performer, "PositionCommandTracker"), performers)
            return production

    def test_corner_tracking_with_brom_drakes_servo(self):
        errors = {
            performer: self.run_swapped("CornerTracking1", performer).metrics()[
                "Corner: Peak Tracking Error"
            ]
            for performer in ("position_command", "shaped_position_command")
        }
        self.assertLess(errors["position_command"], 0.03)
        self.assertLess(errors["shaped_position_command"], 0.1 * errors["position_command"])

    def test_no_servo_refuses_the_starter_as_saphira_runs_it(self):
        """Test the time step that Saphira itself chooses."""
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "starter.py"
            source.write_text(get_production_info("CornerTracking1").starter_text())
            (target,) = find_alternative_actors_for_production(source)
            for option in target["alternatives"]:
                with self.subTest(performer=option["name"]):
                    result = restage_and_run_one(
                        source, "CornerTracking1", Path(tmp), make_swap(target, option)
                    )
                    self.assertEqual(result["exit_code"], 0)
                    self.assertTrue(result["cast_built"])
                    self.assertNotIn("cast_refused", result)

    def test_a_servo_that_refuses_the_time_step_is_not_a_cast_error(self):
        script = (
            "from brom_drake.all import CornerTracking1\n"
            "def main():\n"
            "    production = CornerTracking1(meshcat_port_number=None, time_step=4e-3)\n"
            "    diagram, context = production.easy_cast_and_build()\n"
            "    return production\n"
        )
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "slow.py"
            source.write_text(script)
            (target,) = find_alternative_actors_for_production(source)
            for option in target["alternatives"]:
                with self.subTest(performer=option["name"]):
                    result = restage_and_run_one(
                        source, "CornerTracking1", Path(tmp), make_swap(target, option)
                    )
                    self.assertEqual(result["exit_code"], 1)
                    self.assertFalse(result["cast_built"])
                    self.assertIn("unstable at a time step of 0.004", result["cast_refused"])

    def test_the_corners_joint_friction_is_simulated(self):
        """Test the Drake that Saphira pins: older ones ignore ``friction_scale``."""
        errors = {}
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "starter.py"
            source.write_text(get_production_info("CornerTracking1").starter_text())
            for scale in (0.0, 1.0):
                result = restage_and_run_one(
                    source, "CornerTracking1", Path(tmp), scenario={"friction_scale": scale}
                )
                self.assertEqual(result["exit_code"], 0)
                # Not the contour error: the starter's servo also cuts corners without friction
                errors[scale] = result["metrics"]["Corner: Final Position Error"]
        self.assertLess(errors[0.0], 1e-4)
        self.assertGreater(errors[1.0], 1e-3)

    @needs_armour
    def test_circle_calibration_with_armour(self):
        production = self.run_swapped("CircleCalibration1")
        metrics = production.metrics()
        self.assertLess(metrics["Circle: Peak Wrist Error"], 0.05)

    @needs_armour
    def test_cornell_tech2_with_armour(self):
        production = self.run_swapped("CornellTech2")
        self.assertIn("Goal: Final Joint Error", production.metrics())


if __name__ == "__main__":
    unittest.main()
