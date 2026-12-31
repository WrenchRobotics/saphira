"""Fanout contracts and optional remote fanout augmentation.

Remote cases are data, never code. Saphira executes every case on the caller's CI runner, so a
remote case may only *select* behaviour Saphira already ships: a production class, for actor
cases a ``{"cast_call_index", "actor"}`` reference (or a list of them, to swap several cast
targets in one case) that is expanded from the local actor registry, and for conditions cases a ``scenario-json`` object of parameter values that the
production's Brom ``Scenario`` declares and checks. A remote case carrying executable fields is
rejected outright, even under ``remote-with-fallback``.
"""

import json
import math
import os
import re
from dataclasses import dataclass, field
from http.client import HTTPResponse
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from saphirapy.cast_swaps import MAX_SWAPS_PER_CASE, combination_problem, combined_variant
from saphirapy.simulation_variants import SIMULATION_COMPARISON_TYPE
from saphirapy.github_oidc import (
    OIDC_HEADER,
    OIDCTokenError,
    audience_for,
    oidc_available,
    request_oidc_token,
)

FANOUT_SCHEMA_VERSION = 1
# The Wrench API key, for fanout and reports. It is read from here, never the command line.
API_KEY_ENV = "WRENCH_API_KEY"
DEFAULT_API_URL = "https://api.wrenchrobotics.com"
FANOUT_PATH = "/v1/saphira/fanout"
# urllib's default "Python-urllib/x.y" is blocked by CDN bot checks (e.g. Cloudflare error 1010).
FANOUT_USER_AGENT = f"saphira-facade (fanout-schema/{FANOUT_SCHEMA_VERSION})"

# Fields of a CastMemberOption that carry executable text. Only the local registry may supply them.
CODE_FIELDS = frozenset(
    {
        "import_statements",
        "instantiation_code",
        "variable_name",
        "method_to_call",
        # A package to install comes only from the curated performer list
        "package_requirement",
    }
)
# Remote identifiers become file paths, artifact names, and class lookups on the runner.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# The coarsest time step (s) a Wrench API simulation case may set (the backend refuses coarser).
MAX_REMOTE_TIME_STEP = 0.1
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,199}$")
# The service's fanout request ID, echoed back in reports; anything else is ignored.
_REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# What users read for each kind. The Wrench API's name for start-state cases stays "conditions",
# in requests, scopes and responses.
KIND_LABELS = {"productions": "productions", "casts": "casts", "conditions": "start-state"}
# An exhausted kind as the service names it, and the date part of its reset time.
_KIND_NAME = re.compile(r"^[a-z_]{1,32}$")
_RESET_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_MAX_ERROR_DETAIL = 300
# Scenario parameter names are constructor keyword arguments, so plain Python identifiers.
_PARAMETER_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
# Generous bounds on a scenario's size; Brom's Scenario declarations are far smaller.
_MAX_SCENARIO_PARAMETERS = 50
_MAX_SCENARIO_VECTOR_LENGTH = 64
# The orientation and position keys of a Brom PoseParam value.
_POSE_KEYS = frozenset({"xyz", "rpy", "wxyz"})
# The ID of one of a Brom ChoiceParam's declared choices (an object from a catalog, say). The
# Wrench API and brom_drake check IDs with the same pattern. Only an ID travels; Brom maps it to
# its value (a package:// URL) on the runner, so a case can never name a path or URL itself.
_SCENARIO_CHOICE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")


class FanoutRemoteError(RuntimeError):
    """A remote fanout request failed, with fallback eligibility attached."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class RemoteActorUnavailable(LookupError):
    """A remote actor reference that this Saphira install cannot resolve; the case is skipped."""


# Expands (cast_call_index, actor name) into a full local actor variant, or raises
# RemoteActorUnavailable.
ActorResolver = Callable[[int, str], dict[str, Any]]


class ScenarioUnavailable(ValueError):
    """Remote scenario values that the production's Scenario refuses; the case is skipped."""


