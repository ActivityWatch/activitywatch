#!/bin/bash
set -e

SCRIPT_NAME="$(basename "$0")"
STRIP_V=false

show_usage() {
    cat << EOF
Usage: $SCRIPT_NAME [OPTIONS]

Get the version of ActivityWatch from git tags or CI environment variables.

Options:
    --strip-v, --no-v    Remove the 'v' prefix from the version (if present)
    --help, -h           Show this help message

Environment Variables (used in CI, checked in priority order):
    GITHUB_REF_NAME      GitHub Actions tag/ref (e.g., "v0.14.0")
    TRAVIS_TAG           Travis CI tag
    APPVEYOR_REPO_TAG_NAME AppVeyor CI tag

Version Format:
    - Release tag: v0.14.0
    - Dev version: v0.14.0.dev-abc1234
    - Beta/RC: v0.14.0b1, v0.14.0rc1

Examples:
    $SCRIPT_NAME                    # v0.14.0 or v0.14.0.dev-abc1234
    $SCRIPT_NAME --strip-v          # 0.14.0 or 0.14.0.dev-abc1234
EOF
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --strip-v|--no-v)
                STRIP_V=true
                shift
                ;;
            --help|-h)
                show_usage
                exit 0
                ;;
            *)
                echo "ERROR: Unknown argument: $1" >&2
                show_usage >&2
                exit 1
                ;;
        esac
    done
}

# True if version $1 (vX.Y.Z...) has the same or a higher X.Y.Z than $2.
base_at_least() {
    awk -v a="${1#v}" -v b="${2#v}" 'BEGIN {
        split(a, x, "."); split(b, y, ".")
        for (i = 1; i <= 3; i++) if (x[i]+0 != y[i]+0) exit !(x[i]+0 > y[i]+0)
    }'
}

get_version_internal() {
    local _version=""
    
    if [[ -n "$GITHUB_REF" && "$GITHUB_REF" == refs/tags/v* ]]; then
        _version="$GITHUB_REF_NAME"
    elif [[ -n "$TRAVIS_TAG" ]]; then
        _version="$TRAVIS_TAG"
    elif [[ -n "$APPVEYOR_REPO_TAG_NAME" ]]; then
        _version="$APPVEYOR_REPO_TAG_NAME"
    else
        _version="$(git describe --tags --abbrev=0 --exact-match 2>/dev/null || true)"
        if [[ -z "$_version" ]]; then
            local _latest_tag
            # Exclude research-edition tags so dev versions off master don't
            # inherit a "-research" base (e.g. v0.14.0b4-research.dev-abc1234).
            # Exact-match above intentionally keeps them: building *on* a
            # research tag must report the research version.
            _latest_tag="$(git describe --tags --abbrev=0 --exclude '*-research' 2>/dev/null || echo "v0.0.0")"
            # A patch release cut on a side branch isn't an ancestor of master.
            # Without this, master's builds stay named after the release before
            # it, and the updater replaces them with the patch release.
            local _newest_final
            _newest_final="$(git tag --list 'v*' --sort=-v:refname 2>/dev/null | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)"
            if [[ -n "$_newest_final" ]] && base_at_least "$_newest_final" "$_latest_tag"; then
                _latest_tag="$_newest_final"
            fi
            local _commit_hash
            _commit_hash="$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")"
            _version="${_latest_tag}.dev-${_commit_hash}"
        fi
    fi
    
    echo "$_version"
}

main() {
    parse_args "$@"
    
    local version
    version="$(get_version_internal)"
    
    if $STRIP_V; then
        version="$(echo "$version" | sed -e 's/^v//')"
    fi
    
    echo "$version"
}

main "$@"
