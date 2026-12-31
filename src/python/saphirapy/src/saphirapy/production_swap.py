"""
Fits a script's production settings to the related production it is swapped into.

Related productions share a parent class and the settings it defines, but each also has its own
(a circle's radius, say). So a script that passes some of its production's own settings could not
run in a relative as written. ``fit_constructor_call`` changes the constructor call for the swap:

- a setting the other production does not have is left out;
- one that was renamed, and that the other production knows only by its new name, is passed by it;
- the script's arm is kept if the other production supports it, even when the script leaves it at
  its default. If it does not, the other production's default arm is used;
- joint positions chosen for another arm, or for another path, are left out.

Each change is described in a sentence, for the report: a case that ran without one of the
script's settings should say so. So is a setting that cannot be read before the script runs.
"""

from __future__ import annotations

import ast
import inspect
from collections import Counter
from typing import Any, Mapping

from brom_drake.productions.types.tracking import WristPathTrackingProduction

ARM = "arm"
#: Settings that choose the arm, by name, in productions of any kind
ARM_SETTINGS = (ARM, "arm_variant")
#: Settings that only mean something for one arm
JOINT_SETTINGS = ("start_configuration", "goal_configuration")


def _scenario_fields(production_class: type) -> dict[str, dict[str, Any]]:
    scenario = getattr(production_class, "Scenario", None)
    if scenario is None or not hasattr(scenario, "schema"):
        return {}
    return {field["name"]: field for field in scenario.schema().get("fields", [])}


def renamed_settings(production_class: type) -> dict[str, str]:
    """The old names of the production's settings, with their new ones."""
    scenario = getattr(production_class, "Scenario", None)
    return {} if scenario is None else scenario.old_field_names()


