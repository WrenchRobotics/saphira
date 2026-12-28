"""
Tests the simulation settings Saphira applies to each case: the production's suggestion for the
case's robot and cast, unless the case or the script sets the field itself.
"""

import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

import saphirapy.scenarios as scenarios_module
from saphirapy.fanout import ScenarioUnavailable
from saphirapy.github_actions_contracts import build_summary, finalize_result_payload
from saphirapy.simulation_settings import (
    case_performers,
    names_the_script_sets,
    resolve_simulation_settings,
    simulation_field_names,
)


class Setting:
    def __init__(self, value, reason):
        self.value, self.reason = value, reason


class FakeScenario:
    @staticmethod
    def schema():
        return {
            "fields": [
                {"name": "arm", "subject": "robot"},
                {"name": "time_step", "subject": "simulation"},
                {"name": "table_height", "subject": "environment"},
            ]
        }


class FakeProduction:
    Scenario = FakeScenario
    calls = []

    def __init__(self, meshcat_port_number=None, time_step=1e-3, arm="a"):
        pass

    @classmethod
    def suggested_simulation_settings(cls, scenario=None, performers=None):
        cls.calls.append((dict(scenario or {}), dict(performers or {})))
        if (performers or {}).get("JointTrajectoryTracker") == "armour":
            return {"time_step": Setting(2.5e-4, "suggested for armour on the arm")}
        return {"time_step": Setting(1e-3, "suggested for the arm")}


class OldProduction:
    """A production from a brom_drake without suggestions."""

    Scenario = FakeScenario


ARMOUR = {"name": "armour", "role": "JointTrajectoryTracker"}


def call(source):
    return ast.parse(source).body[0].value


class ResolveTest(unittest.TestCase):
    def test_the_suggestion_for_the_cast_is_applied(self):
        values, report = resolve_simulation_settings(FakeProduction, None, ARMOUR, call("P()"))
        self.assertEqual(values, {"time_step": 2.5e-4})
        self.assertEqual(
            report["time_step"],
            {"value": 2.5e-4, "reason": "suggested for armour on the arm", "source": "suggested"},
        )
        self.assertEqual(FakeProduction.calls[-1][1], {"JointTrajectoryTracker": "armour"})

    def test_the_case_scenario_is_passed_to_the_suggestion(self):
        resolve_simulation_settings(FakeProduction, {"arm": "b"}, None, None)
        self.assertEqual(FakeProduction.calls[-1], ({"arm": "b"}, {}))

    def test_a_case_that_sets_the_field_keeps_its_value(self):
        values, report = resolve_simulation_settings(
            FakeProduction, {"time_step": 5e-4}, ARMOUR, None
        )
        self.assertEqual(values, {})
        self.assertEqual(report["time_step"]["source"], "case")
        self.assertEqual(report["time_step"]["value"], 5e-4)
        self.assertEqual(report["time_step"]["suggested"]["value"], 2.5e-4)

    def test_a_script_that_sets_the_field_keeps_its_value(self):
        for source in ("P(meshcat_port_number=None, time_step=2e-3)", "P(None, 2e-3)"):
            with self.subTest(source=source):
                values, report = resolve_simulation_settings(
                    FakeProduction, None, ARMOUR, call(source)
                )
                self.assertEqual(values, {})
                self.assertEqual(report["time_step"]["source"], "script")

    def test_a_brom_drake_without_suggestions_changes_nothing(self):
        self.assertEqual(resolve_simulation_settings(OldProduction, None, ARMOUR, None), ({}, {}))

    def test_helpers(self):
        self.assertEqual(simulation_field_names(FakeProduction), {"time_step"})
        self.assertEqual(case_performers(ARMOUR), {"JointTrajectoryTracker": "armour"})
        self.assertEqual(case_performers({"name": "rrt"}), {})  # a planning algorithm
        self.assertEqual(case_performers(None), {})
        self.assertEqual(
            names_the_script_sets(call("P(arm='b')"), FakeProduction, {"time_step"}), set()
        )


class StartStateTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(scenarios_module, "production_scenario", lambda name: FakeScenario)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_start_state_cases_may_not_set_simulation_settings(self):
        with self.assertRaisesRegex(ScenarioUnavailable, "time_step"):
            scenarios_module.validate_start_state_scenario("Fake", {"time_step": 2e-3})

    def test_simulation_fields_are_not_a_start_state_subject(self):
        self.assertEqual(
            scenarios_module.scenario_subjects("Fake", {"arm": "b", "time_step": 2e-3}),
            frozenset({"robot"}),
        )


class SummaryTest(unittest.TestCase):
    def test_the_summary_lists_the_settings_each_case_ran_with(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            settings = {
                "production-CornellTech2": {"value": 1e-3, "reason": "suggested for the Kinova Gen3", "source": "suggested"},
                "actor-armour-1": {"value": 2.5e-4, "reason": "suggested for armour on the Kinova Gen3", "source": "suggested"},
                "actor-other-1": {"source": "script", "suggested": {"value": 1e-3, "reason": "x"}},
            }
            for name, entry in settings.items():
                path = directory / f"{name}.json"
                path.write_text(json.dumps({"simulation_settings": {"time_step": entry}}))
                finalize_result_payload(path, name, 0, 1.0, "")
            summary = build_summary(str(directory))
        self.assertIn("Simulation settings:", summary)
        self.assertIn(
            "- time_step = 0.00025 (suggested for armour on the Kinova Gen3): actor-armour-1", summary
        )
        self.assertIn("- time_step = 0.001 (suggested for the Kinova Gen3): production-CornellTech2", summary)
        self.assertIn("- time_step = as set (set by the script): actor-other-1", summary)


if __name__ == "__main__":
    unittest.main()
