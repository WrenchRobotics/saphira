# Releasing

Users reference the actions by major version, as in
`WrenchRobotics/saphira/.github/actions/saphira-run@v0`. GitHub does not resolve versions: `v0`
is an ordinary git tag that points to the newest `v0.x.y` release.

## Every release

Tag a commit on `main` and push the tag:

```bash
git tag v0.2.0
git push origin v0.2.0
```

Pushing the tag is the whole release. [`release.yml`](.github/workflows/release.yml) then:

1. builds `saphira-productions.json`, the brom_drake productions this release supports (from
   `python -m saphirapy.catalog`), and fails if it drops a production the previous release
   supported;
2. creates the GitHub Release with generated notes, a `Pins brom_drake X.Y.Z and Drake X.Y.Z.`
   line and the catalog attached;
3. moves `v0` to the same commit, last, so users on `@v0` only get a release whose catalog was
   built.

Do not create the Release by hand, and never attach one to `v0` itself. Release tags are never
moved or deleted. The Wrench backend vendors the attached catalog for the setup page's production
picker, and saphira-run reads the `Pins brom_drake` line to name the release that pins a user's
brom_drake version, so keep that line if you edit the notes.

The workflow refuses a tag that is not on `main`. It leaves `v0` where it is for a release to an
older minor version (`v0.1.1` after `v0.2.0`), and pre-release tags such as `v0.2.0-rc.1` do not
start it.

## Changing the brom_drake pin

saphirapy pins one exact brom_drake version (`brom_drake==X.Y.Z` in
`src/python/saphirapy/pyproject.toml`), so every run of a release uses the same brom_drake and
the release's catalog matches what users' runners install. Raising the pin is a release decision:
it reaches every user on `@v0` with the next release. Raise it in its own pull request, where the
Starters workflow runs every supported production's starter against the new version.

The same goes for Drake, which saphirapy also pins to one exact version. A new version of either
can change results without breaking anything, and the Starters workflow only checks that the
starters run. So also compare every starter's metrics on the old and the new version, on each arm
its production supports, and list what changed in the pull request. The generated release notes
won't say it, so add it to them by hand. Such a change does not need a new major version.

## Breaking changes

Removing or renaming an input or output, or changing a default so that results change (other than by
raising a pin, see above), needs a new major version. Tag `v1.0.0`; the workflow creates `v1` and
leaves `v0` alone, so existing users are not broken. Update the README examples to the new major version.
