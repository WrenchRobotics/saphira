# Supported productions

Saphira runs scripts that build and simulate these brom_drake productions:

| Category | Production | Related production |
|---|---|---|
| Kinematic motion planning | `ChemLab1` | `ShelfPlanning1` |
| Kinematic motion planning | `ShelfPlanning1` | `ChemLab1` |
| Offline dynamic motion planning | `ChemLab2` | `CornellTech1` |
| Offline dynamic motion planning | `CornellTech1` | `ChemLab2` |
| Grasping | `GraspSelection1` | None |
| Pick and place | `WarehouseLogistics1` | None |
| Trajectory tracking around a circle, on the Trossen WidowX AI by default | `CircleCalibration1` | `CornerTracking1` |
| Trajectory tracking around corners, on the UFACTORY 850 | `CornerTracking1` | `CircleCalibration1` |
| Online motion planning with a tracker | `CornellTech2` | None |

Related productions have the same parent class in brom_drake and are marked stable in its catalog. They can be swapped into a script for production fanout. Productions without
related entries can still run other applicable cases, such as cast and start-state variations.

## Trackers Saphira can cast

For a production with a `JointTrajectoryTracker` role, the casts are the trackers in Saphira's curated list that run in it:

| Tracker | What it does | Productions |
|---|---|---|
| `inverse_dynamics` | brom_drake's default: joint torques from inverse dynamics with feedback | All |
| `armour` | ARMOUR's robust tracking controller | All except `CornerTracking1`. On the UFACTORY 850, also in `CircleCalibration1`, the arm does not move, because ARMOUR's model of it has no joint friction |
| `position_command` | Sends the desired joint positions to a simulated joint servo | `CornerTracking1` |
| `shaped_position_command` | The same servo, with commands that make up for its lag and friction | `CornerTracking1` |

The UFACTORY 850's joints have dry friction, which leaves millimeters of error unless the tracker makes up for it. `CornerTracking1` scales it with `friction_scale`; `CircleCalibration1` on this arm always has all of it. `CornerTracking1`'s `servo_position_gain`, `servo_damping` and `servo_hold_time` only change runs whose tracker has a servo. A start-state case that varies one of these without effect passes with the baseline's metrics, which says nothing about your tracker.

## Starter scripts

brom_drake ships a starter script for each supported production. To see the catalog for your
installed Saphira version, including each starter's text and related productions, run:

```sh
python -m saphirapy.catalog
```

The output is JSON; supported productions appear under `productions`. For working Saphira
examples, see [`chem.py`](../src/examples/motion_planning1/chem.py) for motion planning and
[`corner_tracking.py`](../src/examples/tracking1/corner_tracking.py) for trajectory tracking.
