"""Single-entry-point orchestration for Saphira fanout runs."""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from tqdm import tqdm

from saphirapy.detect_production_map import detect_production_mapping
from saphirapy.fanout import (
    DEFAULT_API_URL,
    FANOUT_PATH,
    FanoutResolution,
    is_simulation_case,
    merge_fanout_cases,
    api_endpoint,
    kind_label,
    plan_limit_message,
    resolve_fanout,
)
from saphirapy.github_actions_contracts import (
    CAST_ERROR_STATUS,
    CAST_FAILED_STATUS,
    cast_case_status,
    build_cast_production_outputs,
    build_remote_actor_resolver,
    fails_run,
    finalize_result_payload,
    with_swap_metadata,
)
from saphirapy.performer_install import (
    PerformerEnvironmentError,
    PerformerEnvironments,
    performers_to_install,
    prepare_performers,
)
from saphirapy.simulation_variants import (
    SIMULATION_VARY,
    TIME_STEPS_ENV,
    is_staging,
    link_simulation_seeds,
    parse_time_steps,
    script_sets_time_step,
    simulation_variants,
)
from saphirapy.scenarios import (
    scenario_subjects,
    validate_start_state_scenario,
    with_scenario_metadata,
)

# Case kinds beyond the baseline: productions are the related productions, casts the alternative
# actors for each cast call, and conditions the production under other initial conditions
# (scenario values). Conditions cases come only from the Wrench API; Saphira makes none locally.
KINDS = ("productions", "casts", "conditions")
# What users write in the action's `vary` input, mapped to the kind names above, which are also
# what the Wrench API expects. `conditions` is still accepted as a deprecated name for
# `start-state`.
VARY_VALUES = {"productions": "productions", "casts": "casts", "start-state": "conditions"}
DEPRECATED_VARY_VALUES = {"conditions": "start-state"}
# `start-state.<subject>` asks only for start-state cases that change nothing but the chosen
# subjects (saphira#45); brom_drake tags each Scenario field with one. Plain `start-state` asks
# for all of them, whatever subjects are also listed.
START_STATE_SUBJECTS = ("robot", "object", "environment")
START_STATE_SUBJECT_VALUES = {f"start-state.{subject}": subject for subject in START_STATE_SUBJECTS}
# The kinds of local cases when none are chosen. Remote fanout then gets every kind the key permits.
DEFAULT_LOCAL_KINDS = ("productions",)
# Debugging knobs. They set the defaults of --fanout-timeout-seconds and --progress, so they reach
# the facade from a workflow's env without being action inputs.
FANOUT_TIMEOUT_ENV = "SAPHIRA_FANOUT_TIMEOUT_SECONDS"
PROGRESS_ENV = "SAPHIRA_PROGRESS"
PROGRESS_MODES = ("auto", "bar", "lines", "none")
# The fanout service bounds local_cases; it only reads their identity, so send no more than that.
MAX_CONTEXT_LOCAL_CASES = 500
_GITHUB_CONTEXT_ENV = {
    "repository": "GITHUB_REPOSITORY",
    "sha": "GITHUB_SHA",
    "run_id": "GITHUB_RUN_ID",
    "run_attempt": "GITHUB_RUN_ATTEMPT",
}
# How much of a case's stderr the result JSON and the job log keep when the case does not pass.
# The full output stays in the case's log files in the artifact.
STDERR_TAIL_LINES = 40
STDERR_TAIL_CHARACTERS = 4000
HEARTBEAT_INTERVAL_SECONDS = 60


def locate_example(path: Path) -> Path:
    if path.is_file():
        return path
    candidates = sorted(path.rglob("*.py"))
    for candidate in candidates:
        if "brom_drake.productions" in candidate.read_text():
            return candidate
    raise FileNotFoundError(f"No production example found under {path}")


def _case_comparison_metadata(case: dict[str, str]) -> dict | None:
    raw = case.get("comparison-metadata-json")
    metadata = with_swap_metadata(
        json.loads(raw) if raw else None, case.get("actor-variant-json", "")
    )
    return with_scenario_metadata(metadata, case.get("scenario-json", ""))


def _decode_output(output: str | bytes | None) -> str:
    # TimeoutExpired carries bytes even when the process was run with text=True.
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""


def stderr_tail(stderr: str) -> str:
    """Return the last lines of a case's stderr, short enough for a result JSON and a job log."""
    tail = "\n".join(stderr.rstrip().splitlines()[-STDERR_TAIL_LINES:])
    if len(tail) > STDERR_TAIL_CHARACTERS:
        tail = tail[-STDERR_TAIL_CHARACTERS:]
    return tail


