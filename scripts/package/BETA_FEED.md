# Standard beta updater feed publisher

`publish_research_feed.py --channel beta` republishes a published standard
release's `latest.json` as `latest-beta.json` on the `beta-updates` branch.
No generator change is involved: every standard tag already ships `latest.json`
pointing at that tag's assets.

This command is automatic. `.github/workflows/beta-feed-publisher.yml` runs on
`release: published` (the pipeline creates a draft; publication is the trigger,
never tag push) and on `workflow_dispatch` for initial provisioning. Research
tags (`*-research`) are skipped. The feed uses the standard signing key; it is
not a new trust root.

GitHub runs a release event with the workflow file from the **tagged commit**.
Publishing a tag that predates this workflow (for example `v0.14.4`), or one cut
from a branch without it, starts no run. Publish those by hand:
`gh workflow run "Publish beta updater feed" -f tag=<tag>`.

Clients that set `[updates] channel = "beta"` read:

```text
https://raw.githubusercontent.com/ActivityWatch/activitywatch/beta-updates/latest-beta.json
```

## Prepare and review

Requires Git, a configured Git author, and `uv` (the script declares its
`semver` dependency). Run from the ActivityWatch checkout, using a new output
directory for each attempt:

```sh
REPO_ROOT=$(git rev-parse --show-toplevel)
TAG=v0.14.3
MANIFEST=/absolute/path/to/latest.json
CANDIDATE=/absolute/path/to/new-feed-candidate

git ls-remote --refs https://github.com/ActivityWatch/activitywatch.git \
  refs/heads/beta-updates
PARENT=<full-sha-from-the-output-or-absent>

uv run --script "$REPO_ROOT/scripts/package/publish_research_feed.py" \
  --channel beta --tag "$TAG" --manifest "$MANIFEST" \
  --expected-parent "$PARENT" --work-dir "$CANDIDATE"

git -C "$CANDIDATE" show HEAD
```

The supplied manifest must already use normalized SemVer (`0.14.3`,
`0.14.0-beta.8`). Tags and asset filenames retain their release spelling.
This publisher accepts stable and a/b/rc **standard** tags, not research tags
and not development builds.

Validation requires:

- An unauthenticated GitHub API read of the exact published, immutable,
  non-draft standard release.
- A non-empty subset of the known updater targets. Shipped standard manifests
  omit Windows (v0.14.3) or Linux deb/rpm (v0.14.0b8); that is accepted here.
  A reduced *research* rollout still needs review (see RESEARCH_FEED.md).
- A supported updater bundle and nonempty uploaded `.sig` asset for each
  platform present, under the exact selected release and standard filename
  prefix (`activitywatch-tauri-`, never `-research-`).
- The manifest signature must equal the publicly downloaded `.sig` contents.
- A valid static updater manifest, with RFC3339 publication date and string
  notes. Unknown fields are refused.

## Publish after release acceptance

The workflow pushes with `--publish`. Manual use is the same invocation with a
**new** work directory and `--publish`. An older beta version is a successful
no-op: a stable hotfix published below a newer prerelease must not rewind the
feed or turn an expected skip into a failed workflow. Equal SemVer with different
content is refused. Identical parsed content is a no-op. Research still refuses
older versions. Release and signature validation run before any skip.
The publisher checks the remote parent at fetch and in pre-push, then
fast-forwards without force.

Workflow concurrency is per tag, so distinct releases cannot evict each other's
pending run. If another tag advances the feed during publication, the workflow
rereads the parent and revalidates in a fresh work directory, up to five attempts.
A failure with an unchanged parent stays red; exhausted contention is also an
explicit failure requiring a retry, never a silently dropped release.

Provision the branch with the current stable manifest **before** any client
ships the `channel = "beta"` setting:

```sh
gh workflow run "Publish beta updater feed" \
  --repo ActivityWatch/activitywatch -f tag=v0.14.3
```

After a successful push, verify the public feed separately:
`https://raw.githubusercontent.com/ActivityWatch/activitywatch/beta-updates/latest-beta.json`.

## Tests

```sh
uv run --with pytest --with pyyaml --with 'semver>=3,<4' python3 -m pytest \
  "$REPO_ROOT/scripts/tests/test_publish_research_feed.py" -q
```

The tests use release fixtures and temporary local Git remotes. They never
publish to GitHub.
