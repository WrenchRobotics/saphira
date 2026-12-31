import ast
import json
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any, TypedDict

from saphirapy.cast_swaps import (
    MAX_COMBINED_CAST_CASES,
    MAX_SWAPS_PER_CASE,
    SWAP_METADATA_PREFIX,
    actor_swaps,
    combination_problem,
    combined_variant,
    swap_label,
)
from saphirapy.productions.cast_member_registry import (
    CAST_MEMBER_ALTERNATIVES,
    get_alternatives_for_type,
)
from saphirapy.restaging import BromRestagingManager
from saphirapy.productions.performer_registry import (
    CURATED_PERFORMERS,
    curated_performer_for_class,
    performers_for_role,
)
from saphirapy.syntax_tree.role_argument_reference import RoleArgumentReference
from saphirapy.fanout import (
    ActorResolver,
    RemoteActorUnavailable,
    exhausted_kinds_from_json,
    normalize_fanout_cases,
    plan_limit_message,
)
from saphirapy.scenarios import CONDITIONS_COMPARISON_TYPE, SCENARIO_METADATA_PREFIX
from saphirapy.simulation_variants import SIMULATION_COMPARISON_TYPE


# The exit code of a case that ran out of time, from `timeout` or the facade's own limit.
TIMEOUT_EXIT_CODE = 124
# Statuses of cases whose simulation ran without succeeding, for example because the algorithm was
# too expensive for the task. They are reported but, unlike "failed", do not fail the run.
SIMULATION_OUTCOME_STATUSES = frozenset({"timed-out"})
# The comparison types the PR comment groups results by.
# "simulation" cases are internal (staging-only); see saphirapy.simulation_variants.
COMPARISON_TYPES = frozenset(
    {"actor", "production", CONDITIONS_COMPARISON_TYPE, SIMULATION_COMPARISON_TYPE, "unmapped"}
)


def case_status(exit_code: Any, simulation_outcome: Any = None) -> str:
    """Return a case's status: passed, one of SIMULATION_OUTCOME_STATUSES, or failed."""
    if str(exit_code) == "0":
        return "passed"
    if isinstance(simulation_outcome, dict) and simulation_outcome.get("timed_out") is True:
        return "timed-out"
    return "failed"


# A cast case is a run with an alternative actor or performer Saphira swapped in. When one fails,
# where it failed decides what it means:
# - cast-error: before its cast was built (restaging, installing the performer's package, building
#   the performer, easy_cast_and_build). Saphira's casting contract, or the production's role
#   contract, is broken, so it fails the run like any failure.
# - cast-failed: after its cast was built, in simulation. The alternative failing says something
#   about the alternative, not about the pull request, so it is reported but does not fail the run.
#   So does a curated performer that refuses the script's settings (``CuratedPerformer.refusals``).
CAST_ERROR_STATUS = "cast-error"
CAST_FAILED_STATUS = "cast-failed"
# Statuses that are reported but do not fail the run.
REPORTED_NOT_FAILING_STATUSES = SIMULATION_OUTCOME_STATUSES | {CAST_FAILED_STATUS}


def fails_run(status: str) -> bool:
    """Whether a case with this status fails the run."""
    return status != "passed" and status not in REPORTED_NOT_FAILING_STATUSES


def _row_status(exit_code: Any, simulation_outcome: Any, recorded_status: Any) -> str:
    """A result file's status: from its exit code, except a failure the facade recorded as a
    cast error or a failed cast case keeps that status."""
    status = case_status(exit_code, simulation_outcome)
    if status == "failed" and recorded_status in (CAST_ERROR_STATUS, CAST_FAILED_STATUS):
        return str(recorded_status)
    return status


def cast_case_status(status: str, case: dict, cast_built: Any = False) -> str:
    """
    A case's status, with a failed cast case split by where it failed: ``cast-failed`` when
    its cast was built (``cast_built``, from the result file) and ``cast-error`` when it was not.
    """
    if status != "failed" or not case.get("actor-variant-json"):
        return status
    return CAST_FAILED_STATUS if cast_built is True else CAST_ERROR_STATUS


class ResultRecord(TypedDict):
    production: str
    production_class: str
    exit_code: str
    duration_seconds: str
    status: str
    comparison_type: str
    comparison_metadata: dict[str, Any]
    metrics: dict[str, str]
    # How to compare each metric (better, unit, tolerance), from the built-in evaluator and the
    # script's SAPHIRA_METRICS. See saphirapy.custom_metrics.
    metric_definitions: dict[str, dict[str, Any]]
    # Problems with the script's custom metrics. They never fail the case.
    metric_warnings: list[str]
    # The simulation settings the case ran with (see saphirapy.simulation_settings).
    simulation_settings: dict[str, Any]
    # Why the case's performer refused the script's settings, or "" (see CuratedPerformer.refusals).
    cast_refused: str
    # The script's settings that could not go to a related production (saphirapy.production_swap).
    swap_notes: list[str]


