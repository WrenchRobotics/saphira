# Suggested Use

This example uses `CornerTracking1` to test a joint trajectory tracker. A UFACTORY 850 moves its
wrist once around a 30 x 20 cm rounded rectangle at 0.25 m/s, then holds still for a second. The
script uses brom_drake's `PositionCommandTracker`, which sends the path to the arm's simulated servo
as joint positions. To test your own tracker, replace it with any performer of the
`JointTrajectoryTracker` role.

With `vary: productions,casts,start-state.robot`, Saphira also runs the script:

- in `CircleCalibration1`, on the same arm;
- with the trackers it can cast here: `inverse_dynamics`, `shaped_position_command` and
  `position_command`. The last repeats the baseline, since the script already uses that tracker;
- in the Wrench API's cases: at other speeds, under a heavier load with more friction and tighter
  corners, and with the arm starting away from the path.

Each case reports `CornerTracking1`'s metrics, or `CircleCalibration1`'s. When the arm starts away
from the path, the peak errors mostly measure that offset. `Corner: Final Position Error` and
`Corner: Corner Overshoot` say more about how the tracker recovered.
