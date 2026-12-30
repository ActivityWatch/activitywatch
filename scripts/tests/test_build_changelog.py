"""
Tests for the changelog generator, focused on submodules that several parents share.

aw-webui is a submodule of aw-server, aw-server-rust and aw-tauri, which used to give it
one changelog section per parent (see the v0.14.0b8 release notes).
"""

import importlib.util
import os
import shutil
import subprocess
from pathlib import Path
from typing import List

import pytest

SCRIPT = Path(__file__).parents[1] / "build_changelog.py"

FILTER_TYPES = ["build", "ci", "tests", "test"]
REPO_ORDER = ["bundle", "server", "server-rust", "webui"]


def _load():
    spec = importlib.util.spec_from_file_location("build_changelog", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changelog = _load()


def git(cwd: Path, *args: str) -> str:
    """Runs git with a deterministic identity, and local submodule URLs allowed."""
    cmd = [
        "git",
        "-c",
        "protocol.file.allow=always",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        *args,
    ]
    return subprocess.run(
        cmd, cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def short(repo: Path, rev: str = "HEAD") -> str:
    return git(repo, "rev-parse", "--short", rev).strip()


def commit(repo: Path, msg: str) -> str:
    with (repo / "log.txt").open("a") as f:
        f.write(msg + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return short(repo)


def init(root: Path, name: str) -> Path:
    git(root, "init", "-q", "-b", "master", name)
    repo = root / name
    (repo / "name.txt").write_text(
        name + "\n"
    )  # so the repos don't share commit hashes
    commit(repo, "chore: initial commit")
    return repo


def add_submodule(parent: Path, name: str, at: str = "HEAD") -> None:
    git(parent, "submodule", "add", "-q", f"../{name}", name)
    git(parent / name, "checkout", "-q", "--detach", at)
    git(parent, "add", name)
    commit(parent, f"build(deps): add {name}")


def bump_submodule(parent: Path, name: str, to: str = "origin/master") -> None:
    """Points `parent` at another commit of its `name` submodule, as a release bump does."""
    git(parent / name, "fetch", "-q", "origin")
    git(parent / name, "checkout", "-q", "--detach", to)
    git(parent, "add", name)
    # sync nested submodules to what the new commit points at (as a release checkout does)
    git(parent, "submodule", "update", "--init", "--recursive", "-q")
    commit(parent, f"build(deps): bump {name}")


def build_tree(tmp_path: Path, server_start: int = 0, rust_start: int = 0) -> dict:
    """
    A miniature of the ActivityWatch tree: a bundle repo with two server repos,
    both of which vendor the same webui repo.

        bundle ─┬─ server ──────┬─ webui
                └─ server-rust ─┘

    webui has three commits; `server_start`/`rust_start` index which one each server
    vendors at the start of the release, so the parents can begin out of sync.

    Returns the bundle path, the tag-like "since" commit, and a `release()` that bumps
    what it is told to and returns the "until" commit.
    """
    webui = init(tmp_path, "webui")
    webui_commits = [
        short(webui),
        commit(webui, "fix(webui): stop the spinner from spinning forever"),
        commit(webui, "feat(webui): add a button"),
    ]

    for name, start in (("server", server_start), ("server-rust", rust_start)):
        add_submodule(init(tmp_path, name), "webui", at=webui_commits[start])

    bundle = init(tmp_path, "bundle")
    for name in ("server", "server-rust"):
        add_submodule(bundle, name)
    git(bundle, "submodule", "update", "--init", "--recursive", "-q")
    since = short(bundle)

    def release(
        server_webui: int = 2, rust_webui: int = 2, bump_rust: bool = True
    ) -> str:
        """The release: the servers bump the webui they vendor, the bundle follows."""
        bump_submodule(tmp_path / "server", "webui", to=webui_commits[server_webui])
        commit(tmp_path / "server", "fix(server): return 200 instead of 500")
        bump_submodule(bundle, "server")
        if bump_rust:
            bump_submodule(
                tmp_path / "server-rust", "webui", to=webui_commits[rust_webui]
            )
            bump_submodule(bundle, "server-rust")
        return short(bundle)

    return {
        "path": bundle,
        "webui": webui,
        "commits": webui_commits,
        "since": since,
        "release": release,
    }


@pytest.fixture
def bundle(tmp_path: Path) -> dict:
    """The usual case: both servers start the release on the same webui commit."""
    return build_tree(tmp_path)


def render(bundle: Path, since: str, until: str) -> str:
    repos = changelog.collect_repos("bundle", str(bundle), (since, until))
    changelog.collect_pins(str(bundle), repos, "bundle")
    return changelog.summary_repos("Test", "bundle", repos, REPO_ORDER, FILTER_TYPES)


def sections(out: str) -> List[str]:
    return [
        line.removeprefix("## 📦 ")
        for line in out.splitlines()
        if line.startswith("## 📦 ")
    ]


def test_commit_link_only_when_there_is_no_pr_link():
    merged = changelog.Commit("abc1234", "fix(x): handle y (#12)", "ActivityWatch", "aw-core")
    assert merged.format() == (
        "fix(x): handle y ([#12](https://github.com/ActivityWatch/aw-core/issues/12))"
    )
    direct = changelog.Commit("abc1234", "fix(x): handle y", "ActivityWatch", "aw-core")
    assert direct.format() == (
        "fix(x): handle y ([`abc1234`](https://github.com/ActivityWatch/aw-core/commit/abc1234))"
    )
    # An issue reference mid-message is not the change's PR; keep the commit link.
    mention = changelog.Commit("abc1234", "fix(x): close #12 race", "ActivityWatch", "aw-core")
    assert "/commit/abc1234" in mention.format()


def test_shared_submodule_gets_a_single_section(bundle):
    until = bundle["release"]()
    out = render(bundle["path"], bundle["since"], until)

    # webui is vendored by both servers, but is only reported once
    assert sections(out).count("webui") == 1
    assert out.count("feat(webui): add a button") == 1
    assert "fix(webui): stop the spinner" in out


def test_sections_are_flat_and_follow_repo_order(bundle):
    until = bundle["release"]()
    out = render(bundle["path"], bundle["since"], until)

    # one level, ordered by repo_order, instead of nested under each parent
    # (server-rust is dropped: it only bumped webui)
    assert sections(out) == ["bundle", "server", "webui"]


def test_parent_with_only_a_submodule_bump_is_dropped(bundle):
    # server-rust only bumps webui, so it has nothing of its own to report
    until = bundle["release"]()
    out = render(bundle["path"], bundle["since"], until)

    assert "server-rust" not in sections(out)
    assert "fix(server): return 200 instead of 500" in out


def test_out_of_sync_parents_get_the_union_and_a_warning(bundle):
    # server-rust lags one commit behind the webui that server vendors
    until = bundle["release"](rust_webui=1)
    out = render(bundle["path"], bundle["since"], until)

    assert sections(out).count("webui") == 1
    assert "pin different commits" in out
    assert f"`server` → `{bundle['commits'][2]}`" in out
    assert f"`server-rust` → `{bundle['commits'][1]}`" in out
    # the union: the commit only `server` points at is still in the changelog
    assert "feat(webui): add a button" in out
    assert "fix(webui): stop the spinner" in out


def test_parent_that_never_bumped_is_named_in_the_warning(bundle):
    # only server bumps webui; server-rust ships the commit it was already on.
    # `git submodule summary` says nothing about a submodule that didn't move, so this
    # only works because the current pins are read separately.
    until = bundle["release"](bump_rust=False)
    out = render(bundle["path"], bundle["since"], until)

    assert sections(out).count("webui") == 1
    assert "pin different commits" in out
    assert f"`server` → `{bundle['commits'][2]}`" in out
    assert f"`server-rust` → `{bundle['commits'][0]}`" in out


def test_union_keeps_commits_when_the_parents_started_apart(tmp_path):
    # server starts a commit ahead of server-rust, and both land on the same commit:
    # the commit in between is only in server-rust's range and must not be dropped
    bundle = build_tree(tmp_path, server_start=1, rust_start=0)
    until = bundle["release"]()
    out = render(bundle["path"], bundle["since"], until)

    assert "fix(webui): stop the spinner" in out
    assert "feat(webui): add a button" in out
    # they agree on what ships now, so there is nothing to warn about
    assert "pin different commits" not in out


def test_in_sync_parents_get_no_warning(bundle):
    until = bundle["release"]()
    out = render(bundle["path"], bundle["since"], until)

    assert "pin different commits" not in out
    assert "⚠️" not in out


def test_parent_that_newly_vendors_a_repo_does_not_replay_its_history(tmp_path):
    # server has vendored webui for a while and bumps it; server-rust adopts webui
    # during this release, which is not a reason to list webui's whole history
    webui = init(tmp_path, "webui")
    old = short(webui)
    commit(webui, "fix(webui): stop the spinner from spinning forever")
    new = commit(webui, "feat(webui): add a button")

    server = init(tmp_path, "server")
    add_submodule(server, "webui", at=old)
    server_rust = init(tmp_path, "server-rust")

    bundle = init(tmp_path, "bundle")
    for name in ("server", "server-rust"):
        add_submodule(bundle, name)
    git(bundle, "submodule", "update", "--init", "--recursive", "-q")
    since = short(bundle)

    bump_submodule(server, "webui", to=new)
    add_submodule(server_rust, "webui", at=new)
    for name in ("server", "server-rust"):
        bump_submodule(bundle, name)

    out = render(bundle, since, short(bundle))

    assert "feat(webui): add a button" in out  # what server actually bumped to
    assert "chore: initial commit" not in out  # not webui's history from the start


def test_unresolvable_pointers_are_reported_not_silently_dropped(tmp_path):
    # a checkout that has none of the commits (a shallow clone, say): the repo should
    # still show up saying so, rather than quietly vanishing from the release notes
    repo = changelog.Repo(name="webui")
    repo.pointers.append(
        changelog.Pointer(
            parent="server", path=str(tmp_path), commit_range=("1111111", "2222222")
        )
    )
    repo.pins.append(
        changelog.Pin(parent="server", path=str(tmp_path), commit="2222222")
    )

    out = changelog.summary_repo("Test", repo, FILTER_TYPES)

    assert "## 📦 webui" in out
    assert "Could not resolve" in out


def test_newly_vendored_repo_without_a_checkout_of_its_base(tmp_path):
    # server-rust adopts webui, and no checkout has the commit server still pins, so
    # there is no range left to log once the history is bounded by it
    webui = init(tmp_path, "webui")
    tip = short(webui)
    repo = changelog.Repo(name="webui")
    repo.pointers.append(
        changelog.Pointer(parent="server-rust", path=str(webui), commit_range=("", ""))
    )
    for parent, pin in (("server", "1111111"), ("server-rust", tip)):
        repo.pins.append(changelog.Pin(parent=parent, path=str(webui), commit=pin))

    assert "chore: initial commit" not in changelog.summary_repo(
        "Test", repo, FILTER_TYPES
    )


def test_newly_vendored_pin_keeps_the_commits_only_it_has(tmp_path):
    # server bumps webui partway; server-rust adopts webui at a *later* commit, which
    # is the only place that commit ships from — it still belongs in the changelog
    webui = init(tmp_path, "webui")
    old = short(webui)
    middle = commit(webui, "fix(webui): stop the spinner from spinning forever")
    newest = commit(webui, "feat(webui): add a button")

    server = init(tmp_path, "server")
    add_submodule(server, "webui", at=old)
    server_rust = init(tmp_path, "server-rust")

    bundle = init(tmp_path, "bundle")
    for name in ("server", "server-rust"):
        add_submodule(bundle, name)
    git(bundle, "submodule", "update", "--init", "--recursive", "-q")
    since = short(bundle)

    bump_submodule(server, "webui", to=middle)
    add_submodule(server_rust, "webui", at=newest)
    for name in ("server", "server-rust"):
        bump_submodule(bundle, name)

    out = render(bundle, since, short(bundle))

    assert "fix(webui): stop the spinner" in out  # what server bumped to
    assert "feat(webui): add a button" in out  # only server-rust's new pin has it
    assert "chore: initial commit" not in out  # still not the whole history


def test_warning_survives_when_every_commit_is_filtered(tmp_path):
    # the only webui commit this release is a filtered one, and the parents disagree:
    # the section has nothing to list, but the mismatch still has to be reported
    # both parents start on the newest webui, so the release only moves server, and
    # only onto a filtered commit
    bundle = build_tree(tmp_path, server_start=2, rust_start=2)
    bundle["commits"].append(
        commit(bundle["webui"], "build(deps): bump some dependency")
    )
    until = bundle["release"](server_webui=3, rust_webui=2)
    out = render(bundle["path"], bundle["since"], until)

    assert "## 📦 webui" in out
    assert "pin different commits" in out


def test_adoption_alone_does_not_replay_history(tmp_path):
    # server has vendored webui all along and doesn't touch it this release; server-rust
    # adopts webui at a newer commit. Nothing "bumped", but the history still isn't new.
    webui = init(tmp_path, "webui")
    commit(webui, "fix(webui): stop the spinner from spinning forever")
    middle = short(webui)
    newest = commit(webui, "feat(webui): add a button")

    server = init(tmp_path, "server")
    add_submodule(server, "webui", at=middle)
    server_rust = init(tmp_path, "server-rust")

    bundle = init(tmp_path, "bundle")
    for name in ("server", "server-rust"):
        add_submodule(bundle, name)
    git(bundle, "submodule", "update", "--init", "--recursive", "-q")
    since = short(bundle)

    add_submodule(server_rust, "webui", at=newest)
    bump_submodule(bundle, "server-rust")

    out = render(bundle, since, short(bundle))

    assert "chore: initial commit" not in out  # not webui's whole history
    assert "feat(webui): add a button" in out  # what the new pin brings
    assert "pin different commits" in out  # server still ships the older one


def test_new_submodule_hidden_commits_url_uses_commits_not_compare(tmp_path):
    # When a submodule did not exist at `since` at all, the "excluded N commits" link
    # must use /commits/<tip>, not /compare/...tip — the latter is a broken URL because
    # there is no base ref to compare from (see ActivityWatch/activitywatch#1495).
    child = init(tmp_path, "child")
    # Two filterable commits so hidden > 1 triggers the footer URL
    commit(child, "ci: add workflow")
    commit(child, "build(deps): bump a dependency")
    tip = short(child)

    bundle = init(tmp_path, "bundle")
    since = short(bundle)
    # child is added during the release — it did not exist at `since`
    add_submodule(bundle, "child")

    repos = changelog.collect_repos("bundle", str(bundle), (since, short(bundle)))
    changelog.collect_pins(str(bundle), repos, "bundle")
    out = changelog.summary_repos("Test", "bundle", repos, REPO_ORDER, FILTER_TYPES)

    # must not produce a broken /compare/...tip URL (empty base)
    assert "/compare/..." not in out
    # must link to the commit list instead
    assert f"/commits/{tip}" in out


@pytest.mark.parametrize(
    "url, slug",
    [
        # another owner, like awatcher
        ("https://github.com/someone/child", "someone/child"),
        # another repo name than the path, like aw-notify
        ("https://github.com/Test/child-rs.git", "Test/child-rs"),
        ("git@github.com:someone/child.git", "someone/child"),
        # the org spelled differently, like aw-tauri
        ("https://github.com/test/child", "Test/child"),
        # not on GitHub
        ("https://example.com/someone/child.git", "Test/child"),
    ],
)
def test_submodule_links_go_to_the_repo_it_is_cloned_from(tmp_path, url, slug):
    child = init(tmp_path, "child")
    bundle = init(tmp_path, "bundle")
    add_submodule(bundle, "child")
    since = short(bundle)
    base = short(child)

    fix = commit(child, "fix: stop crashing")
    commit(child, "feat: add a button (#7)")
    commit(child, "ci: add workflow")
    tip = commit(child, "ci: speed up workflow")
    bump_submodule(bundle, "child")
    git(bundle / "child", "remote", "set-url", "origin", url)

    out = render(bundle, since, short(bundle))

    assert sections(out) == ["child"]
    assert f"https://github.com/{slug}/commit/{fix})" in out
    assert f"https://github.com/{slug}/issues/7)" in out
    assert f"https://github.com/{slug}/compare/{base}...{tip})" in out


def test_root_repo_links_ignore_the_remote(tmp_path):
    # a release built from a fork still links to the repo given with --org and --repo
    bundle = init(tmp_path, "bundle")
    git(bundle, "remote", "add", "origin", "https://github.com/someone/fork.git")
    since = short(bundle)
    fix = commit(bundle, "fix: stop crashing")

    assert f"https://github.com/Test/bundle/commit/{fix})" in render(bundle, since, fix)


def test_uninitialized_submodule_does_not_derail_pin_collection(tmp_path):
    # a deinitialized submodule leaves an empty directory whose git commands answer for
    # the superproject: `git ls-files --stage` there reports the gitlink itself as "./"
    bundle = build_tree(tmp_path)
    until = bundle["release"]()
    git(bundle["path"], "submodule", "deinit", "-f", "-q", "server")

    repos = changelog.collect_repos(
        "bundle", str(bundle["path"]), (bundle["since"], until)
    )
    changelog.collect_pins(str(bundle["path"]), repos, "bundle")

    assert "server" in repos
    assert "./" not in repos  # the superproject's own gitlink, read from inside


def test_support_section_links_the_subscribe_page_without_claiming_gates():
    section = changelog.SUPPORT_SECTION
    assert section.startswith("# Support ActivityWatch")
    # Counted redirect to /subscribe; `release-notes` must stay a known src in /go/.
    assert "https://activitywatch.net/go/?src=release-notes" in section
    assert "activitywatch.net/subscribe" not in section
    assert "no feature gates" in section


def test_support_section_reaches_the_assembled_bundle_notes(bundle, tmp_path, monkeypatch):
    # Exercises build() end-to-end, not just the constant: if the insertion in build()
    # is dropped, the wording test above still passes while published notes lose the link.
    until = bundle["release"]()
    output_path = tmp_path / "notes.md"
    # Keep the test offline and out of the committed contributor caches.
    monkeypatch.setattr(changelog, "get_all_contributors", set)
    monkeypatch.setattr(changelog, "get_twitter_of_ghusers", dict)
    monkeypatch.chdir(bundle["path"])

    changelog.build(
        "ActivityWatch",
        "activitywatch",
        "ActivityWatch",
        (bundle["since"], until),
        str(output_path),
        REPO_ORDER,
    )

    notes = output_path.read_text()
    assert changelog.SUPPORT_SECTION in notes
    # It belongs between the downloads and the contributor list.
    assert (
        notes.index("# Downloads")
        < notes.index("# Support ActivityWatch")
        < notes.index("# Contributors")
    )

# --- scripts/get_latest_release.sh: the release the changelog starts from ---

LATEST_RELEASE_SCRIPT = Path(__file__).parents[1] / "get_latest_release.sh"

needs_gnu_grep = pytest.mark.skipif(
    subprocess.run(["grep", "-P", "x"], input=b"x", capture_output=True).returncode != 0,
    reason="needs grep -P (GNU grep)",
)


def _glr_git(cwd, *args, date="2026-12-16T12:00:00Z"):
    env = {
        "GIT_COMMITTER_DATE": date,
        "GIT_AUTHOR_DATE": date,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": os.environ.get("PATH", ""),
    }
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def _glr_commit_and_tag(repo, *tags, date):
    _glr_git(repo, "commit", "-q", "--allow-empty", "-m", tags[0], date=date)
    for tag in tags:
        _glr_git(repo, "tag", "-a", tag, "-m", tag, date=date)


def _glr_latest(repo, stable_only):
    out = subprocess.run(
        ["bash", str(LATEST_RELEASE_SCRIPT)],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        # Drop inherited GIT_DIR/GIT_WORK_TREE/GIT_CONFIG_* (set inside git hooks
        # and some CI steps) so the script reads the temporary repo, not the caller's.
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "STABLE_ONLY": "true" if stable_only else "false",
        },
    )
    return out.stdout.strip()


@pytest.fixture
def tagged_repo(tmp_path):
    if not shutil.which("git"):
        pytest.skip("needs git")
    _glr_git(tmp_path, "init", "-q")
    _glr_commit_and_tag(tmp_path, "v0.14.3", date="2026-11-15T12:00:00Z")
    _glr_commit_and_tag(tmp_path, "v0.14.4b3", "v0.14.4b3-research", date="2026-12-14T12:00:00Z")
    return tmp_path


@needs_gnu_grep
def test_latest_release_prerelease_with_research_tag_on_the_same_commit(tagged_repo):
    # v0.14.4b4 shipped notes for v0.14.4b4...v0.14.4b4: the research tag,
    # pushed second, was the only tag filtered out.
    _glr_commit_and_tag(tagged_repo, "v0.14.4b4", date="2026-12-16T18:00:00Z")
    _glr_git(tagged_repo, "tag", "-a", "v0.14.4b4-research", "-m", "r", date="2026-12-16T18:01:00Z")
    assert _glr_latest(tagged_repo, stable_only=False) == "v0.14.4b3"


@needs_gnu_grep
def test_latest_release_stable_with_research_tag_on_the_same_commit(tagged_repo):
    _glr_commit_and_tag(tagged_repo, "v0.14.4", date="2026-12-17T12:00:00Z")
    _glr_git(tagged_repo, "tag", "-a", "v0.14.4-research", "-m", "r", date="2026-12-17T12:01:00Z")
    assert _glr_latest(tagged_repo, stable_only=True) == "v0.14.3"
    assert _glr_latest(tagged_repo, stable_only=False) == "v0.14.4b3"


@needs_gnu_grep
def test_latest_release_untagged_commit_returns_the_latest_release(tagged_repo):
    _glr_git(tagged_repo, "commit", "-q", "--allow-empty", "-m", "dev", date="2026-12-16T13:00:00Z")
    assert _glr_latest(tagged_repo, stable_only=False) == "v0.14.4b3"
    assert _glr_latest(tagged_repo, stable_only=True) == "v0.14.3"


# --- scripts/get_previous_research_release.sh: where research notes start ---

RESEARCH_SCRIPT = Path(__file__).parents[1] / "get_previous_research_release.sh"


def _glr_research(repo, tag):
    # Run a copy inside the temporary repo: the script cds to its own repo root.
    scripts = repo / "scripts"
    scripts.mkdir(exist_ok=True)
    for src in (RESEARCH_SCRIPT, LATEST_RELEASE_SCRIPT):
        (scripts / src.name).write_text(src.read_text())
        (scripts / src.name).chmod(0o755)
    out = subprocess.run(
        ["bash", str(scripts / RESEARCH_SCRIPT.name), tag],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )
    return out.stdout.strip()


@needs_gnu_grep
def test_research_stable_without_earlier_stable_research_starts_from_latest_beta(tagged_repo):
    # v0.14.4-research: no stable research release exists yet.
    _glr_commit_and_tag(tagged_repo, "v0.14.4b4", "v0.14.4b4-research", date="2026-12-16T18:00:00Z")
    _glr_commit_and_tag(tagged_repo, "v0.14.4", "v0.14.4-research", date="2026-12-17T02:00:00Z")
    assert _glr_research(tagged_repo, "v0.14.4-research") == "v0.14.4b4-research"


@needs_gnu_grep
def test_research_stable_starts_from_the_previous_stable_research(tagged_repo):
    _glr_commit_and_tag(tagged_repo, "v0.14.4", "v0.14.4-research", date="2026-12-17T02:00:00Z")
    _glr_commit_and_tag(tagged_repo, "v0.14.5b1", "v0.14.5b1-research", date="2027-01-10T12:00:00Z")
    _glr_commit_and_tag(tagged_repo, "v0.14.5", "v0.14.5-research", date="2027-01-20T12:00:00Z")
    assert _glr_research(tagged_repo, "v0.14.5-research") == "v0.14.4-research"


@needs_gnu_grep
def test_research_prerelease_starts_from_the_nearest_research_tag(tagged_repo):
    _glr_commit_and_tag(tagged_repo, "v0.14.4", "v0.14.4-research", date="2026-12-17T02:00:00Z")
    _glr_commit_and_tag(tagged_repo, "v0.14.5b1", "v0.14.5b1-research", date="2027-01-10T12:00:00Z")
    _glr_commit_and_tag(tagged_repo, "v0.14.5b2", "v0.14.5b2-research", date="2027-01-15T12:00:00Z")
    assert _glr_research(tagged_repo, "v0.14.5b2-research") == "v0.14.5b1-research"


@needs_gnu_grep
def test_research_stable_promoted_from_a_beta_commit_skips_that_beta(tagged_repo):
    # v0.14.4-research on the same commit as v0.14.4b4-research: the beta is not
    # its own previous release, or the range would be empty.
    _glr_commit_and_tag(
        tagged_repo,
        "v0.14.4b4",
        "v0.14.4b4-research",
        "v0.14.4",
        "v0.14.4-research",
        date="2026-12-17T02:00:00Z",
    )
    assert _glr_research(tagged_repo, "v0.14.4-research") == "v0.14.4b3-research"
