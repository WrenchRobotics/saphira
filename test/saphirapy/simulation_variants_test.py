"""
`vary: simulation`: hidden, staging-only simulation variants of every seed case, applied after
fanout so remote seeds get them too, never sent to the Wrench API as a kind.
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

import os
import subprocess

import yaml

from saphirapy.facade import _case_comparison_metadata, parse_vary, with_simulation_variants
from saphirapy.facade import build_fanout_context
from saphirapy.fanout import (
    FanoutResolution,
    filter_start_state_cases,
    normalize_fanout_cases,
    prepare_remote_cases,
)
from saphirapy.github_actions_contracts import build_summary, finalize_result_payload
from saphirapy.simulation_variants import (
    MAX_SIMULATION_CASES,
    is_staging,
    parse_time_steps,
    link_simulation_seeds,
    script_sets_time_step,
    simulation_variants,
)

ACTION = Path(__file__).resolve().parents[2] / ".github" / "actions" / "saphira-run" / "action.yaml"

STAGING = "https://api-staging.wrenchrobotics.com"
PRODUCTION = "https://api.wrenchrobotics.com"


def seeds():
    """A local baseline, a local cast case, and a remote start-state case."""
    return normalize_fanout_cases(
        [
            {
                "case-id": "production-CornellTech2",
                "production-class": "CornellTech2",
                "actor-variant-json": "",
                "comparison-metadata-json": json.dumps({"comparison-type": "production"}),
                "source": "local",
            },
            {
                "case-id": "actor-armour-1",
                "production-class": "CornellTech2",
                "actor-variant-json": json.dumps(
                    {"cast_call_index": 1, "name": "armour", "role": "JointTrajectoryTracker"}
                ),
                "comparison-metadata-json": json.dumps({"comparison-type": "actor"}),
                "source": "local",
            },
            {
                "case-id": "wrench-start-1",
                "production-class": "CornellTech2",
                "actor-variant-json": "",
                "scenario-json": json.dumps({"obstacle_center": [0.1, 0.2, 0.3]}),
                "comparison-metadata-json": json.dumps({"comparison-type": "conditions"}),
                "source": "wrench",
            },
        ]
    )


def has_time_step(production):
    return production == "CornellTech2"


def armour_cap(production, actor_variant):
    return (5e-4, "armour needs at most 0.0005 s") if "armour" in actor_variant else None


class StagingOnlyTest(unittest.TestCase):
    def test_only_the_staging_api_is_staging(self):
        self.assertTrue(is_staging(STAGING))
        self.assertTrue(is_staging(STAGING + "/"))
        self.assertFalse(is_staging(PRODUCTION))
        self.assertFalse(is_staging("https://api-staging.wrenchrobotics.com.evil.example"))
        self.assertFalse(is_staging(None))

    def test_simulation_is_hidden_outside_staging(self):
        with self.assertRaisesRegex(ValueError, "Unknown vary values: simulation"):
            parse_vary("simulation", PRODUCTION)
        with self.assertRaisesRegex(ValueError, "Unknown vary values: simulation"):
            parse_vary("casts,simulation")
        # The error's list of choices doesn't mention it either
        try:
            parse_vary("simulation", PRODUCTION)
        except ValueError as error:
            self.assertNotIn("simulation", str(error).split("Choose from")[1])

    def test_simulation_is_not_a_kind_sent_to_the_wrench_api(self):
        vary = parse_vary("casts,simulation", STAGING)
        self.assertTrue(vary.simulation)
        self.assertEqual(vary.kinds, ["casts"])
        alone = parse_vary("simulation", STAGING)
        self.assertTrue(alone.simulation)
        self.assertIsNone(alone.kinds)  # the default seeds, as with an empty vary
        self.assertFalse(parse_vary("casts", STAGING).simulation)


class TimeStepsTest(unittest.TestCase):
    def test_a_list_of_seconds(self):
        self.assertEqual(parse_time_steps("1e-3, 5e-4,1e-3,"), [1e-3, 5e-4])

    def test_unset_means_no_sweep(self):
        self.assertEqual(parse_time_steps(None), [])
        self.assertEqual(parse_time_steps(""), [])

    def test_bad_values_are_refused(self):
        for raw in (" , ", "fast", "0", "-1e-3", "inf", "nan"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_time_steps(raw)


class VariantsTest(unittest.TestCase):
    def variants(self, steps=(1e-3, 2.5e-4), **kw):
        return simulation_variants(
            seeds(), list(steps), has_time_step=has_time_step, performer_cap=armour_cap, **kw
        )

    def test_every_seed_gets_its_variants(self):
        variants, warnings = self.variants()
        by_seed = {}
        for case in variants:
            metadata = json.loads(case["comparison-metadata-json"])
            self.assertEqual(metadata["comparison-type"], "simulation")
            by_seed.setdefault(metadata["seed-case"], []).append(metadata["time-step"])
        # The remote start-state seed too; the cast seed only within its performer's cap
        self.assertEqual(by_seed["production-CornellTech2"], [1e-3, 2.5e-4])
        self.assertEqual(by_seed["wrench-start-1"], [1e-3, 2.5e-4])
        self.assertEqual(by_seed["actor-armour-1"], [2.5e-4])
        self.assertTrue(any("larger than" in w for w in warnings))

    def test_a_variant_keeps_its_seed_and_sets_the_time_step(self):
        variants, _ = self.variants(steps=(2.5e-4,))
        start = next(c for c in variants if "wrench-start-1" in c["case-id"])
        self.assertEqual(
            json.loads(start["scenario-json"]),
            {"obstacle_center": [0.1, 0.2, 0.3], "time_step": 2.5e-4},
        )
        cast = next(c for c in variants if "actor-armour-1" in c["case-id"])
        self.assertIn("armour", cast["actor-variant-json"])
        self.assertEqual(cast["case-id"], "actor-armour-1-dt-0.00025")

    def test_a_seed_that_sets_its_own_time_step_gets_none(self):
        seed = dict(seeds()[0], **{"scenario-json": json.dumps({"time_step": 1e-3})})
        variants, _ = simulation_variants(
            [seed], [5e-4], has_time_step=has_time_step, performer_cap=armour_cap
        )
        self.assertEqual(variants, [])

    def test_productions_without_a_time_step_field_are_skipped_once(self):
        other = [dict(s, **{"production-class": "ChemLab1"}) for s in seeds()]
        variants, warnings = simulation_variants(
            other, [5e-4], has_time_step=has_time_step, performer_cap=armour_cap
        )
        self.assertEqual(variants, [])
        self.assertEqual(len(warnings), 1)

    def test_variants_are_capped(self):
        many = [dict(seeds()[0], **{"case-id": f"seed-{i}"}) for i in range(20)]
        variants, warnings = simulation_variants(
            many, [1e-3, 5e-4], has_time_step=has_time_step, performer_cap=armour_cap
        )
        self.assertEqual(len(variants), MAX_SIMULATION_CASES)
        self.assertTrue(any("left out 16" in w for w in warnings))

    def test_the_cap_is_shared_round_robin(self):
        # Many local seeds first and a remote one last: the remote one still gets a variant
        many = [dict(seeds()[0], **{"case-id": f"seed-{i}"}) for i in range(23)] + [seeds()[2]]
        variants, _ = simulation_variants(
            many, [1e-3, 5e-4], has_time_step=has_time_step, performer_cap=armour_cap
        )
        firsts = [json.loads(v["comparison-metadata-json"])["time-step"] for v in variants]
        self.assertEqual(firsts, [1e-3] * 24)
        self.assertIn("wrench-start-1-dt-0.001", [v["case-id"] for v in variants])

    def test_close_steps_keep_distinct_ids(self):
        variants, _ = simulation_variants(
            [seeds()[0]], [1e-4, 1.00001e-4, 1e-5],
            has_time_step=has_time_step, performer_cap=armour_cap,
        )
        ids = [v["case-id"] for v in variants]
        self.assertEqual(len(set(ids)), 3)
        self.assertIn("production-CornellTech2-dt-1e-05", ids)

    def test_a_variant_with_another_cases_id_is_reported(self):
        # Seeds whose IDs differ only in characters that are replaced make the same variant ID
        twins = [
            dict(seeds()[0], **{"case-id": "seed a"}),
            dict(seeds()[2], **{"case-id": "seed/a"}),
        ]
        resolution = FanoutResolution(cases=twins, source="local", remote_status="skipped")
        expanded, added, warnings = with_simulation_variants(resolution, [1e-3])
        self.assertEqual(added, 1)
        self.assertTrue(any("repeated another case's ID" in w for w in warnings))

    def test_the_real_checks_on_cornelltech2(self):
        # brom_drake's CornellTech2 has a time_step field, and ARMOUR's curated entry caps it
        variants, _ = simulation_variants(seeds(), [1e-3, 2.5e-4])
        self.assertGreater(len(variants), 0)


class ResolutionTest(unittest.TestCase):
    def test_remote_seeds_get_variants_after_fanout(self):
        resolution = FanoutResolution(
            cases=seeds(), source="remote", remote_status="ok", remote_case_count=1
        )
        expanded, added, warnings = with_simulation_variants(resolution, [2.5e-4])
        self.assertEqual(added, 3)
        self.assertEqual(len(expanded.cases), 6)
        self.assertEqual(expanded.remote_case_count, 1)  # still what the service sent
        self.assertIn(
            "wrench-start-1-dt-0.00025", [case["case-id"] for case in expanded.cases]
        )
        self.assertEqual(warnings, [])
        # Applied again, nothing is added: the variants set time_step (so they are not seeds),
        # and the seeds' variants are already there
        again, count_again, _ = with_simulation_variants(expanded, [2.5e-4])
        self.assertEqual(len(again.cases), len(expanded.cases))
        self.assertEqual(count_again, 3)  # the run's simulation cases, none new

    def test_no_time_steps_change_nothing(self):
        resolution = FanoutResolution(cases=seeds(), source="local", remote_status="skipped")
        self.assertEqual(with_simulation_variants(resolution, []), (resolution, 0, []))

    def test_a_script_that_sets_its_own_time_step_gets_none(self):
        resolution = FanoutResolution(cases=seeds(), source="local", remote_status="skipped")
        unchanged, added, warnings = with_simulation_variants(
            resolution, [2.5e-4], script_sets_time_step=True
        )
        self.assertEqual((unchanged, added), (resolution, 0))
        self.assertIn("sets time_step itself", warnings[0])

    def test_detecting_a_script_that_sets_the_time_step(self):
        with TemporaryDirectory() as tmpdir:
            script = Path(tmpdir) / "run.py"
            body = (
                "from brom_drake.productions import ChemLab1\n"
                "production = ChemLab1({})\n"
                "production.build_and_run()\n"
            )
            script.write_text(body.format("time_step=1e-3"))
            self.assertTrue(script_sets_time_step(script))
            script.write_text(body.format(""))
            self.assertFalse(script_sets_time_step(script))
            script.write_text("this is not python(")
            self.assertFalse(script_sets_time_step(script))


def served(step=2e-3, production="CornellTech2", scenario=None):
    """A simulation case as the Wrench API serves it (backend service.to_fanout_case)."""
    case_id = f"wrench-simulation-{production.lower()}-dt"
    return {
        "case-id": case_id,
        "production-class": production,
        "actor-variant-json": "",
        "scenario-json": json.dumps(scenario or {"time_step": step}, sort_keys=True),
        "cast-production-name": case_id,
        "artifact-name": f"matrix-result-{case_id}",
        "source": "wrench",
        "comparison-metadata-json": json.dumps(
            {"comparison-type": "simulation", "time-step": step, "actor-configuration": "current"},
            sort_keys=True,
        ),
    }


def refuse_scenarios(production, scenario):
    raise AssertionError("a simulation case's time step is not a start state")


class ServedSimulationCasesTest(unittest.TestCase):
    """The Wrench API's own simulation seeds, asked for with simulation_cases."""

    def test_the_request_asks_for_them_only_with_vary_simulation(self):
        detection = {"detected_production_class": "CornellTech2"}
        self.assertTrue(build_fanout_context(detection, [], simulation_cases=True)["simulation_cases"])
        self.assertNotIn("simulation_cases", build_fanout_context(detection, []))

    def test_accepted_when_asked_for_without_the_start_state_check(self):
        cases, warnings = prepare_remote_cases(
            [served()], scenario_validator=refuse_scenarios, simulation_cases=True
        )
        self.assertEqual((len(cases), warnings), (1, []))

    def test_skipped_when_the_run_did_not_ask(self):
        cases, warnings = prepare_remote_cases([served()], scenario_validator=refuse_scenarios)
        self.assertEqual(cases, [])
        self.assertIn("did not ask for them", warnings[0])

    def test_a_scenario_that_is_not_just_a_time_step_is_skipped(self):
        for scenario in ({"time_step": 2e-3, "obstacle": 1}, {"time_step": 0.5}, {"time_step": 0}):
            with self.subTest(scenario=scenario):
                cases, warnings = prepare_remote_cases(
                    [served(scenario=scenario)], scenario_validator=refuse_scenarios,
                    simulation_cases=True,
                )
                self.assertEqual(cases, [])
                self.assertEqual(len(warnings), 1)

    def test_the_start_state_filter_keeps_them(self):
        kept, warnings = filter_start_state_cases(
            [served()], frozenset({"object"}), subject_resolver=refuse_scenarios
        )
        self.assertEqual((len(kept), warnings), (1, []))

    def test_linked_to_the_runs_matching_case(self):
        linked = link_simulation_seeds([*seeds(), served()])
        metadata = json.loads(linked[-1]["comparison-metadata-json"])
        self.assertEqual(metadata["seed-case"], "production-CornellTech2")
        self.assertEqual(metadata["seed-production"], "production-CornellTech2")

    def test_counted_and_never_swept(self):
        resolution = FanoutResolution(
            cases=[*seeds(), served()], source="remote", remote_status="ok", remote_case_count=2
        )
        expanded, count, _ = with_simulation_variants(resolution, [2.5e-4])
        # 1 served + 3 sweep variants (the served case sets time_step, so it is no seed)
        self.assertEqual(count, 4)
        self.assertNotIn("wrench-simulation-cornelltech2-dt-dt-0.00025", [c["case-id"] for c in expanded.cases])
        alone, count_alone, _ = with_simulation_variants(resolution, [])
        self.assertEqual(count_alone, 1)

    def test_a_script_that_sets_its_own_time_step_drops_them(self):
        resolution = FanoutResolution(
            cases=[*seeds(), served()], source="remote", remote_status="ok", remote_case_count=2
        )
        kept, count, warnings = with_simulation_variants(resolution, [], script_sets_time_step=True)
        self.assertEqual((len(kept.cases), count), (3, 0))
        self.assertIn("sets time_step itself", warnings[0])


