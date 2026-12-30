"""
Isolated Python environments for the curated performers a run casts.

A cast case that swaps in a performer from outside brom_drake (ARMOUR's tracker, for example)
needs that performer's package. A case that swaps in several needs them all from one package (ARMOUR's
planner and tracker together, say), since a case runs in one environment. Once the fanout is resolved, and before the cases run, Saphira
prepares one environment for each such performer the cases name, and runs those cases with that
environment's Python. Every other case, the baseline included, runs with Saphira's own Python,
which is never changed.

An environment is a virtual environment that holds only the performer's lock (its package and the
dependencies Saphira's own stack does not provide), from its entry in the curated list
(``productions/performer_registry.py``). Everything else (brom_drake, Drake, and whatever the
workflow installed for the user's script) is read from the Python running Saphira. A case only
names the performer; what is installed never comes from the case.

Before it is used, an environment is checked: the locked versions, Saphira's pinned stack, and
every requirement of the performer's packages. One that cannot be prepared is a warning, and only the
cases that need it are affected: they are reported as cast errors without running (see
``github_actions_contracts.CAST_ERROR_STATUS``), which fail the run.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import site
import subprocess
import sys
import tempfile
import venv
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path
from typing import Callable, Iterable, Iterator

# packaging comes with matplotlib, which Saphira pins.
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from .cast_swaps import actor_swaps
from .productions.performer_registry import CuratedPerformer, get_curated_performer

# Change this when environments are built differently, so that older ones are not reused.
ENVIRONMENT_FORMAT = 1
INSTALL_TIMEOUT_SECONDS = 600
CHECK_TIMEOUT_SECONDS = 120
_READY_FILE = "saphira-ready.json"
_LINK_FILE = "saphira-base.pth"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_EXACT_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+!_-]*$")

Runner = Callable[..., subprocess.CompletedProcess]


class PerformerEnvironmentError(RuntimeError):
    """A performer's environment could not be prepared."""


@dataclass(frozen=True)
class PerformerEnvironments:
    """The Pythons prepared for a run's performers, by performer requirement."""

    interpreters: dict[str, str] = field(default_factory=dict)
    reused: tuple[str, ...] = ()
    errors: dict[str, str] = field(default_factory=dict)

    def interpreter_for(self, case: dict) -> str:
        """
        The Python that runs ``case``: its performer's, or Saphira's own.

        :raises PerformerEnvironmentError: If the performer's environment is unavailable.
        """
        performer = performer_for_case(case)
        if performer is None:
            return sys.executable
        interpreter = self.interpreters.get(performer.requirement)
        if interpreter is None:
            reason = self.errors.get(performer.requirement, "it was not prepared")
            raise PerformerEnvironmentError(
                f"No environment for {performer.requirement}: {reason}"
            )
        return interpreter

    def warnings(self) -> list[str]:
        return [
            f"Could not install {requirement} for the cast cases that use it: {error}"
            for requirement, error in self.errors.items()
        ]


def performers_for_case(case: dict) -> list[CuratedPerformer]:
    """
    The curated performers from outside brom_drake that a case casts, in its swap order. The case
    names each in ``actor-variant-json`` (``name`` and ``role``); a name that is not curated is not
    a performer, or the case is refused elsewhere.
    """
    performers = []
    for swap in actor_swaps(case.get("actor-variant-json")):
        role = swap.get("role")
        if not role:
            continue  # a planning algorithm, not a performer
        try:
            performer = get_curated_performer(str(swap.get("name")), role)
        except KeyError:
            continue
        if performer.needs_install:
            performers.append(performer)
    return performers


def performer_for_case(case: dict) -> CuratedPerformer | None:
    """
    The performer whose environment runs ``case``, or None when Saphira's own Python does.

    :raises PerformerEnvironmentError: If the case's performers come from different packages, which
        would need more than one environment.
    """
    performers = performers_for_case(case)
    requirements = sorted({performer.requirement for performer in performers})
    if len(requirements) > 1:
        raise PerformerEnvironmentError(
            "Its performers need different packages (" + ", ".join(requirements) + "), "
            "and a case runs in one environment"
        )
    return performers[0] if performers else None


def performers_to_install(cases: Iterable[dict]) -> list[CuratedPerformer]:
    """The performers the cases need an environment for, once each."""
    performers = (performer for case in cases for performer in performers_for_case(case))
    return list({p.requirement: p for p in performers}.values())


def default_environments_root() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache) / "saphira" / "performer-environments"


