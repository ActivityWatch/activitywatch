#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["semver>=3,<4"]
# ///
"""Validate and prepare an updater feed commit; publish only with --publish.

Default channel is research. `--channel beta` republishes a standard release's
`latest.json` onto `beta-updates` as `latest-beta.json`.
"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from urllib.parse import quote
from urllib.request import Request, urlopen

from semver import Version

REPOSITORY = "ActivityWatch/activitywatch"
# Keep in step with build-tauri's release matrix. A reduced *research* rollout
# needs review. The beta channel accepts a non-empty subset: shipped standard
# manifests omit Windows (v0.14.3) or Linux deb/rpm (v0.14.0b8).
# Linux installer-specific keys match tauri-plugin-updater's
# {os}-{arch}-{installer} lookup (deb/rpm). AppImage stays on the unsuffixed
# linux-<arch> key already in the field.
TARGETS = {
    "darwin-aarch64": ("app.tar.gz",),
    "darwin-x86_64": ("app.tar.gz",),
    "linux-aarch64": ("AppImage", "AppImage.tar.gz"),
    "linux-aarch64-deb": ("deb",),
    "linux-aarch64-rpm": ("rpm",),
    "linux-x86_64": ("AppImage", "AppImage.tar.gz"),
    "linux-x86_64-deb": ("deb",),
    "linux-x86_64-rpm": ("rpm",),
    "windows-x86_64": ("exe", "nsis.zip", "msi", "msi.zip"),
}
# Releases up to v0.14.6 have no Windows updater artifact (#1493), and requiring
# one would refuse their manifests. Empty this after the first release with one.
NOT_YET_SHIPPED = {"windows-x86_64"}
CHANNELS = {
    "research": {
        "ref": "refs/heads/research-updates",
        "manifest": "latest-research.json",
        "tag_re": r"v[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?-research",
        "tag_kind": "research",
        "filename_token": "research",
        "require_complete_matrix": True,
        "commit": "chore(updater): offer research {version}",
    },
    "beta": {
        "ref": "refs/heads/beta-updates",
        "manifest": "latest-beta.json",
        "tag_re": r"v[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?",
        "tag_kind": "standard",
        "filename_token": "",
        "require_complete_matrix": False,
        "commit": "chore(updater): offer beta {version}",
    },
}
# Backward-compatible aliases: existing tests and docs name the research channel.
REF = CHANNELS["research"]["ref"]
MANIFEST = CHANNELS["research"]["manifest"]


def public_bytes(url):
    """Unauthenticated reads prove the release/signature is publicly available."""
    request = Request(url, headers={"User-Agent": "ActivityWatch-feed-publisher"})
    with urlopen(request, timeout=30) as response:
        return response.read()


def normalized_version(raw_version):
    return re.sub(
        r"(a|b|rc)([0-9]+)$",
        lambda m: "-" + {"a": "alpha", "b": "beta", "rc": "rc"}[m[1]] + "." + m[2],
        raw_version,
    )


def raw_version(channel, tag):
    cfg = CHANNELS[channel]
    if not re.fullmatch(cfg["tag_re"], tag):
        raise ValueError(f"Expected a versioned {cfg['tag_kind']} release tag")
    body = tag[1:]
    token = cfg["filename_token"]
    if token:
        suffix = "-" + token
        if not body.endswith(suffix):
            raise ValueError(f"Expected a versioned {cfg['tag_kind']} release tag")
        body = body[: -len(suffix)]
    return body


def bundle_prefix(channel, version):
    token = CHANNELS[channel]["filename_token"]
    if token:
        return f"activitywatch-tauri-{token}-{version}-"
    return f"activitywatch-tauri-{version}-"


def validate_manifest(manifest, release, tag, fetch=None, channel="research"):
    if fetch is None:
        fetch = public_bytes
    cfg = CHANNELS[channel]
    if set(manifest) != {"version", "notes", "pub_date", "platforms"}:
        raise ValueError("Expected only the four static updater manifest fields")
    if not isinstance(manifest["notes"], str):
        raise ValueError("Manifest notes must be a string")
    date = manifest["pub_date"]
    if not isinstance(date, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        date,
    ):
        raise ValueError("Manifest pub_date must be an RFC3339 timestamp")
    datetime.fromisoformat(date.replace("Z", "+00:00"))
    raw = raw_version(channel, tag)
    expected_version = normalized_version(raw)
    Version.parse(expected_version)
    if manifest["version"] != expected_version:
        raise ValueError(
            f"Manifest version must match the normalized {cfg['tag_kind']} tag"
        )
    if (
        release["tag_name"] != tag
        or release["draft"] is not False
        or not release["published_at"]
        or release.get("immutable") is not True
    ):
        raise ValueError(
            "Release must be published, immutable, non-draft, and match the tag"
        )
    if not isinstance(manifest["platforms"], dict):
        raise ValueError(
            "Manifest must contain exactly the complete required target matrix"
        )
    keys = set(manifest["platforms"])
    if cfg["require_complete_matrix"]:
        if not set(TARGETS) - NOT_YET_SHIPPED <= keys <= set(TARGETS):
            raise ValueError(
                "Manifest must contain exactly the complete required target matrix"
            )
    elif not keys or not keys <= set(TARGETS):
        raise ValueError(
            "Manifest platforms must be a non-empty subset of the known target matrix"
        )
    assets = {asset["name"]: asset for asset in release["assets"]}
    if len(assets) != len(release["assets"]):
        raise ValueError("Duplicate release asset names")
    base_url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/"
    prefix = bundle_prefix(channel, raw)
    for target, entry in manifest["platforms"].items():
        if set(entry) != {"url", "signature"}:
            raise ValueError(f"Expected only url and signature for {target}")
        names = [prefix + target + "." + ext for ext in TARGETS[target]]
        matches = [name for name in names if entry["url"] == base_url + name]
        if len(matches) != 1:
            raise ValueError(
                f"Wrong edition, version, release, or bundle format for {target}"
            )
        name = matches[0]
        for asset_name in (name, name + ".sig"):
            asset = assets.get(asset_name)
            if (
                not asset
                or asset["state"] != "uploaded"
                or asset["size"] <= 0
                or asset["browser_download_url"] != base_url + asset_name
            ):
                raise ValueError(
                    f"Missing or invalid uploaded release asset: {asset_name}"
                )
        signature = entry["signature"]
        if (
            not isinstance(signature, str)
            or not signature.strip()
            or signature != fetch(base_url + name + ".sig").decode("utf-8").strip()
        ):
            raise ValueError(f"Missing or mismatched signature for {target}")


def git(repo, *args, input=None):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    ).stdout.strip()


def remote_parent(repo, remote, channel="research"):
    result = git(repo, "ls-remote", "--refs", remote, CHANNELS[channel]["ref"])
    return result.split()[0] if result else "absent"


def prepare(repo, remote, expected_parent, manifest, channel="research"):
    """Create a new isolated checkout, retaining all existing feed branch files."""
    cfg = CHANNELS[channel]
    ref = cfg["ref"]
    feed_manifest = cfg["manifest"]
    repo.mkdir(parents=True, exist_ok=False)
    git(repo, "init", "--quiet")
    if remote_parent(repo, remote, channel) != expected_parent:
        raise ValueError("Stale expected parent; reread the feed and retry validation")
    if expected_parent != "absent":
        git(repo, "fetch", "--no-tags", remote, ref)
        if git(repo, "rev-parse", "FETCH_HEAD") != expected_parent:
            raise ValueError("Feed changed during fetch; reread and retry")
        git(repo, "checkout", "--detach", expected_parent)
        current = json.loads(git(repo, "show", f"{expected_parent}:{feed_manifest}"))
        old, new = Version.parse(current["version"]), Version.parse(manifest["version"])
        if new < old:
            if channel == "beta":
                return None
            raise ValueError(f"Refusing {channel} feed version regression")
        if new == old:
            if manifest != current:
                raise ValueError("Conflicting content at equal SemVer precedence")
            return None
    else:
        git(repo, "checkout", "--orphan", ref.removeprefix("refs/heads/"))
    # Replace any old symlink rather than following a path outside this checkout.
    path = repo / feed_manifest
    if path.is_symlink():
        path.unlink()
    path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    git(repo, "add", "--", feed_manifest)
    git(
        repo,
        "commit",
        "-m",
        cfg["commit"].format(version=manifest["version"]),
        "--",
        feed_manifest,
    )
    return git(repo, "rev-parse", "HEAD")


def publish(repo, remote, expected_parent, commit, channel="research"):
    """Assert the advertised parent in pre-push, then use Git's normal FF/CAS."""
    ref = CHANNELS[channel]["ref"]
    if git(repo, "rev-list", "--parents", "-n", "1", commit).split() != (
        [commit] if expected_parent == "absent" else [commit, expected_parent]
    ):
        raise ValueError("Candidate must be one commit on the expected parent")
    original_hook = Path(git(repo, "rev-parse", "--git-path", "hooks/pre-push"))
    if not original_hook.is_absolute():
        original_hook = repo / original_hook
    expected_oid = "0" * len(commit) if expected_parent == "absent" else expected_parent
    # Git sends the same advertised old OID to receive-pack, which checks it
    # atomically. Checking only ls-remote before push would leave a race window
    # for branch deletion/rewind. Preserve the site's existing pre-push policy.
    with tempfile.TemporaryDirectory(prefix="aw-feed-push-") as directory:
        hook = Path(directory) / "pre-push"
        hook.write_text(
            "#!/bin/sh\nexec "
            + shlex.quote(sys.executable)
            + " -c "
            + shlex.quote(
                "import os, subprocess, sys\n"
                "data = sys.stdin.read()\n"
                "rows = [line.split() for line in data.splitlines()]\n"
                f"expected = {expected_oid!r}\n"
                f"if len(rows) != 1 or rows[0][1:] != [{commit!r}, {ref!r}, expected]:\n"
                "    sys.exit('Feed parent changed during push; reread and retry')\n"
                f"hook = {str(original_hook)!r}\n"
                "if os.access(hook, os.X_OK):\n"
                "    sys.exit(subprocess.run([hook, *sys.argv[1:]], input=data, text=True).returncode)\n"
            )
            + ' "$@"\n',
            encoding="utf-8",
        )
        hook.chmod(0o755)
        git(
            repo,
            "-c",
            f"core.hooksPath={directory}",
            "-c",
            "push.followTags=false",
            "push",
            "--porcelain",
            remote,
            f"{commit}:{ref}",
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--channel",
        choices=tuple(CHANNELS),
        default="research",
        help="research writes latest-research.json; beta republishes standard latest.json",
    )
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument(
        "--expected-parent",
        required=True,
        help="Full feed SHA, or 'absent' for provisioning",
    )
    parser.add_argument(
        "--work-dir",
        required=True,
        type=Path,
        help="New directory to retain the reviewable commit",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Explicitly push after validation and preparation",
    )
    args = parser.parse_args(argv)
    cfg = CHANNELS[args.channel]
    remote = f"https://github.com/{REPOSITORY}.git"
    try:
        if args.expected_parent != "absent" and not re.fullmatch(
            r"[0-9a-f]{40}", args.expected_parent
        ):
            raise ValueError("Expected a full parent SHA or 'absent'")
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        release = json.loads(
            public_bytes(
                f"https://api.github.com/repos/{REPOSITORY}/releases/tags/{quote(args.tag, safe='')}"
            )
        )
        validate_manifest(
            manifest, release, args.tag, channel=args.channel
        )
        repo = args.work_dir.resolve()
        commit = prepare(
            repo, remote, args.expected_parent, manifest, channel=args.channel
        )
        if commit is None:
            print("NO-OP: feed unchanged (identical or newer version already published)")
        elif args.publish:
            publish(
                repo, remote, args.expected_parent, commit, channel=args.channel
            )
            print(f"Published {commit} on {cfg['ref']}")
        else:
            print(f"Prepared {commit} in {repo}; remote unchanged (no --publish)")
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        detail = (
            exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        )
        parser.exit(1, f"ERROR: {detail}\n")


if __name__ == "__main__":
    main()
