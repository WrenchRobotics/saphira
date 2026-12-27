# Saphira

Saphira tests your robotics algorithm in situations you did not write tests for. On every pull request it runs your [brom_drake](https://github.com/kwesiRutledge/brom_drake-py) production as written, then runs the same algorithm in related scenes and with alternative algorithms, and reports what changed compared with your main branch.

Results appear as a GitHub Check and a pull request comment, with a link to a full report on the Wrench website.

## Before you start

You need:

- A GitHub repository where you can add workflows and Actions secrets.
- A Python script in that repository that builds and simulates a brom_drake production. Saphira currently supports `ChemLab1` and `ShelfPlanning1` (kinematic motion planning), `ChemLab2` and `CornellTech1` (offline dynamic motion planning), `GraspSelection1` (grasping), `WarehouseLogistics1` (pick and place), `CircleCalibration1` (trajectory tracking on the Trossen WidowX AI), and `CornellTech2` (online motion planning with a tracker). [`src/examples/motion_planning1/chem.py`](src/examples/motion_planning1/chem.py) is a working example, and brom_drake ships a starter script for each of these productions. `python -m saphirapy.catalog` lists them, with each starter's text.
- A script that works on Python 3.14 with brom_drake 1.3.3. Saphira installs both for you when it runs: each Saphira release runs one exact brom_drake version, so install the same one locally (`pip install brom_drake==1.3.3`). If your workflow installs a different version, the run warns you and names the Saphira release that pins yours.

Saphira is in alpha and free to start. Every account begins on the free plan, which allows 30 fanout calls a month for each kind of corner case (productions, casts and start-state). When a kind's limit is used up, your runs still pass or fail on their own results, and Saphira says which kind was left out and when the limit resets.

## Set up Saphira

The [Wrench dashboard](https://www.wrenchrobotics.com/dashboard) walks you through the same steps and tracks your progress through them.

### 1. Sign up

[Create a Wrench account](https://www.wrenchrobotics.com/signup) with **Continue with GitHub**, or with your email address and the link we send you. Then select **Enable Saphira** on your [dashboard](https://www.wrenchrobotics.com/dashboard). Next time, [sign in](https://www.wrenchrobotics.com/login) the same way.

### 2. Install the Saphira GitHub App

On [Dashboard → GitHub](https://www.wrenchrobotics.com/dashboard/github), install the Wrench Saphira app and choose the repositories that will run Saphira. The app posts each run's results to GitHub. It asks for read access to Actions and contents, and write access to Checks and pull requests.

### 3. Set up a repository

From the dashboard, open the setup page for your repository. It gives you a ready-made workflow with your settings filled in. To do the same by hand:

1. Create an API key for the repository on [Dashboard → API keys](https://www.wrenchrobotics.com/dashboard/keys). Copy it right away: it is not shown again.
2. In your repository, go to **Settings → Secrets and variables → Actions** and add the key as a secret named `WRENCH_SAPHIRA_API_KEY`.
3. Add this workflow as `.github/workflows/saphira.yml`, and change `path-to-example-run` to your production script:

```yaml
name: Saphira

on:
  pull_request:
  push:
    branches: [main]  # pull requests are compared with main's latest results
  workflow_dispatch:

permissions:
  contents: read
  id-token: write       # lets saphira-run prove which repository and run it reports from
  pull-requests: write  # only for the fallback PR comment when the app cannot post

jobs:
  saphira:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      # Install the libraries your script imports, as you would locally. saphira-run uses
      # Python 3.14, so install them into 3.14. If they include brom_drake, saphira-run
      # replaces it with the version it supports.
      - uses: actions/setup-python@v5
        with:
          python-version: '3.14'
      - run: pip install -r requirements.txt

      - uses: WrenchRobotics/saphira/.github/actions/saphira-run@v0
        with:
          path-to-example-run: path/to/your_production.py
          api-key: ${{ secrets.WRENCH_SAPHIRA_API_KEY }}
```

If your default branch is not `main`, change it under `push`. `@v0` follows the newest Saphira release; to keep the same Saphira and brom_drake until you choose to upgrade, use an exact release such as `saphira-run@v0.3.0`.

If your script imports nothing beyond brom_drake and its dependencies, leave out the two install steps. Any pip command works (`pip install -e .`, for example), as long as it runs before saphira-run. saphira-run does not activate virtual environments, so a tool that makes its own (Poetry, uv) must install into the Python 3.14 that `setup-python` provides instead: `uv pip install --system`, or `poetry config virtualenvs.create false` before `poetry install`.

### 4. See your first report

1. Commit the workflow to your default branch. That run records the results that pull requests are compared with.
2. Open a pull request. When the run finishes, the Saphira GitHub App adds a **Saphira Results** Check and a comment to the pull request, each linking to the full report.

Every report is also listed on [Dashboard → Saphira reports](https://www.wrenchrobotics.com/dashboard/saphira/reports).

## If no report appears

Open the workflow run and read its job summary. When the app cannot post, Saphira posts its own pull request comment instead, and the summary says why:

| The summary says | What to do |
|---|---|
| No API key | Add the `WRENCH_SAPHIRA_API_KEY` secret (step 3). |
| No OIDC token | Add `id-token: write` to the workflow's `permissions`. |
| The key was refused | Check that the key is active and was created for this repository. Create a new one if needed. |
| The app is not installed | Install the app on this repository (step 2). The summary includes the install link. |
| The installation is not connected | Connect it on [Dashboard → GitHub](https://www.wrenchrobotics.com/dashboard/github), signed in to the account that owns the key. |

Pull requests from forks get no secrets or OIDC tokens. They run local cases only, and the results stay in the job summary.

A case that **fails** fails the run. Its error output is in the job log, under the case's progress line. A case that **times out** is reported but does not fail the run. See [Results and reports](docs/results.md) for details.

## Report your own metrics

Saphira compares a few metrics on its own. To compare your own as well, such as grasp success or peak joint torque, add a `saphira_metrics(production)` function to your production script that returns a dict of numbers. You don't install or import anything new. See [Custom metrics](docs/custom-metrics.md), and [`src/examples/custom_metrics1/chem_with_metrics.py`](src/examples/custom_metrics1/chem_with_metrics.py) for a working example.

## More documentation

- [Configuration](docs/configuration.md): every input and output of `saphira-run`, running it more than once in a workflow, and debugging settings.
- [Results and reports](docs/results.md): case outcomes, logs and artifacts, and how reports are posted.
- [Custom metrics](docs/custom-metrics.md): reporting and comparing your own metrics with `saphira_metrics`.
- [Security](docs/security.md): API keys tied to a repository, OIDC tokens, and what Saphira sends to the Wrench API.
- [`saphira-collate-comment` (deprecated)](docs/saphira-collate-comment.md).

## License

[MIT](LICENSE)