def _comparison_metadata(
    comparison_type: str,
    **metadata: Any,
) -> dict[str, Any]:
    return {
        "comparison-type": comparison_type,
        **{key.replace("_", "-"): value for key, value in metadata.items()},
    }


def _option_constructor_name(instantiation_code: str) -> str | None:
    for statement in ast.parse(instantiation_code).body:
        if not isinstance(statement, ast.Assign) or not isinstance(statement.value, ast.Call):
            continue
        constructor = statement.value.func
        if isinstance(constructor, ast.Name):
            return constructor.id
        if isinstance(constructor, ast.Attribute):
            return constructor.attr
    return None


def _option_dict(option) -> dict[str, Any]:
    return {
        "name": option.name,
        "import_statements": option.import_statements,
        "instantiation_code": option.instantiation_code,
        "variable_name": option.variable_name,
        "method_to_call": option.method_to_call,
        "role": option.role,
        "package_requirement": option.package_requirement,
    }


def _production_name(manager: BromRestagingManager, tree: ast.AST) -> str | None:
    """The class name of the one production a script builds, or None if that is not clear."""
    try:
        instances = manager.find_production_instances(tree)
    except AssertionError:  # it imports no productions
        return None
    return instances[0].production_class.__name__ if len(instances) == 1 else None


def find_alternative_actors_for_production(production_file: Path) -> list[dict[str, Any]]:
    """
    Return the registered replacements for each cast target in a production file: the
    planning algorithms passed to ``easy_cast_and_build()`` (looked up by algorithm
    type), then the performers given for a role (looked up by role name in the
    curated list, leaving out those that are not offered in this production).
    ``cast_call_index`` is the target's index in ``BromRestagingManager.find_cast_targets``.
    """
    parsed_tree = ast.parse(production_file.read_text())
    manager = BromRestagingManager(output_dir=production_file.parent)
    actors: list[dict[str, Any]] = []
    production_name = _production_name(manager, parsed_tree)

    for cast_call_index, target in enumerate(manager.find_cast_targets(parsed_tree)):
        if isinstance(target, RoleArgumentReference):
            current = curated_performer_for_class(
                target.role, target.performer_class, target.uses_default
            )
            current_name = current.name if current is not None else None
            actors.append(
                {
                    "cast_call_index": cast_call_index,
                    "production_variable": target.production_var,
                    "current_actor": target.performer_expr,
                    "current_actor_class": target.performer_class,
                    "actor_type": None,
                    "role": target.role,
                    "parameter": target.parameter,
                    "alternatives": [
                        _option_dict(performer.to_option(target.production_var))
                        for performer in performers_for_role(target.role, production_name)
                        if performer.name != current_name
                    ],
                }
            )
            continue

        current_actor_class = manager._extract_class_name_from_instantiation(
            target.instantiation_node
        )
        alternatives = []
        if target.cast_member_type is not None:
            alternatives = [
                _option_dict(option)
                for option in get_alternatives_for_type(target.cast_member_type)
                if _option_constructor_name(option.instantiation_code) != current_actor_class
            ]

        actors.append(
            {
                "cast_call_index": cast_call_index,
                "production_variable": target.production_var,
                "current_actor": target.cast_member_expr,
                "current_actor_class": current_actor_class,
                "actor_type": target.cast_member_type,
                "role": None,
                "parameter": None,
                "alternatives": alternatives,
            }
        )

    return actors


def make_swap(target: dict[str, Any], alternative: dict[str, Any]) -> dict[str, Any]:
    """
    The swap that puts ``alternative`` in ``target``, both from
    ``find_alternative_actors_for_production``: the actor's option, with where it goes. That is the
    target's ``cast_call_index`` and, for a role, the ``parameter`` it fills, which reports show.
    An alternative holds only ``CastMemberOption`` fields, so what describes the target goes here.
    """
    swap = {"cast_call_index": target["cast_call_index"], **alternative}
    if target.get("parameter") is not None:
        swap["parameter"] = target["parameter"]
    return swap


def _groups_that_can_run(
    targets: list[dict[str, Any]], size: int, groups: list[list[dict[str, Any]]]
) -> Iterator[list[dict[str, Any]]]:
    """
    ``groups`` of swaps, each with ``size`` more from different ``targets``, in the targets' order
    and then their alternatives'. Found one at a time, so a caller that stops early does no more
    work, and a group that cannot run is never added to, since more swaps cannot fix it.
    """
    for place in range(len(targets) - size + 1):
        target = targets[place]
        larger = (
            candidate
            for group in groups
            for alternative in target["alternatives"]
            for candidate in [[*group, make_swap(target, alternative)]]
            if len(candidate) == 1 or combination_problem(candidate) is None
        )
        if size == 1:
            yield from larger
        elif found := list(larger):
            yield from _groups_that_can_run(targets[place + 1 :], size - 1, found)


