"""Curated performers' generated code: extra factory arguments and variable names."""

import ast
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from saphirapy.fanout import RemoteActorUnavailable
from saphirapy.github_actions_contracts import (
    build_remote_actor_resolver,
    find_alternative_actors_for_production,
)
from saphirapy.productions import performer_registry
from saphirapy.productions.performer_registry import (
    CuratedPerformer,
    get_curated_performer,
    performers_for_role,
)
from saphirapy.productions.relationships import ALL_SUPPORTED_PRODUCTIONS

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


class RunsInTest(unittest.TestCase):
    """Performers that run only in some productions."""

    ROLE = "JointTrajectoryTracker"

    def test_names_for_each_production(self):
        everywhere = ["inverse_dynamics", "armour"]
        servo = ["position_command", "shaped_position_command"]
        for production, expected in [
            ("CornerTracking1", ["inverse_dynamics"] + servo),
            ("CircleCalibration1", everywhere),
            ("CornellTech2", everywhere),
            (None, everywhere),
        ]:
            with self.subTest(production=production):
                names = [p.name for p in performers_for_role(self.ROLE, production)]
                self.assertCountEqual(names, expected)

    def test_the_productions_named_are_supported(self):
        supported = {production.__name__ for production in ALL_SUPPORTED_PRODUCTIONS}
        for performer in performer_registry.CURATED_PERFORMERS:
            for names in (
                performer.productions or (),
                performer.excluded_productions,
                performer.max_time_steps,
            ):
                self.assertLessEqual(set(names), supported)

    def alternatives(self, production, tracker, extra=""):
        source = (
            f"from brom_drake.all import {production}, PositionCommandTracker\n"
            f"{extra}"
            f"production = {production}()\n"
            f"diagram, context = production.easy_cast_and_build({tracker})\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "script.py"
            script.write_text(source)
            ((target),) = find_alternative_actors_for_production(script)
        return [alternative["name"] for alternative in target["alternatives"]]

    def test_a_script_is_offered_only_what_runs_in_its_production(self):
        self.assertCountEqual(self.alternatives("CircleCalibration1", ""), ["armour"])
        self.assertCountEqual(
            self.alternatives("CornerTracking1", ""),
            ["position_command", "shaped_position_command"],
        )

    def test_a_script_with_its_own_shaper_is_compared_with_the_servo_alone(self):
        names = self.alternatives(
            "CornerTracking1",
            "tracker=PositionCommandTracker("
            "production.station.controller_plant, shaper=my_shaper)",
        )
        self.assertIn("position_command", names)
        self.assertIn("shaped_position_command", names)

    def test_only_a_performers_own_refusal_counts(self):
        unstable = f"{performer_registry.UNSTABLE_SERVO} at a time step of 0.004 s"
        servo, armour = ("position_command", self.ROLE), ("armour", self.ROLE)
        for swaps, error, expected in [
            ([servo], unstable, True),
            ([("bidirectional_rrt", None), servo], unstable, True),
            ([armour], unstable, False),
            ([("position_command", "OnlineMotionPlanner")], unstable, False),
            ([servo], "position_gain must be positive; received 0.", False),
            ([servo, armour], "the performer has no port called torque", False),
            ([servo], "", False),
            ([], unstable, False),
        ]:
            with self.subTest(swaps=swaps, error=error):
                self.assertEqual(performer_registry.cast_refusal(swaps, error), expected)

    def test_the_wrench_api_cannot_ask_for_one_that_does_not_run(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "script.py"
            script.write_text(
                "from brom_drake.all import CircleCalibration1\n"
                "production = CircleCalibration1()\n"
                "diagram, context = production.easy_cast_and_build()\n"
            )
            resolve = build_remote_actor_resolver(script)
            with self.assertRaisesRegex(RemoteActorUnavailable, "is not an alternative"):
                resolve(0, "position_command")
            self.assertEqual(resolve(0, "armour")["name"], "armour")


if __name__ == "__main__":
    unittest.main()
