"""
Cast cases that swap several cast targets at once, such as a production's planner and its tracker
(Phase 5 step 4): generating them, restaging them, remote references, environments and settings.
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
from saphirapy import performer_install
from saphirapy.cast_swaps import (
    MAX_COMBINED_CAST_CASES,
    MAX_SWAPS_PER_CASE,
    actor_swaps,
    combination_problem,
    combined_variant,
    swap_label,
)
from saphirapy.facade import _case_comparison_metadata
from saphirapy.fanout import (
    FanoutRemoteError,
    case_run_signature,
    normalize_fanout_case,
    prepare_remote_cases,
)
from saphirapy.github_actions_contracts import (
    build_cast_production_outputs,
    build_remote_actor_resolver,
    cast_case_status,
    combined_actor_swaps,
    find_alternative_actors_for_production,
    make_swap,
    swap_metadata,
)
from saphirapy.performer_install import (
    PerformerEnvironmentError,
    performer_for_case,
    performers_to_install,
)
from saphirapy.productions import performer_registry
from saphirapy.productions.performer_registry import CuratedPerformer, get_curated_performer
from saphirapy.report import MAX_MAP_ENTRIES, _metadata_value
from saphirapy.restage_and_run_production import apply_actor_swaps
from saphirapy.restaging import BromRestagingManager
from saphirapy.simulation_settings import performer_requirements
from saphirapy.syntax_tree.cast_member_option import CastMemberOption

from role_cast_test import SCRIPT, FakeOnlineProduction, _Ref, fake_role_parameters

ARMOUR_TRACKER = get_curated_performer("armour", "JointTrajectoryTracker")


def planner_entry(**kwargs):
    """ARMOUR's planner, from the same package and version as its tracker."""
    fields = dict(
        name="armour",
        role="OnlineMotionPlanner",
        package=ARMOUR_TRACKER.package,
        version=ARMOUR_TRACKER.version,
        sha256=ARMOUR_TRACKER.sha256,
        variable="saphira_armour_planner",
        max_time_steps={"FakeOnlineProduction": 5e-4},
    )
    fields.update(kwargs)
    return CuratedPerformer(**fields)


