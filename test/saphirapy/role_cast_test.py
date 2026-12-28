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


class FakeFillRoleProduction:
    """A production configured with fill_role calls before it is built."""

    def __init__(self, fail_in=None):
        self.fail_in = fail_in
        self.fill_count = 0

    def fill_role(self, role, performer):
        self.fill_count += 1
        if self.fail_in == f"fill{self.fill_count}":
            raise RuntimeError("could not fill role")

    def easy_cast_and_build(self, planner=None, tracker=None, with_watcher=False):
        if self.fail_in == "build":
            raise RuntimeError("could not build cast")
        return object()


class FakeOfflineProduction:
    """Stands in for CornellTech1: its planner is an offline planning function."""

    def easy_cast_and_build(self, planning_algorithm, with_watcher=False):
        pass


ROLES = {
    "FakeOnlineProduction": ["OnlineMotionPlanner", "JointTrajectoryTracker"],
    "FakeTrackingProduction": ["JointTrajectoryTracker"],
    "FakeFillRoleProduction": ["OnlineMotionPlanner", "JointTrajectoryTracker"],
    "FakeOfflineProduction": ["OfflineMotionPlanner"],
}


def fake_role_parameters(production_class):
    """What brom_drake older than 1.3.3 gives: the naming convention, for the listed roles."""
    roles = ROLES.get(production_class.__name__, [])
    return {parameter: role for parameter, role in ROLE_PARAMETERS.items() if role in roles}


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
        patcher = patch.object(restaging_module, "production_role_parameters", fake_role_parameters)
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
        # make_tracker is not defined in this script, so what it builds is unknown;
        # its name is not a class name
        self.assertIsNone(refs[0].performer_class)
        self.assertFalse(refs[0].uses_default)

    def resolve(self, source):
        _, refs = self.find(source, FakeTrackingProduction)
        self.assertEqual(len(refs), 1)
        return refs[0].performer_class, refs[0].uses_default

    def test_script_function_returning_a_class_is_followed(self):
        source = (
            "def make_tracker(production):\n"
            "    return InverseDynamicsTracker(production.station.controller_plant)\n"
            "production.easy_cast_and_build(make_tracker(production))\n"
        )
        self.assertEqual(self.resolve(source), ("InverseDynamicsTracker", False))

    def test_script_function_returning_none_means_the_default(self):
        source = (
            "def make_tracker(production):\n"
            "    return None\n"
            "production.easy_cast_and_build(tracker=make_tracker(production))\n"
        )
        self.assertEqual(self.resolve(source), (None, True))

    def test_explicit_none_and_missing_argument_mean_the_default(self):
        self.assertEqual(self.resolve("production.easy_cast_and_build(None)\n"), (None, True))
        self.assertEqual(self.resolve("production.easy_cast_and_build()\n"), (None, True))

    def test_variable_assigned_from_a_script_function_is_followed(self):
        source = (
            "def make_tracker(production):\n"
            "    def helper():\n"
            "        return 3\n"
            "    return RobustTrackingArmController(plant)\n"
            "tracker = make_tracker(production)\n"
            "production.easy_cast_and_build(tracker=tracker)\n"
        )
        self.assertEqual(self.resolve(source), ("RobustTrackingArmController", False))

    def test_unresolvable_performers_are_unknown(self):
        cases = [
            # returns that disagree
            "def make_tracker(p, x):\n    if x:\n        return None\n    return Armour(p)\n"
            "production.easy_cast_and_build(make_tracker(production, 1))\n",
            # an imported factory
            "production.easy_cast_and_build(create_performer(plant, arm))\n",
            # a factory returned by another call
            "production.easy_cast_and_build(load_performer_factory('R', 'armour')(plant, arm))\n",
        ]
        for source in cases:
            with self.subTest(source=source):
                self.assertEqual(self.resolve(source), (None, False))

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
        patcher = patch.object(restaging_module, "production_role_parameters", fake_role_parameters)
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