def constants(tree: ast.AST) -> dict[str, Any]:
    """
    The variables of a script that only ever hold one literal value, with that value, such as
    ``ARM = "ufactory_uf850"``.
    """
    bound: Counter[str] = Counter()
    values: dict[str, Any] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound[node.id] += 1
        elif isinstance(node, ast.arg):
            bound[node.arg] += 1
        elif isinstance(node, ast.alias):
            bound[node.asname or node.name.split(".")[0]] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound[node.name] += 1
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            bound[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound[node.rest] += 1
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            target = targets[0] if len(targets) == 1 else None
            if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                values[target.id] = node.value.value
    return {name: value for name, value in values.items() if bound[name] == 1}


_UNKNOWN = object()


def _value(node: ast.expr, known: Mapping[str, Any]) -> Any:
    """The value of a constant or of one of the ``known`` variables, or ``_UNKNOWN``."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return known.get(node.id, _UNKNOWN)
    return _UNKNOWN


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


def _spell_out_dicts(call: ast.Call) -> None:
    """Turns ``**{"a": 1}`` and ``**dict(a=1)`` into ``a=1``, where every name can be read."""
    keywords: list[ast.keyword] = []
    for keyword in call.keywords:
        value = keyword.value
        if keyword.arg is None and isinstance(value, ast.Dict):
            names = [key.value if isinstance(key, ast.Constant) else None for key in value.keys]
            if all(isinstance(name, str) and name.isidentifier() for name in names):
                keywords += [ast.keyword(arg=n, value=v) for n, v in zip(names, value.values)]
                continue
        elif (
            keyword.arg is None
            and isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "dict"
            and not value.args
            and all(inner.arg is not None for inner in value.keywords)
        ):
            keywords += value.keywords
            continue
        keywords.append(keyword)
    names = [keyword.arg for keyword in keywords if keyword.arg is not None]
    if len(names) == len(set(names)):  # (else the order matters, so leave them)
        call.keywords = keywords


def script_arm(
    call: ast.Call | None, production_class: type, known: Mapping[str, Any]
) -> str | None:
    """The arm that a script's call of ``production_class`` chooses, if it can be read."""
    if call is None or ARM not in _scenario_fields(production_class):
        return None
    copy = ast.Call(func=call.func, args=list(call.args), keywords=list(call.keywords))
    if not _positional_to_keywords(copy, production_class):
        return None
    _spell_out_dicts(copy)
    arms = [_value(keyword.value, known) for keyword in copy.keywords if keyword.arg == ARM]
    return arms[0] if arms and isinstance(arms[0], str) else None


def fit_constructor_call(
    call: ast.Call, source: type, target: type, known: Mapping[str, Any] | None = None
) -> list[str]:
    """
    Changes ``call``, a script's call of ``source``'s constructor, so that it fits ``target``'s.

    ``known`` holds the script's :func:`constants`. Returns a sentence for each setting that was
    left out, that is not the one the script gave, or that could not be read.
    """
    if source is target or not hasattr(target, "accepted_arguments"):
        return []
    known = known or {}
    name = target.__name__
    if not _positional_to_keywords(call, source):
        return [f"the script's settings were passed to {name} unchecked, because of its *arguments"]
    _spell_out_dicts(call)
    notes: list[str] = []
    accepted = set(target.accepted_arguments())

    def remove(setting: str) -> None:
        call.keywords = [keyword for keyword in call.keywords if keyword.arg != setting]

    def leave_out(setting: str, why: str) -> None:
        remove(setting)
        notes.append(f"{setting} was left out: {why}")

    renamed = renamed_settings(source)
    for keyword in list(call.keywords):
        new = renamed.get(keyword.arg)
        if keyword.arg in accepted or new not in accepted:
            continue
        # Without a value it is as if it were not given, and next to the new name it is ignored
        if any(k.arg == new for k in call.keywords) or _value(keyword.value, known) is None:
            remove(keyword.arg)
        else:
            keyword.arg = new

    unread = any(keyword.arg is None for keyword in call.keywords)
    if unread:
        notes.append(f"the settings that the script passes with ** went to {name} unchecked")

    given = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg is not None}
    left_out = [setting for setting in given if setting not in accepted]
    for setting in left_out:
        leave_out(setting, f"{name} has no such setting")

    def leave_out_joints(why: str) -> None:
        for setting in JOINT_SETTINGS:
            if setting in given and setting not in left_out:
                if _value(given[setting], known) is not None:
                    leave_out(setting, why)

    source_arm = _scenario_fields(source).get(ARM)
    target_arm = _scenario_fields(target).get(ARM)
    if source_arm is None or target_arm is None:
        if any(setting in left_out for setting in ARM_SETTINGS):
            leave_out_joints(f"Saphira can't tell whether it fits the arm of {name}")
        return notes

    def leave_out_path_joints() -> None:
        if issubclass(source, WristPathTrackingProduction):
            leave_out_joints(f"it was chosen for the path of {source.__name__}")

    arm = _value(given[ARM], known) if ARM in given else None
    if arm is None:
        remove(ARM)
        arm = source_arm["default"]
        if unread:
            if arm in target_arm["choices"]:
                _put_arm_under_the_rest(call, arm, target_arm)
            else:
                notes.append(
                    f"the arm is {target_arm['default']}, unless those settings choose one: "
                    f"{name} does not support {arm}"
                )
            leave_out_path_joints()
            return notes
    elif not isinstance(arm, str):
        notes.append(f"the script computes its arm, so it went to {name} unchecked")
        leave_out_path_joints()
        return notes
    if arm not in target_arm["choices"]:
        remove(ARM)
        notes.append(f"the arm is {target_arm['default']}: {name} does not support {arm}")
        leave_out_joints(f"it was chosen for {arm}")
        return notes
    if not any(keyword.arg == ARM for keyword in call.keywords) and arm != target_arm["default"]:
        call.keywords.append(ast.keyword(arg=ARM, value=ast.Constant(arm)))
    leave_out_path_joints()
    return notes


def _put_arm_under_the_rest(call: ast.Call, arm: str, target_arm: Mapping[str, Any]) -> None:
    """
    Passes the script's default arm in such a way that an arm in the settings that the script
    passes with ``**`` wins: ``**{'arm': 'ufactory_uf850', **settings}``.
    """
    if arm == target_arm["default"]:
        return
    unpacked = [keyword.value for keyword in call.keywords if keyword.arg is None]
    merged = ast.Dict(
        keys=[ast.Constant(ARM)] + [None] * len(unpacked), values=[ast.Constant(arm)] + unpacked
    )
    call.keywords = [keyword for keyword in call.keywords if keyword.arg is not None]
    call.keywords.append(ast.keyword(arg=None, value=merged))