class MultiSwapTestCase(unittest.TestCase):
    """A script for a production with a planner and a tracker role, and a curated planner."""

    planner = planner_entry()

    def setUp(self):
        for patcher in (
            patch.object(restaging_module, "production_role_parameters", fake_role_parameters),
            patch.object(
                BromRestagingManager,
                "find_production_instances",
                lambda self, tree: [_Ref("production", FakeOnlineProduction)],
            ),
            patch.object(
                performer_registry,
                "CURATED_PERFORMERS",
                performer_registry.CURATED_PERFORMERS + (self.planner,),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.script = Path(directory.name) / "starter.py"
        self.script.write_text(SCRIPT)

    def outputs(self):
        detection = {
            "detected_production_class": "FakeOnlineProduction",
            "related_productions": ["FakeOnlineProduction"],
        }
        return build_cast_production_outputs(json.dumps(detection), self.script, False, True)

    def indices(self):
        actors = find_alternative_actors_for_production(self.script)
        return {actor["role"]: actor["cast_call_index"] for actor in actors}


class FirstArgumentAttributeTest(MultiSwapTestCase):
    """A role's performer passed first as an attribute (``holder.planner``) also looks like a
    planning algorithm (``planner.plan``); it is one cast target, the role's."""

    def write_call(self, setup, argument):
        self.script.write_text(
            "production = FakeOnlineProduction()\n"
            f"{setup}\n"
            f"diagram, context = production.easy_cast_and_build({argument}, tracker=None)\n"
        )

    def test_it_is_listed_once_as_the_role(self):
        for setup, argument in (
            ("holder = Holder()", "holder.planner"),
            # A known algorithm: its alternatives are functions, which cannot fill the role
            ("rrt = RRTConnectPlanner()", "rrt.performer"),
        ):
            with self.subTest(argument=argument):
                self.write_call(setup, argument)
                actors = find_alternative_actors_for_production(self.script)
                self.assertEqual(
                    [actor["role"] for actor in actors],
                    ["OnlineMotionPlanner", "JointTrajectoryTracker"],
                )
                names = {alt["name"] for actor in actors for alt in actor["alternatives"]}
                self.assertEqual(names, {"armour"})

    def test_the_planner_and_tracker_can_be_swapped_together(self):
        self.write_call("holder = Holder()", "holder.planner")
        swaps = combined_actor_swaps(find_alternative_actors_for_production(self.script))[0]
        tree = ast.parse(self.script.read_text())
        manager = BromRestagingManager(output_dir=self.script.parent)
        out = ast.unparse(apply_actor_swaps(manager, tree, swaps, len(manager.find_cast_targets(tree))))
        self.assertIn("easy_cast_and_build(saphira_armour_planner, tracker=saphira_armour)", out)


class GeneratedCombinationsTest(MultiSwapTestCase):
    def test_each_role_alone_then_both_together(self):
        cases = json.loads(self.outputs()["cast-productions-json"])
        names = [case["cast-production-name"] for case in cases]
        index = self.indices()
        planner, tracker = index["OnlineMotionPlanner"], index["JointTrajectoryTracker"]
        first, second = sorted((planner, tracker))
        self.assertEqual(
            names,
            [
                "production-FakeOnlineProduction",
                f"actor-armour-{planner}",
                f"actor-armour-{tracker}",
                f"actors-armour-{first}-armour-{second}",
            ],
        )
        combined = cases[-1]
        swaps = json.loads(combined["actor-variant-json"])
        self.assertEqual([swap["cast_call_index"] for swap in swaps], [first, second])
        self.assertEqual(
            {swap["variable_name"] for swap in swaps}, {"saphira_armour", "saphira_armour_planner"}
        )
        metadata = json.loads(combined["comparison-metadata-json"])
        self.assertEqual(metadata["comparison-type"], "actor")
        self.assertEqual(
            set(metadata["actor-name"].split(", ")), {"planner=armour", "tracker=armour"}
        )
        self.assertEqual(metadata["cast-call-index"], f"{first}, {second}")
        self.assertEqual(
            metadata["roles-changed"], ["JointTrajectoryTracker", "OnlineMotionPlanner"]
        )
        for index, parameter, role in (
            (planner, "planner", "OnlineMotionPlanner"),
            (tracker, "tracker", "JointTrajectoryTracker"),
        ):
            self.assertEqual(metadata[f"swap.{index}.actor"], "armour")
            self.assertEqual(metadata[f"swap.{index}.parameter"], parameter)
            self.assertEqual(metadata[f"swap.{index}.role"], role)

    def test_the_largest_case_reports_every_swap_whole(self):
        swaps = [
            {"name": "armour", "cast_call_index": index, "role": "JointTrajectoryTracker",
             "parameter": "tracker"}
            for index in range(MAX_SWAPS_PER_CASE)
        ]
        metadata = swap_metadata(swaps)
        self.assertLessEqual(len(metadata), MAX_MAP_ENTRIES)
        self.assertEqual(
            {key: _metadata_value(value) for key, value in metadata.items() if key.startswith("swap.")},
            {key: value for key, value in metadata.items() if key.startswith("swap.")},
        )

    def test_a_swap_without_a_role_reports_only_its_actor(self):
        metadata = swap_metadata([
            {"name": "rrt_connect", "cast_call_index": 0, "role": None},
            {"name": "armour", "cast_call_index": 1, "role": "JointTrajectoryTracker", "parameter": "tracker"},
        ])
        self.assertEqual(metadata["swap.0.actor"], "rrt_connect")
        self.assertNotIn("swap.0.role", metadata)
        self.assertNotIn("swap.0.parameter", metadata)

    def test_alternatives_hold_only_the_option_and_swaps_say_which_argument(self):
        for target in find_alternative_actors_for_production(self.script):
            for alternative in target["alternatives"]:
                CastMemberOption(**alternative)  # refuses any field that is not the option's
                swap = make_swap(target, alternative)
                self.assertEqual(swap["cast_call_index"], target["cast_call_index"])
                self.assertEqual(swap["parameter"], target["parameter"])

    def test_single_swap_cases_keep_their_shape(self):
        cases = json.loads(self.outputs()["cast-productions-json"])
        single = json.loads(cases[1]["actor-variant-json"])
        self.assertIsInstance(single, dict)
        self.assertEqual(single["name"], "armour")

    def test_many_targets_that_cannot_be_combined_are_searched_quickly(self):
        clashing = [
            {"cast_call_index": index, "alternatives": [{"name": "a", "variable_name": "same"}]}
            for index in range(100)
        ]
        with patch(
            "saphirapy.github_actions_contracts.combination_problem", wraps=combination_problem
        ) as check:
            self.assertEqual(combined_actor_swaps(clashing), [])
        # Every pair once, and no larger group, of which there are over four million
        self.assertEqual(check.call_count, 100 * 99 // 2)

    def test_the_search_stops_once_it_has_enough_cases(self):
        compatible = [
            {"cast_call_index": index, "alternatives": [{"name": f"a{n}"} for n in range(3)]}
            for index in range(100)
        ]
        with patch(
            "saphirapy.github_actions_contracts.combination_problem", wraps=combination_problem
        ) as check:
            self.assertEqual(len(combined_actor_swaps(compatible)), MAX_COMBINED_CAST_CASES)
        # Not all 44,550 compatible pairs
        self.assertEqual(check.call_count, MAX_COMBINED_CAST_CASES)

    def test_larger_groups_follow_pairs_in_target_order(self):
        targets = [
            {"cast_call_index": index, "alternatives": [{"name": name} for name in names]}
            for index, names in enumerate((["a"], ["b1", "b2"], ["c"]))
        ]
        self.assertEqual(
            [[swap["name"] for swap in swaps] for swaps in combined_actor_swaps(targets)],
            [["a", "b1"], ["a", "b2"], ["a", "c"], ["b1", "c"], ["b2", "c"],
             ["a", "b1", "c"], ["a", "b2", "c"]],
        )

    def test_combinations_are_capped(self):
        many = [
            {"cast_call_index": index, "alternatives": [{"name": f"a{index}-{n}"} for n in range(3)]}
            for index in range(4)
        ]
        combinations = combined_actor_swaps(many)
        self.assertEqual(len(combinations), MAX_COMBINED_CAST_CASES)
        self.assertTrue(all(len(swaps) == 2 for swaps in combinations))  # pairs come first


class IncompatibleCombinationsTest(MultiSwapTestCase):
    planner = planner_entry(package="another-planner", version="1.0.0", sha256=("0" * 64,))

    def test_performers_from_different_packages_are_not_combined(self):
        cases = json.loads(self.outputs()["cast-productions-json"])
        self.assertFalse(any(case["cast-production-name"].startswith("actors-") for case in cases))
        self.assertEqual(len(cases), 3)  # the baseline and each role alone


class SharedVariableTest(MultiSwapTestCase):
    planner = planner_entry(variable=None)  # saphira_armour, like the tracker

    def test_performers_in_the_same_variable_are_not_combined(self):
        cases = json.loads(self.outputs()["cast-productions-json"])
        self.assertEqual(len(cases), 3)


class RestageTest(MultiSwapTestCase):
    def test_both_roles_are_swapped_in_one_script(self):
        index = self.indices()
        resolve = build_remote_actor_resolver(self.script)
        swaps = actor_swaps(
            combined_variant(
                [
                    resolve(index["JointTrajectoryTracker"], "armour"),
                    resolve(index["OnlineMotionPlanner"], "armour"),
                ]
            )
        )
        manager = BromRestagingManager(output_dir=self.script.parent)
        tree = ast.parse(SCRIPT)
        out = ast.unparse(apply_actor_swaps(manager, tree, swaps, len(manager.find_cast_targets(tree))))
        self.assertIn("tracker=saphira_armour", out)
        self.assertIn("planner=saphira_armour_planner", out)
        self.assertIn("load_performer_factory('OnlineMotionPlanner', 'armour')", out)
        self.assertIn("load_performer_factory('JointTrajectoryTracker', 'armour')", out)
        # Both performers are built before the production is
        build = out.index("easy_cast_and_build(")
        self.assertLess(out.index("saphira_armour = "), build)
        self.assertLess(out.index("saphira_armour_planner = "), build)
        compile(out, "<swapped>", "exec")

    def test_a_repeated_cast_target_is_refused(self):
        tracker = self.indices()["JointTrajectoryTracker"]
        swap = build_remote_actor_resolver(self.script)(tracker, "armour")
        manager = BromRestagingManager(output_dir=self.script.parent)
        tree = ast.parse(SCRIPT)
        with self.assertRaises(ValueError):
            apply_actor_swaps(manager, tree, [swap, swap], len(manager.find_cast_targets(tree)))


class RemoteReferencesTest(MultiSwapTestCase):
    def remote(self, actor_variant):
        case = {
            "case-id": "wrench-combined",
            "production-class": "FakeOnlineProduction",
            "actor-variant-json": json.dumps(actor_variant),
        }
        return prepare_remote_cases([case], build_remote_actor_resolver(self.script))

    def test_a_remote_case_may_name_a_combination(self):
        index = self.indices()
        (case,), warnings = self.remote(
            [
                {"cast_call_index": index["JointTrajectoryTracker"], "actor": "armour"},
                {"cast_call_index": index["OnlineMotionPlanner"], "actor": "armour"},
            ]
        )
        self.assertEqual(warnings, [])
        swaps = json.loads(case["actor-variant-json"])
        self.assertEqual(
            [swap["cast_call_index"] for swap in swaps], sorted(index.values())
        )  # sorted, so it matches the local case
        self.assertIn("instantiation_code", swaps[0])  # expanded from the local registry

    def test_a_remote_cast_is_described_by_the_swaps_it_makes(self):
        index = self.indices()
        planner, tracker = index["OnlineMotionPlanner"], index["JointTrajectoryTracker"]
        one = {"cast_call_index": tracker, "actor": "armour"}
        both = [{"cast_call_index": planner, "actor": "armour"}, one]
        for actor_variant, sent, name, cast_call in (
            (one, None, "armour", tracker),
            (both, None, "planner=armour, tracker=armour", f"{planner}, {tracker}"),
            (
                both,
                {"comparison-type": "production", "actor-name": "other", "swap.7.actor": "other",
                 "description": "ARMOUR for both"},
                "planner=armour, tracker=armour",
                f"{planner}, {tracker}",
            ),
        ):
            with self.subTest(sent=sent, name=name):
                (case,), _ = self.remote(actor_variant)
                if sent is not None:
                    case["comparison-metadata-json"] = json.dumps(sent)
                metadata = _case_comparison_metadata(normalize_fanout_case(case, 0))
                self.assertEqual(metadata["comparison-type"], "actor")
                self.assertEqual(metadata["actor-name"], name)
                self.assertEqual(metadata["cast-call-index"], cast_call)
                self.assertNotIn("swap.7.actor", metadata)
                self.assertEqual(metadata.get("description"), (sent or {}).get("description"))

    def test_a_remote_case_may_give_its_actor_as_null(self):
        (case,), warnings = self.remote(None)
        self.assertEqual(case["actor-variant-json"], "null")
        self.assertEqual(warnings, [])
        self.assertEqual(performers_to_install([case]), [])
        normalized = normalize_fanout_case(case, 0)
        self.assertIsNone(_case_comparison_metadata(normalized))
        # Not a cast: it repeats the baseline, and its failure is the script's
        plain = normalize_fanout_case({**case, "actor-variant-json": ""}, 0)
        self.assertEqual(case_run_signature(normalized), case_run_signature(plain))
        self.assertEqual(cast_case_status("failed", normalized, cast_built=True), "failed")

    def test_local_casts_keep_the_metadata_they_were_built_with(self):
        for case in json.loads(self.outputs()["cast-productions-json"]):
            with self.subTest(case=case["cast-production-name"]):
                self.assertEqual(
                    _case_comparison_metadata(case), json.loads(case["comparison-metadata-json"])
                )

    def test_malformed_combinations_are_refused(self):
        index = self.indices()
        tracker = {"cast_call_index": index["JointTrajectoryTracker"], "actor": "armour"}
        for bad in (
            [tracker],  # a list of one
            [tracker, tracker],  # one cast target twice
            [tracker, {**tracker, "cast_call_index": 5}, {**tracker, "cast_call_index": 6},
             {**tracker, "cast_call_index": 7}, {**tracker, "cast_call_index": 8}],
            [tracker, {"cast_call_index": 9, "actor": "armour", "instantiation_code": "x"}],
            [tracker, "armour"],
        ):
            with self.subTest(bad=bad), self.assertRaises(FanoutRemoteError):
                self.remote(bad)

    def test_an_unknown_actor_in_a_combination_skips_the_case(self):
        index = self.indices()
        cases, warnings = self.remote(
            [
                {"cast_call_index": index["JointTrajectoryTracker"], "actor": "armour"},
                {"cast_call_index": index["OnlineMotionPlanner"], "actor": "nobody"},
            ]
        )
        self.assertEqual(cases, [])
        self.assertEqual(len(warnings), 1)


class IncompatibleRemoteTest(MultiSwapTestCase):
    planner = planner_entry(package="another-planner", version="1.0.0", sha256=("0" * 64,))

    def test_a_remote_combination_that_cannot_share_a_run_is_skipped(self):
        index = self.indices()
        case = {
            "production-class": "FakeOnlineProduction",
            "actor-variant-json": json.dumps(
                [
                    {"cast_call_index": index["JointTrajectoryTracker"], "actor": "armour"},
                    {"cast_call_index": index["OnlineMotionPlanner"], "actor": "armour"},
                ]
            ),
        }
        cases, warnings = prepare_remote_cases([case], build_remote_actor_resolver(self.script))
        self.assertEqual(cases, [])
        self.assertIn("different packages", warnings[0])


class EnvironmentTest(MultiSwapTestCase):
    def combined_case(self):
        index = self.indices()
        resolve = build_remote_actor_resolver(self.script)
        return {
            "actor-variant-json": json.dumps(
                combined_variant(
                    [
                        resolve(index["JointTrajectoryTracker"], "armour"),
                        resolve(index["OnlineMotionPlanner"], "armour"),
                    ]
                )
            )
        }

    def test_one_package_means_one_environment(self):
        case = self.combined_case()
        self.assertEqual([p.requirement for p in performers_to_install([case])], [ARMOUR_TRACKER.requirement])
        self.assertEqual(performer_for_case(case).requirement, ARMOUR_TRACKER.requirement)

    def test_the_smallest_time_step_wins(self):
        case = self.combined_case()
        requirements = performer_requirements(FakeOnlineProduction, case["actor-variant-json"])
        self.assertEqual(requirements["time_step"][0], 5e-4)
        self.assertIn("armour", requirements["time_step"][1])

    def test_packages_that_differ_have_no_environment(self):
        other = planner_entry(package="another-planner", version="1.0.0", sha256=("0" * 64,))
        case = {
            "actor-variant-json": json.dumps(
                [
                    {"cast_call_index": 0, "name": "armour", "role": "JointTrajectoryTracker"},
                    {"cast_call_index": 1, "name": "armour", "role": "OnlineMotionPlanner"},
                ]
            )
        }
        with patch.object(
            performer_registry,
            "CURATED_PERFORMERS",
            performer_registry.CURATED_PERFORMERS[:-1] + (other,),
        ):
            self.assertEqual(len(performers_to_install([case])), 2)
            with self.assertRaises(PerformerEnvironmentError):
                performer_for_case(case)
            environments = performer_install.PerformerEnvironments()
            with self.assertRaises(PerformerEnvironmentError):
                environments.interpreter_for(case)


class SwapHelpersTest(unittest.TestCase):
    def test_actor_swaps_reads_every_shape(self):
        self.assertEqual(actor_swaps(""), [])
        self.assertEqual(actor_swaps(None), [])
        self.assertEqual(actor_swaps("null"), [])
        self.assertEqual(actor_swaps('{"name": "a"}'), [{"name": "a"}])
        self.assertEqual(actor_swaps([{"name": "a"}, {"name": "b"}]), [{"name": "a"}, {"name": "b"}])
        with self.assertRaises(ValueError):
            actor_swaps('"armour"')

    def test_labels_name_the_role(self):
        self.assertEqual(swap_label({"name": "armour", "parameter": "tracker"}), "tracker=armour")
        self.assertEqual(
            swap_label({"name": "armour", "parameter": "fill_role", "role": "JointTrajectoryTracker"}),
            "JointTrajectoryTracker=armour",
        )
        self.assertEqual(swap_label({"name": "bidirectional_rrt"}), "bidirectional_rrt")

    def test_one_swap_keeps_the_variant_shape(self):
        self.assertEqual(combined_variant([{"cast_call_index": 0, "name": "a"}]), {"cast_call_index": 0, "name": "a"})
        self.assertEqual(
            [s["cast_call_index"] for s in combined_variant(
                [{"cast_call_index": 2, "name": "a"}, {"cast_call_index": 0, "name": "b"}]
            )],
            [0, 2],
        )
        with self.assertRaises(ValueError):
            combined_variant([])

    def test_combination_problems(self):
        self.assertIsNone(combination_problem([{"variable_name": "a"}, {"variable_name": "b"}]))
        self.assertIn("same variable", combination_problem([{"variable_name": "a"}, {"variable_name": "a"}]))
        self.assertIn(
            "different packages",
            combination_problem(
                [{"package_requirement": "x==1"}, {"package_requirement": "y==1"}]
            ),
        )


if __name__ == "__main__":
    unittest.main()
