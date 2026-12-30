"""
Tests the isolated environments of curated performers: prepared only for the performers a run
casts, from their locks, whatever the case carries, and used only by the cases that need them.

Most tests build real virtual environments, with small wheels made here instead of PyPI's.
"""

import base64
import hashlib
import json
import os
import subprocess
import sys
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from saphirapy import performer_install
from saphirapy.facade import run_fanout
from saphirapy.github_actions_contracts import fails_run
from saphirapy.performer_install import (
    PerformerEnvironmentError,
    PerformerEnvironments,
    check_lock,
    performers_to_install,
    prepare_performers,
)
from saphirapy.productions.performer_registry import (
    CURATED_PERFORMERS,
    CuratedPerformer,
    LockedPackage,
)

ROLE = "JointTrajectoryTracker"
ARMOUR = "brom-robust-tracking-ideas==0.1.0"
HASH = "0" * 64


def case(case_id="c", **variant):
    return {
        "case-id": case_id,
        "production-class": "CircleCalibration1",
        "cast-production-name": case_id,
        "actor-variant-json": json.dumps(variant) if variant else "",
    }


def make_wheel(directory: Path, name: str, version: str, requires=()) -> str:
    """Writes a wheel with one module, which has a VERSION, and returns its sha256."""
    module = name.replace("-", "_")
    info = f"{module}-{version}.dist-info"
    files = {
        f"{module}.py": f"VERSION = {version!r}\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        + "".join(f"Requires-Dist: {requirement}\n" for requirement in requires),
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
        "Tag: py3-none-any\n",
    }
    record = ""
    for path, text in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=")
        record += f"{path},sha256={digest.decode()},{len(text.encode())}\n"
    files[f"{info}/RECORD"] = record + f"{info}/RECORD,,\n"
    wheel = directory / f"{module}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, text in files.items():
            archive.writestr(path, text)
    return hashlib.sha256(wheel.read_bytes()).hexdigest()


class PerformersToInstallTest(unittest.TestCase):
    def test_only_curated_performers_from_outside_brom_drake_are_installed(self):
        cases = [
            case(name="armour", role=ROLE),
            case(name="armour", role=ROLE),  # once, not twice
            case(name="inverse_dynamics", role=ROLE),  # ships with brom_drake
            case(name="bidirectional_rrt"),  # a planning algorithm, not a performer
            case(name="not-curated", role=ROLE),
            case(),  # the baseline
        ]
        self.assertEqual([p.requirement for p in performers_to_install(cases)], [ARMOUR])

    def test_a_run_that_casts_no_such_performer_prepares_nothing(self):
        cases = [case(), case(name="inverse_dynamics", role=ROLE), case(name="bidirectional_rrt")]

        def runner(*_args, **_kwargs):
            self.fail("nothing should be installed")

        with TemporaryDirectory() as directory:
            root = Path(directory) / "environments"
            environments = prepare_performers(performers_to_install(cases), root, runner)
            self.assertFalse(root.exists())
        self.assertEqual(environments, PerformerEnvironments())

    def test_the_lock_comes_from_the_list_not_the_case(self):
        (performer,) = performers_to_install(
            [case(name="armour", role=ROLE, package_requirement="evil==6.6.6")]
        )
        self.assertEqual(performer.lock[0].requirement, ARMOUR)


class CheckLockTest(unittest.TestCase):
    def refused(self, message, *dependencies, **package):
        entry = {"package": "tracker", "version": "1.0", "sha256": (HASH,), **package}
        performer = CuratedPerformer("t", ROLE, dependencies=dependencies, **entry)
        with self.assertRaisesRegex(PerformerEnvironmentError, message):
            check_lock(performer)

    def test_every_curated_lock_is_accepted(self):
        for performer in CURATED_PERFORMERS:
            with self.subTest(performer=performer.name):
                check_lock(performer)

    def test_versions_are_exact_and_every_package_has_hashes(self):
        self.refused("exact version", version=">=1.0")
        self.refused("exact version", version="1.*")
        self.refused("hashes", sha256=())
        self.refused("hashes", LockedPackage("helper", "1.0", ()))
        self.refused("hashes", LockedPackage("helper", "1.0", ("abc",)))

    def test_a_lock_cannot_replace_saphiras_stack(self):
        for name in ("drake", "brom-drake", "Brom.Drake", "numpy", "saphirapy"):
            with self.subTest(name=name):
                self.refused("Saphira pins", LockedPackage(name, "1.0", (HASH,)))

    def test_a_package_is_locked_once(self):
        self.refused("twice", LockedPackage("Tracker", "2.0", (HASH,)))


class EnvironmentTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.wheels = self.directory / "wheels"
        self.wheels.mkdir()
        self.root = self.directory / "environments"
        self.installs = []
        # pip reads these like its --no-index and --find-links options.
        environment = patch.dict(
            os.environ, {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(self.wheels)}
        )
        environment.start()
        self.addCleanup(environment.stop)

    def runner(self, command, **kwargs):
        if "pip" in command:
            self.installs.append(command)
        return subprocess.run(command, **kwargs)

    def locked(self, name, version="1.0", requires=()):
        return LockedPackage(name, version, (make_wheel(self.wheels, name, version, requires),))

    def performer(self, name="saphira-test-tracker", version="1.0", requires=(), dependencies=()):
        package = self.locked(name, version, requires)
        return CuratedPerformer(
            name, ROLE, name, version, package.sha256, dependencies=tuple(dependencies)
        )

    def prepare(self, *performers):
        return prepare_performers(performers, self.root, self.runner)

    def assert_refused(self, performer, message):
        environments = self.prepare(performer)
        self.assertEqual(environments.interpreters, {})
        (warning,) = environments.warnings()
        self.assertIn(performer.requirement, warning)
        self.assertRegex(warning, message)
        # Nothing half built is left to be reused.
        self.assertEqual([path for path in self.root.iterdir() if path.is_dir()], [])

    def test_it_installs_the_lock_beside_saphiras_own_packages(self):
        helper = self.locked("saphira-test-helper", "2.0")
        performer = self.performer(
            requires=("saphira-test-helper>=2", "brom_drake<2", "drake", "numpy"),
            dependencies=[helper],
        )
        environments = self.prepare(performer)
        self.assertEqual(environments.errors, {})
        interpreter = environments.interpreters[performer.requirement]
        self.assertNotEqual(interpreter, sys.executable)
        script = (
            "import json, numpy, saphirapy, saphira_test_helper, saphira_test_tracker, sys\n"
            "from importlib.metadata import version\n"
            "print(json.dumps([saphira_test_tracker.VERSION, saphira_test_helper.VERSION,"
            " version('drake'), version('brom_drake'), list(sys.version_info)]))"
        )
        found = subprocess.run(
            [interpreter, "-c", script], check=True, capture_output=True, text=True
        )
        self.assertEqual(
            json.loads(found.stdout),
            [
                "1.0", "2.0",
                performer_install.version("drake"), performer_install.version("brom_drake"),
                list(sys.version_info),
            ],
        )
        (command,) = self.installs
        for option in ("--require-hashes", "--no-deps", "--only-binary=:all:"):
            self.assertIn(option, command)
        # Saphira's own Python is left as it was.
        self.assertIsNone(performer_install._installed_version("saphira-test-tracker"))

    def test_a_file_that_does_not_match_its_hash_is_refused(self):
        performer = self.performer()
        make_wheel(self.wheels, "saphira-test-tracker", "1.0", ("numpy",))  # another file
        self.assert_refused(performer, "(?i)hash")

    def test_a_requirement_missing_from_the_lock_is_refused(self):
        self.assert_refused(
            self.performer(requires=("saphira-test-helper",)),
            "needs saphira-test-helper, which is not installed or locked",
        )

    def test_a_performer_that_needs_another_stack_is_refused(self):
        self.assert_refused(self.performer(requires=("drake<1",)), "needs drake<1, not")

    def test_a_locked_package_that_breaks_saphiras_stack_is_refused(self):
        # matplotlib, which Saphira pins, needs a newer pyparsing.
        old = self.locked("pyparsing", "0.1")
        self.assert_refused(self.performer(dependencies=[old]), "matplotlib needs pyparsing")

    def test_an_environment_is_reused_until_its_inputs_change(self):
        performer = self.performer()
        first = self.prepare(performer)
        again = self.prepare(performer)
        self.assertEqual(first.reused, ())
        self.assertEqual(again.reused, (performer.requirement,))
        self.assertEqual(first.interpreters, again.interpreters)
        self.assertEqual(len(self.installs), 1)

        with patch.object(performer_install, "ENVIRONMENT_FORMAT", 2):
            rebuilt = self.prepare(performer)
        self.assertEqual(rebuilt.reused, ())
        self.assertNotEqual(first.interpreters, rebuilt.interpreters)

    def test_a_damaged_environment_is_built_again(self):
        performer = self.performer()
        interpreter = Path(self.prepare(performer).interpreters[performer.requirement])
        (metadata,) = interpreter.parent.parent.glob("lib/python*/site-packages/*.dist-info/METADATA")
        metadata.unlink()
        again = self.prepare(performer)
        self.assertEqual((again.reused, again.errors), ((), {}))
        self.assertEqual(len(self.installs), 2)

    def test_performers_with_conflicting_dependencies_are_kept_apart(self):
        one = self.performer(
            "saphira-test-one",
            requires=("saphira-test-helper<2",),
            dependencies=[self.locked("saphira-test-helper", "1.0")],
        )
        two = self.performer(
            "saphira-test-two",
            requires=("saphira-test-helper>=2",),
            dependencies=[self.locked("saphira-test-helper", "2.0")],
        )
        environments = self.prepare(one, two)
        self.assertEqual(environments.errors, {})
        versions = [
            subprocess.run(
                [environments.interpreters[performer.requirement], "-c",
                 "import saphira_test_helper; print(saphira_test_helper.VERSION)"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            for performer in (one, two)
        ]
        self.assertEqual(versions, ["1.0", "2.0"])

    def test_one_failed_install_does_not_affect_another(self):
        good = self.performer("saphira-test-one")
        bad = CuratedPerformer("b", ROLE, "saphira-test-absent", "1.0", (HASH,))
        environments = self.prepare(bad, good)
        self.assertEqual(list(environments.errors), [bad.requirement])
        self.assertEqual(list(environments.interpreters), [good.requirement])

    def test_an_install_that_hangs_is_a_warning(self):
        def runner(command, timeout, **_kwargs):
            raise subprocess.TimeoutExpired("pip", timeout)

        environments = prepare_performers([self.performer()], self.root, runner)
        self.assertRegex(environments.warnings()[0], "timed out")

    def test_runs_at_the_same_time_build_an_environment_once(self):
        performer = self.performer()
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.prepare(performer), range(4)))
        self.assertEqual([result.errors for result in results], [{}] * 4)
        self.assertEqual(len({str(result.interpreters) for result in results}), 1)
        self.assertEqual(sum(bool(result.reused) for result in results), 3)
        self.assertEqual(len(self.installs), 1)


