"""Curated performers' generated code: extra factory arguments and variable names."""

import ast
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from saphirapy.productions import performer_registry
from saphirapy.productions.performer_registry import CuratedPerformer, get_curated_performer

OBSTACLES = (
    "obstacles=[({production}.obstacle_center, {production}.obstacle_size)] "
    "if hasattr({production}, 'obstacle_center') else []"
)


def planner_entry(**kwargs):
    return CuratedPerformer(
        name="armour",
        role="OnlineMotionPlanner",
        package="brom-robust-tracking-ideas",
        extra_arguments=(OBSTACLES,),
        variable="saphira_armour_planner",
        **kwargs,
    )


class ToOptionTest(unittest.TestCase):
    def run_option(self, option, production):
        """Runs the generated code with a stand-in factory; returns what the factory got."""
        calls = []

        def load_performer_factory(role, name):
            def factory(*args, **kwargs):
                calls.append((role, name, args, kwargs))
                return "performer"

            return factory

        namespace = {"load_performer_factory": load_performer_factory, "scene": production}
        exec(compile(option.instantiation_code, "<option>", "exec"), namespace)
        return calls, namespace

    def production(self, **attributes):
        station = SimpleNamespace(controller_plant="plant", controller_arm="arm")
        return SimpleNamespace(station=station, **attributes)

    def test_extra_arguments_read_the_production(self):
        option = planner_entry().to_option("scene")
        ast.parse(option.instantiation_code)
        calls, namespace = self.run_option(
            option, self.production(obstacle_center=[1, 2, 3], obstacle_size=[0.1, 0.1, 1])
        )
        ((role, name, args, kwargs),) = calls
        self.assertEqual((role, name, args), ("OnlineMotionPlanner", "armour", ("plant", "arm")))
        self.assertEqual(kwargs, {"obstacles": [([1, 2, 3], [0.1, 0.1, 1])]})
        self.assertEqual(namespace["saphira_armour_planner"], "performer")

    def test_extra_arguments_without_what_they_read(self):
        calls, _ = self.run_option(planner_entry().to_option("scene"), self.production())
        self.assertEqual(calls[0][3], {"obstacles": []})

    def test_without_extra_arguments_the_call_is_unchanged(self):
        code = (
            get_curated_performer("armour", "JointTrajectoryTracker")
            .to_option("production")
            .instantiation_code
        )
        self.assertTrue(code.endswith("    production.station.controller_arm,\n)"))
        self.assertIn("saphira_armour = ", code)

    def test_variable_defaults_to_the_name(self):
        entry = CuratedPerformer(
            name="inverse_dynamics", role="JointTrajectoryTracker", package="brom_drake"
        )
        self.assertEqual(entry.variable_name(), "saphira_inverse_dynamics")
        self.assertEqual(planner_entry().variable_name(), "saphira_armour_planner")

    def test_same_name_in_two_roles_is_found_by_role(self):
        with patch.object(
            performer_registry,
            "CURATED_PERFORMERS",
            performer_registry.CURATED_PERFORMERS + (planner_entry(),),
        ):
            self.assertEqual(
                get_curated_performer("armour", "OnlineMotionPlanner").variable_name(),
                "saphira_armour_planner",
            )
            self.assertEqual(
                get_curated_performer("armour", "JointTrajectoryTracker").variable_name(),
                "saphira_armour",
            )


if __name__ == "__main__":
    unittest.main()
