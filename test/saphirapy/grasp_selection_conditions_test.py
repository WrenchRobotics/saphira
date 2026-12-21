"""Conditions cases that choose GraspSelection1's object from its YCB catalog (brom_drake 1.2).

A remote case names an object by a choice ID such as ``"ycb_009_gelatin_box"``. The ID is the
only kind of string a scenario may carry: Saphira checks its shape, brom_drake's
``Scenario.validate`` checks that the production declares it, and ``constructor_kwargs`` maps it
to a ``package://`` URL on the runner, so a URL or path never travels.
"""

import ast
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import brom_drake.productions.all as brom_all
from brom_drake.productions.scenario_presets import DRAKE_YCB_OBJECT_URLS

from saphirapy.facade import _run_case
from saphirapy.fanout import API_KEY_ENV, FanoutRemoteError, resolve_fanout
from saphirapy.detect_production_map import detect_production_mapping
from saphirapy.github_actions_contracts import (
    build_cast_production_outputs,
    build_summary,
    finalize_result_payload,
)
from saphirapy.restaging import BromRestagingManager
from saphirapy.scenarios import scenario_metadata, validate_scenario, with_scenario_metadata

ENDPOINT = "https://fanout.example.test/v1/saphira/fanout"
TOKEN = "wrk_live_abcdefgh_" + "s" * 43
GRASP_DEMO = (
    Path(__file__).resolve().parents[1] / "data" / "grasp_selection_test" / "ycb_grasp_demo.py"
)
EXAMPLE = Path(__file__).resolve().parents[2] / "src" / "examples" / "grasping2" / "ycb_grasp.py"


def drake_models_available() -> bool:
    """Resolving a drake_models URL downloads Drake's models archive the first time."""
    try:
        from brom_drake.utils.model_files import resolve_model_path

        resolve_model_path(next(iter(DRAKE_YCB_OBJECT_URLS.values())))
        return True
    except Exception:
        return False


class Opener:
    status = 200

    def __init__(self, cases):
        self.body = json.dumps({"cases": cases}).encode("utf-8")

    def __call__(self, request, timeout):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


def grasp_case(scenario, case_id="wrench-grasp-object"):
    return {
        "case-id": case_id,
        "production-class": "GraspSelection1",
        "actor-variant-json": "",
        "scenario-json": json.dumps(scenario),
        "comparison-metadata-json": json.dumps({"comparison-type": "conditions"}),
        "source": "wrench",
    }


LOCAL_BASELINE = {
    "case-id": "production-GraspSelection1",
    "production-class": "GraspSelection1",
    "actor-variant-json": "",
}


class RemoteChoiceTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        os.environ.pop(API_KEY_ENV, None)
        self.addCleanup(patcher.stop)

    def resolve(self, cases, validator=validate_scenario):
        return resolve_fanout(
            [LOCAL_BASELINE],
            source="remote",
            endpoint=ENDPOINT,
            token=TOKEN,
            opener=Opener(cases),
            scenario_validator=validator,
        )

    def test_catalog_ids_run_unchanged(self):
        cases = [
            grasp_case({"path_to_object": object_id}, case_id=f"wrench-{index}")
            for index, object_id in enumerate(sorted(DRAKE_YCB_OBJECT_URLS))
        ]
        resolution = self.resolve(cases)

        self.assertEqual(resolution.warnings, [])
        self.assertEqual(
            [json.loads(case["scenario-json"]) for case in resolution.cases[1:]],
            [{"path_to_object": object_id} for object_id in sorted(DRAKE_YCB_OBJECT_URLS)],
        )

    def test_ids_mix_with_other_values(self):
        resolution = self.resolve(
            [grasp_case({"path_to_object": "ycb_009_gelatin_box", "grasp_gripper_command": [0.8]})]
        )

        self.assertEqual(resolution.warnings, [])
        self.assertEqual(
            json.loads(resolution.cases[-1]["scenario-json"]),
            {"grasp_gripper_command": [0.8], "path_to_object": "ycb_009_gelatin_box"},
        )

    def test_well_formed_ids_the_production_does_not_declare_are_skipped(self):
        # Drake ships the cracker box, but the 2F-85 cannot grasp it, so it is not in the catalog.
        resolution = self.resolve(
            [
                grasp_case({"path_to_object": "ycb_003_cracker_box"}, case_id="wrench-cracker"),
                grasp_case({"table_height": "ycb_009_gelatin_box"}, case_id="wrench-wrong-name"),
                grasp_case({"grasp_gripper_command": "ycb_009_gelatin_box"},
                           case_id="wrench-wrong-kind"),
            ]
        )

        self.assertEqual([case["case-id"] for case in resolution.cases],
                         ["production-GraspSelection1"])
        self.assertEqual(len(resolution.warnings), 3)
        self.assertIn("wrench-cracker", resolution.warnings[0])
        self.assertIn("ycb_009_gelatin_box", resolution.warnings[0])  # lists the valid IDs

    def test_paths_and_other_text_reject_the_response(self):
        malformed = [
            {"path_to_object": "package://drake_models/ycb/009_gelatin_box.sdf"},
            {"path_to_object": "../x"},
            {"path_to_object": "/etc/passwd"},
            {"path_to_object": "ycb_009_gelatin_box.sdf"},
            {"path_to_object": "YCB_009_GELATIN_BOX"},
            {"path_to_object": "_ycb"},
            {"path_to_object": ""},
            {"path_to_object": "a" * 65},
            {"path_to_object": "ycb 009"},
            {"path_to_object": "ycb_009_gelatin_box\n"},
            {"path_to_object": True},
            {"path_to_object": ["ycb_009_gelatin_box"]},
            {"grasp_gripper_command": [0.5, "ycb_009_gelatin_box"]},
            {"object_pose": {"xyz": ["ycb_a", 0.0, 0.0], "rpy": [0.0, 0.0, 0.0]}},
            {"object_pose": {"xyz": "ycb_a"}},
        ]
        validator = mock.Mock(side_effect=AssertionError("must not validate"))
        for scenario in malformed:
            with self.subTest(scenario=scenario):
                with self.assertRaises(FanoutRemoteError) as context:
                    self.resolve(
                        [grasp_case({"path_to_object": "ycb_009_gelatin_box"}),
                         grasp_case(scenario, case_id="wrench-bad")],
                        validator=validator,
                    )
                self.assertFalse(context.exception.retryable)
        validator.assert_not_called()

    def test_the_longest_id_has_64_characters(self):
        validator = mock.Mock(side_effect=lambda _production, values: values)
        resolution = self.resolve([grasp_case({"path_to_object": "a" * 64})], validator=validator)

        self.assertEqual(resolution.warnings, [])
        validator.assert_called_once()


class ChoiceMetadataTest(unittest.TestCase):
    def test_ids_are_reported_as_themselves(self):
        self.assertEqual(
            scenario_metadata({"path_to_object": "ycb_009_gelatin_box",
                               "grasp_gripper_command": [0.8]}),
            {"scenario.grasp_gripper_command": "[0.8]",
             "scenario.path_to_object": "ycb_009_gelatin_box"},
        )

    def test_conditions_table_shows_the_id_plainly(self):
        with TemporaryDirectory() as tmpdir:
            results = Path(tmpdir)
            finalize_result_payload(
                results / "production-GraspSelection1.json", "GraspSelection1", 0, 10.0, "",
                "production-GraspSelection1",
                {"comparison-type": "production", "actor-configuration": "current"},
            )
            finalize_result_payload(
                results / "wrench-soup.json", "GraspSelection1", 0, 11.0, "", "wrench-soup",
                with_scenario_metadata(
                    {"comparison-type": "conditions"},
                    json.dumps({"path_to_object": "ycb_005_tomato_soup_can"}),
                ),
            )

            summary = build_summary(str(results))

        conditions = summary.split("#### Start-State Comparison")[1].split("####")[0]
        self.assertIn(
            "| Start state | Defaults | path_to_object = ycb_005_tomato_soup_can |", conditions
        )


