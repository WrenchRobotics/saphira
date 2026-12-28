"""
Simulation settings for each case: the time step (and any other ``"simulation"`` Scenario field)
that suits the case's robot and the performers it casts.

A simulation setting is not an initial condition, so start-state cases never vary it. Instead,
brom_drake productions suggest a value for each case (``suggested_simulation_settings``, brom_drake
1.3.4 and later), and Saphira applies it to every case it runs, unless the case or the script sets
the field itself. The result file records each setting, its value and where it came from, so a
report can say why a case ran at, say, 0.25 ms. A brom_drake without suggestions changes nothing.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any, Mapping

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


def case_performers(actor_variant: Mapping[str, Any] | None) -> dict[str, str]:
    """Role name to performer name, for the performer a cast case swaps in (if any)."""
    if not actor_variant or not actor_variant.get("role"):
        return {}
    return {str(actor_variant["role"]): str(actor_variant["name"])}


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


def resolve_simulation_settings(
    production_class: type,
    scenario: Mapping[str, Any] | None,
    actor_variant: Mapping[str, Any] | None,
    script_call: ast.Call | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """
    The simulation settings one case runs with.

    Returns the values to pass to the production (the suggestions the case and the script leave
    open) and a report for the result file: for each suggested field, its ``value``, ``reason``
    and ``source`` (``"suggested"``, ``"case"`` when the case's scenario sets it, or ``"script"``
    when the script's constructor call does; then ``suggested`` holds what was suggested).
    """
    suggest = getattr(production_class, "suggested_simulation_settings", None)
    names = simulation_field_names(production_class)
    if suggest is None or not names:
        return {}, {}
    scenario = dict(scenario or {})
    suggestions = suggest(scenario, case_performers(actor_variant)) or {}
    script_sets = (
        names_the_script_sets(script_call, production_class, names) if script_call is not None else set()
    )

    values: dict[str, Any] = {}
    report: dict[str, dict[str, Any]] = {}
    for name, setting in sorted(suggestions.items()):
        if name not in names:
            continue
        suggested = {"value": setting.value, "reason": setting.reason}
        if scenario.get(name) is not None:
            report[name] = {"value": scenario[name], "source": "case", "suggested": suggested}
        elif name in script_sets:
            report[name] = {"source": "script", "suggested": suggested}
        else:
            values[name] = setting.value
            report[name] = {**suggested, "source": "suggested"}
    return values, report