def _write_case_logs(output_dir: Path, stdout: str, stderr: str) -> dict[str, str]:
    stdout_log = output_dir / "stdout.log"
    stderr_log = output_dir / "stderr.log"
    stdout_log.write_text(stdout)
    stderr_log.write_text(stderr)
    return {"stdout_log": str(stdout_log), "stderr_log": str(stderr_log)}


def _case_environment() -> dict[str, str]:
    # Each case runs in its own restaged directory, so that files a production writes relative
    # to the working directory (brom_drake's ./brom watcher output, which it deletes and recreates
    # on startup) are not shared with cases running at the same time. `python -m` would otherwise
    # put that directory on sys.path instead of the workspace, so keep the workspace importable.
    environment = dict(os.environ)
    paths = [os.getcwd(), environment.get("PYTHONPATH", "")]
    environment["PYTHONPATH"] = os.pathsep.join(path for path in paths if path)
    return environment


def _run_case(case: dict[str, str], target_file: str, restaged_root: str, results_root: str,
              run_timeout_seconds: int, request_id: str | None = None,
              on_started: Callable[[str], None] | None = None,
              on_heartbeat: Callable[[str, int], None] | None = None,
              interpreter: str | None = None) -> dict[str, str]:
    case_id = case["case-id"]
    result_path = (Path(results_root) / f"{case_id}.json").resolve()
    output_dir = (Path(restaged_root) / case_id).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    command = [
        interpreter or sys.executable,
        "-m",
        "saphirapy.restage_and_run_production",
        "--target-file",
        target_file,
        "--production-class",
        case["production-class"],
        "--output-dir",
        str(output_dir),
        "--result-json",
        str(result_path),
        "--cast-production-name",
        case["cast-production-name"],
    ]
    if case["actor-variant-json"]:
        command.extend(["--actor-variant-json", case["actor-variant-json"]])
    if case.get("scenario-json"):
        command.extend(["--scenario-json", case["scenario-json"]])

    started = time.monotonic()
    heartbeat_stop = threading.Event()
    heartbeat_thread = None
    if on_started:
        on_started(case_id)
    if on_heartbeat:
        heartbeat_thread = threading.Thread(
            target=_report_case_heartbeats,
            args=(heartbeat_stop, case_id, started, on_heartbeat),
        )
        heartbeat_thread.start()
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=run_timeout_seconds,
            cwd=output_dir,
            env=_case_environment(),
        )
        exit_code = completed.returncode
        stdout, stderr = completed.stdout, completed.stderr
    except subprocess.TimeoutExpired as timeout:
        exit_code = 124
        stdout, stderr = _decode_output(timeout.stdout), _decode_output(timeout.stderr)
    finally:
        if heartbeat_thread:
            heartbeat_stop.set()
            heartbeat_thread.join()
    duration = time.monotonic() - started
    log_files = _write_case_logs(output_dir, stdout, stderr)
    payload = finalize_result_payload(
        result_path,
        case["production-class"],
        exit_code,
        duration,
        str(output_dir),
        case["cast-production-name"],
        _case_comparison_metadata(case),
    )
    # A performer that refuses the script's settings failed as an alternative, like one that fails
    # in simulation
    payload["status"] = cast_case_status(
        payload["status"],
        case,
        payload.get("cast_built") is True or bool(payload.get("cast_refused")),
    )
    payload["case_id"] = case_id
    payload["fanout_source"] = case.get("source", "local")
    payload["fanout_request_id"] = request_id
    payload.update(log_files)
    tail = stderr_tail(stderr) if payload["status"] != "passed" else ""
    if tail:
        payload["stderr_tail"] = tail
    result_path.write_text(json.dumps(payload, indent=2))
    return {
        "case-id": case_id,
        "result-json-path": str(result_path),
        "exit-code": str(exit_code),
        "status": payload["status"],
        "stderr-tail": tail,
    }


def _report_case_heartbeats(
    stop: threading.Event,
    case_id: str,
    started: float,
    on_heartbeat: Callable[[str, int], None],
) -> None:
    while not stop.wait(HEARTBEAT_INTERVAL_SECONDS):
        on_heartbeat(case_id, int(time.monotonic() - started))