class GraspSelectionRestagingTest(unittest.TestCase):
    def setUp(self):
        self.manager = BromRestagingManager(output_dir=Path("unused"))
        self.tree = ast.parse(GRASP_DEMO.read_text())

    def test_the_production_is_found(self):
        refs = self.manager.find_production_instances(self.tree)

        self.assertEqual([ref.production_class for ref in refs], [brom_all.GraspSelection1])

    def test_a_plain_function_selector_is_not_a_cast_call(self):
        # Saphira swaps actors passed as methods (planner.plan); this script passes a function.
        self.assertEqual(self.manager.find_easy_cast_and_build_calls(self.tree), [])

    def test_positional_object_is_replaced_by_the_scenario(self):
        ref = self.manager.find_production_instances(self.tree)[0]
        production_class = brom_all.GraspSelection1
        tree = self.manager.replace_production_in_ast(self.tree, ref, production_class)
        values = validate_scenario("GraspSelection1", {"path_to_object": "ycb_005_tomato_soup_can"})

        out = self.manager.apply_scenario_in_ast(tree, ref, production_class, values)
        call = self.manager._node_at_path(out, ref.node_path).value

        self.assertEqual(call.args, [])
        self.assertEqual(
            ast.unparse(call),
            "GraspSelection1(gripper_choice=GripperType.Robotiq_2f_85, "
            "grasp_gripper_command=np.array([0.9]), meshcat_port_number=meshcat_port_number, "
            "config=config, **GraspSelection1.Scenario.constructor_kwargs("
            "{'path_to_object': 'ycb_005_tomato_soup_can'}))",
        )
        # The ID stays an ID in the restaged file; Brom maps it to its URL when the file runs.
        self.assertNotIn("package://", ast.unparse(call))

    def test_the_production_runs_as_the_baseline_without_related_productions(self):
        detection = detect_production_mapping(EXAMPLE)
        self.assertEqual(detection["status"], "ok")
        self.assertIsNone(detection["detected_parent_class"])
        self.assertEqual(detection["detected_production_class"], "GraspSelection1")

        outputs = build_cast_production_outputs(json.dumps(detection), EXAMPLE, True, True)

        cases = json.loads(outputs["cast-productions-json"])
        self.assertEqual([case["case-id"] for case in cases], ["production-GraspSelection1"])
        self.assertEqual(json.loads(outputs["alternative-productions-json"]), [])

    def test_the_example_is_found_too(self):
        tree = ast.parse(EXAMPLE.read_text())

        refs = self.manager.find_production_instances(tree)

        self.assertEqual([ref.production_class for ref in refs], [brom_all.GraspSelection1])


@unittest.skipUnless(drake_models_available(), "Drake's drake_models package could not be downloaded")
class GraspSelectionEndToEndTest(unittest.TestCase):
    """A remote case naming a YCB object is checked, restaged, run, and reported."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        os.environ.pop(API_KEY_ENV, None)
        self.addCleanup(patcher.stop)

    def test_remote_object_choice_runs(self):
        resolution = resolve_fanout(
            [LOCAL_BASELINE],
            source="remote",
            endpoint=ENDPOINT,
            token=TOKEN,
            opener=Opener([grasp_case({"path_to_object": "ycb_005_tomato_soup_can"},
                                      case_id="wrench-soup")]),
            scenario_validator=validate_scenario,
        )
        self.assertEqual(resolution.warnings, [])
        case = resolution.cases[-1]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            outcome = _run_case(case, str(GRASP_DEMO), str(root / "restaged"),
                                str(root / "results"), 600)

            self.assertEqual(outcome["status"], "passed", outcome.get("stderr-tail"))
            payload = json.loads(Path(outcome["result-json-path"]).read_text())
            self.assertEqual(payload["comparison_type"], "conditions")
            self.assertEqual(payload["scenario"], {"path_to_object": "ycb_005_tomato_soup_can"})
            restaged = Path(payload["restaged_file"]).read_text()
            self.assertIn(
                "GraspSelection1.Scenario.constructor_kwargs("
                "{'path_to_object': 'ycb_005_tomato_soup_can'})",
                restaged,
            )

            summary = build_summary(str(root / "results"))

        self.assertIn("path_to_object = ycb_005_tomato_soup_can", summary)


if __name__ == "__main__":
    unittest.main()