# Checks (production class name, scenario values) against the production's Brom Scenario and
# returns the normalized values, or raises ScenarioUnavailable.
ScenarioValidator = Callable[[str, dict[str, Any]], dict[str, Any]]
# Returns the subjects (robot, object, environment) that a start-state case's scenario values
# change, for (production class name, values), or raises ScenarioUnavailable.
SubjectResolver = Callable[[str, dict[str, Any]], frozenset[str]]
START_STATE_SUBJECTS = ("robot", "object", "environment")


@dataclass(frozen=True)
class FanoutResolution:
    cases: list[dict[str, str]]
    source: str
    remote_status: str
    warnings: list[str] = field(default_factory=list)
    # Whether a GitHub Actions OIDC token went with the remote request: sent, unavailable (the job
    # cannot request one), failed, or not-requested (no remote request was made).
    oidc_status: str = "not-requested"
    # The service's ID for the fanout request, which links the run's report to it.
    request_id: str | None = None
    # Remote cases that will run. A remote case that repeats a local case runs once, as local. A
    # case's "source" is the label the service gave it ("wrench"), so it cannot be counted on.
    remote_case_count: int = 0
    # Kinds the service left out because the account's monthly plan limit for them is used up,
    # each as {"kind", "limit", "resets_on"} (a UTC date, YYYY-MM-DD).
    exhausted_kinds: list[dict[str, Any]] = field(default_factory=list)


def _decode_exhausted_kinds(raw: Any, reset_key: str = "resets_at") -> list[dict[str, Any]]:
    """Return the well-formed entries of an ``exhausted_kinds`` list; drop the rest.

    They reach CI logs, job summaries and PR comments, so only short, known shapes are kept.
    ``reset_key`` is "resets_at" in the service's response and "resets_on" once normalized.
    """
    if not isinstance(raw, list):
        return []
    kinds = []
    for item in raw[:16]:
        if not isinstance(item, dict):
            continue
        kind, limit, resets_at = item.get("kind"), item.get("limit"), item.get(reset_key)
        reset = _RESET_DATE.match(resets_at) if isinstance(resets_at, str) else None
        if (
            isinstance(kind, str)
            and _KIND_NAME.fullmatch(kind)
            and isinstance(limit, int)
            and not isinstance(limit, bool)
            and limit >= 0
            and reset
        ):
            kinds.append({"kind": kind, "limit": limit, "resets_on": reset.group(1)})
    return kinds


def exhausted_kinds_from_json(text: str) -> list[dict[str, Any]]:
    """Read the facade's ``exhausted-kinds-json`` output, keeping only well-formed entries."""
    try:
        raw = json.loads(text) if text else []
    except json.JSONDecodeError:
        return []
    return _decode_exhausted_kinds(raw, reset_key="resets_on")


def kind_label(kind: str) -> str:
    """What users read for a kind the Wrench API names."""
    return KIND_LABELS.get(kind, kind)


def plan_limit_message(exhausted: dict[str, Any]) -> str:
    """One line saying a kind's monthly plan limit is used up, for logs, summaries and comments."""
    return (
        f"Your plan's monthly limit for {kind_label(exhausted['kind'])} cases "
        f"({exhausted['limit']} calls) is used up, so Wrench sent none this run. It resets on {exhausted['resets_on']} (UTC). "
        "Your Wrench dashboard shows your usage."
    )


def api_endpoint(api_url: str, path: str) -> str:
    """Return the URL of ``path`` on the Wrench API at ``api_url``."""
    return f"{api_url.rstrip('/')}{path}"


def _normalize_scenario(raw: Any, index: int) -> str:
    """Return a case's scenario values as key-sorted JSON, or "" when it sets none."""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f"Fanout case {index} has invalid scenario-json") from error
    if not isinstance(raw, dict):
        raise ValueError(
            f'Fanout case {index} scenario-json must be an object like {{"parameter": value}}'
        )
    return json.dumps(raw, sort_keys=True) if raw else ""