def _record_unavailable_performer(case: dict[str, str], results_root: Path, error: Exception,
                                  request_id: str | None = None) -> dict[str, str]:
    """Records a cast case whose performer has no environment, without running it: Saphira's own
    Python might have another version of the package, which is not the one the case asks for."""
    result = _record_worker_failure(case, results_root, error, request_id)
    result_path = Path(result["result-json-path"])
    payload = json.loads(result_path.read_text())
    payload["status"] = cast_case_status(payload["status"], case)
    payload["error"] = str(error)
    result_path.write_text(json.dumps(payload, indent=2))
    return {**result, "status": payload["status"], "stderr-tail": str(error)}


def _record_worker_failure(case: dict[str, str], results_root: Path, error: Exception,
                           request_id: str | None = None) -> dict[str, str]:
    result_path = results_root / f"{case['case-id']}.json"
    payload = finalize_result_payload(
        result_path,
        case["production-class"],
        1,
        0.0,
        "",
        case["cast-production-name"],
        _case_comparison_metadata(case),
    )
    payload["case_id"] = case["case-id"]
    payload["fanout_source"] = case.get("source", "local")
    payload["fanout_request_id"] = request_id
    payload["error"] = f"Worker failed: {error}"
    result_path.write_text(json.dumps(payload, indent=2))
    return {
        "case-id": case["case-id"],
        "result-json-path": str(result_path),
        "exit-code": "1",
        "status": payload["status"],
    }


class ProgressReporter:
    def __init__(self, total: int, mode: str) -> None:
        if mode not in PROGRESS_MODES:
            raise ValueError(f"Unknown progress mode: {mode}")
        if mode == "auto":
            mode = "lines" if os.environ.get("GITHUB_ACTIONS") or not sys.stderr.isatty() else "bar"
        self.mode = mode
        self.total = total
        self.completed = 0
        self.lock = threading.Lock()
        self.bar = (
            tqdm(total=total, desc="Saphira cast productions", unit="case", dynamic_ncols=False)
            if mode == "bar"
            else None
        )

    def started(self, case_id: str) -> None:
        if self.mode == "none":
            return
        with self.lock:
            text = f"Saphira facade: {case_id} started"
            if self.bar is not None:
                self.bar.write(text)
            else:
                print(text, flush=True)

    def heartbeat(self, case_id: str, elapsed_seconds: int) -> None:
        if self.mode == "none":
            return
        with self.lock:
            text = f"Saphira facade: {case_id} still running ({elapsed_seconds}s elapsed)"
            if self.bar is not None:
                self.bar.write(text)
            else:
                print(text, flush=True)

    def record(self, result: dict[str, str]) -> None:
        with self.lock:
            self.completed += 1
            status = result["status"]
            if status != "passed":
                status = f"{status} (exit code {result['exit-code']})"
            if self.bar is not None:
                self.bar.update(1)
                self.bar.set_postfix(case=result["case-id"], status=result["status"])
            elif self.mode == "lines":
                print(
                    f"Saphira facade: [{self.completed}/{self.total}] "
                    f"{result['case-id']} {status}",
                    flush=True,
                )
            tail = result.get("stderr-tail")
            if tail and self.mode != "none":
                self._write_stderr_tail(result["case-id"], tail)

    def _write_stderr_tail(self, case_id: str, tail: str) -> None:
        if os.environ.get("GITHUB_ACTIONS"):
            text = f"::group::{case_id} stderr (last lines)\n{tail}\n::endgroup::"
        else:
            text = f"--- {case_id} stderr (last lines) ---\n{tail}"
        if self.bar is not None:
            self.bar.write(text)
        else:
            print(text, flush=True)

    def close(self) -> None:
        if self.bar is not None:
            self.bar.close()


def run_fanout(
    target_file: Path,
    resolution: FanoutResolution,
    restaged_root: Path,
    results_root: Path,
    max_workers: int | None,
    run_timeout_seconds: int,
    progress_mode: str = "auto",
    environments: PerformerEnvironments | None = None,
) -> list[dict[str, str]]:
    results_root.mkdir(parents=True, exist_ok=True)
    restaged_root.mkdir(parents=True, exist_ok=True)
    worker_count = max_workers or min(os.cpu_count() or 1, max(1, len(resolution.cases)))
    worker_count = max(1, min(worker_count, max(1, len(resolution.cases))))
    completed: list[dict[str, str]] = []
    progress = ProgressReporter(len(resolution.cases), progress_mode)
    environments = environments or PerformerEnvironments()

    def run_case(case: dict[str, str]) -> dict[str, str]:
        try:
            interpreter = environments.interpreter_for(case)
        except PerformerEnvironmentError as error:
            return _record_unavailable_performer(
                case, results_root, error, resolution.request_id
            )
        return _run_case(
            case,
            str(target_file.resolve()),
            str(restaged_root),
            str(results_root),
            run_timeout_seconds,
            resolution.request_id,
            progress.started,
            progress.heartbeat,
            interpreter,
        )

    try:
        # Cases wait on subprocesses; threads let them report through the shared progress reporter.
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                pool.submit(run_case, case): case
                for case in resolution.cases
            }
            for future in as_completed(futures):
                case = futures[future]
                try:
                    result = future.result()
                except Exception as error:
                    result = _record_worker_failure(
                        case, results_root, error, resolution.request_id
                    )
                completed.append(result)
                progress.record(result)
    finally:
        progress.close()
    return sorted(completed, key=lambda result: result["case-id"])