class CastVariantTest(unittest.TestCase):
    def test_a_cast_seeds_variant_stays_a_simulation_case(self):
        variants, _ = simulation_variants(
            [seeds()[1]], [2.5e-4], has_time_step=has_time_step, performer_cap=armour_cap
        )
        metadata = _case_comparison_metadata(variants[0])
        self.assertEqual(metadata["comparison-type"], "simulation")
        self.assertEqual(metadata["seed-case"], "actor-armour-1")
        self.assertEqual(metadata["time-step"], 2.5e-4)
        # Its seed is still an actor case
        self.assertEqual(_case_comparison_metadata(seeds()[1])["comparison-type"], "actor")


class ActionInputsTest(unittest.TestCase):
    """The composite action's own input check, which runs before the facade."""

    def check(self, vary, api_url):
        steps = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
        script = next(step for step in steps if step.get("name") == "Check inputs")["run"]
        env = {
            **os.environ,
            "FANOUT_SOURCE": "remote",
            "REPORT_MODE": "app",
            "VARY": vary,
            "KINDS": "",
            "PYTHON_VERSION": "3.14",
            "RUN_TIMEOUT_SECONDS": "300",
            "MAX_CONCURRENCY": "2",
            "API_URL": api_url,
        }
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)

    def test_simulation_is_accepted_on_staging_only(self):
        self.assertEqual(self.check("start-state,simulation", STAGING).returncode, 0)
        refused = self.check("start-state,simulation", PRODUCTION)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("not 'simulation'", refused.stdout)
        # The error's list of choices doesn't mention it
        self.assertNotIn("simulation,", refused.stdout.split("not '")[0])

    def test_the_action_exposes_the_count(self):
        outputs = yaml.safe_load(ACTION.read_text())["outputs"]
        self.assertIn("simulation-case-count", outputs["simulation-case-count"]["value"])


