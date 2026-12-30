"""Tests the Production Metrics evaluator: CircleCalibration1, CornerTracking1 and CornellTech2 report their own
metrics, with brom_drake's definitions of how to compare them."""

import unittest

# Import Drake first to ensure proper binding order
import pydrake.all  # noqa: F401

from brom_drake.productions.motion_planning.online import CORNELL_TECH2_METRICS
from brom_drake.productions.tracking import CIRCLE_CALIBRATION1_METRICS, CORNER_TRACKING1_METRICS

from saphirapy.productions.evaluators.production_metrics import ProductionMetricsEvaluator
from saphirapy.productions.evaluators.registry import EVALUATORS, metric_definitions


class FakeProduction:
    def __init__(self, metrics):
        self._metrics = metrics

    def metrics(self):
        return self._metrics


class ProductionMetricsEvaluatorTest(unittest.TestCase):
    def test_it_reports_the_production_metrics_as_floats(self):
        values, warnings = ProductionMetricsEvaluator(
            FakeProduction({"Circle: Peak Wrist Error": 0.002, "Planning: Failed Plans": 0})
        ).measure()
        self.assertEqual(values, {"Circle: Peak Wrist Error": 0.002, "Planning: Failed Plans": 0.0})
        self.assertEqual(warnings, [])

    def test_a_non_finite_metric_is_left_out_with_a_warning(self):
        values, warnings = ProductionMetricsEvaluator(
            FakeProduction({"Goal: Final Joint Error": float("nan"), "Circle: Settling Time": 1.5})
        ).measure()
        self.assertEqual(values, {"Circle: Settling Time": 1.5})
        self.assertEqual(len(warnings), 1)
        self.assertIn("Goal: Final Joint Error", warnings[0])

    def test_definitions_come_from_brom_drake(self):
        definitions = metric_definitions()
        for table in (CIRCLE_CALIBRATION1_METRICS, CORNER_TRACKING1_METRICS, CORNELL_TECH2_METRICS):
            for name, definition in table.items():
                with self.subTest(metric=name):
                    self.assertEqual(definitions[name], dict(definition))

    def test_it_runs_on_the_productions_with_roles(self):
        placed = dict(EVALUATORS)[ProductionMetricsEvaluator]
        self.assertEqual(
            {cls.__name__ for cls in placed},
            {"CircleCalibration1", "CornerTracking1", "CornellTech2"},
        )


if __name__ == "__main__":
    unittest.main()