@dataclass(frozen=True)
class Vary:
    """A parsed `vary` input: the kinds to vary and, if narrowed, the start-state subjects.
    ``simulation`` asks for simulation variants of every seed (see saphirapy.simulation_variants);
    it is not a kind, so it is never sent to the Wrench API."""

    kinds: list[str] | None
    start_state_subjects: list[str] | None = None
    simulation: bool = False


def parse_vary(raw: str | None, api_url: str | None = None) -> Vary:
    """Parse a comma-separated `vary` list; empty means the defaults (kinds None).

    Accepts the `vary` names (productions, casts, start-state), `start-state.robot`,
    `start-state.object` and `start-state.environment`, and, for older workflows, the deprecated
    `conditions`, which means the same as start-state. Against the staging Wrench API
    (``api_url``) it also accepts the hidden `simulation`, which is reported as unknown anywhere
    else.
    """
    values = [value.strip() for value in (raw or "").split(",") if value.strip()]
    simulation = SIMULATION_VARY in values and is_staging(api_url)
    values = [value for value in values if not (simulation and value == SIMULATION_VARY)]
    unknown = [
        value
        for value in values
        if value not in VARY_VALUES
        and value not in DEPRECATED_VARY_VALUES
        and value not in START_STATE_SUBJECT_VALUES
    ]
    if unknown:
        raise ValueError(
            f"Unknown vary values: {', '.join(unknown)}. Choose from "
            f"{', '.join([*VARY_VALUES, *START_STATE_SUBJECT_VALUES])}."
        )
    kinds = [
        "conditions" if value in START_STATE_SUBJECT_VALUES else VARY_VALUES.get(value, value)
        for value in values
    ]
    whole = any(value in ("start-state", "conditions") for value in values)
    chosen = {
        START_STATE_SUBJECT_VALUES[value] for value in values if value in START_STATE_SUBJECT_VALUES
    }
    subjects = None if whole or not chosen else [s for s in START_STATE_SUBJECTS if s in chosen]
    return Vary(list(dict.fromkeys(kinds)) or None, subjects, simulation)


def parse_kinds(raw: str | None) -> list[str] | None:
    """The kinds of a `vary` list; see ``parse_vary``."""
    return parse_vary(raw).kinds


def script_productions(detection: dict) -> frozenset[str] | None:
    """The productions the script can run in: its own and its related ones. None when no production
    was detected."""
    detected = detection.get("detected_production_class")
    if not detected or detected == "UNMAPPED":
        return None
    return frozenset({str(detected), *map(str, detection.get("related_productions") or [])})


def build_fanout_context(
    detection: dict,
    local_cases: list[dict[str, str]],
    fanout_kinds: list[str] | None = None,
    environ: dict[str, str] | None = None,
    start_state_subjects: list[str] | None = None,
    simulation_cases: bool = False,
) -> dict:
    """Describe this run to the fanout service. Every field is a selection hint, not a credential."""
    environ = os.environ if environ is None else environ
    context: dict = {
        key: environ[name] for key, name in _GITHUB_CONTEXT_ENV.items() if environ.get(name)
    }
    for key, detection_key in (
        ("detected_parent", "detected_parent_class"),
        ("detected_production", "detected_production_class"),
    ):
        value = detection.get(detection_key)
        if value and value != "UNMAPPED":
            context[key] = str(value)
    if fanout_kinds:
        context["fanout_kinds"] = fanout_kinds
    if start_state_subjects:
        context["start_state_subjects"] = start_state_subjects
    if simulation_cases:
        # Internal (vary: simulation, staging only): also serve the API's simulation cases
        context["simulation_cases"] = True
    context["local_cases"] = [
        {"case-id": case["case-id"], "production-class": case["production-class"]}
        for case in local_cases[:MAX_CONTEXT_LOCAL_CASES]
    ]
    return context