class CastBuiltMarkerTest(unittest.TestCase):
    """The restaged script records whether it got past building its cast."""

    SOURCE = (
        "def main(production, fail_in='nothing'):\n"
        "    if fail_in == 'setup':\n"
        "        raise RuntimeError('could not build the performer')\n"
        "    diagram = production.easy_cast_and_build(tracker=None)\n"
        "    if fail_in == 'simulation':\n"
        "        raise RuntimeError('diverged')\n"
        "    return diagram\n"
    )

    def setUp(self):
        self.manager = BromRestagingManager(output_dir=Path("unused"))
        patcher = patch.object(restaging_module, "production_role_parameters", fake_role_parameters)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_swapped(self, fail_in):
        tree = ast.parse(self.SOURCE)
        (target,) = self.manager.find_role_arguments(tree, {"production": FakeTrackingProduction})
        option = get_curated_performer("armour").to_option("production")
        option.instantiation_code = "saphira_armour = object()"
        swapped = ast.unparse(self.manager.replace_cast_target_in_ast(tree, target, option))
        namespace = {}
        exec(compile(swapped, "<swapped>", "exec"), namespace)
        try:
            namespace["main"](FakeTrackingProduction(), fail_in)
        except RuntimeError:
            pass
        return swapped, namespace.get(restaging_module.CAST_BUILT_FLAG, False)

    def run_fill_role_swapped(self, fail_in):
        source = (
            "def main(production):\n"
            "    production.fill_role(kJointTrajectoryTracker, OldTracker())\n"
            "    production.fill_role(kOnlineMotionPlanner, OldPlanner())\n"
            "    diagram = production.easy_cast_and_build()\n"
            "    if production.fail_in == 'simulation':\n"
            "        raise RuntimeError('diverged')\n"
            "    return diagram\n"
        )
        tree = ast.parse(source)
        targets = self.manager.find_role_arguments(
            tree, {"production": FakeFillRoleProduction}
        )
        target = next(ref for ref in targets if ref.parameter == "fill_role")
        option = get_curated_performer("armour").to_option("production")
        option.instantiation_code = "saphira_armour = object()"
        option.import_statements = []
        swapped = ast.unparse(self.manager.replace_cast_target_in_ast(tree, target, option))
        namespace = {
            "kJointTrajectoryTracker": "tracker",
            "kOnlineMotionPlanner": "planner",
            "OldTracker": lambda: object(),
            "OldPlanner": lambda: object(),
        }
        exec(compile(swapped, "<swapped>", "exec"), namespace)
        try:
            namespace["main"](FakeFillRoleProduction(fail_in))
        except RuntimeError:
            pass
        return swapped, namespace.get(restaging_module.CAST_BUILT_FLAG, False)

    def test_the_flag_is_set_right_after_the_cast_is_built(self):
        swapped, built = self.run_swapped("nothing")
        self.assertTrue(built)
        self.assertLess(swapped.index("easy_cast_and_build("), swapped.index(restaging_module.CAST_BUILT_FLAG))

    def test_a_failure_before_the_cast_is_built_leaves_the_flag_unset(self):
        self.assertFalse(self.run_swapped("setup")[1])

    def test_a_failure_in_simulation_comes_after_the_flag(self):
        self.assertTrue(self.run_swapped("simulation")[1])

    def test_fill_role_cast_is_marked_only_after_all_fills_and_build_succeed(self):
        swapped, built = self.run_fill_role_swapped("simulation")
        self.assertTrue(built)
        self.assertGreater(
            swapped.index(restaging_module.CAST_BUILT_FLAG),
            swapped.index("easy_cast_and_build("),
        )

    def test_a_failed_fill_or_build_leaves_the_marker_unset(self):
        for failure in ("fill1", "fill2", "build"):
            with self.subTest(failure=failure):
                self.assertFalse(self.run_fill_role_swapped(failure)[1])

    def test_ambiguous_role_fill_order_is_not_marked_as_built(self):
        sources = (
            "def main(production):\n"
            "    if condition:\n"
            "        production.fill_role(kJointTrajectoryTracker, OldTracker())\n"
            "    diagram = production.easy_cast_and_build()\n",
            "def main(production):\n"
            "    diagram = production.easy_cast_and_build()\n"
            "    production.fill_role(kJointTrajectoryTracker, OldTracker())\n",
            "def main(production):\n"
            "    production.fill_role(kJointTrajectoryTracker, OldTracker())\n"
            "    first = production.easy_cast_and_build()\n"
            "    second = production.easy_cast_and_build()\n",
        )
        for source in sources:
            with self.subTest(source=source):
                tree = ast.parse(source)
                target = next(
                    ref
                    for ref in self.manager.find_role_arguments(
                        tree, {"production": FakeFillRoleProduction}
                    )
                    if ref.parameter == "fill_role"
                )
                marked = self.manager.mark_cast_built(tree, target)
                self.assertNotIn(restaging_module.CAST_BUILT_FLAG, ast.unparse(marked))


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
                line = performer.lock[0].requirement_line()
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
        self.assertEqual(
            curated_performer_for_class(role, None, uses_default=True).name, "inverse_dynamics"
        )
        self.assertIsNone(curated_performer_for_class(role, None))
        self.assertIsNone(curated_performer_for_class(role, "SomeOtherTracker"))


class RoleParametersTest(unittest.TestCase):
    """Which argument fills which role: declared by brom_drake 1.3.3, guessed before it."""

    def test_declared_role_parameters_are_read_from_the_catalog(self):
        from brom_drake.productions.catalog import list_productions

        names = {info.name for info in list_productions()}
        if "CornellTech2" not in names:
            self.skipTest("needs brom_drake 1.3.3 or newer")
        from brom_drake.productions.all import CircleCalibration1, CornellTech2, ShelfPlanning1

        self.assertEqual(
            restaging_module.production_role_parameters(CornellTech2),
            {"planner": "OnlineMotionPlanner", "tracker": "JointTrajectoryTracker"},
        )
        self.assertEqual(
            restaging_module.production_role_parameters(CircleCalibration1),
            {"tracker": "JointTrajectoryTracker"},
        )
        self.assertEqual(restaging_module.production_role_parameters(ShelfPlanning1), {})

    def test_a_declared_parameter_with_any_name_is_found(self):
        class ControllerProduction:
            def easy_cast_and_build(self, controller=None, with_watcher=False):
                pass

        declared = {"controller": "JointTrajectoryTracker"}
        manager = BromRestagingManager(output_dir=Path("unused"))
        tree = ast.parse("production.easy_cast_and_build(controller=Armour(plant))\n")
        with patch.object(restaging_module, "production_role_parameters", lambda cls: declared):
            refs = manager.find_role_arguments(tree, {"production": ControllerProduction})
        self.assertEqual([(r.parameter, r.role) for r in refs], [("controller", "JointTrajectoryTracker")])

    def test_older_brom_drake_falls_back_to_the_naming_convention(self):
        class OldInfo:  # a catalog entry without role_parameters
            role_names = ["JointTrajectoryTracker"]

        with patch(
            "brom_drake.productions.catalog.get_production_info", lambda name: OldInfo()
        ):
            self.assertEqual(
                restaging_module.production_role_parameters(FakeTrackingProduction),
                {"tracker": "JointTrajectoryTracker"},
            )

    def test_a_production_outside_the_catalog_has_no_role_parameters(self):
        self.assertEqual(restaging_module.production_role_parameters(FakeOnlineProduction), {})


class ActorListingTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(restaging_module, "production_role_parameters", fake_role_parameters)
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