def combined_actor_swaps(
    targets: list[dict[str, Any]], limit: int = MAX_COMBINED_CAST_CASES
) -> list[list[dict[str, Any]]]:
    """
    The cases that swap two or more cast targets at once, from
    ``find_alternative_actors_for_production``: pairs of targets first, then larger groups, up to
    ``MAX_SWAPS_PER_CASE`` targets and ``limit`` cases in all. Each case takes one alternative for
    each target in its group; groups that cannot run in one script (see
    ``cast_swaps.combination_problem``) are left out.
    """
    combinations: list[list[dict[str, Any]]] = []
    for size in range(2, MAX_SWAPS_PER_CASE + 1):
        found = islice(_groups_that_can_run(targets, size, [[]]), limit - len(combinations))
        before = len(combinations)
        combinations.extend(found)
        # With no group of this size there is no larger one either
        if len(combinations) in (before, limit):
            break
    return combinations


def combined_cast_case(production_class: str, swaps: list[dict[str, Any]]) -> dict[str, Any]:
    """A local cast case that makes all of ``swaps`` in one run."""
    variant = combined_variant(swaps)
    ordered = variant if isinstance(variant, list) else [variant]
    key = "-".join(f"{swap['name']}-{swap['cast_call_index']}" for swap in ordered)
    return {
        "production-class": production_class,
        "actor-variant-json": json.dumps(variant),
        "cast-production-name": f"actors-{key}",
        "artifact-name": f"actor-result-{key}",
        "comparison-metadata-json": json.dumps(swap_metadata(ordered)),
    }


def swap_metadata(swaps: list[dict[str, Any]]) -> dict[str, Any]:
    """
    The comparison metadata of a case that makes several swaps: what the Actor and Cast Call
    columns show (``planner=armour, tracker=armour`` and ``0, 1``), and each swap on its own, as
    ``swap.<cast_call_index>.actor`` and, for a role, ``.parameter`` and ``.role``. These are
    separate entries because the Wrench API limits the length of each one.
    """
    metadata = _comparison_metadata(
        "actor",
        actor_name=", ".join(swap_label(swap) for swap in swaps),
        cast_call_index=", ".join(str(swap["cast_call_index"]) for swap in swaps),
        roles_changed=sorted({swap["role"] for swap in swaps if swap.get("role")}),
    )
    for swap in swaps:
        prefix = f"{SWAP_METADATA_PREFIX}{swap['cast_call_index']}."
        metadata[f"{prefix}actor"] = swap["name"]
        for field in ("parameter", "role"):
            if swap.get(field):
                metadata[f"{prefix}{field}"] = swap[field]
    return metadata


def with_swap_metadata(
    metadata: dict[str, Any] | None, actor_variant_json: str
) -> dict[str, Any] | None:
    """Record the swaps a case makes in its comparison metadata.

    Entries about the swaps always describe the ones this runner resolved and makes, so any the
    fanout service sent are replaced, and a cast case is an actor case even if it sent none
    (except a ``vary: simulation`` variant, which stays a simulation case). Its other entries,
    such as a description, are kept.
    """
    swaps = actor_swaps(actor_variant_json)
    if not swaps:
        return metadata
    if len(swaps) == 1:
        made = _comparison_metadata("actor", actor_name=swaps[0].get("name"))
        # Only a label, also for a case that failed: a missing index must not fail the report
        if "cast_call_index" in swaps[0]:
            made["cast-call-index"] = swaps[0]["cast_call_index"]
    else:
        made = swap_metadata(swaps)
    kept = {
        key: value
        for key, value in (metadata or {}).items()
        if key != "roles-changed" and not str(key).startswith(SWAP_METADATA_PREFIX)
    }
    if kept.get("comparison-type") == SIMULATION_COMPARISON_TYPE:
        # A simulation variant of a cast seed: its swaps are recorded, but it stays a
        # simulation case, compared with its seed rather than with the baseline
        made.pop("comparison-type", None)
    return {**kept, **made}


