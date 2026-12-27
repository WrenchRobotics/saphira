"""
Tests casting performers by role name: finding the performer a script gives for a
role, swapping it for a curated performer, and the curated list itself.
"""

import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

import saphirapy.restaging as restaging_module
from saphirapy.github_actions_contracts import (
    build_remote_actor_resolver,
    find_alternative_actors_for_production,
)
from saphirapy.productions.performer_registry import (
    CURATED_PERFORMERS,
    ROLE_PARAMETERS,
    curated_performer_for_class,
    get_curated_performer,
    performers_for_role,
)
from saphirapy.restaging import BromRestagingManager
from saphirapy.syntax_tree.role_argument_reference import RoleArgumentReference


class FakeOnlineProduction:
    """Stands in for CornellTech2: a planner role and a tracker role."""

    def easy_cast_and_build(self, planner=None, tracker=None, with_watcher=False):
        pass


class FakeTrackingProduction:
    """Stands in for CircleCalibration1: a tracker role only."""

    def easy_cast_and_build(self, tracker=None, with_watcher=False):
        pass


class FakeOfflineProduction:
    """Stands in for CornellTech1: its planner is an offline planning function."""

    def easy_cast_and_build(self, planning_algorithm, with_watcher=False):
        pass


ROLES = {
    "FakeOnlineProduction": ["OnlineMotionPlanner", "JointTrajectoryTracker"],
    "FakeTrackingProduction": ["JointTrajectoryTracker"],
    "FakeOfflineProduction": ["OfflineMotionPlanner"],
}


def fake_role_names(production_class):
    return ROLES.get(production_class.__name__, [])


SCRIPT = '''
from pydrake.all import Simulator
from brom_drake.all import InverseDynamicsTracker


def main():
    production = Production(meshcat_port_number=None)
    production.prepare_scene()
    tracker = InverseDynamicsTracker(production.station.controller_plant)
    diagram, context = production.easy_cast_and_build(tracker=tracker, with_watcher=True)
    Simulator(diagram, context).AdvanceTo(1.0)
'''


class RoleArgumentDetectionTest(unittest.TestCase):
    def setUp(self):
        self.manager = BromRestagingManager(output_dir=Path("unused"))
        patcher = patch.object(restaging_module, "production_role_names", fake_role_names)
        patcher.start()
        self.addCleanup(patcher.stop)

    def find(self, source, production_class):
        tree = ast.parse(source)
        return tree, self.manager.find_role_arguments(tree, {"production": production_class})

    def test_keyword_tracker_is_found_with_its_class(self):
        _, refs = self.find(SCRIPT, FakeOnlineProduction)
        by_role = {ref.role: ref for ref in refs}
        self.assertEqual(set(by_role), {"OnlineMotionPlanner", "JointTrajectoryTracker"})
        tracker = by_role["JointTrajectoryTracker"]
        self.assertEqual(tracker.parameter, "tracker")
        self.assertEqual(tracker.performer_expr, "tracker")
        self.assertEqual(tracker.performer_class, "InverseDynamicsTracker")
        self.assertIsNone(by_role["OnlineMotionPlanner"].performer_expr)  # not passed

    def test_positional_tracker_is_found(self):
        source = "production.easy_cast_and_build(make_tracker(production), with_watcher=True)\n"
        _, refs = self.find(source, FakeTrackingProduction)
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].positional_index, 0)
        self.assertEqual(refs[0].performer_class, "make_tracker")

    def test_offline_planner_parameter_is_not_a_role_argument(self):
        source = "production.easy_cast_and_build(rrt.plan)\n"
        _, refs = self.find(source, FakeOfflineProduction)
        self.assertEqual(refs, [])

    def test_fill_role_performer_is_found(self):
        source = "production.fill_role(kJointTrajectoryTracker, ArmourThing(plant))\n"
        _, refs = self.find(source, FakeTrackingProduction)
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].parameter, "fill_role")
        self.assertEqual(refs[0].performer_class, "ArmourThing")

    def test_unknown_production_variable_is_ignored(self):
        tree = ast.parse("other.easy_cast_and_build(tracker=t)\n")
        self.assertEqual(self.manager.find_role_arguments(tree, {"production": FakeOnlineProduction}), [])