def normalize_fanout_case(case: dict[str, Any], index: int) -> dict[str, str]:
    """Validate and normalize one local or remote cast-production case."""
    if not isinstance(case, dict):
        raise ValueError(f"Fanout case {index} must be an object")

    production_class = str(case.get("production-class") or "").strip()
    if not production_class:
        raise ValueError(f"Fanout case {index} is missing production-class")

    actor_variant = case.get("actor-variant-json", "")
    if not isinstance(actor_variant, str):
        actor_variant = json.dumps(actor_variant, sort_keys=True)
    if actor_variant.strip() == "null":  # no actor, which is empty text everywhere else
        actor_variant = ""
    scenario = _normalize_scenario(case.get("scenario-json"), index)

    case_id = str(case.get("case-id") or case.get("cast-production-name") or "").strip()
    if not case_id:
        case_id = f"production-{production_class}"

    normalized = {
        "case-id": case_id,
        "production-class": production_class,
        "actor-variant-json": actor_variant,
        "cast-production-name": str(
            case.get("cast-production-name") or case_id
        ),
        "artifact-name": str(case.get("artifact-name") or f"matrix-result-{case_id}"),
    }
    # Only conditions cases carry one, so other cases keep their established shape.
    if scenario:
        normalized["scenario-json"] = scenario
    if "source" in case:
        normalized["source"] = str(case["source"])
    if "comparison-metadata-json" in case:
        normalized["comparison-metadata-json"] = str(case["comparison-metadata-json"])
    return normalized


