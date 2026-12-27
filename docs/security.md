# Security

## Keys tied to a repository

A Wrench API key can be tied to one GitHub repository, so that a leaked key is useless anywhere else. The Wrench API accepts such a key only together with a GitHub Actions OIDC token proving that the request comes from a workflow in that repository. `saphira-run` requests one and sends it in the `Wrench-GitHub-OIDC` header whenever the workflow grants `id-token: write`, as in the README's example. Keys without a repository work with or without it, so keep the permission in every workflow: switching to a repository key then only means replacing the secret.

## OIDC tokens

The token's audience is the scheme and host of `api-url` (`https://api.wrenchrobotics.com` by default), so a token requested for one Wrench environment does not work in another. Pull requests from forks get neither secrets nor OIDC tokens, so they use local cases. If GitHub fails to provide a token, the run continues without it and the job summary says why. A key tied to a repository is then refused.

The `oidc-status` output reports what happened: `sent`, `unavailable` (no permission), `failed`, or `not-requested` (no remote request was made).

## Handling of secrets

Neither the OIDC token nor the API key is ever printed. The action passes the API key to `saphira-run-facade` and `saphira-submit` through the `WRENCH_API_KEY` environment variable, never on the command line. Both CLIs read it only from there.

## What Saphira sends to the Wrench API

To request cases, the facade sends the detected parent and production, the local case IDs, and the `GITHUB_REPOSITORY`, `GITHUB_SHA`, `GITHUB_RUN_ID`, and `GITHUB_RUN_ATTEMPT` values, so the service can choose relevant cases.

To post results, `saphira-submit` sends the detected parent and production, each case's status, exit code, duration and metrics, how each metric is compared (its direction, unit and tolerance, from your script's `SAPHIRA_METRICS`), and the ID and name of the run's uploaded artifact. It does not send your source code or the cases' logs.

## Remote cases are data, never code

A remote actor case only names a registered actor (`{"cast_call_index": 0, "actor": "bidirectional_rrt"}`), and Saphira expands it from the actor registry of the installed `saphira` version. A remote case that carries `import_statements`, `instantiation_code`, `variable_name`, `method_to_call`, or `package_requirement` fails the run under every fanout source.

Performers cast for a role (a tracker, for example) work the same way: a remote case names one from Saphira's curated performer list (`saphirapy/productions/performer_registry.py`), and the code that builds it comes from that list. Each entry outside brom_drake is pinned to an exact package version and the sha256 hashes of its files on PyPI, so a name never leads to an unpinned package or a URL. Before the cases run, saphira-run installs each such package once into its own Python with `pip install --no-deps --require-hashes`, from the list's entry; nothing in the case is used but the performer's name. A remote actor this version does not know about, or one that does not fit the production's cast call, is skipped with a warning in the job summary.

A remote start-state case carries only values in `scenario-json`: numbers, lists of numbers, poses, nulls, and choice IDs. A choice ID matches `^[a-z0-9][a-z0-9_]{0,63}$` and must be a parameter's whole value, never an item of a list or pose. It names an entry the production itself declares (such as `ycb_009_gelatin_box`), and brom_drake maps it to the entry's value on the runner, so a remote case can never supply a path, URL or other free text. Any other shape (other strings, booleans, other keys in a pose, parameter names that are not identifiers) fails the run under every fanout source. Saphira then checks the values with the production's brom_drake `Scenario`, which refuses a choice ID the production does not declare, skipping with a warning a case it refuses, and writes them into the restaged file as literals passed to `Scenario.constructor_kwargs`, so they never become code.
