"""
``vary: simulation``: each seed case again at other simulation settings. Internal and staging-only.

Simulation cases come from two places:

- The Wrench API's own simulation seeds (staging's ``seeds/saphira/simulation.json``): each runs a
  production, with the script's cast, at a time step. Saphira asks for them with
  ``simulation_cases`` in its fanout request; the API serves them without a scope and never
  counts them against a plan, so a plan's limits never leave them out.
- The workflow's sweep, if it sets ``SAPHIRA_SIMULATION_TIME_STEPS`` (comma-separated seconds):
  for every seed (any case the run has after fanout: the baseline, related productions, cast and
  start-state cases, local or from the Wrench API) whose production has a ``time_step``
  simulation field, one case per step. A variant is its seed with that time step in its scenario,
  so it runs the seed's cast and start state.

It follows other rules than the other ``vary`` values:

- It is not a kind of case the Wrench API makes. Saphira never sends it in a fanout request,
  so the plan's limits and the service's choices never leave it out, and it is applied to
  remote seeds as well as local ones.
- A seed's own simulation needs still hold: a step larger than what a cast seed's curated
  performer allows on that production (``CuratedPerformer.max_time_steps``) is skipped, and a
  seed whose scenario, or whose script's constructor call, already sets ``time_step`` gets none.
  A variant's step does override what the production suggests for its robot; that is the point
  of the comparison, so a step coarser than the suggestion may make the simulation diverge.
- The cap per run is shared round-robin: every seed gets its first step before any gets its
  second, so seeds late in fanout order (remote ones, often) are not starved.
- It is hidden: it is accepted only against the staging Wrench API, and its cases are
  categorized as ``simulation``, for Wrench's own comparison of results across time steps.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse

#: The ``vary`` value, and the comparison type of its cases.
SIMULATION_VARY = "simulation"
SIMULATION_COMPARISON_TYPE = "simulation"
#: Where the workflow sets the time steps (seconds, comma-separated).
TIME_STEPS_ENV = "SAPHIRA_SIMULATION_TIME_STEPS"
#: The only Wrench API hosts where ``vary: simulation`` is accepted.
STAGING_HOSTS = frozenset({"api-staging.wrenchrobotics.com"})
#: The most variant cases one run adds.
MAX_SIMULATION_CASES = 24
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def is_staging(api_url: str | None) -> bool:
    """Whether ``api_url`` is the staging Wrench API."""
    host = (urlparse(api_url or "").hostname or "").lower()
    return host in STAGING_HOSTS


def parse_time_steps(raw: str | None) -> list[float]:
    """
    The time steps of a comma-separated list of seconds, without repeats, in the order given.

    Unset or empty means no sweep: only the Wrench API's simulation cases.

    :raises ValueError: If a value isn't a positive, finite number, or a set list has none.
    """
    steps: list[float] = []
    for text in (raw or "").split(","):
        text = text.strip()
        if not text:
            continue
        try:
            step = float(text)
        except ValueError:
            raise ValueError(
                f"{TIME_STEPS_ENV}: {text!r} is not a number of seconds"
            ) from None
        if not math.isfinite(step) or step <= 0:
            raise ValueError(
                f"{TIME_STEPS_ENV}: {text!r} must be a positive number of seconds"
            )
        if step not in steps:
            steps.append(step)
    if (raw or "").strip() and not steps:
        raise ValueError(f"{TIME_STEPS_ENV} has no time steps")
    return steps


def _step_label(step: float) -> str:
    # 12 significant digits: distinct steps a workflow would set never share a label
    return format(step, ".12g").replace("+", "")


def script_sets_time_step(target_file) -> bool:
    """Whether the script's own production constructor call passes ``time_step``."""
    import ast
    from pathlib import Path

    import brom_drake.productions.all as brom_all

    from .restage_and_run_production import _script_constructor_call
    from .restaging import BromRestagingManager
    from .simulation_settings import names_the_script_sets

    try:
        tree = ast.parse(Path(target_file).read_text())
        manager = BromRestagingManager(output_dir=Path("."))
        instances = manager.find_production_instances(tree)
        if len(instances) != 1:
            return False
        call = _script_constructor_call(manager, tree, instances[0])
        if call is None:
            return False
        func = call.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        production = getattr(brom_all, name, None)
        if not isinstance(production, type):
            return False
        return "time_step" in names_the_script_sets(call, production, {"time_step"})
    except Exception:  # a script Saphira cannot read is reported elsewhere
        return False


def _time_step_field(production_class_name: str) -> bool:
    """Whether the production has a ``time_step`` simulation field in this brom_drake."""
    import brom_drake.productions.all as brom_all

    from .simulation_settings import simulation_field_names

    production = getattr(brom_all, production_class_name, None)
    return isinstance(production, type) and "time_step" in simulation_field_names(
        production
    )


