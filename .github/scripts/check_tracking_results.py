"""Check how the arm behaved in a CornerTracking1 run, from its result files.

    python .github/scripts/check_tracking_results.py RESULTS_DIRECTORY

saphira-run passes a case whose script exits normally, however badly the arm tracked. This check
fails when a case for src/examples/tracking1 is missing, did not pass, or ran but tracked in a way
that brom_drake's default tracker does not. It needs only the standard library.
"""

import json
import sys
from pathlib import Path

BASELINE = "production-CornerTracking1"
RELATED = "production-CircleCalibration1"
CASTS = ("position_command", "shaped_position_command")

PEAK_CONTOUR = "Corner: Peak Contour Error"
OVERSHOOT = "Corner: Corner Overshoot"
RESIDUAL = "Corner: Residual Motion"
FINAL = "Corner: Final Position Error"
COLLISION = "Execution: Time in Collision"

# The default tracker strays 7.1 mm from the path (brom_drake 1.3.7, Drake 1.60). Without joint
# friction, which Drake before 1.60 does not simulate, it is 0.07 mm.
CONTOUR_RANGE = (1e-3, 15e-3)
# How far an arm that started off the path may end from where the baseline did, and how much more
# it may overshoot the corners. It ends within a micrometer when it recovers.
RECOVERY_TOLERANCE = 1e-3
MAX_RESIDUAL_MOTION = 1e-3


def is_start_offset(result: dict) -> bool:
    return bool((result.get("scenario") or {}).get("start_offset"))


def cast_name(result: dict) -> str:
    return str((result.get("comparison_metadata") or {}).get("actor-name", ""))


def find_problems(results: list[dict]) -> list[str]:
    """What is wrong with a run's results; empty when the arm behaved."""
    problems = []
    by_name = {result.get("cast_production_name"): result for result in results}

    for result in results:
        if result.get("status") != "passed":
            problems.append(
                f"{result.get('cast_production_name')} was {result.get('status')!r}, not 'passed'."
            )

    for name in (BASELINE, RELATED):
        if name not in by_name:
            problems.append(f"{name} did not run.")
    casts = {cast_name(result) for result in results}
    problems += [f"No case cast {name}." for name in CASTS if name not in casts]
    offsets = [result for result in results if is_start_offset(result)]
    if not offsets:
        problems.append(
            "No case started the arm away from the path: is wrench-backend's "
            "seeds/saphira/tracking.json loaded?"
        )

    def metric(result: dict, name: str) -> float | None:
        value = (result.get("metrics") or {}).get(name)
        if value is None:
            problems.append(f"{result.get('cast_production_name')} did not report {name}.")
        return value

    for result in results:
        if result.get("status") != "passed":
            continue
        collision = metric(result, COLLISION)
        if collision:
            problems.append(f"{result['cast_production_name']} was in collision for {collision:g} s.")

    baseline = by_name.get(BASELINE)
    if baseline is None or baseline.get("status") != "passed":
        return problems

    contour = metric(baseline, PEAK_CONTOUR)
    low, high = CONTOUR_RANGE
    if contour is not None and not low <= contour <= high:
        problems.append(
            f"The baseline's {PEAK_CONTOUR} was {contour * 1e3:.3g} mm, not {low * 1e3:g} to "
            f"{high * 1e3:g} mm. Far below, joint friction is not simulated."
        )

    for result in offsets:
        if result.get("status") != "passed":
            continue
        name = result["cast_production_name"]
        for key in (FINAL, OVERSHOOT):
            value, reference = metric(result, key), metric(baseline, key)
            if None not in (value, reference) and value - reference > RECOVERY_TOLERANCE:
                problems.append(
                    f"{name} did not recover: its {key} was {value * 1e3:.3g} mm, against the "
                    f"baseline's {reference * 1e3:.3g} mm."
                )
        residual = metric(result, RESIDUAL)
        if residual is not None and residual > MAX_RESIDUAL_MOTION:
            problems.append(f"{name} was still moving {residual * 1e3:.3g} mm at the end.")
    return problems


def main(directory: str) -> int:
    results = [json.loads(path.read_text()) for path in sorted(Path(directory).rglob("*.json"))]
    problems = find_problems(results)
    for problem in problems:
        print(f"::error title=Tracking behavior::{problem}")
    if not problems:
        print(f"The arm behaved as expected in all {len(results)} cases.")
    return 1 if problems else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1]))
