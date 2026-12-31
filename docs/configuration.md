# Configuring `saphira-run`

The `saphira-run` action is the single entry point to Saphira. It detects the production in your script, builds the cases to run, runs them, and reports the results. The [README](../README.md) has the workflow to start from. This page covers everything else it accepts and returns.

## Inputs

| Input | Default | What it does |
|---|---|---|
| `path-to-example-run` | required | The production script, or a directory to search. In a directory, the first `.py` file that imports from `brom_drake.productions` is used. |
| `api-key` | none | Wrench API key, e.g. `${{ secrets.WRENCH_SAPHIRA_API_KEY }}`. Without it, only local cases run and the workflow posts its own PR comment. |
| `api-url` | `https://api.wrenchrobotics.com` | The Wrench API to use for fanout and reports. See [Environments](#environments). |
| `vary` | empty | What to vary besides the baseline: `productions`, `casts` and `start-state`, or start-state narrowed to `start-state.robot`, `start-state.object` or `start-state.environment`. See [What to vary](#what-to-vary). |
| `fanout-source` | `remote-with-fallback` | Where cases come from. See [Fanout source](#fanout-source). |
| `report-mode` | `auto` | How results are posted: `auto`, `app`, or `none`. See [Results and reports](results.md#how-results-are-posted). |
| `name` | empty | Names these results. Needed when a workflow runs `saphira-run` more than once. See [Running more than once](#running-saphira-run-more-than-once). |
| `run-timeout-seconds` | `900` | How long a case may run before it is stopped and reported as timed out. |
| `max-concurrency` | empty | How many cases run at the same time. |
| `python-version` | `3.14` | Must be `3.14`, the only version that both brom_drake 1.x and Drake support. |
| `github-token` | `${{ github.token }}` | Used only for the workflow's own PR comment, when the app does not post. |

## Outputs

| Output | What it contains |
|---|---|
| `report-status` | `posted`, `fallback`, `skipped`, or `failed`. |
| `report-url` | The run's report page on the Wrench website or, where the API does not link one, the app's PR comment or Check. |
| `result-count` | How many cases ran. |
| `failed-count` | Cases that failed, including cast errors. The action fails when this is not zero. |
| `timed-out-count` | Cases that timed out. They are reported but do not fail the run. |
| `cast-failed-count` | Cast cases (an alternative Saphira swapped in) that failed in simulation, or refused your script's settings. They are reported but do not fail the run. |
| `cast-error-count` | Cast cases that could not be set up. They fail the run, and are counted in `failed-count` too. |
| `detected-parent` | The production family Saphira detected. |
| `fanout-source` | The fanout source that was used. |
| `remote-status` | Whether remote fanout was available. |
| `remote-case-count` | How many of the cases that ran came from the Wrench API. |
| `exhausted-kinds` | Comma-separated fanout kinds the Wrench API left out because your plan's monthly limit for them is used up, such as `casts`. Empty when every kind was served. Each one also gets a warning annotation and a "Plan limits" note in the job summary. |
| `fanout-request-id` | The Wrench API's ID for the fanout request. Empty without remote fanout. |
| `oidc-status` | `sent`, `unavailable` (no `id-token: write` permission), `failed`, or `not-requested` (no remote request was made). |
| `results-directory` | Where the result JSON files are, for later steps that read them. |
| `restaged-directory` | Where the restaged production files are. |

## What to vary

Every run includes the baseline: your production as written. `vary` adds more cases:

- `productions` runs related productions (other scenes) with your current cast. No case runs your script in a production that is not related to yours, since its cast may not fit: Saphira skips such a case from the Wrench API with a warning. The related production gets your script's settings, with two exceptions, which the job summary lists under "Settings that did not carry over":
  - A setting that it does not have, such as a circle's radius, is left out.
  - It uses your script's arm if it supports it, and otherwise its own default arm. A CircleCalibration1 script with the WidowX AI runs CornerTracking1 with the UFACTORY 850, for example. Joint positions chosen for another arm are left out, and so is the start configuration when the two follow different paths.

  Saphira reads the settings from your script without running it. It can't read settings passed with `*args` or `**settings` (unless the dict is written out in the call), or an arm that your script computes, so these reach the related production unchecked, and the job summary says so. If the related production then refuses them, or your script uses something that only its own production has, such as `production.circle`, the case fails. Use `vary: casts` to leave the related productions out.
- `casts` runs your production with each alternative actor, such as a different motion planner. A planner that several `easy_cast_and_build()` calls share, such as one in each branch of an `if`, is one actor and is swapped in all of them. For a production with roles, such as CircleCalibration1 or CornellTech2, it also swaps the performer you give for a role (for example `tracker=`) with each performer Saphira lists for that role in that production, such as ARMOUR's tracker (see [Trackers Saphira can cast](SupportedProductions.md#trackers-saphira-can-cast)). Saphira knows which `easy_cast_and_build()` arguments are roles because the brom_drake production declares them in `role_parameters` (CornellTech2 declares `planner` and `tracker`); an argument that is not declared gets no role swaps. A performer that comes in its own package is installed only when one of the run's cases needs it, in an [isolated environment](security.md#performer-environments) that your baseline does not use. After the cases that swap one cast call each, `casts` adds cases that swap several at once, such as both ARMOUR's planner and ARMOUR's tracker in CornellTech2: pairs first, then larger groups, at most 4 swaps in a case and 8 such cases per run. Saphira leaves out a combination that cannot run in one script: performers from different packages (a case runs in one environment), or two performers stored in the same variable.
- `start-state` runs your production from other initial states of the robot and scene, such as a different starting configuration, a moved shelf or a taller table. Only the Wrench API provides these cases; see [Start-state cases](#start-state-cases).

```yaml
          vary: productions,casts
```

`vary` applies to local cases and to the cases requested from the Wrench API. When it is empty, local cases include `productions`, and the API returns every kind your key allows. Requesting a kind your key does not allow fails the run, and the error names the missing scope.

### Choosing what the start state changes

`start-state` asks for every start-state case. To ask only for cases that change one part of the scene, name it instead:

- `start-state.robot`: the arm, its base (pedestal), its start and goal, and the gripper command.
- `start-state.object`: the object the robot handles, and where it starts.
- `start-state.environment`: everything else, such as tables, shelves and placement regions.

Simulation settings such as the time step are not part of the start state; see [Simulation settings](#simulation-settings).

```yaml
          vary: productions,start-state.object
```

A case is chosen only if everything it changes is chosen, so `start-state.object` leaves out a case that moves both the object and the robot, and `start-state.object,start-state.robot` includes it. Plain `start-state` includes every case, whatever else is listed. The subjects come from the production's brom_drake `Scenario` (brom_drake 1.2.8 and later), which tags each parameter; an untagged parameter counts as `environment`, and a parameter left at its default counts as unchanged. A narrowed request counts against your plan's start-state limit the same as a full one.

`vary` was called `kinds`, and `start-state` was called `conditions`. Both old names still work but are deprecated: a run that uses them gets a warning annotation, and they will be removed in a future release. Set `vary` or `kinds`, not both.

## Start-state cases

A start-state case runs the same production and cast with different values for some of the production's initial conditions. The production declares which conditions may change in its brom_drake `Scenario` (brom_drake 1.1.0 and later), with each parameter's type, units and allowed range. Brom's own productions (ChemLab1, ChemLab2, ChemLab3, ShelfPlanning1, CornellTech1 and GraspSelection1) already declare one; the brom_drake documentation's Scenarios page shows how to declare one for a new production. Each parameter must be a keyword argument of the production's constructor.

### Simulation settings

Some Scenario parameters are simulation settings, such as `time_step`, with the subject `simulation` (brom_drake 1.3.4 and later). They are not part of the start state: no `vary` value varies them, and a start-state case that sets one is skipped with a warning. Instead, every case runs with settings Saphira works out for it:

- The production suggests settings for the robot it simulates. brom_drake knows only its own performers: CornellTech2 suggests 1 ms on the Kinova Gen3, CircleCalibration1 1 ms on the WidowX AI, and CornerTracking1 1 ms on the UFACTORY 850.
- A curated performer from another package states the largest time step it keeps its guarantees at, per production, in Saphira's curated list. A cast that swaps it in runs at no more than that. ARMOUR's tracker needs 0.25 ms on CornellTech2 (the Gen3), and allows 1 ms on CircleCalibration1. Its limit on CornerTracking1 has not been measured.

A setting your script passes to the production's constructor (`CornellTech2(time_step=5e-4)`) is kept for every case. The job summary lists the settings each case ran with and why, and each result file records them under `simulation_settings`.

A case carries its values in `scenario-json`, a JSON object from parameter name to value:

```json
{"shelf_pose": {"xyz": [0.05, 1.05, 0.65], "rpy": [0.0, 0.0, 1.5708]}, "table_height": 0.2}
```

Values are numbers, lists of numbers, poses (`xyz` with either `rpy` or a scalar-first `wxyz` quaternion), choice IDs, or `null` for the production's default. A choice ID picks one entry from a list the production declares, such as an object to grasp (see [Grasped objects](#grasped-objects)). It is lowercase letters, digits and underscores, at most 64 characters, and never a path or URL. Before a case runs, Saphira checks its values with the production's `Scenario`: a case with an unknown parameter, a value of the wrong type, one outside its range, or a choice ID the production does not declare is skipped with a warning in the job summary. The restaged production then receives the values as constructor arguments:

```python
production = ShelfPlanning1(
    meshcat_port_number=meshcat_port_number,
    **ShelfPlanning1.Scenario.constructor_kwargs({"shelf_pose": {...}}),
)
```

Arguments your script passes for the same parameters are removed from the call, and so are arguments the scenario rules out: setting `start_pose` removes `start_configuration`. The values are recorded in the case's result JSON (`scenario`) and restaging manifest.

### Grasped objects

`GraspSelection1` (brom_drake 1.2.0 and later) tests a grasp selection algorithm on one object. Its `Scenario` has two parameters:

- `path_to_object`: a choice ID from its object catalog. brom_drake replaces the ID with the object's `package://drake_models/ycb/...` URL when the restaged file runs.
- `grasp_gripper_command`: a list of one number from 0 (open) to 1 (closed).

| Choice ID | Object |
| --- | --- |
| `ycb_005_tomato_soup_can` | YCB tomato soup can |
| `ycb_009_gelatin_box` | YCB gelatin box |
| `ycb_010_potted_meat_can` | YCB potted meat can |

The catalog lists the YCB objects that Drake ships and GraspSelection1's Robotiq 2F-85 gripper can grasp. A case such as `{"path_to_object": "ycb_009_gelatin_box"}` runs your algorithm on the gelatin box instead of your script's object. Every GraspSelection1 case also reports `Grasp Success`, whether the object was still held at the end of the run (see [Saphira's built-in metrics](custom-metrics.md#saphiras-built-in-metrics)).

Your own script may use any model file or `package://` URL for `path_to_object`, for example `package://drake_models/ycb/010_potted_meat_can.sdf`. The first run that uses a `drake_models` URL downloads Drake's models archive from github.com, so the runner needs network access. `saphira-run` caches the download (`~/.cache/drake/package_map`) for later runs with the same Drake version. See [src/examples/grasping2](../src/examples/grasping2) for a complete script.

### Pick and place

`WarehouseLogistics1` (brom_drake 1.2.6 and later) moves an object from a tote to a region on a shelf rack: your grasp selection algorithm picks the grasp, and your planner plans each move (to the grasp, the carry, and to the shelf). Its `Scenario` sets the cell, including:

- `arm`: `ur10e`, `kinova_gen3_7dof` or `kinova_gen3_6dof`, all on the same pedestal, so the rest of the cell keeps its coordinates.
- `path_to_object`: `ycb_004_sugar_box`, `ycb_005_tomato_soup_can`, `ycb_009_gelatin_box` or `ycb_010_potted_meat_can`, and `X_WorldObject`, its pose in the tote.
- `placement_center`, `placement_size`, `placement_faces` (`all` or `tote_face`) and `placement_yaw_range`: where and how the object may come to rest.
- `pedestal_position`, `pedestal_yaw`, `start_configuration` or `start_pose`, and `grasp_gripper_command`.

brom_drake checks these values against each other as well as one by one, for example a `start_configuration` against the chosen arm's joints, or the tote and the region against its reach, and Saphira skips a case its production refuses. A case such as `{"arm": "kinova_gen3_7dof"}` runs your algorithms on a Kinova arm instead of your script's. brom_drake has tested the task with a top-down grasp of the sugar box, so a case with another object tests your grasp selection as much as your planner. Every WarehouseLogistics1 case also reports `Placement Success`, `Grasp Success`, how far the object slipped in the gripper during the carry, and metrics of the planned motions (see [Saphira's built-in metrics](custom-metrics.md#saphiras-built-in-metrics)).

WarehouseLogistics1 plans every move before the simulation starts. A case your planner finds hard can keep it searching until the job's `run-timeout-seconds`, so give your planner an iteration or time limit. Like GraspSelection1, it uses Drake's YCB models, which the first run downloads from github.com.

## Fanout source

`fanout-source` decides where cases come from:

- `remote-with-fallback` (default) asks the Wrench API for cases. It uses local cases instead when no API key is set (as on pull requests from forks, where secrets are withheld), when the service is unreachable, or when it returns a retryable server error. It still fails for invalid responses and authorization errors.
- `remote` fails if the service cannot provide cases.
- `local` never contacts the service.

Remote cases are deduplicated against local cases by `case-id` and by what they run (production, actor and scenario values), and each result JSON records which source its case came from.

## Running `saphira-run` more than once

When a workflow runs `saphira-run` more than once, for example in a matrix, give each run its own `name`, such as `name: ${{ matrix.name }}`. The name is used for the run's Check, its PR comment section, and its artifact. With `name: Motion Planning`, the heading is `Saphira Results (Motion Planning)` and the artifact is `saphira-results-motion-planning`. Without a name, they are `Saphira Results` and `saphira-results`.

## Environments

`api-url` chooses the Wrench environment, and so which app posts the results:

- `https://api.wrenchrobotics.com` posts as Wrench Saphira.
- `https://api-staging.wrenchrobotics.com` posts as Wrench Saphira [Staging].

Each environment needs an API key from its own website.

## Pinning a version

The examples use `saphira-run@v0`, which moves to each new `v0.x.y` release, so you get fixes and new features without changes that break your workflow. To control exactly when your CI picks up changes, pin a release tag such as `@v0.1.0`, or a commit SHA. [RELEASING.md](../RELEASING.md) explains how the tags are managed.

## Debugging

Two environment variables help when debugging. Set them in the workflow's or step's `env`:

- `SAPHIRA_PROGRESS`: `auto` (default), `bar`, `lines`, or `none`.
- `SAPHIRA_FANOUT_TIMEOUT_SECONDS`: the timeout of the request to the Wrench API, `10` by default.

In `auto` mode, GitHub Actions uses line progress and reports when each case starts, then every 60 seconds while it is still running. Set `SAPHIRA_PROGRESS` to `none` to suppress these messages.