class SummaryTest(unittest.TestCase):
    def test_variants_are_listed_beside_their_seed(self):
        with TemporaryDirectory() as tmpdir:
            results = Path(tmpdir)
            seed = finalize_result_payload(
                results / "seed.json",
                "CornellTech2",
                0,
                1.0,
                "",
                "production-CornellTech2",
                {"comparison-type": "production"},
            )
            path = results / "seed.json"
            payload = json.loads(path.read_text())
            payload["simulation_settings"] = {"time_step": {"value": 1e-3, "source": "suggested"}}
            path.write_text(json.dumps(payload))
            finalize_result_payload(
                results / "variant.json",
                "CornellTech2",
                0,
                2.0,
                "",
                "production-CornellTech2-dt-0.00025",
                {
                    "comparison-type": "simulation",
                    "seed-case": "production-CornellTech2",
                    "seed-production": "production-CornellTech2",
                    "time-step": 2.5e-4,
                },
            )
            summary = build_summary(str(results))
        self.assertIn("#### Simulation Comparison", summary)
        section = summary.split("#### Simulation Comparison")[1]
        self.assertIn("| Time step (s) | 0.001 | 0.00025 |", section)
        self.assertIsNotNone(seed)

    def test_a_seed_without_a_suggested_step_reads_default(self):
        with TemporaryDirectory() as tmpdir:
            results = Path(tmpdir)
            finalize_result_payload(
                results / "seed.json", "ChemLab1", 0, 1.0, "", "production-ChemLab1",
                {"comparison-type": "production"},
            )
            finalize_result_payload(
                results / "variant.json", "ChemLab1", 0, 1.0, "", "production-ChemLab1-dt-0.002",
                {"comparison-type": "simulation", "seed-production": "production-ChemLab1",
                 "time-step": 2e-3},
            )
            section = build_summary(str(results)).split("#### Simulation Comparison")[1]
        self.assertIn("| Time step (s) | default | 0.002 |", section)


if __name__ == "__main__":
    unittest.main()
