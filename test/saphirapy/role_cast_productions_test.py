"""
End-to-end casts by role on brom_drake's own starters: ARMOUR replaces the default
tracker in CircleCalibration1 and CornellTech2, and the swapped script runs.

These need brom_drake 1.3.2 or newer (for both productions) and
brom-robust-tracking-ideas; they are skipped otherwise.
"""

import ast
import importlib.util
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

from brom_drake.productions.catalog import get_production_info, list_productions

from saphirapy.github_actions_contracts import find_alternative_actors_for_production
from saphirapy.restaging import BromRestagingManager
from saphirapy.syntax_tree.cast_member_option import CastMemberOption

CATALOG_NAMES = {info.name for info in list_productions()}
HAS_ARMOUR = importlib.util.find_spec("brom_robust_tracking_ideas") is not None


def swap_to_armour(production_name: str, directory: Path) -> Path:
    """Writes the production's starter with ARMOUR cast as its tracker."""
    starter = directory / f"{production_name.lower()}_starter.py"
    starter.write_text(get_production_info(production_name).starter_text())
    actors = find_alternative_actors_for_production(starter)
    tracker = next(a for a in actors if a["role"] == "JointTrajectoryTracker")
    # Both starters cast the default tracker (through make_tracker), so it is not
    # offered again as an alternative
    names = [alt["name"] for alt in tracker["alternatives"]]
    assert "inverse_dynamics" not in names, names
    armour = next(alt for alt in tracker["alternatives"] if alt["name"] == "armour")
    manager = BromRestagingManager(output_dir=directory)
    tree = ast.parse(starter.read_text())
    target = manager.find_cast_targets(tree)[tracker["cast_call_index"]]
    # "parameter" says which argument the actor fills, for reports; it is not part of the option
    option = CastMemberOption(**{key: value for key, value in armour.items() if key != "parameter"})
    tree = manager.replace_cast_target_in_ast(tree, target, option)
    swapped = directory / f"{starter.stem}_armour.py"
    swapped.write_text(ast.unparse(tree))
    return swapped


@unittest.skipUnless(
    {"CircleCalibration1", "CornellTech2"} <= CATALOG_NAMES and HAS_ARMOUR,
    "needs brom_drake >= 1.3.2 and brom-robust-tracking-ideas",
)
class RoleCastProductionsTest(unittest.TestCase):
    def run_swapped(self, production_name: str):
        with TemporaryDirectory() as tmp:
            swapped = swap_to_armour(production_name, Path(tmp))
            text = swapped.read_text()
            self.assertIn("load_performer_factory('JointTrajectoryTracker', 'armour')", text)
            namespace = runpy.run_path(str(swapped), run_name="swapped")
            production = namespace["main"]()
            performers = [type(p).__name__ for p in production.performers]
            self.assertIn("RobustTrackingArmController", performers)
            return production

    def test_circle_calibration_with_armour(self):
        production = self.run_swapped("CircleCalibration1")
        metrics = production.metrics()
        self.assertLess(metrics["Circle: Peak Wrist Error"], 0.05)

    def test_cornell_tech2_with_armour(self):
        production = self.run_swapped("CornellTech2")
        self.assertIn("Goal: Final Joint Error", production.metrics())


if __name__ == "__main__":
    unittest.main()
