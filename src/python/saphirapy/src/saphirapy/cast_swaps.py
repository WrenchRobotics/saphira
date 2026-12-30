"""
The swaps a cast case makes: one or more ``(cast target, actor)`` pairs.

A cast case's ``actor-variant-json`` is one actor variant (a JSON object with a
``cast_call_index`` and the local registry's code for the actor) when the case swaps one cast
target, or a JSON list of them when it swaps several at once, such as a production's planner and
its tracker. Each cast target appears at most once in a case, and the list is sorted by
``cast_call_index``, so the same combination always has the same signature.

Remote cases name swaps the same way, by reference: ``{"cast_call_index", "actor"}`` for one, or a
list of those for several. See ``saphirapy.fanout``.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

#: The most cast targets one case may swap. It bounds what a remote case can ask for.
MAX_SWAPS_PER_CASE = 4
#: The most combined cases (two or more swaps) Saphira generates locally for one production.
MAX_COMBINED_CAST_CASES = 8
#: Comparison metadata about one swap is keyed ``swap.<cast_call_index>.<field>``.
SWAP_METADATA_PREFIX = "swap."


def actor_swaps(actor_variant: Any) -> list[dict[str, Any]]:
    """
    The swaps a case's ``actor-variant-json`` makes, in order: an empty list for none, one for
    a single variant, several for a list. Accepts the JSON text or its decoded value.

    :raises ValueError: If it is neither a variant nor a list of variants.
    """
    if isinstance(actor_variant, str):
        actor_variant = json.loads(actor_variant) if actor_variant else None
    if actor_variant is None:  # also the JSON text "null"
        return []
    if isinstance(actor_variant, Mapping):
        return [dict(actor_variant)]
    if isinstance(actor_variant, list) and all(isinstance(swap, Mapping) for swap in actor_variant):
        return [dict(swap) for swap in actor_variant]
    raise ValueError("actor-variant-json must be an actor variant or a list of actor variants")


def combined_variant(swaps: Iterable[Mapping[str, Any]]) -> dict[str, Any] | list[dict[str, Any]]:
    """
    The ``actor-variant-json`` value for ``swaps``: the variant itself for one swap, so that
    single-swap cases keep their shape, or the list sorted by cast target for several.

    :raises ValueError: If there are no swaps, too many, or two for the same cast target.
    """
    ordered = sorted((dict(swap) for swap in swaps), key=lambda swap: int(swap["cast_call_index"]))
    if not ordered:
        raise ValueError("a cast case swaps at least one cast target")
    if len(ordered) > MAX_SWAPS_PER_CASE:
        raise ValueError(f"a cast case swaps at most {MAX_SWAPS_PER_CASE} cast targets")
    indices = [int(swap["cast_call_index"]) for swap in ordered]
    if len(set(indices)) != len(indices):
        raise ValueError("a cast case swaps each cast target at most once")
    return ordered[0] if len(ordered) == 1 else ordered


def swap_label(swap: Mapping[str, Any]) -> str:
    """
    How a report names one swap: ``tracker=armour`` for a role given to ``easy_cast_and_build``,
    ``JointTrajectoryTracker=armour`` for one given to ``fill_role``, the actor's name otherwise.
    """
    parameter = swap.get("parameter")
    if parameter == "fill_role":
        parameter = swap.get("role")
    return f"{parameter}={swap['name']}" if parameter else str(swap["name"])


def combination_problem(swaps: list[Mapping[str, Any]]) -> str | None:
    """
    Why ``swaps`` cannot run in one script, or None when they can.

    Two swaps that store their actor in the same variable would overwrite each other. Performers
    from more than one package would need more than one isolated environment, and a case runs
    in one; see ``saphirapy.performer_install``.
    """
    variables = [swap.get("variable_name") for swap in swaps if swap.get("variable_name")]
    if len(set(variables)) != len(variables):
        return "two of its actors are stored in the same variable"
    requirements = {
        swap["package_requirement"] for swap in swaps if swap.get("package_requirement")
    }
    if len(requirements) > 1:
        return (
            "its performers come from different packages ("
            + ", ".join(sorted(requirements))
            + "), and a case runs in one environment"
        )
    return None