def prepare_performers(
    performers: Iterable[CuratedPerformer],
    root: Path | None = None,
    runner: Runner = subprocess.run,
) -> PerformerEnvironments:
    """Prepares each performer's environment. One that fails does not affect the others."""
    interpreters: dict[str, str] = {}
    reused: list[str] = []
    errors: dict[str, str] = {}
    for performer in performers:
        try:
            interpreter, was_ready = _prepare(
                performer, root or default_environments_root(), runner
            )
        except (
            PerformerEnvironmentError, OSError, RuntimeError, ValueError, subprocess.SubprocessError
        ) as error:
            # One line, since it becomes a workflow annotation.
            errors[performer.requirement] = " ".join(str(error).split())
            continue
        interpreters[performer.requirement] = str(interpreter)
        if was_ready:
            reused.append(performer.requirement)
    return PerformerEnvironments(interpreters, tuple(reused), errors)


def stack_requirements() -> list[Requirement]:
    """Saphira's own direct dependencies, brom_drake and Drake among them."""
    parsed = (Requirement(line) for line in requires("saphirapy") or [])
    return [r for r in parsed if r.marker is None or r.marker.evaluate({"extra": ""})]


def check_lock(performer: CuratedPerformer) -> None:
    """
    Refuses a lock that is not exact and hashed, or that replaces part of Saphira's stack.

    :raises PerformerEnvironmentError: If the lock is refused.
    """
    stack = {canonicalize_name(requirement.name) for requirement in stack_requirements()}
    stack.add("saphirapy")
    seen = set()
    for package in performer.lock:
        name = canonicalize_name(package.name)
        if not _EXACT_VERSION.match(package.version):
            raise PerformerEnvironmentError(f"{package.name} is not locked to an exact version")
        if not package.sha256 or not all(_SHA256.match(digest) for digest in package.sha256):
            raise PerformerEnvironmentError(f"{package.requirement} is not locked with sha256 hashes")
        if name in stack:
            raise PerformerEnvironmentError(
                f"its lock would replace {package.name}, which Saphira pins"
            )
        if name in seen:
            raise PerformerEnvironmentError(f"its lock lists {package.name} twice")
        seen.add(name)


def _base_site_directories() -> list[str]:
    directories = list(site.getsitepackages())
    if site.ENABLE_USER_SITE:
        directories.append(site.getusersitepackages())
    return [directory for directory in directories if os.path.isdir(directory)]


def _fingerprint(performer: CuratedPerformer) -> str:
    """Identifies what an environment is built from: the lock, this Python, and Saphira's stack."""
    stack = {}
    for requirement in stack_requirements():
        try:
            stack[canonicalize_name(requirement.name)] = version(requirement.name)
        except PackageNotFoundError:
            stack[canonicalize_name(requirement.name)] = None
    inputs = {
        "format": ENVIRONMENT_FORMAT,
        "lock": sorted(package.requirement_line() for package in performer.lock),
        "python": [sys.version, os.path.realpath(sys.executable), sys.prefix],
        "base": _base_site_directories(),
        "stack": stack,
    }
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Holds a lock on ``path`` against other Saphira runs that share the environments."""
    with path.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield  # closing the file releases the lock


def _prepare(performer: CuratedPerformer, root: Path, runner: Runner) -> tuple[Path, bool]:
    """The performer's Python, and whether its environment already existed."""
    check_lock(performer)
    fingerprint = _fingerprint(performer)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    environment = root.resolve() / f"{canonicalize_name(performer.package)}-{fingerprint[:16]}"
    interpreter = environment / "bin" / "python"
    ready = environment / _READY_FILE
    with _locked(environment.with_name(f"{environment.name}.lock")):
        if _recorded_fingerprint(ready) == fingerprint:
            try:
                _check_environment(interpreter, performer, runner)
                return interpreter, True
            except (PerformerEnvironmentError, OSError):
                pass  # damaged since it was built: build it again
        shutil.rmtree(environment, ignore_errors=True)
        try:
            _build(environment, interpreter, performer, runner)
            _check_environment(interpreter, performer, runner)
        except BaseException:
            shutil.rmtree(environment, ignore_errors=True)
            raise
        # Written last, so that an interrupted build is never reused.
        ready.write_text(json.dumps({"fingerprint": fingerprint}))
    return interpreter, False


