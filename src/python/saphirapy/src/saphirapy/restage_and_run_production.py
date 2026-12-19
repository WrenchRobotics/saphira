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
from saphirapy.custom_metrics import (
    METRICS_FUNCTION_NAME,
    collect_custom_metrics,
    defines_custom_metrics,
    merge_metrics,
)
from saphirapy.productions.evaluators.grasp_success import GraspSuccessEvaluator
from saphirapy.productions.evaluators.placement_success import PlacementSuccessEvaluator
from saphirapy.productions.evaluators.offline_kinematic_motion_planning import (
    OfflineKinematicMotionPlanningEvaluator,
)
from saphirapy.restaging import BromRestagingManager, force_watcher_in_ast
from saphirapy.scenarios import validate_scenario
from saphirapy.syntax_tree.cast_member_option import CastMemberOption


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
    actor_variant: dict | None,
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
        f"  saphirapy: {_yaml_scalar(installed_package_version('saphirapy'))}",
        f"current_actors: {_yaml_scalar(current_actors)}",
    ]
    if actor_variant is None:
        lines.append("actor_variant: null")
    else:
        lines.append("actor_variant:")
        for key, value in actor_variant.items():
            lines.append(f"  {key}: {_yaml_scalar(value)}")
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
    except Exception:
        traceback.print_exc()
        return restaged_module, None, 1


def _flush_watcher(production) -> None:
    """Write the brom watcher's raw data and figures, so metrics can read them from disk."""
    watcher = getattr(production, "watcher", None)
    if watcher is not None:
        if hasattr(watcher, "_save_figures"):
            watcher._save_figures()
        if hasattr(watcher, "_save_raw_data"):
            watcher._save_raw_data()


# How to compare each built-in metric, whichever production family reported it.
BUILTIN_METRIC_DEFINITIONS = {
    **OfflineKinematicMotionPlanningEvaluator.METRIC_DEFINITIONS,
    **GraspSuccessEvaluator.METRIC_DEFINITIONS,
    **PlacementSuccessEvaluator.METRIC_DEFINITIONS,
}


def _collect_outcome_metrics(
    evaluator, measure: str, kind: str, warnings: list[str]
) -> dict[str, float]:
    """An outcome evaluator's metrics (Grasp Success, Placement Success), or a warning instead."""
    try:
        reason = evaluator.unfinished_reason()
        if reason is not None:
            warnings.append(reason)
            return {}
        return evaluator.outcome().as_metrics()
    except Exception as error:
        # A failed measurement costs the case its metrics, not its result.
        traceback.print_exc()
        warnings.append(
            f"measuring {measure} failed ({type(error).__name__}: {error}), so the case "
            f"reports no {kind} metrics"
        )
        return {}


def _collect_grasp_metrics(production, warnings: list[str]) -> dict[str, float]:
    """Grasp Success and the final object state it is judged from, or a warning instead."""
    return _collect_outcome_metrics(
        GraspSuccessEvaluator(production), "Grasp Success", "grasp", warnings
    )


def _collect_placement_metrics(production, warnings: list[str]) -> dict[str, float]:
    """Placement Success, as brom_drake's evaluate_placement() judges it, or a warning instead."""
    return _collect_outcome_metrics(
        PlacementSuccessEvaluator(production), "Placement Success", "placement", warnings
    )


def _collect_additional_metrics(production, warnings: list[str] | None = None) -> dict[str, float]:
    """Saphira's built-in metrics for the production's family; problems go to ``warnings``."""
    if warnings is None:
        warnings = []
    if isinstance(production, brom_all.GraspSelection1):
        return _collect_grasp_metrics(production, warnings)
    if isinstance(production, brom_all.WarehouseLogistics1):
        return _collect_placement_metrics(production, warnings)
    if production is None or not isinstance(
        production, brom_all.KinematicMotionPlanningProduction
    ):
        return {}

    metrics = OfflineKinematicMotionPlanningEvaluator(production=production).evaluate()
    return {metric_name: float(metric_value) for metric_name, metric_value in metrics.items()}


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


def restage_and_run_one(
    target_file: Path,
    production_class_name: str,
    output_dir: Path,
    actor_variant: dict | None = None,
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
    if scenario is not None:
        # The facade checked remote values already; check again, since this is where they run.
        scenario = validate_scenario(production_class_name, scenario)
        new_tree = manager.apply_scenario_in_ast(
            new_tree, production_ref, alt_production, scenario
        )
    cast_calls = manager.find_easy_cast_and_build_calls(parsed_tree)
    current_actors = [
        {
            "cast_call_index": index,
            "expression": cast_call.cast_member_expr,
            "class_name": manager._extract_class_name_from_instantiation(
                cast_call.instantiation_node
            ),
            "actor_type": cast_call.cast_member_type,
        }
        for index, cast_call in enumerate(cast_calls)
    ]
    if actor_variant is not None:
        cast_call_index = int(actor_variant["cast_call_index"])
        if cast_call_index >= len(cast_calls):
            raise ValueError(f"No cast call exists at index {cast_call_index}.")
        actor_option = CastMemberOption(
            name=str(actor_variant["name"]),
            import_statements=list(actor_variant["import_statements"]),
            instantiation_code=str(actor_variant["instantiation_code"]),
            variable_name=str(actor_variant["variable_name"]),
            method_to_call=str(actor_variant["method_to_call"]),
        )
        new_tree = manager.replace_cast_member_in_ast(new_tree, cast_calls[cast_call_index], actor_option)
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
    if actor_variant is not None:
        result["actor_variant"] = actor_variant["name"]
    if scenario is not None:
        result["scenario"] = scenario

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
