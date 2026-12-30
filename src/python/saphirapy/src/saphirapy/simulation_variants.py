"""
``vary: simulation``: each seed case again at other simulation settings. Internal and staging-only.

A seed is any case the run has after fanout: the baseline, related productions, cast and
start-state cases, local or from the Wrench API. With ``vary: simulation``, Saphira adds, for
every seed whose production has a ``time_step`` simulation field, one case per time step in the
list the workflow sets (``SAPHIRA_SIMULATION_TIME_STEPS``, comma-separated seconds). A variant
is its seed with that time step in its scenario, so it runs the seed's cast and start state.

It follows other rules than the other ``vary`` values:

- It is not a kind of case the Wrench API makes. Saphira never sends it in a fanout request,
  so the plan's limits and the service's choices never leave it out, and it is applied to
  remote seeds as well as local ones.
- A seed's own simulation needs still hold: a step larger than what a cast seed's curated
  performer allows on that production (``CuratedPerformer.max_time_steps``) is skipped.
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

    :raises ValueError: If a value isn't a positive, finite number, or the list is empty.
    """
    steps: list[float] = []
    for text in (raw or "").split(","):
        text = text.strip()
        if not text:
            continue
        try:
            step = float(text)
        except ValueError:
            raise ValueError(f"{TIME_STEPS_ENV}: {text!r} is not a number of seconds") from None
        if not math.isfinite(step) or step <= 0:
            raise ValueError(f"{TIME_STEPS_ENV}: {text!r} must be a positive number of seconds")
        if step not in steps:
            steps.append(step)
    if not steps:
        raise ValueError(f"vary: simulation needs {TIME_STEPS_ENV}, a comma-separated list of time steps")
    return steps


def _step_label(step: float) -> str:
    return f"{step:g}".replace("+", "")


def _time_step_field(production_class_name: str) -> bool:
    """Whether the production has a ``time_step`` simulation field in this brom_drake."""
    import brom_drake.productions.all as brom_all

    from .simulation_settings import simulation_field_names

    production = getattr(brom_all, production_class_name, None)
    return isinstance(production, type) and "time_step" in simulation_field_names(production)


def _performer_cap(production_class_name: str, actor_variant: str) -> tuple[float, str] | None:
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
    The variant cases for ``seeds`` (normalized fanout cases), seed by seed and step by step,
    up to ``limit``, and warnings for what was left out. A seed that already sets ``time_step``
    gets no variants.
    """
    variants: list[dict[str, str]] = []
    warnings: list[str] = []
    no_field: set[str] = set()
    skipped_by_cap = 0
    left_out = 0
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
        metadata = json.loads(seed.get("comparison-metadata-json") or "{}")
        seed_type = str(metadata.get("comparison-type") or "")
        for step in time_steps:
            if cap is not None and step > cap[0]:
                skipped_by_cap += 1
                continue
            if len(variants) >= limit:
                left_out += 1
                continue
            name = _UNSAFE.sub("-", f"{seed['case-id']}-dt-{_step_label(step)}")[:128]
            variants.append(
                {
                    "case-id": name,
                    "production-class": production,
                    "actor-variant-json": seed.get("actor-variant-json", ""),
                    "cast-production-name": name,
                    "artifact-name": f"simulation-result-{name}",
                    "scenario-json": json.dumps({**scenario, "time_step": step}, sort_keys=True),
                    "comparison-metadata-json": json.dumps(
                        {
                            "comparison-type": SIMULATION_COMPARISON_TYPE,
                            "seed-case": seed["case-id"],
                            "seed-production": seed.get("cast-production-name")
                            or seed["case-id"],
                            "seed-comparison-type": seed_type,
                            "time-step": step,
                        }
                    ),
                    "source": "simulation",
                }
            )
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