def normalize_fanout_cases(cases: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [normalize_fanout_case(case, index) for index, case in enumerate(cases)]


def case_run_signature(case: Mapping[str, str]) -> tuple[str, str, str]:
    """Return what a normalized case actually runs: its production class, actor variant and
    scenario values.

    Two cases with the same signature restage and run identically, whatever their IDs. Local and
    remote cases name the same run differently (``production-X`` and ``wrench-<key>``), so IDs
    alone cannot find duplicates.
    """
    actor_variant = case["actor-variant-json"]
    if actor_variant:
        try:
            actor_variant = json.dumps(json.loads(actor_variant), sort_keys=True)
        except json.JSONDecodeError:
            pass
    # normalize_fanout_case already sorted the scenario's keys.
    return case["production-class"], actor_variant, case.get("scenario-json", "")


def merge_fanout_cases(
    local_cases: list[dict[str, Any]], remote_cases: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Merge remote additions without allowing duplicates to run twice.

    A case is a duplicate when an earlier one has its ID (the ID names its output files) or
    runs the same production with the same actor variant and scenario values. The first one
    wins, so a remote case that repeats a local case runs once, as local.

    ``remote_cases`` must already have passed :func:`prepare_remote_cases`.
    """
    merged: list[dict[str, str]] = []
    seen_case_ids: set[str] = set()
    seen_signatures: set[tuple[str, str, str]] = set()
    for source, cases in (("local", local_cases), ("remote", remote_cases)):
        for case in normalize_fanout_cases(cases):
            case["source"] = case.get("source", source)
            signature = case_run_signature(case)
            if case["case-id"] in seen_case_ids or signature in seen_signatures:
                continue
            seen_case_ids.add(case["case-id"])
            seen_signatures.add(signature)
            merged.append(case)
    return merged


# --- Remote case trust boundary ---------------------------------------------------------------


def _untrusted(message: str) -> FanoutRemoteError:
    # Never retryable: a service sending code or malformed cases is an incident, not an outage.
    return FanoutRemoteError(f"Rejected remote fanout case: {message}", retryable=False)


def _find_code_fields(value: Any, path: str) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in CODE_FIELDS:
                found.append(f"{path}.{key}")
            found.extend(_find_code_fields(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_find_code_fields(item, f"{path}[{index}]"))
    return found


def _decode_json_field(case: dict[str, Any], key: str, index: int) -> Any:
    raw = case.get(key, "")
    if not isinstance(raw, str):
        return raw
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise _untrusted(f"case {index} has invalid {key}") from error


def _is_number(value: Any) -> bool:
    # JSON booleans decode to bool, a subclass of int; Brom refuses them as numbers too.
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_number_list(value: Any, max_length: int) -> bool:
    return (
        isinstance(value, list)
        and 0 < len(value) <= max_length
        and all(_is_number(item) for item in value)
    )


def _scenario_shape_problems(scenario: Any) -> list[str]:
    """Check that scenario values are plain data of the shapes Brom's parameter types take.

    Values are numbers (FloatParam), lists of numbers (VectorParam), pose objects with ``xyz``
    and ``rpy`` or ``wxyz`` lists (PoseParam), choice IDs such as ``"ycb_009_gelatin_box"``
    (ChoiceParam), or null for "the production's default". A choice ID is the only string
    allowed, and only as a parameter's whole value, never inside a list or pose. Whether a name,
    type, range or choice fits the production is for its Scenario to decide.
    """
    if not isinstance(scenario, dict):
        return ["must be an object of parameter values"]
    if len(scenario) > _MAX_SCENARIO_PARAMETERS:
        return [f"sets more than {_MAX_SCENARIO_PARAMETERS} parameters"]
    problems: list[str] = []
    for name, value in scenario.items():
        if not _PARAMETER_NAME.fullmatch(name):
            problems.append(f"has an invalid parameter name {name[:40]!r}")
        elif isinstance(value, dict):
            if not value or not set(value) <= _POSE_KEYS or not all(
                _is_number_list(item, 4) for item in value.values()
            ):
                problems.append(
                    f'{name} must be a pose like {{"xyz": [x, y, z], "rpy": [r, p, y]}}'
                )
        elif isinstance(value, str):
            if not _SCENARIO_CHOICE.fullmatch(value):
                problems.append(
                    f"{name} must be a choice ID of lowercase letters, digits and underscores, "
                    "not a path or other text"
                )
        elif not (
            value is None
            or _is_number(value)
            or _is_number_list(value, _MAX_SCENARIO_VECTOR_LENGTH)
        ):
            problems.append(
                f"{name} must be a number, a list of numbers, a pose, a choice ID, or null"
            )
    return problems


def _check_remote_case(
    case: Any, index: int
) -> tuple[dict[str, Any], list[tuple[int, str]] | None, dict[str, Any] | None]:
    """Validate one remote case and return it with its actor references and scenario, if any."""
    if not isinstance(case, dict):
        raise _untrusted(f"case {index} must be an object")

    actor_variant = _decode_json_field(case, "actor-variant-json", index)
    metadata = _decode_json_field(case, "comparison-metadata-json", index)
    scenario = _decode_json_field(case, "scenario-json", index)
    found = (
        _find_code_fields(case, f"cases[{index}]")
        + _find_code_fields(actor_variant, f"cases[{index}].actor-variant-json")
        + _find_code_fields(metadata, f"cases[{index}].comparison-metadata-json")
        + _find_code_fields(scenario, f"cases[{index}].scenario-json")
    )
    if found:
        raise _untrusted(
            f"case {index} carries executable fields ({', '.join(found)}); remote cases may "
            "only reference actors by registered name"
        )

    production_class = str(case.get("production-class") or "")
    if not _IDENTIFIER.fullmatch(production_class):
        raise _untrusted(f"case {index} has an invalid production-class")
    for key in ("case-id", "cast-production-name", "artifact-name"):
        if key in case and not _SAFE_NAME.fullmatch(str(case[key])):
            raise _untrusted(f"case {index} has an invalid {key}")

    if scenario is not None:
        problems = _scenario_shape_problems(scenario)
        if problems:
            raise _untrusted(f"case {index} scenario-json {'; '.join(problems)}")

    if actor_variant is None:
        return case, None, scenario
    references = actor_variant if isinstance(actor_variant, list) else [actor_variant]
    shape = (
        f'case {index} actor-variant-json must be {{"cast_call_index": <int>, '
        '"actor": "<registered name>"}, or a list of 2 to '
        f"{MAX_SWAPS_PER_CASE} of them for different cast calls"
    )
    if isinstance(actor_variant, list) and not 2 <= len(actor_variant) <= MAX_SWAPS_PER_CASE:
        raise _untrusted(shape)
    for reference in references:
        if (
            not isinstance(reference, dict)
            or set(reference) != {"cast_call_index", "actor"}
            or type(reference["cast_call_index"]) is not int
            or reference["cast_call_index"] < 0
            or not isinstance(reference["actor"], str)
            or not _IDENTIFIER.fullmatch(reference["actor"])
        ):
            raise _untrusted(shape)
    indices = [reference["cast_call_index"] for reference in references]
    if len(set(indices)) != len(indices):
        raise _untrusted(shape)
    return (
        case,
        [(reference["cast_call_index"], reference["actor"]) for reference in references],
        scenario,
    )


def is_simulation_case(case: Mapping[str, Any]) -> bool:
    """Whether a case is one of the Wrench API's internal simulation cases (another time step)."""
    try:
        metadata = json.loads(case.get("comparison-metadata-json") or "{}")
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(metadata, dict) and metadata.get("comparison-type") == SIMULATION_COMPARISON_TYPE


def _simulation_scenario_problem(scenario: Any) -> str | None:
    """Why a simulation case's scenario isn't just its time step, or None."""
    if not isinstance(scenario, dict) or set(scenario) != {"time_step"}:
        return "a simulation case's scenario must be exactly its time_step"
    step = scenario["time_step"]
    if not _is_number(step) or not 0 < step <= MAX_REMOTE_TIME_STEP:
        return f"its time_step must be a number of seconds in (0, {MAX_REMOTE_TIME_STEP}]"
    return None


def prepare_remote_cases(
    remote_cases: list[Any],
    actor_resolver: ActorResolver | None = None,
    scenario_validator: ScenarioValidator | None = None,
    script_productions: frozenset[str] | None = None,
    simulation_cases: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Apply the trust boundary to remote cases, expand actor references locally, and check
    scenario values against the production's Scenario.

    Every case is checked before any is expanded, so one bad case rejects the whole response.
    Returns the runnable cases and warnings for cases that were skipped: actor references this
    Saphira cannot resolve, scenario values the production does not accept, and productions not in
    ``script_productions``: the script's own and its related ones (None for no such check). Another
    production may have other roles, so the script's cast does not fit it.

    Simulation cases (comparison type ``simulation``) are kept only when ``simulation_cases``
    (the run asked for them, see ``saphirapy.simulation_variants``), and their scenario must be
    exactly a time step; it is not a start state, so the scenario validator does not see it.
    """
    checked = [_check_remote_case(case, index) for index, case in enumerate(remote_cases)]

    prepared: list[dict[str, Any]] = []
    warnings: list[str] = []
    for case, reference, scenario in checked:
        case_id = case.get("case-id") or case.get("production-class")
        if script_productions is not None and case["production-class"] not in script_productions:
            warnings.append(
                f"Skipped remote case {case_id}: {case['production-class']} is not related to the "
                f"script's production (it can run in {', '.join(sorted(script_productions))})"
            )
            continue
        try:
            if reference is not None:
                if actor_resolver is None:
                    raise RemoteActorUnavailable("no local actor registry is available")
                swaps = [
                    actor_resolver(cast_call_index, actor_name)
                    for cast_call_index, actor_name in reference
                ]
                problem = combination_problem(swaps) if len(swaps) > 1 else None
                if problem is not None:
                    raise RemoteActorUnavailable(f"its actors cannot share one run: {problem}")
                case = {**case, "actor-variant-json": json.dumps(combined_variant(swaps))}
            if is_simulation_case(case):
                if not simulation_cases:
                    raise ScenarioUnavailable(
                        "simulation cases are internal and this run did not ask for them"
                    )
                problem = _simulation_scenario_problem(scenario)
                if problem is not None:
                    raise ScenarioUnavailable(problem)
            elif scenario is not None:
                if scenario_validator is None:
                    raise ScenarioUnavailable("no scenario validator is available")
                # Keep Brom's normalized values (poses in rpy form), so equal scenarios match.
                values = scenario_validator(str(case["production-class"]), scenario)
                case = {**case, "scenario-json": json.dumps(values, sort_keys=True)}
        except (RemoteActorUnavailable, ScenarioUnavailable) as error:
            warnings.append(f"Skipped remote case {case_id}: {error}")
            continue
        prepared.append(case)
    return prepared, warnings


def filter_start_state_cases(
    cases: list[dict[str, Any]],
    subjects: frozenset[str],
    subject_resolver: SubjectResolver | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep the cases that are not start-state cases, and the start-state cases whose every
    subject is in ``subjects``. Returns the cases kept and a warning for each case skipped
    because its subjects could not be found."""
    kept: list[dict[str, Any]] = []
    warnings: list[str] = []
    for case in cases:
        scenario = case.get("scenario-json")
        # A simulation case's scenario is its time step, not a start state
        if not scenario or is_simulation_case(case):
            kept.append(case)
            continue
        case_id = case.get("case-id") or case.get("production-class")
        try:
            if subject_resolver is None:
                raise ScenarioUnavailable("no subject resolver is available")
            case_subjects = subject_resolver(str(case["production-class"]), json.loads(scenario))
        except ScenarioUnavailable as error:
            warnings.append(f"Skipped remote case {case_id}: {error}")
            continue
        if case_subjects <= subjects:
            kept.append(case)
    return kept, warnings


# --- Remote request ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RemoteFanout:
    cases: list[dict[str, Any]]
    request_id: str | None
    exhausted_kinds: list[dict[str, Any]]
    # The subjects the service filtered start-state cases by, or None when it did not (as an
    # older service never does).
    start_state_subjects: frozenset[str] | None = None


def _decode_start_state_subjects(raw: Any) -> frozenset[str] | None:
    if not isinstance(raw, list) or not raw or not all(item in START_STATE_SUBJECTS for item in raw):
        return None
    return frozenset(raw)


def _decode_remote_cases(response: HTTPResponse) -> RemoteFanout:
    try:
        payload = json.loads(response.read().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise FanoutRemoteError("Remote fanout response was not valid JSON", retryable=False) from error

    cases = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(cases, list):
        raise FanoutRemoteError("Remote fanout response must contain a cases list", retryable=False)
    request_id = payload.get("request_id") if isinstance(payload, dict) else None
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        request_id = None
    exhausted = _decode_exhausted_kinds(
        payload.get("exhausted_kinds") if isinstance(payload, dict) else None
    )
    subjects = _decode_start_state_subjects(
        payload.get("start_state_subjects") if isinstance(payload, dict) else None
    )
    return RemoteFanout(cases, request_id, exhausted, subjects)


def _error_detail(body: Any) -> str:
    """Return the service's ``detail`` message from an error body, if it has a usable one."""
    try:
        payload = json.loads(body.read().decode("utf-8"))
    except Exception:
        return ""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, str):
        return ""
    # Error details reach CI logs and PR summaries; keep them single-line and short.
    detail = " ".join(detail.split())
    return f": {detail[:_MAX_ERROR_DETAIL]}"


def _http_error(status: int, body: Any) -> FanoutRemoteError:
    return FanoutRemoteError(
        f"Remote fanout service returned HTTP {status}{_error_detail(body)}",
        retryable=status >= 500,
    )


def fetch_remote_fanout(
    endpoint: str,
    *,
    token: str | None = None,
    oidc_token: str | None = None,
    timeout_seconds: float = 10.0,
    context: dict[str, Any] | None = None,
    opener: Callable[..., HTTPResponse] = urlopen,
) -> RemoteFanout:
    """POST the run context and return the service's cases, request ID, exhausted kinds and
    start-state filter, never logging either token."""
    body = {"schema_version": FANOUT_SCHEMA_VERSION, **(context or {})}
    request = Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": FANOUT_USER_AGENT,
        },
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if oidc_token:
        request.add_header(OIDC_HEADER, oidc_token)

    try:
        with opener(request, timeout=timeout_seconds) as response:
            if response.status >= 400:
                raise _http_error(response.status, response)
            return _decode_remote_cases(response)
    except HTTPError as error:
        raise _http_error(error.code, error) from error
    except (TimeoutError, URLError, OSError) as error:
        raise FanoutRemoteError("Remote fanout service was unreachable", retryable=True) from error


def resolve_fanout(
    local_cases: list[dict[str, Any]],
    *,
    source: str = "local",
    endpoint: str | None = None,
    token: str | None = None,
    timeout_seconds: float = 10.0,
    context: dict[str, Any] | None = None,
    actor_resolver: ActorResolver | None = None,
    scenario_validator: ScenarioValidator | None = None,
    subject_resolver: SubjectResolver | None = None,
    script_productions: frozenset[str] | None = None,
    environ: Mapping[str, str] | None = None,
    opener: Callable[..., HTTPResponse] = urlopen,
    simulation_cases: bool = False,
) -> FanoutResolution:
    """Resolve local cases and optional remote additions.

    ``token`` defaults to the ``WRENCH_API_KEY`` environment variable. ``remote-with-fallback``
    falls back only for retryable transport/service failures and a missing token (as on fork
    pull requests, where secrets are unavailable). Invalid responses, remote cases carrying
    code, and authorization failures remain hard errors.

    A GitHub Actions OIDC token goes with the request whenever the job can get one, as keys tied
    to a repository require. Without one the request is still made, and a warning says why when
    GitHub failed to provide it.

    When ``context`` narrows start-state cases by ``start_state_subjects`` and the service does
    not say it applied that filter, as an older service never does, Saphira filters the remote
    start-state cases itself with ``subject_resolver``.

    Remote cases for a production outside ``script_productions`` are skipped with a warning; see
    ``prepare_remote_cases``.
    """
    if source == "local":
        return FanoutResolution(merge_fanout_cases(local_cases, []), "local", "disabled")
    if source not in {"remote", "remote-with-fallback"}:
        raise ValueError(f"Unknown fanout source: {source}")
    if not endpoint:
        raise ValueError("fanout endpoint is required for remote fanout")

    token = (token or os.environ.get(API_KEY_ENV) or "").strip() or None
    if token is None:
        if source == "remote-with-fallback":
            return FanoutResolution(
                merge_fanout_cases(local_cases, []), "local-fallback", "no fanout token provided"
            )
        raise ValueError(
            f"fanout-source 'remote' needs a Wrench API key: set {API_KEY_ENV}"
        )

    oidc_token, oidc_status, oidc_warnings = _oidc_token(
        endpoint, environ=environ, timeout_seconds=timeout_seconds, opener=opener
    )
    try:
        remote = fetch_remote_fanout(
            endpoint,
            token=token,
            oidc_token=oidc_token,
            timeout_seconds=timeout_seconds,
            context=context,
            opener=opener,
        )
    except FanoutRemoteError as error:
        if source == "remote-with-fallback" and error.retryable:
            return FanoutResolution(
                merge_fanout_cases(local_cases, []),
                "local-fallback",
                str(error),
                oidc_warnings,
                oidc_status,
            )
        raise

    remote_cases, warnings = prepare_remote_cases(
        remote.cases, actor_resolver, scenario_validator, script_productions, simulation_cases
    )
    requested = (context or {}).get("start_state_subjects")
    if requested and remote.start_state_subjects != frozenset(requested):
        remote_cases, filter_warnings = filter_start_state_cases(
            remote_cases, frozenset(requested), subject_resolver
        )
        warnings += filter_warnings
    cases = merge_fanout_cases(local_cases, remote_cases)
    return FanoutResolution(
        cases,
        "local-plus-remote",
        "available",
        oidc_warnings + warnings,
        oidc_status,
        remote.request_id,
        remote_case_count=len(cases) - len(merge_fanout_cases(local_cases, [])),
        exhausted_kinds=remote.exhausted_kinds,
    )


def _oidc_token(
    endpoint: str,
    *,
    environ: Mapping[str, str] | None,
    timeout_seconds: float,
    opener: Callable[..., HTTPResponse],
) -> tuple[str | None, str, list[str]]:
    """Return the OIDC token to send (or ``None``), its status, and any warning about it."""
    if not oidc_available(environ):
        return None, "unavailable", []
    try:
        token = request_oidc_token(
            audience_for(endpoint),
            environ=environ,
            timeout_seconds=timeout_seconds,
            opener=opener,
        )
    except OIDCTokenError as error:
        # Keys without a repository work without a token, so auto carries on and says why.
        return None, "failed", [f"No GitHub Actions OIDC token was sent: {error}"]
    return token, "sent", []
