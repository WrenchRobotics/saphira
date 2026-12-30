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

from saphirapy.facade import parse_vary, with_simulation_variants
from saphirapy.fanout import FanoutResolution, normalize_fanout_cases
from saphirapy.github_actions_contracts import build_summary, finalize_result_payload
from saphirapy.simulation_variants import (
    MAX_SIMULATION_CASES,
    is_staging,
    parse_time_steps,
    simulation_variants,
)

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

    def test_bad_values_are_refused(self):
        for raw in ("", " , ", "fast", "0", "-1e-3", "inf", "nan"):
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

    def test_the_real_checks_on_cornelltech2(self):
        # brom_drake's CornellTech2 has a time_step field, and ARMOUR's curated entry caps it
        variants, _ = simulation_variants(seeds(), [1e-3, 2.5e-4])
        self.assertGreater(len(variants), 0)


class ResolutionTest(unittest.TestCase):
    def test_remote_seeds_get_variants_after_fanout(self):
        resolution = FanoutResolution(
            cases=seeds(), source="remote", remote_status="ok", remote_case_count=1
        )
        expanded, added = with_simulation_variants(resolution, [2.5e-4])
        self.assertEqual(added, 3)
        self.assertEqual(len(expanded.cases), 6)
        self.assertEqual(expanded.remote_case_count, 1)  # still what the service sent
        self.assertIn(
            "wrench-start-1-dt-0.00025", [case["case-id"] for case in expanded.cases]
        )
        # Applied twice, nothing repeats
        # Applied again, the seeds' variants are not repeated (only the variants' own are new)
        again, _ = with_simulation_variants(expanded, [2.5e-4])
        ids = [case["case-id"] for case in again.cases]
        self.assertEqual(len(ids), len(set(ids)))

    def test_no_time_steps_change_nothing(self):
        resolution = FanoutResolution(cases=seeds(), source="local", remote_status="skipped")
        self.assertEqual(with_simulation_variants(resolution, []), (resolution, 0))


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