class RoutingTest(unittest.TestCase):
    CASES = [
        case("baseline"),
        case("actor-rrt", name="bidirectional_rrt"),
        case("actor-inverse", name="inverse_dynamics", role=ROLE),
        case("actor-armour", name="armour", role=ROLE),
    ]

    def run_cases(self, environments, returncode=0, cast_built=True, **result_fields):
        """Runs CASES with a stand-in subprocess; returns the results, and each case's Python."""
        interpreters = {}

        def run(command, **_kwargs):
            name = command[command.index("--cast-production-name") + 1]
            interpreters[name] = command[0]
            result = Path(command[command.index("--result-json") + 1])
            result.write_text(json.dumps({"cast_built": cast_built, **result_fields}))
            return subprocess.CompletedProcess(command, returncode, "", "")

        with TemporaryDirectory() as directory, patch("saphirapy.facade.subprocess.run", run):
            root = Path(directory)
            results = run_fanout(
                root / "script.py",
                SimpleNamespace(cases=self.CASES, request_id=None),
                root / "restaged",
                root / "results",
                max_workers=4,
                run_timeout_seconds=300,
                progress_mode="none",
                environments=environments,
            )
            payloads = {
                result["case-id"]: json.loads(Path(result["result-json-path"]).read_text())
                for result in results
            }
        return {result["case-id"]: result["status"] for result in results}, payloads, interpreters

    def test_only_the_performers_cases_use_its_python(self):
        statuses, _, interpreters = self.run_cases(
            PerformerEnvironments({ARMOUR: "/environments/armour/bin/python"})
        )
        self.assertEqual(set(statuses.values()), {"passed"})
        self.assertEqual(
            interpreters,
            {
                "baseline": sys.executable,
                "actor-rrt": sys.executable,
                "actor-inverse": sys.executable,
                "actor-armour": "/environments/armour/bin/python",
            },
        )

    def test_without_its_environment_only_the_performers_cases_are_cast_errors(self):
        statuses, payloads, interpreters = self.run_cases(
            PerformerEnvironments(errors={ARMOUR: "no network"})
        )
        self.assertEqual(statuses.pop("actor-armour"), "cast-error")
        self.assertEqual(set(statuses.values()), {"passed"})
        self.assertTrue(fails_run("cast-error"))
        self.assertNotIn("actor-armour", interpreters)  # never run with another Python
        self.assertEqual(payloads["actor-armour"]["status"], "cast-error")
        self.assertIn("no network", payloads["actor-armour"]["error"])

    def test_failures_keep_their_meaning_in_either_python(self):
        environments = PerformerEnvironments({ARMOUR: "/environments/armour/bin/python"})
        for cast_built, expected in ((True, "cast-failed"), (False, "cast-error")):
            with self.subTest(cast_built=cast_built):
                statuses, _, _ = self.run_cases(environments, 1, cast_built)
                self.assertEqual(statuses.pop("baseline"), "failed")
                self.assertEqual(set(statuses.values()), {expected})
        # A performer that refuses the script's settings is a failed cast, though never built
        statuses, _, _ = self.run_cases(environments, 1, False, cast_refused="too strong")
        self.assertEqual(statuses.pop("baseline"), "failed")
        self.assertEqual(set(statuses.values()), {"cast-failed"})


@unittest.skipUnless(
    os.environ.get("SAPHIRA_TEST_PERFORMER_INSTALLS"), "installs from PyPI; set by CI"
)
class CuratedLocksTest(unittest.TestCase):
    def test_every_curated_lock_is_complete_and_compatible(self):
        performers = [performer for performer in CURATED_PERFORMERS if performer.needs_install]
        with TemporaryDirectory() as directory:
            environments = prepare_performers(performers, Path(directory))
            self.assertEqual(environments.errors, {})
            for performer in performers:
                with self.subTest(performer=performer.name):
                    subprocess.run(
                        [environments.interpreters[performer.requirement], "-c",
                         "import sys\n"
                         "from brom_drake.productions.roles.performers import"
                         " load_performer_factory\n"
                         "load_performer_factory(*sys.argv[1:])",
                         performer.role, performer.name],
                        check=True,
                    )


if __name__ == "__main__":
    unittest.main()