def build_remote_actor_resolver(production_file: Path) -> ActorResolver:
    """Resolve remote ``{"cast_call_index", "actor"}`` references against the local registry.

    A reference expands to exactly the actor variant a local case for the same alternative
    would carry, so executable code only ever comes from this installed Saphira version.
    """
    swaps_by_call: dict[int, dict[str, dict[str, Any]]] | None = None

    def resolve(cast_call_index: int, actor_name: str) -> dict[str, Any]:
        nonlocal swaps_by_call
        if swaps_by_call is None:
            swaps_by_call = {
                actor["cast_call_index"]: {
                    alternative["name"]: make_swap(actor, alternative)
                    for alternative in actor["alternatives"]
                }
                for actor in find_alternative_actors_for_production(production_file)
            }
        registered = {
            option.name for options in CAST_MEMBER_ALTERNATIVES.values() for option in options
        } | {performer.name for performer in CURATED_PERFORMERS}
        if actor_name not in registered:
            raise RemoteActorUnavailable(
                f"actor {actor_name!r} is not in this Saphira version's actor registry "
                "(it may need a newer saphira release)"
            )
        swap = swaps_by_call.get(cast_call_index, {}).get(actor_name)
        if swap is None:
            raise RemoteActorUnavailable(
                f"actor {actor_name!r} is not an alternative for cast call {cast_call_index} "
                f"in {production_file.name}"
            )
        return dict(swap)

    return resolve


def build_cast_production_outputs(
    detection_json: str,
    production_file: Path,
    include_alternative_productions: bool,
    include_alternative_actors: bool,
) -> dict[str, str]:
    """Build GitHub Actions matrix outputs for baseline and optional cast productions."""
    payload = json.loads(detection_json)
    related_productions = payload.get("related_productions") or []
    if not isinstance(related_productions, list):
        raise ValueError("related_productions must be a list")

    detected_production = str(payload.get("detected_production_class") or "UNMAPPED")
    alternative_productions: list[str] = []
    if include_alternative_productions and detected_production != "UNMAPPED":
        alternative_productions = [
            str(production)
            for production in related_productions
            if str(production) != detected_production
        ]

    alternative_actors: list[dict[str, Any]] = []
    actor_combinations: list[list[dict[str, Any]]] = []
    if include_alternative_actors and detected_production != "UNMAPPED":
        targets = find_alternative_actors_for_production(production_file)
        for actor in targets:
            for alternative in actor["alternatives"]:
                alternative_actors.append(make_swap(actor, alternative))
        actor_combinations = combined_actor_swaps(targets)

    # The detected production always runs, as the baseline the other cases compare against, even
    # when it has no related productions (GraspSelection1, for example), so conditions cases have
    # a run under the default conditions to compare with.
    baseline_productions = [
        str(production)
        for production in related_productions
        if str(production) == detected_production or str(production) in alternative_productions
    ]
    if detected_production != "UNMAPPED" and detected_production not in baseline_productions:
        baseline_productions.insert(0, detected_production)
    cast_productions: list[dict[str, Any]] = [
        {
            "production-class": str(production),
            "actor-variant-json": "",
            "cast-production-name": f"production-{production}",
            "artifact-name": f"matrix-result-{production}",
            "comparison-metadata-json": json.dumps(
                _comparison_metadata(
                    "production",
                    actor_configuration="current",
                )
            ),
        }
        for production in baseline_productions
    ]
    cast_productions.extend(
        {
            "production-class": detected_production,
            "actor-variant-json": json.dumps(actor),
            "cast-production-name": f"actor-{actor['name']}-{actor['cast_call_index']}",
            "artifact-name": f"actor-result-{actor['name']}-{actor['cast_call_index']}",
            "comparison-metadata-json": json.dumps(
                _comparison_metadata(
                    "actor",
                    actor_name=actor["name"],
                    cast_call_index=actor["cast_call_index"],
                    current_actor_class=actor.get("current_actor_class"),
                    actor_type=actor.get("actor_type"),
                )
            ),
        }
        for actor in alternative_actors
    )
    cast_productions.extend(
        combined_cast_case(detected_production, swaps) for swaps in actor_combinations
    )
    cast_productions = normalize_fanout_cases(cast_productions)

    return {
        "detected-production": detected_production,
        "alternative-productions-json": json.dumps(alternative_productions),
        "alternative-actors-json": json.dumps(alternative_actors),
        "has-alternative-productions": str(bool(alternative_productions)).lower(),
        "has-alternative-actors": str(bool(alternative_actors)).lower(),
        "cast-productions-json": json.dumps(cast_productions),
    }


