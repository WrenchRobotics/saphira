import argparse
import ast
import importlib.util
import inspect
import json
import sys
import traceback
import uuid
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import ModuleType

import brom_drake.productions.all as brom_all
from saphirapy.cast_swaps import actor_swaps, combination_problem, combined_variant, swap_label
from saphirapy.custom_metrics import (
    METRICS_FUNCTION_NAME,
    collect_custom_metrics,
    defines_custom_metrics,
    merge_metrics,
)
from saphirapy.production_swap import constants
from saphirapy.productions.evaluators.registry import evaluators_for, metric_definitions
from saphirapy.productions.performer_registry import cast_refusal
from saphirapy.simulation_settings import resolve_simulation_settings
from saphirapy.restaging import (
    CAST_BUILT_FLAG,
    SCRIPT_ERROR,
    BromRestagingManager,
    force_watcher_in_ast,
)
from saphirapy.scenarios import validate_scenario
from saphirapy.syntax_tree.cast_member_option import CastMemberOption
from saphirapy.syntax_tree.role_argument_reference import RoleArgumentReference


def _yaml_scalar(value: object) -> str:
    return json.dumps(value)


def installed_package_version(distribution_name: str) -> str:
    """Return the installed distribution version, or ``unknown`` if unavailable."""
    try:
        return version(distribution_name)
    except PackageNotFoundError:
        return "unknown"


def write_restaging_manifest(
    manifest_path: Path,
    target_file: Path,
    production_class_name: str,
    restaged_file: Path,
    cast_production_name: str,
    current_actors: list[dict[str, str | int | None]],
    actor_variant: dict | list | None,
    exit_code: int,
    scenario: dict | None = None,
) -> None:
    """Write the exact restaging inputs and generated file location as YAML."""
    lines = [
        f"cast_production_name: {_yaml_scalar(cast_production_name)}",
        f"source_file: {_yaml_scalar(str(target_file))}",
        f"production_class: {_yaml_scalar(production_class_name)}",
        f"restaged_file: {_yaml_scalar(str(restaged_file))}",
        f"exit_code: {exit_code}",
        "package_versions:",
        f"  brom_drake: {_yaml_scalar(installed_package_version('brom_drake'))}",
        f"  drake: {_yaml_scalar(installed_package_version('drake'))}",
        f"  saphirapy: {_yaml_scalar(installed_package_version('saphirapy'))}",
        f"current_actors: {_yaml_scalar(current_actors)}",
    ]
    swaps = actor_swaps(actor_variant)
    if not swaps:
        lines.append("actor_variant: null")
    elif len(swaps) == 1:
        lines.append("actor_variant:")
        for key, value in swaps[0].items():
            lines.append(f"  {key}: {_yaml_scalar(value)}")
    else:
        lines.append("actor_variant:")
        for swap in swaps:
            prefix = "  - "
            for key, value in swap.items():
                lines.append(f"{prefix}{key}: {_yaml_scalar(value)}")
                prefix = "    "
    # The validated values the production was constructed with, or null for its defaults.
    lines.append(f"scenario: {_yaml_scalar(scenario)}")

    manifest_path.write_text("\n".join(lines) + "\n")