def report_fanout_warnings(warnings: list[str], summary_path: str | None) -> None:
    """Surface skipped remote cases as workflow annotations and in the job summary."""
    if not warnings:
        return
    for warning in warnings:
        print(f"::warning title=Saphira fanout::{warning}", flush=True)
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write("### Saphira fanout warnings\n\n")
            handle.writelines(f"- {warning}\n" for warning in warnings)
            handle.write("\n")


def report_plan_limits(exhausted_kinds: list[dict[str, Any]]) -> None:
    """Annotate the run for each kind left out by the account's monthly plan limit. The job
    summary and the workflow's PR comment say so too, through the collated summary."""
    for exhausted in exhausted_kinds:
        print(f"::warning title=Saphira plan limit::{plan_limit_message(exhausted)}", flush=True)


def exhausted_kinds_outputs(exhausted_kinds: list[dict[str, Any]]) -> dict[str, str]:
    """The action outputs for kinds left out by the plan limit: a list in the `vary` input's
    names, and JSON that keeps the Wrench API's own kind names for scripts that parse it."""
    return {
        "exhausted-kinds": ",".join(kind_label(item["kind"]) for item in exhausted_kinds),
        "exhausted-kinds-json": json.dumps(exhausted_kinds),
    }


def with_simulation_variants(
    resolution: FanoutResolution, time_steps: list[float], script_sets_time_step: bool = False
) -> tuple[FanoutResolution, int, list[str]]:
    """
    ``resolution`` with its simulation cases settled, how many it has, and warnings for the
    caller to report. The Wrench API's simulation cases are linked to their seeds, then the sweep's
    variants of every seed (``time_steps``) are added: after fanout, so remote seeds get them as
    well as local ones. A script that sets ``time_step`` itself gets no simulation cases.
    """
    served = [case for case in resolution.cases if is_simulation_case(case)]
    if script_sets_time_step:
        if not (served or time_steps):
            return resolution, 0, []
        kept = [case for case in resolution.cases if not is_simulation_case(case)]
        return replace(resolution, cases=kept), 0, [
            "vary: simulation: the script sets time_step itself, so its cases have no "
            "simulation cases"
        ]
    seeds = merge_fanout_cases(link_simulation_seeds(resolution.cases), [])
    variants, warnings = simulation_variants(seeds, time_steps) if time_steps else ([], [])
    cases = merge_fanout_cases(seeds, variants)
    added = len(cases) - len(seeds)
    if added < len(variants):
        warnings.append(
            f"vary: simulation: {len(variants) - added} variant(s) repeated another case's ID "
            "or run and were left out"
        )
    return replace(resolution, cases=cases), len(served) + added, warnings


