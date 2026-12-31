import os
import tempfile
import unittest
from importlib.metadata import version
from pathlib import Path
from unittest import mock

from saphirapy import brom_drake_check
from saphirapy.brom_drake_check import (
    find_release_pinning,
    main,
    mismatch_message,
    release_pin,
)
from saphirapy.github_actions_contracts import build_summary

RELEASES = [
    {"tag_name": "v0.5.0-rc.1", "prerelease": True, "body": "Pins brom_drake 1.2.3."},
    {"tag_name": "v0.4.0", "body": "Pins brom_drake 1.2.6.\n\n## What's Changed\n..."},
    {"tag_name": "v0.3.1", "body": "Pins brom_drake 1.2.5.\n\nFixes."},
    {"tag_name": "v0.3.0", "body": "Pins brom_drake 1.2.5."},
    {"tag_name": "v0.2.9", "draft": True, "body": "Pins brom_drake 1.2.4."},
    {"tag_name": "v0.1.1", "body": "First alpha release"},
]


class TestReleasePins(unittest.TestCase):
    def test_reads_the_pin_line(self):
        self.assertEqual(release_pin("Pins brom_drake 1.2.5.\n\nNotes"), "1.2.5")
        self.assertEqual(release_pin("Pins brom_drake 1.3.0rc1."), "1.3.0rc1")
        self.assertEqual(release_pin("Pins brom_drake 1.3.7 and Drake 1.60.0.\n"), "1.3.7")
        self.assertIsNone(release_pin("First alpha release"))
        self.assertIsNone(release_pin(None))

    def test_finds_the_newest_published_release_with_that_pin(self):
        self.assertEqual(find_release_pinning("1.2.5", RELEASES), "v0.3.1")
        self.assertEqual(find_release_pinning("1.2.6", RELEASES), "v0.4.0")

    def test_skips_drafts_and_pre_releases(self):
        self.assertIsNone(find_release_pinning("1.2.3", RELEASES))
        self.assertIsNone(find_release_pinning("1.2.4", RELEASES))


class TestMismatchMessage(unittest.TestCase):
    #: What to install locally: brom_drake alone would accept another Drake
    BOTH = f"brom_drake==1.2.6 and drake=={version('drake')}"

    def test_says_nothing_when_versions_match_or_none_was_installed(self):
        fetch = mock.Mock(side_effect=AssertionError("should not fetch"))
        self.assertIsNone(mismatch_message("1.2.5", "1.2.5", fetch))
        self.assertIsNone(mismatch_message("", "1.2.5", fetch))

    def test_names_the_release_that_pins_the_users_version(self):
        message = mismatch_message("1.2.5", "1.2.6", lambda url: RELEASES)
        self.assertIn("Your workflow installed brom_drake 1.2.5", message)
        self.assertIn("runs brom_drake 1.2.6", message)
        self.assertIn("use saphira-run@v0.3.1", message)
        self.assertIn(self.BOTH, message)

    def test_says_how_to_match_when_no_release_pins_it(self):
        message = mismatch_message("1.2.3", "1.2.6", lambda url: RELEASES)
        self.assertIn("No Saphira release pins brom_drake 1.2.3", message)
        self.assertIn(self.BOTH, message)

    def test_falls_back_to_the_releases_page_when_github_is_unreachable(self):
        def unreachable(url):
            raise OSError("network down")

        message = mismatch_message("1.2.3", "1.2.6", unreachable)
        self.assertIn(brom_drake_check.RELEASES_PAGE, message)
        self.assertIn(self.BOTH, message)


class TestMain(unittest.TestCase):
    def run_main(self, installed_before: str) -> tuple[dict[str, str], str]:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with (
                mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}),
                mock.patch.object(brom_drake_check, "fetch_releases", lambda url: RELEASES),
                mock.patch("builtins.print") as printed,
            ):
                self.assertEqual(main(["--installed-before", installed_before]), 0)
            lines = output.read_text().splitlines()
        outputs = dict(line.split("=", 1) for line in lines)
        return outputs, " ".join(str(call.args[0]) for call in printed.call_args_list)

    def test_writes_the_running_version_and_no_notice_when_they_match(self):
        running = version("brom_drake")
        outputs, printed = self.run_main(running)
        self.assertEqual(outputs, {"brom-drake-version": running, "brom-drake-notice": ""})
        self.assertEqual(printed, "")

    def test_warns_and_writes_the_notice_on_a_mismatch(self):
        outputs, printed = self.run_main("1.2.3")
        self.assertIn("Your workflow installed brom_drake 1.2.3", outputs["brom-drake-notice"])
        self.assertTrue(printed.startswith("::warning title=brom_drake version::"))

    def test_the_summary_shows_the_notice_first(self):
        summary = build_summary("no-such-directory", brom_drake_notice="Saphira replaced it.")
        self.assertIn("#### brom_drake version\n\n- Saphira replaced it.", summary)
        self.assertNotIn("brom_drake version", build_summary("no-such-directory"))


if __name__ == "__main__":
    unittest.main()
