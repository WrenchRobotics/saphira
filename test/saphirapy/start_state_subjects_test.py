"""Start-state cases narrowed by subject: vary: start-state.robot, .object, .environment (#45).

brom_drake 1.2.8 tags each Scenario field with the subject it changes. A start-state case's
subjects are those of the fields it sets, and a narrowed request keeps a case only if every one of
its subjects is chosen. The Wrench API filters the cases and says so; when it does not (an older
service), Saphira filters them itself.
"""

import json
import os
import unittest
from unittest import mock

from saphirapy.facade import Vary, build_fanout_context, parse_kinds, parse_vary
from saphirapy.fanout import API_KEY_ENV, ScenarioUnavailable, resolve_fanout
from saphirapy.scenarios import scenario_subjects, validate_scenario

ENDPOINT = "https://fanout.example.test/v1/saphira/fanout"
TOKEN = "wrk_live_abcdefgh_" + "s" * 43
NEAR_SHELF_POSE = {"xyz": [0.05, 1.05, 0.65], "wxyz": [0.7071, 0.0, 0.0, 0.7071]}


def case(case_id, scenario, production="ShelfPlanning1"):
    return {
        "case-id": case_id,
        "production-class": production,
        "actor-variant-json": "",
        "scenario-json": json.dumps(scenario),
        "comparison-metadata-json": json.dumps({"comparison-type": "conditions"}),
        "source": "wrench",
    }


ROBOT = case("wrench-robot", {"start_configuration": [0.0] * 6})
ENVIRONMENT = case("wrench-environment", {"shelf_pose": NEAR_SHELF_POSE})
OBJECT = case(
    "wrench-object", {"path_to_object": "ycb_009_gelatin_box"}, production="GraspSelection1"
)
# Made up: no seed yet sets fields of two subjects.
OBJECT_AND_ROBOT = case(
    "wrench-object-and-robot",
    {"path_to_object": "ycb_009_gelatin_box", "grasp_gripper_command": [0.8]},
    production="GraspSelection1",
)
PRODUCTION = {
    "case-id": "wrench-production",
    "production-class": "ChemLab1",
    "actor-variant-json": "",
    "source": "wrench",
}
REMOTE = [ROBOT, ENVIRONMENT, OBJECT, OBJECT_AND_ROBOT, PRODUCTION]
LOCAL_BASELINE = {
    "case-id": "production-ShelfPlanning1",
    "production-class": "ShelfPlanning1",
    "actor-variant-json": "",
}


class Opener:
    status = 200

    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


class ParseVaryTest(unittest.TestCase):
    def test_a_subject_asks_for_start_state_cases_of_that_subject(self):
        self.assertEqual(parse_vary("productions,start-state.object"),
                         Vary(["productions", "conditions"], ["object"]))

    def test_subjects_are_listed_once_in_a_fixed_order(self):
        vary = parse_vary("start-state.environment, start-state.robot,start-state.environment")

        self.assertEqual(vary, Vary(["conditions"], ["robot", "environment"]))

    def test_plain_start_state_asks_for_every_subject(self):
        self.assertEqual(parse_vary("start-state,start-state.robot"), Vary(["conditions"], None))
        self.assertEqual(parse_vary("conditions,start-state.robot"), Vary(["conditions"], None))

    def test_no_subject_means_no_narrowing(self):
        self.assertEqual(parse_vary("productions,casts"), Vary(["productions", "casts"], None))
        self.assertEqual(parse_vary(""), Vary(None, None))

    def test_parse_kinds_still_returns_the_kinds(self):
        self.assertEqual(parse_kinds("casts,start-state.robot"), ["casts", "conditions"])

    def test_unknown_subjects_are_refused_with_the_choices(self):
        for value in ("start-state.gripper", "start-state.", "start_state.robot", "conditions.robot"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "start-state.robot, start-state.object"):
                    parse_vary(value)

    def test_the_context_sends_the_subjects(self):
        context = build_fanout_context(
            {}, [], ["conditions"], {}, start_state_subjects=["robot", "object"]
        )

        self.assertEqual(context["start_state_subjects"], ["robot", "object"])
        self.assertNotIn("start_state_subjects", build_fanout_context({}, [], None, {}))


