"""The staging workflow's check on how the arm behaved in a CornerTracking1 run."""

import copy
import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/check_tracking_results.py"
spec = importlib.util.spec_from_file_location("check_tracking_results", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

# The metrics of a real run, on brom_drake 1.3.7 and Drake 1.60
METRICS = {
    check.PEAK_CONTOUR: 0.00712,
    check.OVERSHOOT: 0.00241,
    check.RESIDUAL: 4.74e-06,
    check.FINAL: 0.00669,
    check.COLLISION: 0.0,
}
OFFSET = "wrench-corner-tracking-1-start-offset-0-3"


def case(name, scenario=None, actor=None, **metrics):
    return {
        "cast_production_name": name,
        "status": "passed",
        "scenario": scenario,
        "comparison_metadata": {"actor-name": actor} if actor else {},
        "metrics": {**METRICS, **metrics},
    }


GOOD = [
    case(check.BASELINE),
    {**case(check.RELATED), "metrics": {check.COLLISION: 0.0}},
    case("actor-position_command-0", actor="position_command"),
    case("actor-shaped_position_command-0", actor="shaped_position_command"),
    case(OFFSET, {"start_offset": 0.3}, **{check.PEAK_CONTOUR: 0.137}),
]


class TrackingResultsCheckTest(unittest.TestCase):
    def problems(self, name=None, metrics=None, **changes):
        results = copy.deepcopy(GOOD)
        for result in results:
            if result["cast_production_name"] == name:
                result.update(changes)
                result["metrics"].update(metrics or {})
        return "\n".join(check.find_problems(results))

    def test_a_good_run_has_no_problems(self):
        self.assertEqual(self.problems(), "")

    def test_every_expected_case_must_run(self):
        for missing, message in [
            (0, f"{check.BASELINE} did not run"),
            (1, f"{check.RELATED} did not run"),
            (2, "No case cast position_command"),
            (3, "No case cast shaped_position_command"),
            (4, "No case started the arm away from the path"),
        ]:
            with self.subTest(message):
                results = [result for index, result in enumerate(GOOD) if index != missing]
                self.assertIn(message, "\n".join(check.find_problems(results)))

    def test_a_failed_cast_is_a_problem_here(self):
        # saphira-run only warns about these
        found = self.problems("actor-position_command-0", status="cast-failed")
        self.assertIn("'cast-failed', not 'passed'", found)

    def test_an_arm_without_joint_friction_is_noticed(self):
        found = self.problems(check.BASELINE, {check.PEAK_CONTOUR: 6.8e-05})
        self.assertIn("joint friction is not simulated", found)

    def test_an_arm_that_does_not_recover_is_noticed(self):
        self.assertIn("did not recover", self.problems(OFFSET, {check.FINAL: 0.05}))
        self.assertIn("did not recover", self.problems(OFFSET, {check.OVERSHOOT: 0.01}))
        self.assertIn("still moving", self.problems(OFFSET, {check.RESIDUAL: 0.01}))

    def test_a_collision_is_noticed_in_any_case(self):
        self.assertIn("in collision", self.problems(check.RELATED, {check.COLLISION: 0.2}))

    def test_a_missing_metric_is_a_problem(self):
        results = copy.deepcopy(GOOD)
        del results[-1]["metrics"][check.FINAL]
        self.assertIn(f"did not report {check.FINAL}", "\n".join(check.find_problems(results)))


if __name__ == "__main__":
    unittest.main()
