"""
Which brom_drake productions Saphira can run, read from brom_drake's production catalog.

The catalog (brom_drake.productions.catalog) is the only list of productions. This module narrows
it to the entries Saphira supports and never adds its own, so a production added to the catalog
under a supported task appears here without a change to Saphira.
"""

from brom_drake.productions.all import (
    KinematicMotionPlanningProduction,
    OfflineDynamicMotionPlanningProduction,
)
from brom_drake.productions.types import WristPathTrackingProduction
from brom_drake.productions.catalog import (
    ProductionInfo,
    ProductionTask,
    get_production_info,
    list_productions,
)


# The tasks whose productions Saphira swaps for one another, keyed by the parent class that
# detect_production_map.py checks a detected production against with issubclass. The catalog's
# stable productions of a task with that parent are related, so a production joins them when
# brom_drake marks it stable, without a change here.
SUPPORTED_TASKS: dict[type, ProductionTask] = {
    KinematicMotionPlanningProduction: ProductionTask.kKinematicMotionPlanning,
    OfflineDynamicMotionPlanningProduction: ProductionTask.kDynamicMotionPlanning,
    WristPathTrackingProduction: ProductionTask.kTrajectoryTracking,
}

# Productions Saphira runs on their own, with no related productions to swap in: their fanout is
# conditions cases only. Named one by one, because the catalog does not mark them stable yet
# (they are experimental), so a status filter would drop them. WarehouseLogistics1 is the only
# pick-and-place production that runs (ChemLab3 is broken), so it has nothing to swap in either.
#
# CornellTech2 (online planning with a tracker) is standalone too: its casts swap the performers
# for its roles, and no other production takes the same ones. It is a subclass of CornellTech1, so
# the standalone list is checked before the related productions.
STANDALONE_PRODUCTION_NAMES: tuple[str, ...] = (
    "GraspSelection1",
    "WarehouseLogistics1",
    "CornellTech2",
)


def _related_productions() -> dict[type, list[type]]:
    related: dict[type, list[type]] = {}
    for parent_class, task in SUPPORTED_TASKS.items():
        related[parent_class] = [
            info.production_class
            for info in list_productions(task=task, status="stable")
            if issubclass(info.production_class, parent_class)
        ]
    return related


# The productions fanout swaps in for one another, keyed by their shared parent class.
RELATED_PRODUCTIONS: dict[type, list[type]] = _related_productions()

STANDALONE_PRODUCTIONS: list[type] = [
    get_production_info(name).production_class for name in STANDALONE_PRODUCTION_NAMES
]

ALL_SUPPORTED_PRODUCTIONS: set[type] = set(STANDALONE_PRODUCTIONS)
for prods in RELATED_PRODUCTIONS.values():
    ALL_SUPPORTED_PRODUCTIONS.update(prods)


def supported_production_infos() -> list[ProductionInfo]:
    """The catalog entries Saphira supports, in the catalog's order."""
    return [info for info in list_productions() if info.production_class in ALL_SUPPORTED_PRODUCTIONS]


def related_production_names(production_class: type) -> list[str]:
    """
    The other productions fanout runs a supported production's script in: the rest of its parent
    class's list, or none for a standalone production.
    """
    if production_class in STANDALONE_PRODUCTIONS:
        return []
    for parent_class, productions in RELATED_PRODUCTIONS.items():
        if issubclass(production_class, parent_class):
            return [prod.__name__ for prod in productions if prod is not production_class]
    return []
