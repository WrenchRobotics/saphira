#!/usr/bin/env bash
# Downloads the latest GitHub Release's saphira-productions.json into DIR, for
# `python -m saphirapy.catalog --require-superset-of DIR/saphira-productions.json`.
#
#   download-previous-catalog.sh [--skip-on-error] DIR
#
# Writes found=true|false and tag=<release tag> to $GITHUB_OUTPUT (when set). Exits 0 with
# found=false when there is nothing to compare with: no release yet, or a release made before the
# catalog existed. Any other failure (the API unreachable, a refused token, a failed download)
# exits 1, so release.yml never skips the check by accident.
#
# --skip-on-error turns those failures into a warning and found=false instead. The Starters
# workflow uses it: on a pull request the unit tests and the starter matrix also catch a dropped
# production, so a GitHub hiccup should not fail the check there.
set -euo pipefail

skip_on_error=false
if [ "${1:-}" = "--skip-on-error" ]; then
  skip_on_error=true
  shift
fi
dir="${1:?usage: download-previous-catalog.sh [--skip-on-error] DIR}"
repo="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY must be set}"
asset="saphira-productions.json"

output() {
  if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "$1" >> "$GITHUB_OUTPUT"; fi
}

fail() {
  if [ "$skip_on_error" = true ]; then
    echo "::warning::$1 Skipping the comparison with the last release."
    output "found=false"
    exit 0
  fi
  echo "::error::$1"
  exit 1
}

errors="$(mktemp)"
if ! release="$(gh api "repos/$repo/releases/latest" 2>"$errors")"; then
  # GitHub answers 404 both for "no release yet" and for a repository it cannot see.
  if grep -q "HTTP 404" "$errors" && gh api "repos/$repo" --silent 2>/dev/null; then
    echo "::notice::$repo has no release yet, so there is no catalog to compare with."
    output "found=false"
    exit 0
  fi
  fail "Could not look up $repo's latest release: $(tr '\n' ' ' < "$errors")"
fi

tag="$(jq -r '.tag_name' <<<"$release")"
output "tag=$tag"
if ! jq -e --arg asset "$asset" 'any(.assets[]; .name == $asset)' <<<"$release" >/dev/null; then
  echo "::notice::$tag has no $asset (it predates the catalog), so there is nothing to compare with."
  output "found=false"
  exit 0
fi

if ! gh release download "$tag" --repo "$repo" --pattern "$asset" --dir "$dir" --clobber 2>"$errors"; then
  fail "$tag has $asset, but downloading it failed: $(tr '\n' ' ' < "$errors")"
fi
echo "Downloaded $tag's $asset."
output "found=true"
