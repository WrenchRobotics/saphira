"""
ycb_grasp_demo.py
Description:

    A GraspSelection1 script for Saphira's tests. It differs from src/examples/grasping2 in
    the ways a restager has to handle:

    - path_to_object and the gripper arguments are passed positionally, so a conditions case
      that replaces path_to_object must turn them into keywords first.
    - The grasp selection algorithm is a plain function, not a method, so Saphira finds no
      cast call to swap (it can still restage the production and its conditions).

    Its script is shorter than the default so each case runs in a few seconds of sim time.
"""

from typing import List

import numpy as np
from pydrake.all import Box, Cylinder, RigidTransform, RotationMatrix, Simulator, Sphere

# Internal imports
from brom_drake.all import GRIPPER_FINGER_PADS, GripperType, ObjectGeometry
from brom_drake.productions.all import (
    GraspSelection1,
    GraspSelection1Configuration,
    GraspSelection1Script,
)

# Distance from the Robotiq 2F-85's base frame to the center of its open finger pads (its grasp
# point), along the gripper's approach (z) axis. The fingers close along the gripper's y axis.
ROBOTIQ_2F_85_PAD_DEPTH = GRIPPER_FINGER_PADS[GripperType.Robotiq_2f_85].p_BaseGraspPoint_open[2]


def shape_corners(shape) -> np.ndarray:
    """The 8 corners of a shape's bounding box, in the shape's frame."""
    if isinstance(shape, Box):
        half = np.array([shape.width(), shape.depth(), shape.height()]) / 2.0
    elif isinstance(shape, Cylinder):
        half = np.array([shape.radius(), shape.radius(), shape.length() / 2.0])
    elif isinstance(shape, Sphere):
        half = np.full(3, shape.radius())
    else:
        raise TypeError(f"Unexpected shape {shape}")
    signs = np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)])
    return signs * half


def top_down_grasp(geometry: ObjectGeometry) -> List[RigidTransform]:
    """
    A simple grasp selection algorithm: come straight down from above and close
    across the narrower horizontal side of the object's bounding box.

    It only looks at the object's collision shapes, so it works for any object in
    GraspSelection1's catalog. (The YCB models' collision geometry is one Box or
    Cylinder plus 8 small Spheres at its corners; the bounding box covers them all.)
    """
    points = np.vstack(
        [
            c.X_ObjectShape.multiply(shape_corners(c.shape).T).T
            for c in geometry.collision_shapes
        ]
    )
    lo, hi = points.min(axis=0), points.max(axis=0)
    center = (lo + hi) / 2.0

    # Gripper z (approach) points down; the fingers close along gripper y.
    R_ObjectGripper = RotationMatrix.MakeXRotation(np.pi)
    if hi[0] - lo[0] <= hi[1] - lo[1]:
        # Close along the object's x axis instead.
        R_ObjectGripper = RotationMatrix.MakeZRotation(np.pi / 2.0) @ R_ObjectGripper

    # Put the pads low on the object, but clear of the floor.
    p_ObjectPads = np.array([center[0], center[1], max(center[2], lo[2] + 0.04)])
    approach = R_ObjectGripper.col(2)
    X_ObjectGrasp = RigidTransform(
        R_ObjectGripper, p_ObjectPads - ROBOTIQ_2F_85_PAD_DEPTH * approach
    )
    X_ObjectPreGrasp = RigidTransform(
        R_ObjectGripper, p_ObjectPads - (ROBOTIQ_2F_85_PAD_DEPTH + 0.1) * approach
    )
    return [X_ObjectPreGrasp, X_ObjectGrasp]


def main(meshcat_port_number: int = 7001):
    # Setup
    if meshcat_port_number < 0:
        meshcat_port_number = None  # Use None for CI

    config = GraspSelection1Configuration(
        script=GraspSelection1Script(
            settling_time_on_floor=1.0,
            gripper_approach_time=2.0,
            grasp_closing_time=1.0,
            post_grasp_settling_time=0.5,
            drop_time=1.0,
        ),
    )

    # Create the production (positional arguments on purpose; see the module docstring)
    production = GraspSelection1(
        "package://drake_models/ycb/009_gelatin_box.sdf",
        GripperType.Robotiq_2f_85,
        np.array([0.9]),
        meshcat_port_number=meshcat_port_number,
        config=config,
    )

    diagram, diagram_context = production.easy_cast_and_build(
        top_down_grasp,
        with_watcher=True,
    )

    simulator = Simulator(diagram, diagram_context)
    simulator.Initialize()
    simulator.AdvanceTo(production.config.script.total_time())


if __name__ == "__main__":
    main()
