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
| Trajectory tracking on the Trossen WidowX AI | `CircleCalibration1` | None |
| Trajectory tracking on the UFACTORY 850 | `CornerTracking1` | None |
| Online motion planning with a tracker | `CornellTech2` | None |

Related productions can be swapped into a script for production fanout. Productions without
related entries can still run other applicable cases, such as cast and start-state variations.

## Trackers Saphira can cast

For a production with a `JointTrajectoryTracker` role, the casts are the trackers in Saphira's curated list that run in it:

| Tracker | What it does | Productions |
|---|---|---|
| `inverse_dynamics` | brom_drake's default: joint torques from inverse dynamics with feedback | All |
| `armour` | ARMOUR's robust tracking controller | All |
| `position_command` | Sends the desired joint positions to a simulated joint servo | `CornerTracking1` |
| `shaped_position_command` | The same servo, with commands that make up for its lag and friction | `CornerTracking1` |

`CornerTracking1`'s dry joint friction needs Drake 1.60 or newer. Saphira runs an older Drake, so its `friction_scale` has no effect yet.

## Starter scripts

brom_drake ships a starter script for each supported production. To see the catalog for your
installed Saphira version, including each starter's text and related productions, run:

```sh
python -m saphirapy.catalog
```

The output is JSON; supported productions appear under `productions`. For a working Saphira
example, see [`chem.py`](../src/examples/motion_planning1/chem.py).
