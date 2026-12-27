"""
Installing the packages of the curated performers a run casts.

A cast case that swaps in a performer from outside brom_drake (ARMOUR's tracker, for example)
needs that performer's package. Before the cases run, Saphira installs each such package once,
from its entry in the curated list (``productions/performer_registry.py``): the exact version,
with ``pip --require-hashes`` against the sha256 of every file PyPI serves for it. The case only
names the performer; the package, version and hashes always come from the list, never from the
case, so a remote case cannot make Saphira install anything else.

Packages are installed with ``--no-deps``: a curated package's dependencies must already be among
Saphira's own pinned dependencies (brom_drake, drake, numpy, ...), which is checked when an entry
is added. A failed install does not stop the other cases: the cases that needed it fail before their cast
is built, so they are reported as cast errors (see ``github_actions_contracts.CAST_ERROR_STATUS``),
which fail the run: Saphira could not keep its casting contract.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Callable, Iterable

from .productions.performer_registry import CuratedPerformer, get_curated_performer


@dataclass(frozen=True)
class InstallOutcome:
    """What happened to the packages a run needed."""

    installed: tuple[str, ...] = ()
    already_installed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    error: str = ""

    def warnings(self) -> list[str]:
        if not self.failed:
            return []
        return [
            "Could not install "
            + ", ".join(self.failed)
            + f" for the cast cases that use {'it' if len(self.failed) == 1 else 'them'}"
            + (f": {self.error}" if self.error else "")
        ]


def performers_to_install(cases: Iterable[dict]) -> list[CuratedPerformer]:
    """
    The curated performers, from outside brom_drake, that the cases cast. Each case names its
    performer in ``actor-variant-json`` (``name`` and ``role``); a name that is not curated is
    ignored here (it is not a performer, or the case is refused elsewhere).
    """
    performers: dict[str, CuratedPerformer] = {}
    for case in cases:
        raw = case.get("actor-variant-json")
        if not raw:
            continue
        variant = json.loads(raw) if isinstance(raw, str) else raw
        role = variant.get("role")
        if not role:
            continue  # a planning algorithm, not a performer
        try:
            performer = get_curated_performer(str(variant.get("name")), role)
        except KeyError:
            continue
        if performer.needs_install:
            performers[performer.requirement] = performer
    return list(performers.values())


def _installed_version(package: str) -> str | None:
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def install_performers(
    performers: Iterable[CuratedPerformer],
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> InstallOutcome:
    """
    Installs the performers' packages into this Python, pinned and hash-checked. A package that
    is already installed at the curated version is left alone.
    """
    needed, already = [], []
    for performer in performers:
        if _installed_version(performer.package) == performer.version:
            already.append(performer.requirement)
        else:
            needed.append(performer)
    if not needed:
        return InstallOutcome(already_installed=tuple(already))

    with tempfile.TemporaryDirectory() as directory:
        requirements = Path(directory) / "performers.txt"
        requirements.write_text(
            "".join(f"{performer.requirement_line()}\n" for performer in needed)
        )
        completed = runner(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--require-hashes",
                "--no-input",
                "--disable-pip-version-check",
                "-r",
                str(requirements),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    names = tuple(performer.requirement for performer in needed)
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip().splitlines()[-3:]
        return InstallOutcome(already_installed=tuple(already), failed=names, error=" ".join(tail))
    return InstallOutcome(installed=names, already_installed=tuple(already))