def _append_production_return_to_main(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            node.body.append(ast.parse("return locals().get('production')").body[0])
            return ast.fix_missing_locations(tree)

    return tree


def _load_module_from_path(module_path: Path) -> ModuleType:
    module_name = f"_saphira_restaged_{module_path.stem}_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module from {module_path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _invoke_restaged_main(restaged_module: ModuleType):
    main_fn = getattr(restaged_module, "main", None)
    if not callable(main_fn):
        raise ValueError("Restaged module must define a callable main()")

    signature = inspect.signature(main_fn)
    kwargs = {}
    for name, parameter in signature.parameters.items():
        if name == "meshcat_port_number":
            kwargs[name] = -1
            continue

        if parameter.default is inspect._empty and parameter.kind not in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            raise ValueError(
                f"Unsupported restaged main() parameter {name!r}; only defaulted parameters are supported."
            )

    return main_fn(**kwargs)


def _run_restaged_module(restaged_file: Path) -> tuple[ModuleType | None, object, int]:
    """Load and run the restaged script. Returns the module, main()'s production, and exit code.

    The module is returned even when main() fails, so its custom metric definitions can be read.
    """
    restaged_module = None
    try:
        restaged_module = _load_module_from_path(restaged_file)
        return restaged_module, _invoke_restaged_main(restaged_module), 0
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1 if exc.code else 0
        return restaged_module, None, int(exit_code)
    except Exception as error:
        traceback.print_exc()
        if restaged_module is not None:
            setattr(restaged_module, SCRIPT_ERROR, str(error))
        return restaged_module, None, 1


def _flush_watcher(production) -> None:
    """Write the brom watcher's raw data and figures, so metrics can read them from disk."""
    watcher = getattr(production, "watcher", None)
    if watcher is not None:
        if hasattr(watcher, "_save_figures"):
            watcher._save_figures()
        if hasattr(watcher, "_save_raw_data"):
            watcher._save_raw_data()


# How to compare each built-in metric, whichever evaluator reported it.
BUILTIN_METRIC_DEFINITIONS = metric_definitions()


def _collect_additional_metrics(production, warnings: list[str] | None = None) -> dict[str, float]:
    """The built-in metrics of every evaluator placed on the production (see
    saphirapy.productions.evaluators.registry); problems go to ``warnings``.

    Each evaluator is measured on its own, so one that fails or can't measure this run costs only
    its own metrics.
    """
    if warnings is None:
        warnings = []
    metrics: dict[str, float] = {}
    for evaluator_class in evaluators_for(production):
        evaluator = evaluator_class(production)
        try:
            values, evaluator_warnings = evaluator.measure()
        except Exception as error:
            if not evaluator_class.ERRORS_ARE_WARNINGS:
                raise
            # A failed measurement costs the case these metrics, not its result.
            traceback.print_exc()
            warnings.append(
                f"measuring {evaluator_class.MEASURE} failed ({type(error).__name__}: {error}), "
                f"so the case reports no {evaluator_class.KIND} metrics"
            )
            continue
        metrics.update({name: float(value) for name, value in values.items()})
        warnings.extend(evaluator_warnings)
    return metrics


def collect_case_metrics(
    restaged_module: ModuleType | None, production, exit_code: int = 0
) -> tuple[dict[str, float], dict[str, dict], list[str]]:
    """The case's metric values, how to compare them, and any warnings about the script's metrics.

    Built-in metrics come first; the script's saphira_metrics() and SAPHIRA_METRICS are merged
    over them. See saphirapy.custom_metrics.
    """
    flush_warnings: list[str] = []
    if production is None and exit_code == 0 and hasattr(restaged_module, METRICS_FUNCTION_NAME):
        # main() finished, but Saphira only finds the production through a local of this name.
        flush_warnings.append(
            "main() has no local variable named `production`, so saphira_metrics was not "
            "called; assign the production to `production` inside main()"
        )
    if isinstance(production, brom_all.KinematicMotionPlanningProduction):
        # The built-in evaluator reads the watcher's raw data, as it always has.
        _flush_watcher(production)
    elif production is not None and defines_custom_metrics(restaged_module):
        # Other productions' watchers are flushed only for a script's own metrics, and a failure
        # here costs the case its watcher files, not its result.
        try:
            _flush_watcher(production)
        except Exception as error:
            traceback.print_exc()
            flush_warnings.append(
                f"saving the brom watcher's data failed ({type(error).__name__}: {error}); "
                "saphira_metrics ran without it"
            )

    builtin_warnings: list[str] = []
    builtin_values = _collect_additional_metrics(production, builtin_warnings)
    builtin_definitions = {
        name: definition
        for name, definition in BUILTIN_METRIC_DEFINITIONS.items()
        if name in builtin_values
    }
    custom = collect_custom_metrics(restaged_module, production)
    custom.warnings[:0] = flush_warnings + builtin_warnings
    return merge_metrics(builtin_values, builtin_definitions, custom)


def _current_actor(manager: BromRestagingManager, index: int, target) -> dict:
    """What a cast target holds in the script, for the restaging manifest."""
    if isinstance(target, RoleArgumentReference):
        return {
            "cast_call_index": index,
            "expression": target.performer_expr,
            "class_name": target.performer_class,
            "actor_type": None,
            "role": target.role,
        }
    return {
        "cast_call_index": index,
        "expression": target.cast_member_expr,
        "class_name": manager._extract_class_name_from_instantiation(target.instantiation_node),
        "actor_type": target.cast_member_type,
    }


def _script_constructor_call(manager, tree, production_ref) -> ast.Call | None:
    """The script's call that constructs its production, if it can be found."""
    node_path = getattr(production_ref, "node_path", None)
    if node_path is None:
        return None
    try:
        node = manager._node_at_path(tree, node_path)
    except Exception:
        return None
    value = getattr(node, "value", None)
    return value if isinstance(value, ast.Call) else None


def apply_actor_swaps(
    manager: BromRestagingManager, tree: ast.AST, swaps: list[dict], target_count: int
) -> ast.AST:
    """
    Makes each of a case's swaps (see ``saphirapy.cast_swaps``) in ``tree``, a script with
    ``target_count`` cast targets.

    :raises ValueError: If the swaps cannot be made together, or one names a missing cast target.
    """
    if len(swaps) > 1:
        combined_variant(swaps)  # refuses a repeated cast target or too many swaps
        problem = combination_problem(swaps)
        if problem is not None:
            raise ValueError(f"These actors cannot be cast in one run: {problem}.")
    for swap in swaps:
        cast_call_index = int(swap["cast_call_index"])
        # Found again in the tree as it now is: an earlier swap inserts statements, which moves
        # the nodes after it. Swapping never adds or removes a cast target, so indices still hold.
        current_targets = manager.find_cast_targets(tree)
        if len(current_targets) != target_count:
            raise ValueError("A swap changed the script's cast targets.")
        if cast_call_index >= len(current_targets):
            raise ValueError(f"No cast call exists at index {cast_call_index}.")
        actor_option = CastMemberOption(
            name=str(swap["name"]),
            import_statements=list(swap["import_statements"]),
            instantiation_code=str(swap["instantiation_code"]),
            variable_name=str(swap["variable_name"]),
            method_to_call=str(swap.get("method_to_call") or ""),
            role=swap.get("role"),
            package_requirement=swap.get("package_requirement"),
        )
        tree = manager.replace_cast_target_in_ast(
            tree, current_targets[cast_call_index], actor_option
        )
    return tree


def restage_and_run_one(
    target_file: Path,
    production_class_name: str,
    output_dir: Path,
    actor_variant: dict | list | None = None,
    cast_production_name: str | None = None,
    scenario: dict | None = None,
) -> dict:
    manager = BromRestagingManager(output_dir=output_dir)
    parsed_tree = ast.parse(target_file.read_text())

    production_instances = manager.find_production_instances(parsed_tree)
    if len(production_instances) != 1:
        raise ValueError(
            "Expected exactly one production instance in target file, "
            + f"found {len(production_instances)}."
        )

    production_ref = production_instances[0]
    alt_production = getattr(brom_all, production_class_name, None)
    if alt_production is None:
        raise ValueError(f"Could not resolve production class named {production_class_name}.")

    new_tree = manager.replace_production_in_ast(parsed_tree, production_ref, alt_production)
    swap_notes = list(manager.swap_notes)
    if scenario is not None:
        # The facade checked remote values already; check again, since this is where they run.
        scenario = validate_scenario(production_class_name, scenario)
    # The simulation settings (time step) the production suggests for this robot and cast, unless
    # the case or the script sets them; see saphirapy.simulation_settings.
    suggested_values, simulation_report = resolve_simulation_settings(
        alt_production,
        scenario,
        actor_variant,
        # (After the swap, so with the settings that this production gets)
        _script_constructor_call(manager, new_tree, production_ref),
        constants(new_tree),
    )
    applied = scenario
    if suggested_values:
        applied = {**validate_scenario(production_class_name, suggested_values), **(scenario or {})}
    if applied:
        new_tree = manager.apply_scenario_in_ast(
            new_tree, production_ref, alt_production, applied
        )
    cast_targets = manager.find_cast_targets(parsed_tree)
    current_actors = [_current_actor(manager, index, target) for index, target in enumerate(cast_targets)]
    swaps = actor_swaps(actor_variant)
    new_tree = apply_actor_swaps(manager, new_tree, swaps, len(cast_targets))
    # Last, so a replaced cast call is covered too: Saphira measures runs from the watcher.
    new_tree = force_watcher_in_ast(new_tree, alt_production)
    new_tree = _append_production_return_to_main(new_tree)

    output_dir.mkdir(parents=True, exist_ok=True)
    file_cast_production_name = cast_production_name or production_class_name
    restaged_file = output_dir / f"{target_file.stem}_{file_cast_production_name}.py"
    restaged_file.write_text(ast.unparse(new_tree))

    restaged_module, production, exit_code = _run_restaged_module(restaged_file)
    manifest_path = output_dir / f"{file_cast_production_name}.yaml"
    write_restaging_manifest(
        manifest_path,
        target_file,
        production_class_name,
        restaged_file,
        file_cast_production_name,
        current_actors,
        actor_variant,
        exit_code,
        scenario,
    )
    result = {
        "production_class": production_class_name,
        "restaged_file": str(restaged_file),
        "restaging_manifest": str(manifest_path),
        "exit_code": int(exit_code),
    }
    if cast_production_name is not None:
        result["cast_production_name"] = cast_production_name
    if swaps:
        result["actor_variant"] = (
            swaps[0]["name"] if len(swaps) == 1 else ", ".join(swap_label(swap) for swap in swaps)
        )
        if len(swaps) > 1:
            result["actor_swaps"] = [
                {
                    "name": swap["name"],
                    "cast_call_index": int(swap["cast_call_index"]),
                    "role": swap.get("role"),
                }
                for swap in swaps
            ]
        # Whether the script got past building its cast; see restaging.CAST_BUILT_FLAG
        result["cast_built"] = bool(getattr(restaged_module, CAST_BUILT_FLAG, False))
        error = getattr(restaged_module, SCRIPT_ERROR, "")
        if cast_refusal([(swap["name"], swap.get("role")) for swap in swaps], error):
            result["cast_refused"] = error
    if scenario is not None:
        result["scenario"] = scenario
    if swap_notes:
        result["swap_notes"] = swap_notes
        for note in swap_notes:
            print(f"Saphira: {note}")
    if simulation_report:
        result["simulation_settings"] = simulation_report
        for name, entry in simulation_report.items():
            if entry["source"] == "suggested":
                print(f"Saphira: {name} = {entry['value']} ({entry['reason']})")

    metrics, metric_definitions, metric_warnings = collect_case_metrics(
        restaged_module, production, exit_code
    )
    if metrics:
        result["metrics"] = metrics
    if metric_definitions:
        result["metric_definitions"] = metric_definitions
    if metric_warnings:
        result["metric_warnings"] = metric_warnings
        for warning in metric_warnings:
            print(f"Saphira metrics: {warning}", file=sys.stderr)

    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate and run one restaged cast production."
    )
    parser.add_argument("--target-file", type=Path, required=True)
    parser.add_argument("--production-class", type=str, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--result-json", type=Path, required=False)
    parser.add_argument("--actor-variant-json", type=str, required=False)
    parser.add_argument("--cast-production-name", type=str, required=False)
    parser.add_argument(
        "--scenario-json",
        type=str,
        required=False,
        help="Values for the production's Scenario parameters, as a JSON object.",
    )
    args = parser.parse_args()

    result = restage_and_run_one(
        target_file=args.target_file.resolve(),
        production_class_name=args.production_class,
        output_dir=args.output_dir.resolve(),
        actor_variant=(json.loads(args.actor_variant_json) if args.actor_variant_json else None),
        cast_production_name=args.cast_production_name,
        scenario=(json.loads(args.scenario_json) if args.scenario_json else None),
    )

    if args.result_json is not None:
        args.result_json.parent.mkdir(parents=True, exist_ok=True)
        args.result_json.write_text(json.dumps(result, indent=2))

    print(json.dumps(result))
    return 0 if result["exit_code"] == 0 else result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