def _recorded_fingerprint(ready: Path) -> str | None:
    try:
        return json.loads(ready.read_text())["fingerprint"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _build(
    environment: Path, interpreter: Path, performer: CuratedPerformer, runner: Runner
) -> None:
    venv.create(environment, symlinks=True, with_pip=False)
    # Install before linking to Saphira's packages: pip then sees an empty environment, so it
    # installs, and hash-checks, every locked package, even one Saphira's Python already has.
    with tempfile.TemporaryDirectory() as directory:
        requirements = Path(directory) / "lock.txt"
        requirements.write_text(
            "".join(f"{package.requirement_line()}\n" for package in performer.lock)
        )
        completed = runner(
            [
                sys.executable,
                "-m",
                "pip",
                "--python",
                str(interpreter),
                "install",
                "--require-hashes",
                # The lock is complete, which _check_environment confirms.
                "--no-deps",
                # Building from source would run build dependencies that no hash covers.
                "--only-binary=:all:",
                "--no-input",
                "--disable-pip-version-check",
                "-r",
                str(requirements),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT_SECONDS,
        )
    if completed.returncode != 0:
        raise PerformerEnvironmentError(_tail(completed))
    # addsitedir appends, so the environment's own packages come first. It also follows .pth
    # files, which editable installs use.
    (site_packages,) = environment.glob("lib/python*/site-packages")
    (site_packages / _LINK_FILE).write_text(
        "".join(
            f"import site; site.addsitedir({directory!r})\n"
            for directory in _base_site_directories()
        )
    )


def _check_environment(interpreter: Path, performer: CuratedPerformer, runner: Runner) -> None:
    """
    Runs ``environment_problems`` with the environment's own Python.

    :raises PerformerEnvironmentError: If there are any problems.
    """
    locked = {package.name: package.version for package in performer.lock}
    completed = runner(
        [
            str(interpreter),
            "-c",
            "import json, sys\n"
            "from saphirapy.performer_install import environment_problems\n"
            "print(json.dumps(environment_problems(json.loads(sys.argv[1]), sys.argv[2])))",
            json.dumps(locked),
            sys.version,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=CHECK_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        raise PerformerEnvironmentError(_tail(completed))
    problems = json.loads(completed.stdout.strip().splitlines()[-1])
    if problems:
        raise PerformerEnvironmentError("; ".join(problems))


def environment_problems(locked: dict[str, str], python: str) -> list[str]:
    """
    What is wrong with the environment this runs in: another Python than Saphira's, a locked
    package or a part of Saphira's stack at another version, a requirement of a locked package that
    is missing or unmet, or a locked package that breaks a requirement of Saphira's stack.
    """
    problems = []
    if sys.version != python:
        problems.append(f"its Python is {sys.version}, not Saphira's {python}")
    for name, expected in locked.items():
        found = _installed_version(name)
        if found != expected:
            problems.append(f"{name} is {found or 'missing'}, not the locked {expected}")
    problems += _unmet([Requirement(name) for name in locked])
    # Problems among the workflow's own packages are not this environment's doing.
    names = {canonicalize_name(name) for name in locked}
    problems += _unmet(stack_requirements(), only=names)
    problems += [
        problem
        for requirement in stack_requirements()
        if (problem := _problem(requirement, "saphirapy"))
    ]
    return list(dict.fromkeys(problems))


def _installed_version(package: str) -> str | None:
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def _problem(requirement: Requirement, needed_by: str) -> str | None:
    found = _installed_version(requirement.name)
    if found is None:
        return f"{needed_by} needs {requirement.name}, which is not installed or locked"
    if not requirement.specifier.contains(found, prereleases=True):
        return f"{needed_by} needs {requirement.name}{requirement.specifier}, not {found}"
    return None


def _unmet(roots: Iterable[Requirement], only: set[str] | None = None) -> list[str]:
    """The unmet requirements of ``roots``, followed through everything they need. ``only``
    limits what is reported to requirements on those packages."""
    problems = []
    pending = list(roots)
    seen = set()
    while pending:
        parent = pending.pop()
        key = (canonicalize_name(parent.name), frozenset(parent.extras))
        if key in seen or _installed_version(parent.name) is None:
            continue
        seen.add(key)
        for line in requires(parent.name) or []:
            requirement = Requirement(line)
            if requirement.marker is not None and not any(
                requirement.marker.evaluate({"extra": extra}) for extra in {"", *parent.extras}
            ):
                continue
            problem = _problem(requirement, parent.name)
            if problem and (only is None or canonicalize_name(requirement.name) in only):
                problems.append(problem)
            pending.append(requirement)
    return problems


def _tail(completed: subprocess.CompletedProcess) -> str:
    """Why a command failed: pip's message from its first ERROR line, or the last lines."""
    lines = (completed.stderr or completed.stdout or "").strip().splitlines()
    first = next((i for i, line in enumerate(lines) if line.startswith("ERROR")), len(lines) - 3)
    return " ".join(lines[max(0, first):][:6]) or f"exit code {completed.returncode}"
