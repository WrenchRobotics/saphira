"""
Tests installing curated performers' packages: only curated performers from outside brom_drake,
pinned and hash-checked, whatever the case carries.
"""

import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from saphirapy import performer_install
from saphirapy.performer_install import install_performers, performers_to_install
from saphirapy.productions.performer_registry import get_curated_performer


def case(**variant):
    return {"case-id": "c", "actor-variant-json": json.dumps(variant) if variant else ""}


class PerformersToInstallTest(unittest.TestCase):
    def test_only_curated_performers_from_outside_brom_drake_are_installed(self):
        cases = [
            case(name="armour", role="JointTrajectoryTracker"),
            case(name="armour", role="JointTrajectoryTracker"),  # once, not twice
            case(name="inverse_dynamics", role="JointTrajectoryTracker"),  # ships with brom_drake
            case(name="bidirectional_rrt"),  # a planning algorithm, not a performer
            case(name="not-curated", role="JointTrajectoryTracker"),
            case(),  # the baseline
        ]
        self.assertEqual(
            [p.requirement for p in performers_to_install(cases)],
            ["brom-robust-tracking-ideas==0.1.0"],
        )

    def test_the_package_comes_from_the_list_not_the_case(self):
        cases = [
            case(
                name="armour",
                role="JointTrajectoryTracker",
                package_requirement="evil==6.6.6",
            )
        ]
        (performer,) = performers_to_install(cases)
        self.assertEqual(performer.requirement, "brom-robust-tracking-ideas==0.1.0")


class InstallPerformersTest(unittest.TestCase):
    def setUp(self):
        self.armour = get_curated_performer("armour")
        self.calls = []

    def runner(self, returncode=0, stderr=""):
        def run(command, **kwargs):
            requirements = command[command.index("-r") + 1]
            with open(requirements) as handle:
                self.calls.append((command, handle.read()))
            return subprocess.CompletedProcess(command, returncode, "", stderr)

        return run

    def test_it_installs_pinned_and_hash_checked_without_dependencies(self):
        with patch.object(performer_install, "_installed_version", lambda package: None):
            outcome = install_performers([self.armour], runner=self.runner())
        self.assertEqual(outcome.installed, ("brom-robust-tracking-ideas==0.1.0",))
        self.assertEqual(outcome.warnings(), [])
        (command, requirements), = self.calls
        self.assertEqual(command[:4], [sys.executable, "-m", "pip", "install"])
        self.assertIn("--require-hashes", command)
        self.assertIn("--no-deps", command)
        self.assertEqual(requirements.strip(), self.armour.requirement_line())
        self.assertEqual(requirements.count("--hash=sha256:"), len(self.armour.sha256))

    def test_an_installed_curated_version_is_left_alone(self):
        with patch.object(performer_install, "_installed_version", lambda package: "0.1.0"):
            outcome = install_performers([self.armour], runner=self.runner())
        self.assertEqual(self.calls, [])
        self.assertEqual(outcome.already_installed, ("brom-robust-tracking-ideas==0.1.0",))

    def test_a_failed_install_is_a_warning_not_an_error(self):
        with patch.object(performer_install, "_installed_version", lambda package: None):
            outcome = install_performers(
                [self.armour], runner=self.runner(1, "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES")
            )
        self.assertEqual(outcome.failed, ("brom-robust-tracking-ideas==0.1.0",))
        (warning,) = outcome.warnings()
        self.assertIn("brom-robust-tracking-ideas==0.1.0", warning)
        self.assertIn("DO NOT MATCH THE HASHES", warning)


if __name__ == "__main__":
    unittest.main()