def write_output(path: str | None, key: str, value: str) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        if "\n" in value:
            handle.write(f"{key}<<EOF\n{value}\nEOF\n")
        else:
            handle.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Detect, augment, and run Saphira fanout cases.")
    parser.add_argument("--path-to-example-run", type=Path, required=True)
    parser.add_argument("--fanout-source", choices=("local", "remote", "remote-with-fallback"), default="local")
    parser.add_argument(
        "--api-url",
        default=DEFAULT_API_URL,
        help="The Wrench API. The fanout endpoint and the OIDC audience are derived from it.",
    )
    parser.add_argument(
        "--vary",
        "--kinds",
        dest="kinds",
        default="",
        help=f"Comma-separated things to vary besides the baseline: {', '.join(VARY_VALUES)}, "
        f"or start-state narrowed to {', '.join(START_STATE_SUBJECT_VALUES)}. "
        f"Empty runs {', '.join(DEFAULT_LOCAL_KINDS)} locally and requests every kind the key "
        "permits from the Wrench API. --kinds and the value conditions are deprecated names.",
    )
    # argparse converts string defaults with type, so a bad value is refused like a bad flag.
    parser.add_argument(
        "--fanout-timeout-seconds", type=float, default=os.environ.get(FANOUT_TIMEOUT_ENV, "10")
    )
    # Hidden and staging-only, like `vary: simulation` itself; see saphirapy.simulation_variants.
    parser.add_argument(
        "--simulation-time-steps",
        default=os.environ.get(TIME_STEPS_ENV, ""),
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--max-concurrency", type=int)
    parser.add_argument("--run-timeout-seconds", type=int, default=900)
    parser.add_argument(
        "--progress", choices=PROGRESS_MODES, default=os.environ.get(PROGRESS_ENV) or "auto"
    )
    parser.add_argument("--restaged-output-directory", type=Path, default=Path("productions/facade-restaged"))
    parser.add_argument("--result-directory", type=Path, default=Path("productions/facade-results"))
    parser.add_argument("--github-output")
    args = parser.parse_args()
    if args.progress not in PROGRESS_MODES:
        parser.error(f"{PROGRESS_ENV} must be one of {', '.join(PROGRESS_MODES)}")

    try:
        vary = parse_vary(args.kinds, args.api_url)
        time_steps = parse_time_steps(args.simulation_time_steps) if vary.simulation else []
    except ValueError as error:
        parser.error(str(error))
    kinds = vary.kinds
    local_kinds = kinds or DEFAULT_LOCAL_KINDS
    target_file = locate_example(args.path_to_example_run).resolve()
    detection = detect_production_mapping(target_file)
    local_outputs = build_cast_production_outputs(
        json.dumps(detection),
        target_file,
        "productions" in local_kinds,
        "casts" in local_kinds,
    )
    local_cases = json.loads(local_outputs["cast-productions-json"])
    resolution = resolve_fanout(
        local_cases,
        source=args.fanout_source,
        endpoint=api_endpoint(args.api_url, FANOUT_PATH),
        timeout_seconds=args.fanout_timeout_seconds,
        context=build_fanout_context(
            detection,
            local_cases,
            kinds,
            start_state_subjects=vary.start_state_subjects,
            simulation_cases=vary.simulation,
        ),
        actor_resolver=build_remote_actor_resolver(target_file),
        scenario_validator=validate_start_state_scenario,
        subject_resolver=scenario_subjects,
        script_productions=script_productions(detection),
        simulation_cases=vary.simulation,
    )
    report_fanout_warnings(resolution.warnings, os.environ.get("GITHUB_STEP_SUMMARY"))
    report_plan_limits(resolution.exhausted_kinds)
    resolution, simulation_case_count, simulation_warnings = with_simulation_variants(
        resolution,
        time_steps,
        script_sets_time_step=vary.simulation and script_sets_time_step(target_file),
    )
    report_fanout_warnings(simulation_warnings, os.environ.get("GITHUB_STEP_SUMMARY"))
    environments = prepare_performers(performers_to_install(resolution.cases))
    for requirement in environments.interpreters:
        action = "Reusing" if requirement in environments.reused else "Prepared"
        print(f"{action} an isolated environment with {requirement} for the cast cases that use it.")
    report_fanout_warnings(environments.warnings(), os.environ.get("GITHUB_STEP_SUMMARY"))
    results = run_fanout(
        target_file,
        resolution,
        args.restaged_output_directory,
        args.result_directory,
        args.max_concurrency,
        args.run_timeout_seconds,
        args.progress,
        environments,
    )
    outputs = {
        "example-file": str(target_file),
        "detected-parent": str(detection.get("detected_parent_class") or "UNMAPPED"),
        "detected-production": str(detection.get("detected_production_class") or "UNMAPPED"),
        "fanout-source": resolution.source,
        "remote-status": resolution.remote_status,
        "oidc-status": resolution.oidc_status,
        "fanout-request-id": resolution.request_id or "",
        "fanout-cases-json": json.dumps(resolution.cases),
        "remote-case-count": str(resolution.remote_case_count),
        "simulation-case-count": str(simulation_case_count),
        **exhausted_kinds_outputs(resolution.exhausted_kinds),
        "results-directory": str(args.result_directory),
        "result-count": str(len(results)),
        # Cases that timed out are simulation outcomes: reported, but not failures of the run.
        "failed-count": str(sum(fails_run(result["status"]) for result in results)),
        "timed-out-count": str(sum(result["status"] == "timed-out" for result in results)),
        # Failed cast cases are reported, but do not fail the run either.
        "cast-failed-count": str(
            sum(result["status"] == CAST_FAILED_STATUS for result in results)
        ),
        # Cast errors (a cast that could not be set up) fail the run, and count in failed-count.
        "cast-error-count": str(sum(result["status"] == CAST_ERROR_STATUS for result in results)),
    }
    for key, value in outputs.items():
        write_output(args.github_output or os.environ.get("GITHUB_OUTPUT"), key, value)
    return 0 if outputs["failed-count"] == "0" else 1


if __name__ == "__main__":
    raise SystemExit(main())