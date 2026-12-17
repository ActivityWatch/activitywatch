#!/bin/bash

# TODO: Merge with scripts/package/getversion.sh

# Script that fetches the previous release (if current commit is a tag),
# or the latest release, if current commit is not a tag.

# If stable only, then we return the latest stable release, 
# else, we will return the latest release, either stable or prerelease.
RE_STABLE='(?<=[/])v[0-9\.]+$'
RE_INCL_PRERELEASE='(?<=[/])v[0-9\.]+(a|b|rc)?[0-9]+$'

# Every tag on this commit. A release commit can carry both vX and
# vX-research; `git describe --exact-match` names only the newest of them,
# so filtering by it alone kept vX as its own "previous release".
HEAD_TAGS=$(git tag --points-at HEAD)

RE=$RE_INCL_PRERELEASE
if [ -n "$STABLE_ONLY" ]; then
    if [ "$STABLE_ONLY" = "true" ]; then
        RE=$RE_STABLE
    fi
fi
ALL_TAGS=`git for-each-ref --sort=creatordate --format '%(refname)' refs/tags`

# If the current commit is tagged, filter out all of its tags
if [ -n "$HEAD_TAGS" ]; then
    ALL_TAGS=$(echo "$ALL_TAGS" | grep -v -x -F -f <(echo "$HEAD_TAGS" | sed 's#^#refs/tags/#'))
fi

echo "$ALL_TAGS" | grep -P "$RE" --only-matching | tail -n1
