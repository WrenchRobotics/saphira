"""Production Metrics: the metrics a brom_drake production computes for itself.

Productions with roles report their own metrics through ``production.metrics()``, from monitors
they add when built: CircleCalibration1 the wrist error around the circle (peak, RMS, settling,
steady state) plus planning and execution metrics, CornerTracking1 the error along its rounded
rectangle (off the path and in time, corner overshoot, residual motion), and
CornellTech2 the planning and execution metrics of brom_drake.metrics plus how far the arm ends
from the goal. Each production also
publishes how to compare them, in Saphira's format (``CIRCLE_CALIBRATION1_METRICS``,
``CORNER_TRACKING1_METRICS``, ``CORNELL_TECH2_METRICS``).

This evaluator reports those metrics for every script that runs one of these productions, so a
user's own script gets them without defining ``saphira_metrics``. A script that does define it
(brom_drake's starters do) is merged over these, as for any built-in metric.
"""

from __future__ import annotations

import math

from brom_drake.productions.motion_planning.online import CORNELL_TECH2_METRICS
from brom_drake.productions.tracking import CIRCLE_CALIBRATION1_METRICS, CORNER_TRACKING1_METRICS

from saphirapy.productions.evaluators.base import Evaluator


def _merged_definitions(*tables: dict[str, dict]) -> dict[str, dict]:
    """One table of definitions; a metric two productions share must be defined the same way."""
    merged: dict[str, dict] = {}
    for table in tables:
        for name, definition in table.items():
            if name in merged and merged[name] != dict(definition):
                raise ValueError(f"metric {name!r} is defined differently by two productions")
            merged[name] = dict(definition)
    return merged


class ProductionMetricsEvaluator(Evaluator):
    """Reports ``production.metrics()``, after the run."""

    MEASURE = "the production's own metrics"
    KIND = "production"
    METRIC_DEFINITIONS = _merged_definitions(
        CIRCLE_CALIBRATION1_METRICS, CORNER_TRACKING1_METRICS, CORNELL_TECH2_METRICS
    )

    def measure(self) -> tuple[dict[str, float], list[str]]:
        values: dict[str, float] = {}
        warnings: list[str] = []
        for name, value in self.production.metrics().items():
            number = float(value)
            if not math.isfinite(number):
                warnings.append(f"the production's metric {name!r} is {number}, so it is left out")
                continue
            values[name] = number
        return values, warnings
