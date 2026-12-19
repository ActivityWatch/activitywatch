#!/bin/bash
# Prints the release a Research Edition tag's changelog starts from.
# Usage: get_previous_research_release.sh <research tag>  (run with HEAD at that tag)
#
# - A stable research tag (vX.Y.Z-research) starts from the latest earlier
#   stable research tag, like a standard stable release starts from the last
#   stable one. With none yet, it falls back to the prerelease rule below.
# - A research prerelease starts from the nearest earlier research tag, unless
#   a newer standard release lies between them.
set -euo pipefail

TAG="$1"
cd "$(dirname "$0")/.."

# Every tag on the release commit is excluded, not just $TAG: a stable
# research tag can share its commit with the beta it was promoted from.
HEAD_TAGS=$(git tag --points-at "$TAG^{commit}")
EXCLUDES=()
while IFS= read -r t; do
    [ -n "$t" ] && EXCLUDES+=(--exclude "$t")
done <<< "$HEAD_TAGS"

if [[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+-research$ ]]; then
    prev_stable=$(git tag --merged "$TAG" --list 'v*-research' \
        | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+-research$' \
        | grep -vxF -f <(echo "$HEAD_TAGS") \
        | sort -V | tail -n1 || true)
    if [ -n "$prev_stable" ]; then
        echo "$prev_stable"
        exit 0
    fi
fi

# get_latest_release.sh only matches standard tags; use git describe to find
# the topologically nearest ancestral research release. Excluding the release
# commit's tags also ignores newer or unrelated lineages.
LAST_RELEASE=$(STABLE_ONLY=false ./scripts/get_latest_release.sh)
prev_research=$(git describe --tags --abbrev=0 \
    --match '*-research' "${EXCLUDES[@]}" \
    "$TAG" 2>/dev/null || true)
if [ -n "$LAST_RELEASE" ] && [ -n "$prev_research" ] && \
   git merge-base --is-ancestor "$LAST_RELEASE" "$prev_research"; then
    LAST_RELEASE="$prev_research"
fi
echo "$LAST_RELEASE"
