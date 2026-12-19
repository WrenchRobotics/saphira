"""Path lengths shared by the motion evaluators: in joint space, and of a frame in Cartesian space.

The kinematic motion-planning evaluator measures the configurations the arm went through; the
planned-motion evaluator measures the paths a production planned. Both report "Joint Space Length
of Plan" and "Cartesian Space Length of Plan" with these functions, so the numbers compare across
productions.
"""

from __future__ import annotations

from typing import Callable

import numpy as np

# densify() follows each straight joint-space segment in steps of at most this (rad).
DEFAULT_STEP = 0.02


def joint_space_length(configurations: np.ndarray) -> float:
    """The summed distance (rad) between consecutive configurations, one per row."""
    configurations = np.asarray(configurations, dtype=float)
    if len(configurations) < 2:
        return 0.0
    return float(np.sum(np.linalg.norm(np.diff(configurations, axis=0), axis=1)))


def cartesian_space_length(
    configurations: np.ndarray, position_of: Callable[[np.ndarray], np.ndarray]
) -> float:
    """The summed distance (m) a frame travels between consecutive configurations, one per row;
    ``position_of`` gives the frame's position in the world for a configuration."""
    configurations = np.asarray(configurations, dtype=float)
    if len(configurations) < 2:
        return 0.0
    positions = np.array([np.asarray(position_of(q), dtype=float).reshape(-1) for q in configurations])
    return float(np.sum(np.linalg.norm(np.diff(positions, axis=0), axis=1)))


def densify(path: np.ndarray, step: float = DEFAULT_STEP) -> np.ndarray:
    """A path of waypoints (one per row) with points added along each straight joint-space
    segment, so a frame's Cartesian path between waypoints is followed, not cut short."""
    path = np.asarray(path, dtype=float)
    if len(path) < 2:
        return path
    samples = [path[0]]
    for start, end in zip(path[:-1], path[1:]):
        count = max(1, int(np.ceil(np.max(np.abs(end - start)) / step)))
        for fraction in np.linspace(0.0, 1.0, count + 1)[1:]:
            samples.append(start + fraction * (end - start))
    return np.asarray(samples)