class ScenarioSubjectsTest(unittest.TestCase):
    def test_a_case_has_the_subjects_of_the_fields_it_sets(self):
        values = {"path_to_object": "ycb_009_gelatin_box", "grasp_gripper_command": [0.8]}

        self.assertEqual(scenario_subjects("GraspSelection1", values), {"object", "robot"})

    def test_goals_are_robot_and_shelves_are_environment(self):
        self.assertEqual(scenario_subjects("ShelfPlanning1", {"goal_configuration": [0.0] * 6}),
                         {"robot"})
        self.assertEqual(scenario_subjects("ShelfPlanning1", {"shelf_pose": NEAR_SHELF_POSE}),
                         {"environment"})

    def test_a_field_left_at_its_default_changes_nothing(self):
        values = {"start_pose": None, "shelf_pose": NEAR_SHELF_POSE}

        self.assertEqual(scenario_subjects("ShelfPlanning1", values), {"environment"})

    def test_a_production_without_a_scenario_is_unavailable(self):
        with self.assertRaises(ScenarioUnavailable):
            scenario_subjects("NotAProduction", {"table_height": 0.2})


class NarrowedFanoutTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        os.environ.pop(API_KEY_ENV, None)
        self.addCleanup(patcher.stop)

    def resolve(self, payload, subjects, resolver=scenario_subjects):
        context = {"fanout_kinds": ["productions", "conditions"]}
        if subjects is not None:
            context["start_state_subjects"] = subjects
        opener = Opener(payload)
        resolution = resolve_fanout(
            [LOCAL_BASELINE],
            source="remote",
            endpoint=ENDPOINT,
            token=TOKEN,
            context=context,
            opener=opener,
            scenario_validator=validate_scenario,
            subject_resolver=resolver,
        )
        return resolution, json.loads(opener.requests[0].data)

    @staticmethod
    def remote_ids(resolution):
        return [case["case-id"] for case in resolution.cases[1:]]

    def test_the_request_names_the_subjects(self):
        _, body = self.resolve({"cases": []}, ["object"])

        self.assertEqual(body["start_state_subjects"], ["object"])

    def test_a_service_that_filtered_is_trusted(self):
        # The service already left out what it filtered; Saphira keeps whatever it sent.
        payload = {"cases": [OBJECT_AND_ROBOT, PRODUCTION], "start_state_subjects": ["object"]}

        resolution, _ = self.resolve(payload, ["object"])

        self.assertEqual(self.remote_ids(resolution), ["wrench-object-and-robot", "wrench-production"])
        self.assertEqual(resolution.warnings, [])

    def test_an_older_service_is_filtered_by_saphira(self):
        resolution, _ = self.resolve({"cases": REMOTE}, ["object"])

        # The object-and-robot case also moves the robot, so it is left out.
        self.assertEqual(sorted(self.remote_ids(resolution)), ["wrench-object", "wrench-production"])
        self.assertEqual(resolution.remote_case_count, 2)

    def test_two_subjects_keep_cases_that_change_either_or_both(self):
        resolution, _ = self.resolve({"cases": REMOTE}, ["robot", "object"])

        self.assertEqual(
            sorted(self.remote_ids(resolution)),
            ["wrench-object", "wrench-object-and-robot", "wrench-production", "wrench-robot"],
        )

    def test_a_service_that_filtered_by_other_subjects_is_filtered_again(self):
        payload = {"cases": REMOTE, "start_state_subjects": ["robot", "object", "environment"]}

        resolution, _ = self.resolve(payload, ["environment"])

        self.assertEqual(sorted(self.remote_ids(resolution)),
                         ["wrench-environment", "wrench-production"])

    def test_without_subjects_nothing_is_filtered(self):
        resolution, body = self.resolve({"cases": REMOTE}, None)

        self.assertNotIn("start_state_subjects", body)
        self.assertEqual(len(self.remote_ids(resolution)), len(REMOTE))

    def test_cases_whose_subjects_cannot_be_found_are_skipped_with_a_warning(self):
        def unavailable(production, values):
            raise ScenarioUnavailable("no subjects here")

        resolution, _ = self.resolve({"cases": [ROBOT, PRODUCTION]}, ["robot"], unavailable)

        self.assertEqual(self.remote_ids(resolution), ["wrench-production"])
        self.assertEqual(resolution.warnings, ["Skipped remote case wrench-robot: no subjects here"])

    def test_malformed_echoes_count_as_no_filter(self):
        for echo in ([], ["gripper"], "object", None):
            with self.subTest(echo=echo):
                resolution, _ = self.resolve(
                    {"cases": REMOTE, "start_state_subjects": echo}, ["object"]
                )
                self.assertEqual(sorted(self.remote_ids(resolution)),
                                 ["wrench-object", "wrench-production"])


if __name__ == "__main__":
    unittest.main()
