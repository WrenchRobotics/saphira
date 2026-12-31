"""
Fits a script's production settings to the related production it is swapped into.

Related productions share a parent class and the settings it defines, but each also has its own
(a circle's radius, say). So a script that passes some of its production's own settings could not
run in a relative as written. ``fit_constructor_call`` changes the constructor call for the swap:

- a setting the other production does not have is left out;
- one that was renamed, and that the other production knows only by its new name, is passed by it;
- the script's arm is kept if the other production supports it, even when the script leaves it at
  its default. If it does not, the other production's default arm is used, and joint positions
  chosen for the script's arm are left out.

Each change is described in a sentence, for the report: a case that ran without one of the
script's settings should say so.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any

ARM = "arm"
#: Settings that only mean something for one arm
JOINT_SETTINGS = ("start_configuration", "goal_configuration")


def _scenario_fields(production_class: type) -> dict[str, dict[str, Any]]:
    scenario = getattr(production_class, "Scenario", None)
    if scenario is None or not hasattr(scenario, "schema"):
        return {}
    return {field["name"]: field for field in scenario.schema().get("fields", [])}


def renamed_settings(production_class: type) -> dict[str, str]:
    """The old names of the production's settings, with their new ones (brom_drake 1.3.6)."""
    old_names = getattr(getattr(production_class, "Scenario", None), "old_field_names", None)
    return old_names() if old_names is not None else {}


def _literal(node: ast.expr) -> Any:
    """The value of a literal expression, or None if it is anything else (or ``None``)."""
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def _positional_to_keywords(call: ast.Call, production_class: type) -> bool:
    """Names the call's positional arguments. False if that cannot be done, and nothing changes."""
    if not call.args:
        return True
    names = [
        parameter.name
        for parameter in inspect.signature(production_class).parameters.values()
        if parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]
    if len(call.args) > len(names) or any(isinstance(arg, ast.Starred) for arg in call.args):
        return False
    call.keywords = [
        ast.keyword(arg=name, value=argument) for name, argument in zip(names, call.args)
    ] + call.keywords
    call.args = []
    return True


def fit_constructor_call(call: ast.Call, source: type, target: type) -> list[str]:
    """
    Changes ``call``, a script's call of ``source``'s constructor, so that it fits ``target``'s.

    Returns a sentence for each setting that was left out, or whose value is not the one the
    script gave. Settings passed with ``**`` are left as they are, because they are not known
    before the script runs.
    """
    if source is target or not hasattr(target, "accepted_arguments"):
        return []
    if not _positional_to_keywords(call, source):
        return []
    notes: list[str] = []
    name = target.__name__
    accepted = set(target.accepted_arguments())

    renamed = renamed_settings(source)
    for keyword in call.keywords:
        if keyword.arg not in accepted and renamed.get(keyword.arg) in accepted:
            keyword.arg = renamed[keyword.arg]

    def leave_out(setting: str, why: str) -> None:
        call.keywords = [keyword for keyword in call.keywords if keyword.arg != setting]
        notes.append(f"{setting} was left out: {why}")

    for setting in [k.arg for k in call.keywords if k.arg is not None and k.arg not in accepted]:
        leave_out(setting, f"{name} has no such setting")

    given = {keyword.arg: keyword.value for keyword in call.keywords}
    source_arm = _scenario_fields(source).get(ARM, {})
    target_arm = _scenario_fields(target).get(ARM, {})
    if not source_arm or not target_arm:
        return notes
    arm = _literal(given[ARM]) if ARM in given else source_arm["default"]
    if not isinstance(arm, str):
        return notes  # the script computes it, so only running it can tell
    if arm in target_arm["choices"]:
        if ARM not in given and arm != target_arm["default"]:
            call.keywords.append(ast.keyword(arg=ARM, value=ast.Constant(arm)))
        return notes
    call.keywords = [keyword for keyword in call.keywords if keyword.arg != ARM]
    notes.append(f"the arm is {target_arm['default']}: {name} does not support {arm}")
    for setting in JOINT_SETTINGS:
        if setting in given and not _is_none(given[setting]):
            leave_out(setting, f"it was chosen for {arm}")
    return notes


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None
