"""Which built-in evaluators run on which productions.

Each evaluator is placed on the production types it serves, by parent class where it can be, so
a new production of a supported type is covered without a change here. An evaluator can serve
several types (Grasp Success judges GraspSelection1 runs and pick and places), and a production
gets every evaluator placed on any of its classes, in the order listed. To measure a new aspect
of a production, place an existing evaluator on it first; add a new evaluator only for something
none of them measures.
"""

from __future__ import annotations

import brom_drake.productions.all as brom_all

from saphirapy.productions.evaluators.base import Evaluator
from saphirapy.productions.evaluators.grasp_success import GraspSuccessEvaluator
from saphirapy.productions.evaluators.offline_kinematic_motion_planning import (
    OfflineKinematicMotionPlanningEvaluator,
)
from saphirapy.productions.evaluators.placement_success import PlacementSuccessEvaluator
from saphirapy.productions.evaluators.planned_motion import PlannedMotionEvaluator
from saphirapy.productions.evaluators.production_metrics import ProductionMetricsEvaluator

# (evaluator, the production classes it runs on)
EVALUATORS: tuple[tuple[type[Evaluator], tuple[type, ...]], ...] = (
    (OfflineKinematicMotionPlanningEvaluator, (brom_all.KinematicMotionPlanningProduction,)),
    (PlacementSuccessEvaluator, (brom_all.WarehouseLogistics1,)),
    (GraspSuccessEvaluator, (brom_all.GraspSelection1, brom_all.WarehouseLogistics1)),
    (PlannedMotionEvaluator, (brom_all.WarehouseLogistics1,)),
    (
        ProductionMetricsEvaluator,
        (brom_all.CircleCalibration1, brom_all.CornerTracking1, brom_all.CornellTech2),
    ),
)


def evaluators_for(production) -> list[type[Evaluator]]:
    """The evaluators placed on the production's classes, in order."""
    if production is None:
        return []
    return [
        evaluator
        for evaluator, production_types in EVALUATORS
        if isinstance(production, production_types)
    ]


def metric_definitions() -> dict[str, dict]:
    """How to compare every metric a built-in evaluator can report. A name two evaluators share
    must be defined the same way by both."""
    definitions: dict[str, dict] = {}
    for evaluator, _ in EVALUATORS:
        for name, definition in evaluator.METRIC_DEFINITIONS.items():
            definitions.setdefault(name, definition)
    return definitions
