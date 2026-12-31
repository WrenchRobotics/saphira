# Suggested Use

This example uses `CornerTracking1` to test a joint trajectory tracker. A UFACTORY 850 moves its
wrist once around a 30 x 20 cm rounded rectangle at 0.25 m/s, then holds still for a second. The
script uses brom_drake's `InverseDynamicsTracker`. To test your own tracker, replace it with any
performer of the `JointTrajectoryTracker` role.

With `vary: productions,casts,start-state.robot`, Saphira also runs the script:

- in `CircleCalibration1`, on the same arm;
- with the other trackers it can cast here, `position_command` and `shaped_position_command`;
- with the arm starting away from the path (`start_offset`). Only the Wrench API provides these
  cases.

Each case reports `CornerTracking1`'s metrics, or `CircleCalibration1`'s. When the arm starts away
from the path, the peak errors mostly measure that offset. `Corner: Final Position Error` and
`Corner: Corner Overshoot` say more about how the tracker recovered.
