"""
corner_tracking.py
Description:

    This script uses the CornerTracking1 production to test a joint trajectory tracker: a
    UFACTORY 850 moves its wrist around a rounded rectangle at 0.25 m/s, then holds still.
    The simulated joints have dry friction that the tracker does not compensate for.
"""

from pydrake.all import Simulator

from brom_drake.all import (
    CORNER_TRACKING1_METRICS,
    CornerTracking1,
    InverseDynamicsTracker,
)

# How Saphira compares each metric that saphira_metrics returns
SAPHIRA_METRICS = CORNER_TRACKING1_METRICS


def saphira_metrics(production: CornerTracking1) -> dict:
    return production.metrics()


def main(meshcat_port_number: int = 7001):
    # Setup
    if meshcat_port_number < 0:
        meshcat_port_number = None  # Use None for CI

    # Create the production
    production = CornerTracking1(
        meshcat_port_number=meshcat_port_number,  # Use None for CI
    )

    # Create the tracker to test. Any performer of the JointTrajectoryTracker role works here;
    # the plant it gets is the arm's nominal model.
    tracker = InverseDynamicsTracker(production.station.controller_plant)
    diagram, diagram_context = production.easy_cast_and_build(
        tracker,
        with_watcher=True,
    )

    # Follow the path, then hold still
    simulator = Simulator(diagram, diagram_context)
    simulator.Initialize()
    simulator.AdvanceTo(production.simulation_duration)

    for name, value in production.metrics().items():
        print(f"{name}: {value:.6g}")


if __name__ == "__main__":
    main()
