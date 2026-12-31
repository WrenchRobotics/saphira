"""
Tell the user when saphira-run replaced the brom_drake their workflow installed.

Each Saphira release pins one brom_drake version, and saphira-run installs it, replacing any other
version the workflow installed first. A script written against that other version may behave
differently under Saphira, so the run says so, and names the Saphira release that pins the user's
version when there is one. Saphira never switches releases by itself.

    saphira-check-brom-drake --installed-before 1.2.3

The release workflow writes "Pins brom_drake X.Y.Z and Drake X.Y.Z." into each release's notes,
which is how a release's pin is found here without downloading anything else.
"""

import argparse
import json
import os
import re
import sys
import urllib.request
from importlib.metadata import PackageNotFoundError, version
from typing import Callable

RELEASES_URL = "https://api.github.com/repos/WrenchRobotics/saphira/releases?per_page=100"
RELEASES_PAGE = "https://github.com/WrenchRobotics/saphira/releases"
PIN_PATTERN = re.compile(r"Pins brom_drake ([0-9][0-9A-Za-z.+-]*[0-9A-Za-z])")

Fetch = Callable[[str], list[dict]]


def release_pin(notes: str | None) -> str | None:
    """The brom_drake version a release's notes say it pins, or None."""
    match = PIN_PATTERN.search(notes or "")
    return match.group(1) if match else None


def find_release_pinning(brom_drake_version: str, releases: list[dict]) -> str | None:
    """The newest published, non-pre-release Saphira release that pins this brom_drake version."""
    for release in releases:  # GitHub lists the newest first
        if release.get("draft") or release.get("prerelease"):
            continue
        if release_pin(release.get("body")) == brom_drake_version:
            return release.get("tag_name")
    return None


def fetch_releases(url: str = RELEASES_URL) -> list[dict]:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.load(response)
    return payload if isinstance(payload, list) else []


def mismatch_message(
    installed_before: str, running: str, fetch: Fetch = fetch_releases
) -> str | None:
    """
    The message for a run whose workflow installed another brom_drake than Saphira runs, or None
    when there is nothing to say: the versions match, or the workflow installed none.
    """
    if not installed_before or installed_before == running:
        return None

    message = (
        f"Your workflow installed brom_drake {installed_before}, but this Saphira release runs "
        f"brom_drake {running}, so Saphira replaced it for this run."
    )
    # brom_drake accepts older Drakes too, which can give other results
    both = f"brom_drake=={running} and drake=={version('drake')}"
    try:
        tag = find_release_pinning(installed_before, fetch(RELEASES_URL))
    except Exception:
        return (
            f"{message} To keep your version, use the Saphira release that pins it "
            f"({RELEASES_PAGE}); to match Saphira locally, install {both}."
        )
    if tag:
        return (
            f"{message} Saphira {tag} pins brom_drake {installed_before}: use "
            f"saphira-run@{tag} to keep it, or install {both} locally to match "
            "this release."
        )
    return (
        f"{message} No Saphira release pins brom_drake {installed_before}; install "
        f"{both} locally to match Saphira."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "--installed-before",
        default="",
        help="The brom_drake version installed before saphirapy, empty if none.",
    )
    args = parser.parse_args(argv)

    try:
        running = version("brom_drake")
    except PackageNotFoundError:
        print("::error::brom_drake is not installed after installing saphirapy.", flush=True)
        return 1

    message = mismatch_message(args.installed_before.strip(), running)
    if message:
        print(f"::warning title=brom_drake version::{message}", flush=True)

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a") as output:
            output.write(f"brom-drake-version={running}\n")
            output.write(f"brom-drake-notice={message or ''}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