class RoleArgumentReplacementTest(unittest.TestCase):
    def setUp(self):
        self.manager = BromRestagingManager(output_dir=Path("unused"))
        patcher = patch.object(restaging_module, "production_role_names", fake_role_names)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.armour = get_curated_performer("armour").to_option("production")

    def swap(self, source, production_class, role="JointTrajectoryTracker"):
        tree = ast.parse(source)
        refs = self.manager.find_role_arguments(tree, {"production": production_class})
        ref = next(r for r in refs if r.role == role)
        return ast.unparse(self.manager.replace_role_argument_in_ast(tree, ref, self.armour))

    def test_keyword_argument_gets_the_curated_performer(self):
        out = self.swap(SCRIPT, FakeOnlineProduction)
        self.assertIn("tracker=saphira_armour", out)
        self.assertIn(
            "from brom_drake.productions.roles.performers import load_performer_factory", out
        )
        self.assertIn("load_performer_factory('JointTrajectoryTracker', 'armour')", out)
        # The performer is built right before the call, after the scene is ready
        self.assertLess(out.index("saphira_armour = "), out.index("easy_cast_and_build("))
        self.assertLess(out.index("production.prepare_scene()"), out.index("saphira_armour = "))
        compile(out, "<swapped>", "exec")

    def test_missing_keyword_is_added(self):
        source = "production.easy_cast_and_build(with_watcher=True)\n"
        out = self.swap(source, FakeOnlineProduction)
        self.assertIn("easy_cast_and_build(with_watcher=True, tracker=saphira_armour)", out)

    def test_positional_argument_is_replaced_in_place(self):
        source = "production.easy_cast_and_build(make_tracker(production), with_watcher=True)\n"
        out = self.swap(source, FakeTrackingProduction)
        self.assertIn("easy_cast_and_build(saphira_armour, with_watcher=True)", out)

    def test_fill_role_performer_is_replaced(self):
        source = "if True:\n    production.fill_role(kJointTrajectoryTracker, Old(plant))\n"
        out = self.swap(source, FakeTrackingProduction)
        self.assertIn("production.fill_role(kJointTrajectoryTracker, saphira_armour)", out)
        compile(out, "<swapped>", "exec")


class CuratedPerformerTest(unittest.TestCase):
    def test_every_entry_is_pinned_and_hashed_or_ships_with_brom_drake(self):
        for performer in CURATED_PERFORMERS:
            with self.subTest(performer=performer.name):
                self.assertIn(performer.role, ROLE_PARAMETERS.values())
                if performer.package == "brom_drake":
                    self.assertFalse(performer.needs_install)
                    continue
                self.assertRegex(performer.version, r"^\d+(\.\d+)*$")
                self.assertGreater(len(performer.sha256), 0)
                for digest in performer.sha256:
                    self.assertRegex(digest, r"^[0-9a-f]{64}$")
                line = performer.requirement_line()
                self.assertTrue(line.startswith(f"{performer.package}=={performer.version} "))
                self.assertEqual(line.count("--hash=sha256:"), len(performer.sha256))

    def test_names_are_unique_within_a_role(self):
        pairs = [(p.role, p.name) for p in CURATED_PERFORMERS]
        self.assertEqual(len(pairs), len(set(pairs)))

    def test_armour_is_listed_for_the_tracker_role(self):
        names = [p.name for p in performers_for_role("JointTrajectoryTracker")]
        self.assertEqual(names[:2], ["inverse_dynamics", "armour"])
        self.assertEqual(
            get_curated_performer("armour").requirement, "brom-robust-tracking-ideas==0.1.0"
        )
        with self.assertRaises(KeyError):
            get_curated_performer("armour", role="OnlineMotionPlanner")

    def test_current_performer_is_recognised(self):
        role = "JointTrajectoryTracker"
        self.assertEqual(curated_performer_for_class(role, "InverseDynamicsTracker").name, "inverse_dynamics")
        self.assertEqual(curated_performer_for_class(role, "RobustTrackingArmController").name, "armour")
        self.assertEqual(curated_performer_for_class(role, None, None).name, "inverse_dynamics")
        self.assertIsNone(curated_performer_for_class(role, "make_tracker", "make_tracker(production)"))


class ActorListingTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(restaging_module, "production_role_names", fake_role_names)
        patcher.start()
        self.addCleanup(patcher.stop)
        finder = patch.object(
            BromRestagingManager,
            "find_production_instances",
            lambda self, tree: [_Ref("production", FakeOnlineProduction)],
        )
        finder.start()
        self.addCleanup(finder.stop)

    def test_role_targets_list_curated_alternatives_and_resolve(self):
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "starter.py"
            script.write_text(SCRIPT)
            actors = find_alternative_actors_for_production(script)
            tracker = next(a for a in actors if a["role"] == "JointTrajectoryTracker")
            # The script casts the default tracker, so only ARMOUR is an alternative
            self.assertEqual([alt["name"] for alt in tracker["alternatives"]], ["armour"])
            alternative = tracker["alternatives"][0]
            self.assertEqual(alternative["package_requirement"], "brom-robust-tracking-ideas==0.1.0")
            json.dumps(actors)  # matrix outputs are JSON

            resolved = build_remote_actor_resolver(script)(tracker["cast_call_index"], "armour")
            self.assertEqual(resolved["role"], "JointTrajectoryTracker")
            self.assertEqual(resolved["variable_name"], "saphira_armour")


class _Ref:
    def __init__(self, variable_name, production_class):
        self.variable_name = variable_name
        self.production_class = production_class


if __name__ == "__main__":
    unittest.main()
