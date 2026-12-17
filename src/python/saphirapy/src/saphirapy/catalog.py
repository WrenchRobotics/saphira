"""
Print the brom_drake productions Saphira supports as JSON.

    python -m saphirapy.catalog [--output saphira-productions.json]

Each supported entry is brom_drake's ProductionInfo.to_dict(), plus:

- related: the other productions fanout runs the script in (empty for GraspSelection1);
- starter_text: the starter script's text, from the installed brom_drake.

The catalog's other entries are listed under coming_to_saphira, without those two fields, so the
setup page can show what is on the way. A release attaches this output to itself as
saphira-productions.json, which the Wrench backend vendors without depending on Drake.
"""

import argparse
import json
import sys
from importlib.metadata import version
from pathlib import Path

from brom_drake.productions.catalog import CATALOG_SCHEMA_VERSION, list_productions

from saphirapy.productions.relationships import (
    ALL_SUPPORTED_PRODUCTIONS,
    related_production_names,
)

# Goes up when a top-level field is removed, renamed or changes meaning. Each entry's own fields
# follow brom_drake's CATALOG_SCHEMA_VERSION, which entry_schema_version repeats.
SAPHIRA_CATALOG_SCHEMA_VERSION = 1


def build_catalog() -> dict:
    supported: list[dict] = []
    coming: list[dict] = []
    for info in list_productions():
        entry = info.to_dict()
        if info.production_class in ALL_SUPPORTED_PRODUCTIONS:
            if not info.starter:
                raise ValueError(f"{info.name} is supported by Saphira but has no starter script.")
            entry["related"] = related_production_names(info.production_class)
            entry["starter_text"] = info.starter_text()
            supported.append(entry)
        else:
            coming.append(entry)

    return {
        "schema_version": SAPHIRA_CATALOG_SCHEMA_VERSION,
        "entry_schema_version": CATALOG_SCHEMA_VERSION,
        "brom_drake_version": version("brom_drake"),
        "productions": supported,
        "coming_to_saphira": coming,
    }


def missing_productions(previous: dict, current: dict) -> list[str]:
    """Productions an earlier catalog supported that this one does not, in the earlier order."""
    names = {entry["name"] for entry in current.get("productions", [])}
    return [
        entry["name"] for entry in previous.get("productions", []) if entry["name"] not in names
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print the brom_drake productions Saphira supports as JSON."
    )
    parser.add_argument(
        "--output", type=Path, help="Write the JSON to this file instead of standard output."
    )
    parser.add_argument(
        "--require-superset-of",
        type=Path,
        metavar="PREVIOUS_JSON",
        help=(
            "Fail if a production this earlier saphira-productions.json supports is missing, "
            "so a script that ran under an earlier release keeps running."
        ),
    )
    args = parser.parse_args(argv)

    catalog = build_catalog()
    if args.require_superset_of:
        previous = json.loads(args.require_superset_of.read_text())
        missing = missing_productions(previous, catalog)
        if missing:
            print(
                f"::error::Saphira no longer supports {', '.join(missing)}, which "
                f"{args.require_superset_of} supports.",
                flush=True,
            )
            return 1

    text = json.dumps(catalog, indent=2) + "\n"
    if args.output:
        args.output.write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