def finalize_result_payload(
    result_json_path: Path,
    production_class: str,
    exit_code: int,
    duration_seconds: float,
    restaged_file_default: str,
    cast_production_name: str | None = None,
    comparison_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if result_json_path.exists():
        try:
            payload = json.loads(result_json_path.read_text())
        except Exception:
            payload = {}

    payload.setdefault("production_class", production_class)
    payload.setdefault("restaged_file", restaged_file_default)
    payload["exit_code"] = int(exit_code)
    payload["duration_seconds"] = float(duration_seconds)
    # What the simulation did, as opposed to whether Saphira could run it. For now only timeouts.
    payload["simulation_outcome"] = {"timed_out": exit_code == TIMEOUT_EXIT_CODE}
    payload["status"] = case_status(exit_code, payload["simulation_outcome"])
    if cast_production_name is not None:
        payload["cast_production_name"] = cast_production_name
    if comparison_metadata:
        payload["comparison_metadata"] = comparison_metadata
        comparison_type = comparison_metadata.get("comparison-type")
        if comparison_type is not None:
            payload["comparison_type"] = str(comparison_type)

    result_json_path.parent.mkdir(parents=True, exist_ok=True)
    result_json_path.write_text(json.dumps(payload, indent=2))
    return payload


def _parse_directories(raw: str) -> list[Path]:
    directories = [line.strip() for line in raw.splitlines() if line.strip()]
    if not directories:
        directories = ["productions/matrix-results"]
    return [Path(directory) for directory in directories]


def _collect_result_files(directories: list[Path]) -> list[Path]:
    files: list[Path] = []
    for directory in directories:
        if directory.is_dir():
            files.extend(sorted(directory.rglob("*.json")))
    return files


def _classify_comparison(
    payload: dict[str, Any], fallback_name: str
) -> tuple[str, dict[str, Any]]:
    metadata = payload.get("comparison_metadata")
    if isinstance(metadata, dict):
        comparison_type = metadata.get("comparison-type") or metadata.get("comparison_type")
        if comparison_type in COMPARISON_TYPES:
            return str(comparison_type), metadata

    comparison_type = payload.get("comparison_type")
    if comparison_type in COMPARISON_TYPES:
        return str(comparison_type), metadata if isinstance(metadata, dict) else {}

    if fallback_name.startswith("actor-"):
        return "actor", {}
    if fallback_name.startswith("baseline-") or fallback_name.startswith("production-"):
        return "production", {}
    return "unmapped", {}


def _normalize_result_file(file_path: Path) -> ResultRecord:
    production = file_path.stem
    production_class = file_path.stem
    exit_code = "parse_error"
    simulation_outcome: Any = None
    duration_seconds = "n/a"
    metrics: dict[str, str] = {}
    metric_definitions: dict[str, dict[str, Any]] = {}
    metric_warnings: list[str] = []
    comparison_type = "unmapped"
    comparison_metadata: dict[str, Any] = {}
    recorded_status: Any = None
    simulation_settings: dict[str, Any] = {}
    cast_refused = ""
    swap_notes: list[str] = []

    try:
        payload = json.loads(file_path.read_text())
        if not isinstance(payload, dict):
            raise ValueError("result payload must be an object")
        comparison_name = str(payload.get("cast_production_name") or file_path.stem)
        production = str(payload.get("cast_production_name") or file_path.stem)
        production_class = str(payload.get("production_class") or production_class)
        exit_code = str(payload.get("exit_code", "unknown"))
        simulation_outcome = payload.get("simulation_outcome")
        recorded_status = payload.get("status")
        if isinstance(payload.get("simulation_settings"), dict):
            simulation_settings = payload["simulation_settings"]
        cast_refused = str(payload.get("cast_refused") or "")
        if isinstance(payload.get("swap_notes"), list):
            swap_notes = [str(note) for note in payload["swap_notes"]]
        duration_seconds = str(payload.get("duration_seconds", "n/a"))
        comparison_type, comparison_metadata = _classify_comparison(payload, comparison_name)
        metrics_payload = payload.get("metrics")
        if isinstance(metrics_payload, dict):
            metrics = {str(name): str(value) for name, value in metrics_payload.items()}
        definitions_payload = payload.get("metric_definitions")
        if isinstance(definitions_payload, dict):
            metric_definitions = {
                str(name): dict(definition)
                for name, definition in definitions_payload.items()
                if isinstance(definition, dict)
            }
        warnings_payload = payload.get("metric_warnings")
        if isinstance(warnings_payload, list):
            metric_warnings = [str(warning) for warning in warnings_payload]
    except Exception:
        pass

    return {
        "production": production,
        "production_class": production_class,
        "exit_code": exit_code,
        "duration_seconds": duration_seconds,
        "status": _row_status(exit_code, simulation_outcome, recorded_status),
        "comparison_type": comparison_type,
        "comparison_metadata": comparison_metadata,
        "metrics": metrics,
        "metric_definitions": metric_definitions,
        "metric_warnings": metric_warnings,
        "simulation_settings": simulation_settings,
        "cast_refused": cast_refused,
        "swap_notes": swap_notes,
    }


def _simulation_settings_lines(rows: list[ResultRecord]) -> list[str]:
    """Which simulation settings each case ran with, when the production suggested them."""
    groups: dict[tuple[str, str, str], list[str]] = {}
    for row in rows:
        for name, entry in sorted((row.get("simulation_settings") or {}).items()):
            if not isinstance(entry, dict):
                continue
            if entry.get("source") == "suggested":
                key = (name, str(entry.get("value")), str(entry.get("reason", "suggested")))
            else:
                key = (name, str(entry.get("value", "as set")), f"set by the {entry.get('source')}")
            groups.setdefault(key, []).append(str(row["production"]))
    if not groups:
        return []
    lines = ["", "Simulation settings:"]
    for (name, value, reason), cases in sorted(groups.items()):
        lines.append(f"- {name} = {value} ({reason}): {', '.join(sorted(cases))}")
    return lines


def _swap_note_lines(rows: list[ResultRecord]) -> list[str]:
    """What changed in the script's settings to run it in a related production."""
    lines = [
        f"- {row['production']}: {' '.join(note.split())}"
        for row in sorted(rows, key=lambda row: row["production"])
        for note in row.get("swap_notes") or []
    ]
    return ["", "Settings that did not carry over:", *lines] if lines else []


def _refusal_lines(rows: list[ResultRecord]) -> list[str]:
    """Why performers refused the script's settings, a line per case."""
    refused = {row["production"]: row.get("cast_refused") for row in rows}
    lines = [
        # One line each, however the error was laid out
        f"- {case}: {' '.join(reason.split())}"
        for case, reason in sorted(refused.items())
        if reason
    ]
    return ["", "Casts that refused the script's settings:", *lines] if lines else []


def collect_result_records(results_directories: str) -> list[ResultRecord]:
    """Return one record per result JSON file under the newline-separated directories."""
    return [
        _normalize_result_file(file_path)
        for file_path in _collect_result_files(_parse_directories(results_directories))
    ]


def _metric_names(rows: list[ResultRecord]) -> list[str]:
    names: list[str] = []
    for row in rows:
        for name in row["metrics"]:
            if name not in names:
                names.append(name)
    return names


def _append_results_table(
    lines: list[str],
    heading: str,
    headers: list[str],
    rows: list[list[str]],
    metric_names: list[str],
) -> None:
    if not rows:
        return

    lines.append(heading)
    full_headers = headers + metric_names
    lines.append("| " + " | ".join(full_headers) + " |")
    alignments = ["---"] * len(headers) + ["---:"] * len(metric_names)
    lines.append("| " + " | ".join(alignments) + " |")
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")


def _append_transposed_results_table(
    lines: list[str],
    heading: str,
    field_names: list[str],
    columns: list[list[str]],
) -> None:
    """Render a table where each entry of `columns` is a column; the first value becomes its header."""
    if not columns:
        return

    lines.append(heading)
    lines.append("| " + " | ".join([field_names[0]] + [column[0] for column in columns]) + " |")
    lines.append("| " + " | ".join(["---"] * (len(columns) + 1)) + " |")
    for index, field_name in enumerate(field_names[1:], start=1):
        lines.append(
            "| " + " | ".join([field_name] + [column[index] for column in columns]) + " |"
        )


def scenario_values(metadata: dict[str, Any]) -> list[tuple[str, str]]:
    """Return the (parameter, value) pairs a conditions case ran with, from its metadata."""
    return sorted(
        (str(key)[len(SCENARIO_METADATA_PREFIX):], str(value))
        for key, value in metadata.items()
        if str(key).startswith(SCENARIO_METADATA_PREFIX)
    )


def _append_conditions_table(
    lines: list[str],
    conditions_rows: list[ResultRecord],
    production_rows: list[ResultRecord],
    result_values: Any,
) -> None:
    """Compare conditions cases with their production run under its default conditions."""
    if not conditions_rows:
        return
    conditions_classes = {row["production_class"] for row in conditions_rows}
    rows = [
        row
        for row in production_rows
        if row["production_class"] in conditions_classes
        and str(row["comparison_metadata"].get("actor-configuration") or "current") == "current"
    ] + conditions_rows

    metric_names = _metric_names(rows)
    table_rows: list[list[str]] = []
    for row in rows:
        values = scenario_values(row["comparison_metadata"])
        changed = "<br>".join(f"{name} = {value}" for name, value in values) or "Defaults"
        table_rows.append(
            [
                changed.replace("|", "\\|"),
                row["production_class"].replace("|", "\\|"),
                row["production"].replace("|", "\\|"),
                row["exit_code"],
                row["duration_seconds"],
                row["status"],
                *result_values(row, metric_names),
            ]
        )
    _append_transposed_results_table(
        lines,
        "#### Start-State Comparison",
        [
            "Start state",
            "Production",
            "Cast Production",
            "Exit Code",
            "Duration (s)",
            "Status",
            *_metric_headers(rows, metric_names),
        ],
        table_rows,
    )


def _append_simulation_section(lines, rows, simulation_rows, result_values) -> None:
    """
    The simulation variants beside their seeds: each seed case at the time step it ran with,
    then its variants, so a metric that moves with the time step stands out.
    """
    if not simulation_rows:
        return
    by_production = {row["production"]: row for row in rows}
    ordered: list[tuple[str, ResultRecord]] = []
    for row in simulation_rows:
        seed_name = str(row["comparison_metadata"].get("seed-production") or "")
        seed = by_production.get(seed_name)
        if seed is not None and all(seed is not entry for _, entry in ordered):
            ordered.append((seed_name, seed))
        ordered.append((seed_name, row))
    metric_names = _metric_names([row for _, row in ordered])
    table_rows = []
    for seed_name, row in ordered:
        if row["comparison_type"] == SIMULATION_COMPARISON_TYPE:
            step = row["comparison_metadata"].get("time-step")
        else:
            step = (row.get("simulation_settings") or {}).get("time_step", {}).get("value")
        table_rows.append(
            [
                # A Wrench API simulation case whose production has no plain case in this run
                seed_name.replace("|", "\\|") or "(none in this run)",
                # A seed with no suggested step ran at the production's own default
                "default" if step is None else f"{float(step):g}",
                row["production"].replace("|", "\\|"),
                row["exit_code"],
                row["duration_seconds"],
                row["status"],
                *result_values(row, metric_names),
            ]
        )
    _append_transposed_results_table(
        lines,
        "#### Simulation Comparison",
        [
            "Seed",
            "Time step (s)",
            "Cast Production",
            "Exit Code",
            "Duration (s)",
            "Status",
            *_metric_headers([row for _, row in ordered], metric_names),
        ],
        table_rows,
    )


def _metric_headers(rows: list[ResultRecord], names: list[str]) -> list[str]:
    """Table headers for the metric columns, with each metric's unit when a case defines one."""
    headers = []
    for name in names:
        unit = next(
            (
                str(row["metric_definitions"][name]["unit"])
                for row in rows
                if row["metric_definitions"].get(name, {}).get("unit")
            ),
            "",
        )
        header = f"{name} ({unit})" if unit else name
        headers.append(header.replace("|", "\\|"))
    return headers


MAX_SUMMARY_METRIC_WARNINGS = 20


def _append_metric_warnings(lines: list[str], rows: list[ResultRecord]) -> None:
    """List each distinct metric warning once, with the cases it came from."""
    cases_by_warning: dict[str, list[str]] = {}
    for row in rows:
        for warning in row["metric_warnings"]:
            cases = cases_by_warning.setdefault(warning, [])
            if row["production"] not in cases:
                cases.append(row["production"])
    if not cases_by_warning:
        return

    lines.extend(["", "#### Metric Warnings", ""])
    for warning, cases in list(cases_by_warning.items())[:MAX_SUMMARY_METRIC_WARNINGS]:
        shown = ", ".join(f"`{case}`" for case in cases[:3])
        more = f" and {len(cases) - 3} more" if len(cases) > 3 else ""
        # Exception messages can span lines; keep each warning on its list item.
        text = " ".join(warning.split())[:300]
        lines.append(f"- {text} ({shown}{more})")
    if (hidden := len(cases_by_warning) - MAX_SUMMARY_METRIC_WARNINGS) > 0:
        lines.append(f"- {hidden} more warning(s) are in the cases' result JSON files")


def build_summary(
    results_directories: str, exhausted_kinds_json: str = "", brom_drake_notice: str = ""
) -> str:
    """The combined results as Markdown, for the job summary and the workflow's PR comment.

    ``exhausted_kinds_json`` is the facade's ``exhausted-kinds-json`` output: kinds left out by
    the account's monthly plan limit, listed first so a run with fewer cases says why.
    ``brom_drake_notice`` says that Saphira replaced the workflow's own brom_drake, if it did.
    """
    rows = collect_result_records(results_directories)

    lines = ["### Combined Saphira Metrics"]
    notice = " ".join(brom_drake_notice.split())
    if notice:
        lines.extend(["", "#### brom_drake version", "", f"- {notice}", ""])
    exhausted = exhausted_kinds_from_json(exhausted_kinds_json)
    if exhausted:
        lines.extend(["", "#### Plan limits", ""])
        lines.extend(f"- {plan_limit_message(item)}" for item in exhausted)
        lines.append("")
    if not rows:
        lines.append("- No result files were found")
        return "\n".join(lines)

    pass_count = 0
    timed_out_count = 0
    cast_failed_count = 0
    cast_error_count = 0
    fail_count = 0
    parse_error_count = 0

    for row in rows:
        if row["exit_code"] == "parse_error":
            parse_error_count += 1
        if row["status"] == "passed":
            pass_count += 1
        elif row["status"] == "timed-out":
            timed_out_count += 1
        elif row["status"] == CAST_FAILED_STATUS:
            cast_failed_count += 1
        else:
            cast_error_count += row["status"] == CAST_ERROR_STATUS
            fail_count += 1

    production_rows = [row for row in rows if row["comparison_type"] == "production"]
    actor_rows = [row for row in rows if row["comparison_type"] == "actor"]
    actor_rows.extend(
        row for row in production_rows if row["production"].startswith("baseline-")
    )
    conditions_rows = [
        row for row in rows if row["comparison_type"] == CONDITIONS_COMPARISON_TYPE
    ]
    other_rows = [row for row in rows if row["comparison_type"] == "unmapped"]
    simulation_rows = [
        row for row in rows if row["comparison_type"] == SIMULATION_COMPARISON_TYPE
    ]

    def result_values(row: ResultRecord, values: list[str]) -> list[str]:
        metric_values = [row["metrics"].get(name, "") for name in values]
        return [value.replace("|", "\\|") for value in metric_values]

    actor_metric_names = _metric_names(actor_rows)
    actor_table_rows: list[list[str]] = []
    for row in actor_rows:
        metadata = row["comparison_metadata"]
        actor_name = str(
            metadata.get("actor-name")
            or metadata.get("actor_name")
            or "Current actors"
        )
        cast_call_value = metadata.get("cast-call-index")
        if cast_call_value is None:
            cast_call_value = metadata.get("cast_call_index")
        cast_call_index = "" if cast_call_value is None else str(cast_call_value)
        actor_table_rows.append(
            [
                actor_name.replace("|", "\\|"),
                cast_call_index.replace("|", "\\|"),
                row["production_class"].replace("|", "\\|"),
                row["production"].replace("|", "\\|"),
                row["exit_code"],
                row["duration_seconds"],
                row["status"],
                *result_values(row, actor_metric_names),
            ]
        )
    _append_transposed_results_table(
        lines,
        "#### Actor Comparison",
        [
            "Actor",
            "Cast Call",
            "Production",
            "Cast Production",
            "Exit Code",
            "Duration (s)",
            "Status",
            *_metric_headers(actor_rows, actor_metric_names),
        ],
        actor_table_rows,
    )

    production_metric_names = _metric_names(production_rows)
    production_table_rows: list[list[str]] = []
    for row in production_rows:
        metadata = row["comparison_metadata"]
        actor_configuration = str(
            metadata.get("actor-configuration")
            or metadata.get("actor_configuration")
            or "Current actors"
        )
        production_table_rows.append(
            [
                row["production_class"].replace("|", "\\|"),
                row["production"].replace("|", "\\|"),
                actor_configuration.replace("|", "\\|"),
                row["exit_code"],
                row["duration_seconds"],
                row["status"],
                *result_values(row, production_metric_names),
            ]
        )
    _append_transposed_results_table(
        lines,
        "#### Production Comparison",
        [
            "Production",
            "Cast Production",
            "Actor Configuration",
            "Exit Code",
            "Duration (s)",
            "Status",
            *_metric_headers(production_rows, production_metric_names),
        ],
        production_table_rows,
    )

    _append_conditions_table(lines, conditions_rows, production_rows, result_values)

    other_metric_names = _metric_names(other_rows)
    other_table_rows: list[list[str]] = []
    for row in other_rows:
        other_table_rows.append(
            [
                row["production_class"].replace("|", "\\|"),
                row["exit_code"],
                row["duration_seconds"],
                row["status"],
                *result_values(row, other_metric_names),
            ]
        )
    _append_results_table(
        lines,
        "#### Other Results",
        ["Result", "Exit Code", "Duration (s)", "Status"],
        other_table_rows,
        _metric_headers(other_rows, other_metric_names),
    )

    _append_simulation_section(lines, rows, simulation_rows, result_values)

    lines.append("")
    timed_out = f"{timed_out_count} timed out, " if timed_out_count else ""
    cast_failed = f"{cast_failed_count} cast failed, " if cast_failed_count else ""
    cast_errors = (
        f" (including {cast_error_count} cast error{'s' if cast_error_count != 1 else ''})"
        if cast_error_count
        else ""
    )
    lines.append(
        f"Totals: {pass_count} passed, {timed_out}{cast_failed}{fail_count} failed{cast_errors}"
    )
    lines.extend(_simulation_settings_lines(rows))
    lines.extend(_swap_note_lines(rows))
    lines.extend(_refusal_lines(rows))
    if parse_error_count:
        lines.append(f"Warning: {parse_error_count} result file(s) could not be parsed")
    _append_metric_warnings(lines, rows)

    return "\n".join(lines)