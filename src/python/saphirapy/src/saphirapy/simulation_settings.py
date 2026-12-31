"""
Simulation settings for each case: the time step (and any other ``"simulation"`` Scenario field)
that suits the case's robot and the performers it casts.

A simulation setting is not an initial condition, so start-state cases never vary it. Instead,
Saphira works out each case's settings and applies them to every case it runs, unless the case or
the script sets the field itself:

- brom_drake productions suggest values for the robot a case simulates
  (``suggested_simulation_settings``, brom_drake 1.3.4 and later). brom_drake knows only its own
  performers.
- A curated performer from another package states the largest time step it keeps its guarantees
  at, per production, in Saphira's curated list (``CuratedPerformer.max_time_steps``). A cast case
  that swaps it in runs at no more than that.

The result file records each setting, its value and where it came from, so a report can say why a
case ran at, say, 0.25 ms. A brom_drake without suggestions or simulation fields changes nothing.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any, Mapping

from saphirapy.production_swap import script_arm

SIMULATION_SUBJECT = "simulation"


def simulation_field_names(production_class: type) -> set[str]:
    """The production's Scenario fields with the subject ``"simulation"``."""
    scenario = getattr(production_class, "Scenario", None)
    if scenario is None or not hasattr(scenario, "schema"):
        return set()
    return {
        field["name"]
        for field in scenario.schema().get("fields", [])
        if field.get("subject") == SIMULATION_SUBJECT
    }


def names_the_script_sets(call: ast.Call, production_class: type, names: set[str]) -> set[str]:
    """Which of ``names`` the script's constructor call passes, by keyword or by position."""
    set_names = {keyword.arg for keyword in call.keywords if keyword.arg in names}
    try:
        parameters = [
            name
            for name in inspect.signature(production_class.__init__).parameters
            if name != "self"
        ]
    except (TypeError, ValueError):
        parameters = []
    for index, argument in enumerate(call.args):
        if isinstance(argument, ast.Starred):
            break
        if index < len(parameters) and parameters[index] in names:
            set_names.add(parameters[index])
    return set_names


def performer_requirements(
    production_class: type, actor_variant: Any
) -> dict[str, tuple[float, str]]:
    """What the curated performers a cast case swaps in need on this production: field name to
    (value, reason). Today only a largest time step; with several performers, the smallest."""
    from .cast_swaps import actor_swaps
    from .productions.performer_registry import get_curated_performer

    chosen: dict[str, tuple[float, str]] = {}
    for swap in actor_swaps(actor_variant):
        if not swap.get("role"):
            continue
        try:
            performer = get_curated_performer(str(swap["name"]), str(swap["role"]))
        except KeyError:
            continue
        step = performer.max_time_steps.get(production_class.__name__)
        if step is None or ("time_step" in chosen and chosen["time_step"][0] <= step):
            continue
        chosen["time_step"] = (step, f"{performer.name} needs at most {step:g} s on this production")
    return chosen


def resolve_simulation_settings(
    production_class: type,
    scenario: Mapping[str, Any] | None,
    actor_variant: Any,
    script_call: ast.Call | None,
    known: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """
    The simulation settings one case runs with.

    The production's suggestion for the case's robot, made stricter by what a swapped-in curated
    performer needs (a smaller time step wins). Returns the values to pass to the production (those
    the case and the script leave open) and a report for the result file: for each field, its
    ``value``, ``reason`` and ``source`` (``"suggested"``, ``"case"`` when the case's scenario sets
    it, or ``"script"`` when the script's constructor call does; then ``suggested`` holds what
    Saphira would have used). ``known`` holds the script's constants (see
    ``saphirapy.production_swap.constants``), to read the arm that its call chooses.
    """
    names = simulation_field_names(production_class)
    if not names:
        return {}, {}
    scenario = dict(scenario or {})
    suggest = getattr(production_class, "suggested_simulation_settings", None)
    chosen: dict[str, tuple[Any, str]] = {}
    arm = script_arm(script_call, production_class, known or {})
    robot = {**({} if arm is None else {"arm": arm}), **scenario}
    for name, setting in (suggest(robot) if suggest is not None else {}).items():
        chosen[name] = (setting.value, setting.reason)
    for name, (value, reason) in performer_requirements(production_class, actor_variant).items():
        current = chosen.get(name)
        if name == "time_step" and current is not None and current[0] <= value:
            continue  # the production's step is already small enough
        chosen[name] = (value, reason)

    script_sets = (
        names_the_script_sets(script_call, production_class, names) if script_call is not None else set()
    )
    values: dict[str, Any] = {}
    report: dict[str, dict[str, Any]] = {}
    for name, (value, reason) in sorted(chosen.items()):
        if name not in names:
            continue
        suggested = {"value": value, "reason": reason}
        if scenario.get(name) is not None:
            report[name] = {"value": scenario[name], "source": "case", "suggested": suggested}
        elif name in script_sets:
            report[name] = {"source": "script", "suggested": suggested}
        else:
            values[name] = value
            report[name] = {**suggested, "source": "suggested"}
    return values, report
