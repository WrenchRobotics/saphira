# Suggested Use

This example uses `GraspSelection1` to test a simple top-down grasp selection algorithm on a YCB
object that Drake ships (the potted meat can), named with a Drake `package://` URL.

The first run downloads Drake's models archive from github.com, so it needs network access. Later
runs use the copy cached in `~/.cache/drake/package_map`.

With the `conditions` kind, Saphira can run the same script against the other objects in
`GraspSelection1`'s catalog, without editing it:

| Choice ID | Object |
| --- | --- |
| `ycb_005_tomato_soup_can` | Tomato soup can |
| `ycb_009_gelatin_box` | Gelatin box |
| `ycb_010_potted_meat_can` | Potted meat can |

The grasp selection algorithm is a plain function, `top_down_grasp`, that only reads the object's
collision shapes, so it works for every object in the catalog. It places the gripper's finger pads,
not its wrist, using the grasp point brom_drake's `GRIPPER_FINGER_PADS` table gives for the 2F-85.

Each case reports Saphira's built-in `Grasp Success` metric (1 when the object is still held at
the end of the run), with `Final Object Speed` and `Final Object Distance From Gripper`.