def _performer_cap(
    production_class_name: str, actor_variant: str
) -> tuple[float, str] | None:
    import brom_drake.productions.all as brom_all

    from .simulation_settings import performer_requirements

    production = getattr(brom_all, production_class_name, None)
    if not isinstance(production, type) or not actor_variant:
        return None
    return performer_requirements(production, actor_variant).get("time_step")


def simulation_variants(
    seeds: Iterable[Mapping[str, str]],
    time_steps: list[float],
    limit: int = MAX_SIMULATION_CASES,
    has_time_step=_time_step_field,
    performer_cap=_performer_cap,
) -> tuple[list[dict[str, str]], list[str]]:
    """
    The variant cases for ``seeds`` (normalized fanout cases), round-robin over the seeds (each
    seed's first step, then each seed's second, ...) up to ``limit``, and warnings for what was
    left out. A seed that already sets ``time_step`` gets no variants.
    """
    warnings: list[str] = []
    no_field: set[str] = set()
    skipped_by_cap = 0
    # Each eligible seed with the steps it may take, in fanout order
    eligible: list[tuple[Mapping[str, str], dict[str, Any], str, list[float]]] = []
    for seed in seeds:
        production = seed["production-class"]
        if production in no_field or not has_time_step(production):
            if production not in no_field:
                no_field.add(production)
                warnings.append(
                    f"vary: simulation: {production} has no time_step simulation field, so its "
                    "cases have no simulation variants"
                )
            continue
        scenario = json.loads(seed.get("scenario-json") or "{}")
        if scenario.get("time_step") is not None:
            continue
        cap = performer_cap(production, seed.get("actor-variant-json", ""))
        steps = [step for step in time_steps if cap is None or step <= cap[0]]
        skipped_by_cap += len(time_steps) - len(steps)
        metadata = json.loads(seed.get("comparison-metadata-json") or "{}")
        eligible.append(
            (seed, scenario, str(metadata.get("comparison-type") or ""), steps)
        )

    variants: list[dict[str, str]] = []
    left_out = 0
    # Round-robin: every seed's first step, then every seed's second, and so on
    for round_index in range(len(time_steps)):
        for seed, scenario, seed_type, steps in eligible:
            if round_index >= len(steps):
                continue
            if len(variants) >= limit:
                left_out += 1
                continue
            step = steps[round_index]
            variants.append(_variant(seed, scenario, seed_type, step))
    if skipped_by_cap:
        warnings.append(
            f"vary: simulation: skipped {skipped_by_cap} variant(s) with a time step larger than "
            "a cast performer allows on its production"
        )
    if left_out:
        warnings.append(
            f"vary: simulation: left out {left_out} variant(s) beyond {limit} per run"
        )
    return variants, warnings


def link_simulation_seeds(cases: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    ``cases`` with each Wrench API simulation case linked to its seed: the run's case for the
    same production with the same cast and no start state, so the summary shows them side by side.
    A sweep variant already names its seed.
    """
    plain = {
        (case["production-class"], case.get("actor-variant-json", "")): case
        for case in cases
        if not case.get("scenario-json")
    }
    linked = []
    for case in cases:
        metadata = json.loads(case.get("comparison-metadata-json") or "{}")
        if (
            metadata.get("comparison-type") == SIMULATION_COMPARISON_TYPE
            and "seed-case" not in metadata
        ):
            seed = plain.get(
                (case["production-class"], case.get("actor-variant-json", ""))
            )
            if seed is not None:
                metadata["seed-case"] = seed["case-id"]
                metadata["seed-production"] = (
                    seed.get("cast-production-name") or seed["case-id"]
                )
                case = {
                    **case,
                    "comparison-metadata-json": json.dumps(metadata, sort_keys=True),
                }
        linked.append(case)
    return linked


def _variant(
    seed: Mapping[str, str], scenario: dict[str, Any], seed_type: str, step: float
) -> dict[str, str]:
    name = _UNSAFE.sub("-", f"{seed['case-id']}-dt-{_step_label(step)}")[:128]
    return {
        "case-id": name,
        "production-class": seed["production-class"],
        "actor-variant-json": seed.get("actor-variant-json", ""),
        "cast-production-name": name,
        "artifact-name": f"simulation-result-{name}",
        "scenario-json": json.dumps({**scenario, "time_step": step}, sort_keys=True),
        "comparison-metadata-json": json.dumps(
            {
                "comparison-type": SIMULATION_COMPARISON_TYPE,
                "seed-case": seed["case-id"],
                "seed-production": seed.get("cast-production-name") or seed["case-id"],
                "seed-comparison-type": seed_type,
                "time-step": step,
            }
        ),
        "source": "simulation",
    }
