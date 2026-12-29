#!/usr/bin/env bash
#
# Bump every submodule to the tip of its master branch and commit the
# pointer updates, one confirmed commit at a time. Press Enter to accept
# each step, `n` to skip it, `q` to abort.
#
# Order matters because aw-tauri's Cargo.lock is authoritative for which
# aw-server-rust revision ships (see scripts/check_tauri_server.py and
# `make sync-tauri-server`):
#
#   1. nested submodules, recursively: aw-webui inside aw-server,
#      aw-server-rust and aw-tauri, and media inside aw-webui and aw-qt
#      -> commit + push "build(deps): updated <name>" in each parent,
#         deepest first
#   2. every direct submodule: checkout master, fast-forward
#   3. aw-tauri/src-tauri/Cargo.lock: relock the aw-server-rust git deps
#      to the aw-server-rust submodule's HEAD
#      -> commit + push "build(deps): updated cargo locks" in aw-tauri
#   4. bundle: align aw-server-rust pointer to the Tauri lock, validate,
#      commit + push "build(deps): updated submodules"
#
# Policy: pure submodule-pointer bumps are pushed straight to master, no PR.
# There is nothing to review as long as the new pointer is upstream master
# (or an ancestor of it), and this script guarantees exactly that: it only
# ever fast-forwards a submodule to its origin/master, and it refuses to
# commit a pointer that is not already contained in an origin/ branch —
# so a parent's CI can always check the pinned commit out.
#
# Usage: scripts/bump-submodules.sh [--yes] [--no-push] [--dry-run] [--skip a,b]
#
#   --yes       accept every prompt
#   --no-push   commit locally but never push (step 3 is skipped: cargo
#               can only relock to a revision that exists on GitHub)
#   --dry-run   fetch and report what would change; move nothing that
#               exists (submodules with no checkout yet are initialised so
#               the plan is complete, also on a fresh clone)
#   --skip      comma-separated submodules to leave alone (default: awatcher);
#               a name matches at any depth (aw-webui = every copy), a path
#               (aw-server/aw-webui) matches that copy and everything under it

set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

YES=0 PUSH=1 DRY=0 SKIP="awatcher"
while [ $# -gt 0 ]; do
    case "$1" in
        --yes)     YES=1 ;;
        --no-push) PUSH=0 ;;
        --dry-run) DRY=1 ;;
        --skip)    SKIP="$2"; shift ;;
        -h|--help) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

# ---------------------------------------------------------------- helpers

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }

# confirm "question" -> 0 = yes, 1 = skip. `q` aborts the whole run.
confirm() {
    if [ "$DRY" = 1 ]; then echo "  [dry-run] would: $*"; return 1; fi
    if [ "$YES" = 1 ]; then return 0; fi
    printf '%s [Enter=yes / n=skip / q=quit] ' "$*"
    # End of input is not an answer: an empty one means "yes", so a closed or
    # non-terminal stdin would otherwise accept every commit and push.
    if ! read -r answer; then
        echo; echo "no answer on stdin; aborting (pass --yes to run unattended)" >&2
        exit 1
    fi
    case "$answer" in
        q|Q) echo "aborted"; exit 1 ;;
        n|N) return 1 ;;
        *)   return 0 ;;
    esac
}

# run <dir> <git args...>: run git in a submodule, echoing under dry-run.
run() {
    local dir=$1; shift
    if [ "$DRY" = 1 ]; then echo "  [dry-run] (cd $dir && git $*)"; return 0; fi
    git -C "$dir" "$@"
}

in_skip() { case ",$SKIP," in *",$1,"*) return 0 ;; esac; return 1; }

# skipped <path>: --skip names either a path (matches it and everything
# below) or a bare name (matches every submodule with that basename).
skipped() {
    local p=$1
    while :; do
        in_skip "$p" && return 0
        in_skip "${p##*/}" && return 0
        case "$p" in */*) p=${p%/*} ;; *) return 1 ;; esac
    done
}

# A parent may only pin a submodule commit that already exists on GitHub:
# CI checks the submodule out at that SHA. unpushed <repo> -> 0 if HEAD is
# not contained in any origin/ branch.
unpushed() {
    ! git -C "$1" branch -r --contains "$(git -C "$1" rev-parse HEAD)" 2>/dev/null | grep -q 'origin/'
}

# Dependency order for pushes: a nested repo before the parent whose gitlink
# points at it (deepest first), aw-server-rust before aw-tauri (the lock
# references it), the bundle last. Everything else is independent.
push_order() {
    local nested="" first="" rest=""
    for m in "$@"; do
        case "$m" in
            */*) nested="$nested
$m" ;;
            aw-server-rust) first="aw-server-rust $first" ;;
            aw-tauri) first="$first aw-tauri" ;;
            *) rest="$rest $m" ;;
        esac
    done
    nested=$(printf '%s\n' "$nested" | awk -F/ 'NF{print NF, $0}' | sort -rn | cut -d' ' -f2-)
    echo $nested $first $rest
}

# Tracked-file modifications inside a submodule (untracked files are fine).
dirty() { [ -n "$(git -C "$1" status --porcelain --untracked-files=no)" ]; }

# Direct modules whose fast-forward ff_master refused (dirty, or a local
# master ahead of origin). Filled in step 2; step 3/4 must treat them as
# "the bundle keeps its current gitlink".
HELD=""
held() { case " $HELD " in *" $1 "*) return 0 ;; esac; return 1; }

# The gitlink step 4 will commit for direct module <m>: its checkout, unless
# <m> is skipped or held, in which case the bundle keeps the one it has.
pointer_to_commit() {
    if in_skip "$1" || held "$1"; then git rev-parse "HEAD:$1"; else target_sha "$1"; fi
}

# webui_unknown: 0 if a --dry-run can't tell which aw-webui the bundle would get,
# because step 1 would first commit a new pointer in one of the three.
webui_unknown() {
    local m
    for m in aw-server aw-server-rust aw-tauri; do
        case " $DRY_NESTED " in *" $m "*) return 0 ;; esac
    done
    return 1
}

# same_webui: 0 if aw-server, aw-server-rust and aw-tauri have the same aw-webui
# at the pointers the bundle commit will contain. Each builds its own copy, and a
# skipped, held or declined one stays behind while the others move.
# One that is skipped in a fresh clone has no checkout to read. Its pointer stays, so
# the others then have to keep the aw-webui they have in the bundle now.
same_webui() {
    local m at webui now first="" same=0 unread=""
    for m in aw-server aw-server-rust aw-tauri; do
        [ -e "$m/.git" ] || unread="$unread $m"
    done
    for m in aw-server aw-server-rust aw-tauri; do
        case " $unread " in *" $m "*) echo "  $m: no checkout, keeps its aw-webui"; continue ;; esac
        # Without an aligned lock step 4 leaves the server and Tauri pointers alone.
        if [ "$LOCK_ALIGNED" != 1 ] && [ "$m" != aw-server ]; then at=$(git rev-parse "HEAD:$m")
        else at=$(pointer_to_commit "$m"); fi
        webui=$(git -C "$m" rev-parse -q --verify "$at:aw-webui") || webui=none
        echo "  $m: aw-webui @ ${webui:0:7}"
        [ -n "$first" ] || first=$webui
        if [ "$webui" = none ] || [ "$webui" != "$first" ]; then same=1; fi
        if [ -n "$unread" ]; then
            now=$(git -C "$m" rev-parse -q --verify "$(git rev-parse "HEAD:$m"):aw-webui") || now=none
            [ "$webui" = "$now" ] || same=1
        fi
    done
    return "$same"
}

# webui_elsewhere: 0 if the aw-webui checkout in one of the three is not at the
# pointer its parent has: --skip aw-tauri/aw-webui, or local changes in it, leave
# it behind when the parent moves.
webui_elsewhere() {
    local m
    for m in aw-server aw-server-rust aw-tauri; do
        [ -e "$m/aw-webui/.git" ] || continue
        [ "$(git -C "$m/aw-webui" rev-parse HEAD)" = "$(git -C "$m" rev-parse HEAD:aw-webui)" ] || return 0
    done
    return 1
}

# Repos that would have received a pointer commit earlier in a --dry-run.
# origin/master has not moved for them, but the preview must carry the
# hypothetical commit upwards (media -> aw-webui -> aw-server -> bundle).
DRY_BUMPED=""
dry_bumped() { case " $DRY_BUMPED " in *" $1 "*) return 0 ;; esac; return 1; }

# Where <dir> will be after this run: its HEAD normally, but under --dry-run
# nothing moves, so reason about origin/master instead (unless it is dirty
# and would be left alone).
target_sha() {
    if [ "$DRY" = 1 ] && ! dirty "$1"; then git -C "$1" rev-parse origin/master
    else git -C "$1" rev-parse HEAD; fi
}

# pointer_changed <repo> <path>: the gitlink <repo> records for <path>
# differs from where <path> is (or would be). Ignores modified content
# inside the submodule — only a moved pointer counts.
pointer_changed() {
    if [ "$DRY" = 1 ]; then
        local key=$2; [ "$1" = . ] || key="$1/$2"
        dry_bumped "$key" && return 0
        [ "$(git -C "$1" rev-parse "HEAD:$2")" != "$(target_sha "$1/$2")" ]
    else
        ! git -C "$1" diff --quiet --ignore-submodules=dirty -- "$2"
    fi
}

# checkout master and fast-forward; never merge. Returns 1 if skipped.
ff_master() {
    local dir=$1 before after
    if dirty "$dir"; then
        warn "$dir has local modifications; not touching it"
        git -C "$dir" status --porcelain --untracked-files=no | sed 's/^/    /' >&2
        return 1
    fi
    before=$(git -C "$dir" rev-parse HEAD)
    git -C "$dir" fetch -q origin master
    after=$(git -C "$dir" rev-parse origin/master)
    # Local commits that are not upstream must never be abandoned or turned
    # into the pointer: a detached HEAD or another branch would be dropped
    # by `checkout master`, and `pull --ff-only` is happy with a local
    # master that is *ahead*. Refuse both (the preflight table said so).
    if [ "$(git -C "$dir" rev-list --count origin/master..HEAD)" != 0 ]; then
        warn "$dir: HEAD has $(git -C "$dir" rev-list --count origin/master..HEAD) commit(s) not on origin/master; leaving as-is (push or drop them first)"
        return 1
    fi
    if git -C "$dir" show-ref -q --verify refs/heads/master \
       && [ "$(git -C "$dir" rev-list --count origin/master..master)" != 0 ]; then
        warn "$dir: local master has $(git -C "$dir" rev-list --count origin/master..master) commit(s) not on origin/master; leaving as-is (push or drop them first)"
        return 1
    fi
    if [ "$before" = "$after" ] && [ "$(git -C "$dir" rev-parse --abbrev-ref HEAD)" = master ]; then
        echo "  $dir: master @ ${after:0:7} (up to date)"
        return 0
    fi
    if [ "$DRY" = 1 ]; then
        if [ "$before" = "$after" ]; then
            echo "  [dry-run] $dir: would check out master @ ${after:0:7} (detached at the same commit)"
        else
            echo "  [dry-run] $dir: would fast-forward ${before:0:7} -> ${after:0:7}"
            git -C "$dir" log --oneline "${before}..${after}" | sed 's/^/      /'
        fi
        return 0
    fi
    git -C "$dir" checkout -q master
    if ! git -C "$dir" pull -q --ff-only origin master; then
        warn "$dir: local master has diverged from origin/master; resolve it by hand, leaving as-is"
        return 1
    fi
    echo "  $dir: master ${before:0:7} -> $(git -C "$dir" rev-parse --short HEAD)"
    git -C "$dir" log --oneline "${before}..HEAD" | sed 's/^/      /'
}

# commit_pointer <repo> <submodule path> <message>: commit a moved
# submodule pointer inside <repo>, then push <repo>'s master.
commit_pointer() {
    local repo=$1 path=$2 msg=$3
    if ! pointer_changed "$repo" "$path"; then
        echo "  $repo: $path pointer unchanged"
        return 0
    fi
    if [ "$DRY" = 1 ]; then
        local key=$path to; [ "$repo" = . ] || key="$repo/$path"
        if dry_bumped "$key"; then to="(new commit from its own pointer bump)"
        else to=$(git -C "$repo/$path" rev-parse --short origin/master); fi
        echo "  [dry-run] $repo: $path $(git -C "$repo" rev-parse --short "HEAD:$path") -> $to"
        DRY_BUMPED="$DRY_BUMPED ${repo#./}"
    else
        git -C "$repo" diff --submodule=log --ignore-submodules=dirty -- "$path" | sed 's/^/    /'
    fi
    # Same rule as the bundle: never pin a commit CI cannot fetch. A declined
    # push of the child stops here, so a parent can never publish a gitlink
    # to a commit that exists only on this machine.
    if [ "$DRY" = 0 ] && unpushed "$repo/$path"; then
        if [ "$PUSH" = 1 ] && confirm "$repo/$path @ $(git -C "$repo/$path" rev-parse --short HEAD) is not on GitHub; push it first?"; then
            run "$repo/$path" push -q origin master
        else
            warn "$repo: not committing the $path pointer; push $repo/$path first, then re-run"
            return 0
        fi
    fi
    confirm "commit in $repo: \"$msg\"?" || return 0
    run "$repo" add -- "$path"
    run "$repo" commit -q -m "$msg"
    push_master "$repo"
}

push_master() {
    local repo=$1
    [ "$PUSH" = 1 ] || { warn "$repo: not pushed (--no-push)"; return 0; }
    confirm "push $repo master to origin?" || { warn "$repo: not pushed"; return 0; }
    run "$repo" push -q origin master
    echo "  $repo: pushed $(git -C "$repo" rev-parse --short HEAD)"
}

# ---------------------------------------------------------------- preflight

step "preflight"
for tool in git python3 cargo; do
    command -v "$tool" >/dev/null || { echo "missing: $tool" >&2; exit 1; }
done
if [ -n "$(git diff --cached --name-only)" ]; then
    echo "bundle has staged changes; commit or unstage them first" >&2; exit 1
fi
# --- the bundle itself: on master, and at origin/master before anything is
# committed on top of it. The first real run committed 7 pointer updates on a
# master that was already two commits behind upstream and the final push was
# rejected non-fast-forward; nothing had raced, the script just never looked.
if [ "$(git rev-parse --abbrev-ref HEAD)" != master ]; then
    echo "bundle is on '$(git rev-parse --abbrev-ref HEAD)', not master; switch first" >&2; exit 1
fi
git fetch -q origin master
if git merge-base --is-ancestor HEAD origin/master; then
    if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/master)" ]; then
        if [ "$DRY" = 1 ]; then
            # A dry run moves nothing, but previewing the old tree would lie
            # (.gitmodules and gitlinks may differ upstream). Ask for the FF.
            echo "bundle master is behind origin/master ($(git rev-parse --short HEAD) -> $(git rev-parse --short origin/master)); a dry run does not move it — run \`git merge --ff-only origin/master\` first" >&2; exit 1
        else
            git merge -q --ff-only origin/master
            echo "  bundle master fast-forwarded to $(git rev-parse --short HEAD)"
        fi
    fi
elif git merge-base --is-ancestor origin/master HEAD; then
    # Ahead, not diverged: a bump commit on top would push those commits too.
    echo "bundle master is $(git rev-list --count origin/master..HEAD) commit(s) ahead of origin/master; push or stash them first" >&2; exit 1
else
    echo "bundle master has diverged from origin/master ($(git rev-list --left-right --count HEAD...origin/master | tr '\t' '/') ahead/behind); rebase or reset it first" >&2; exit 1
fi
if [ -n "$(git status --porcelain --untracked-files=no --ignore-submodules=dirty)" ]; then
    warn "bundle has uncommitted tracked changes; only submodule pointers will be committed, but check this is intended:"
    git status --porcelain --untracked-files=no --ignore-submodules=dirty | sed 's/^/    /' >&2
fi
# init_missing <repo>: initialise (never move) the submodules of <repo>
# that have no checkout yet, skipped ones excepted. A populated submodule
# stays wherever it is until ff_master looks at it, so --dry-run and --skip
# mean what they say, and a fresh clone still yields a complete plan.
init_missing() {
    local repo=$1 p prefix=""
    [ "$repo" = . ] || prefix="$repo/"
    [ -f "$repo/.gitmodules" ] || return 0
    for p in $(git -C "$repo" config -f .gitmodules --get-regexp '^submodule\..*\.path$' | awk '{print $2}'); do
        skipped "$prefix$p" && continue
        [ -e "$repo/$p/.git" ] && continue
        echo "  $prefix$p: no checkout yet; initialising"
        git -C "$repo" submodule update --init -q -- "$p"
    done
}
init_missing .

DIRECT=$(git submodule --quiet foreach 'echo $sm_path')

# --- every submodule, direct and nested: fetch, then show the full starting
# state in one table so the plan can be judged before the first mutation.
#   branch          what the submodule checkout is on (HEAD = detached)
#   vs origin/master  ahead/behind counts; "diverged" means local commits
#                   that are not upstream -> ff_master will leave it alone
#   dirty           tracked-file modifications -> left alone
step "preflight: fetch every submodule and show the plan"
printf '  %-32s %-10s %-18s %s\n' "submodule" "branch" "vs origin/master" "note"
DIVERGED=""
for m in $(git submodule --quiet foreach --recursive 'echo $displaypath'); do
    note=""
    if skipped "$m"; then
        printf '  %-32s %-10s %-18s %s\n' "$m" "$(git -C "$m" rev-parse --abbrev-ref HEAD)" "-" "skipped"
        continue
    fi
    git -C "$m" fetch -q origin master 2>/dev/null || { printf '  %-32s %-10s %-18s %s\n' "$m" "?" "fetch failed" "$note"; continue; }
    br=$(git -C "$m" rev-parse --abbrev-ref HEAD)
    ab=$(git -C "$m" rev-list --left-right --count HEAD...origin/master | tr '\t' '/')
    ahead=${ab%%/*}; behind=${ab##*/}
    vs="up to date"
    [ "$behind" != 0 ] && vs="behind $behind"
    if [ "$ahead" != 0 ]; then vs="DIVERGED +$ahead/-$behind"; DIVERGED="$DIVERGED $m"; fi
    # HEAD is usually detached at the pin; an ahead local master hides behind it.
    if git -C "$m" show-ref -q --verify refs/heads/master; then
        la=$(git -C "$m" rev-list --count origin/master..master)
        [ "$la" != 0 ] && { note="${note:+$note, }local master +$la"; DIVERGED="$DIVERGED $m"; }
    fi
    dirty "$m" && note="${note:+$note, }dirty"
    printf '  %-32s %-10s %-18s %s\n' "$m" "$br" "$vs" "$note"
done
if [ -n "$DIVERGED" ]; then
    warn "diverged submodules have local commits not on origin/master and will NOT be moved:$(printf ' %s' $DIVERGED)"
    warn "push or drop those commits first if they were meant to be included"
fi
echo "  bundle: master @ $(git rev-parse --short HEAD)$([ "$(git rev-parse HEAD)" = "$(git rev-parse origin/master)" ] && echo ' (= origin/master)')"
if [ "$DRY" = 0 ]; then
    confirm "proceed with the bump?" || { echo "nothing done"; exit 0; }
fi

# ---------------------------------------------------------------- 1. nested submodules

# Every submodule that a direct submodule carries itself, at any depth
# (aw-webui inside aw-server / aw-server-rust / aw-tauri, media inside aw-qt
# and inside every aw-webui, ...). Discovered, not listed, so a new nested
# submodule is picked up automatically.
step "1/4 nested submodules inside each direct submodule"
NESTED_PARENTS=""
# bump_nested <repo>: fast-forward every submodule inside <repo>, deepest
# first, so a grandchild is committed in its parent before that parent's own
# pointer is committed one level up. <repo> must already be where it should.
bump_nested() {
    local repo=$1 child nested
    [ -f "$repo/.gitmodules" ] || return 0
    # A new parent revision may declare a child that has no checkout yet:
    # initialise those (never move an existing one — ff_master does that).
    init_missing "$repo"
    nested=$(git -C "$repo" config -f .gitmodules --get-regexp '^submodule\..*\.path$' | awk '{print $2}')
    for child in $nested; do
        if skipped "$repo/$child"; then echo "  $repo/$child: skipped"; continue; fi
        ff_master "$repo/$child" || continue
        bump_nested "$repo/$child"
        commit_pointer "$repo" "$child" "build(deps): updated $(basename "$child")"
    done
    NESTED_PARENTS="$NESTED_PARENTS $repo"
}
for parent in $DIRECT; do
    in_skip "$parent" && { echo "  $parent: skipped"; continue; }
    ff_master "$parent" >/dev/null || continue          # parent itself on master first
    bump_nested "$parent"
done
[ -n "$NESTED_PARENTS" ] || echo "  (no direct submodule carries nested submodules)"
# Under --dry-run: the repos whose nested pointers would move. Step 3 adds aw-tauri
# to DRY_BUMPED for a new lock too, which leaves its aw-webui alone.
DRY_NESTED=$DRY_BUMPED

# ---------------------------------------------------------------- 2. direct submodules

step "2/4 direct submodules -> origin/master"
# Modules ff_master refused sit at whatever commit they were on; step 3/4
# must not mistake that for a bump (see HELD above).
for m in $DIRECT; do
    in_skip "$m" && { echo "  $m: skipped"; continue; }
    ff_master "$m" || HELD="$HELD $m"
done

# ---------------------------------------------------------------- 3. Tauri Cargo pin

step "3/4 aw-tauri Cargo.lock -> aw-server-rust @ HEAD"
# Alignment is judged against the two gitlinks the bundle commit will
# contain, not against the checkouts: a skipped or held module keeps the
# bundle's current gitlink while its checkout may sit somewhere else.
SERVER_SHA=$([ -e aw-server-rust/.git ] && pointer_to_commit aw-server-rust || echo none)
TAURI_REV=$([ -e aw-tauri/.git ] && pointer_to_commit aw-tauri || echo none)
LOCK=aw-tauri/src-tauri/Cargo.lock
# Step 4 must know whether the lock really matches the server pointer we are
# about to commit. The lock is what check_tauri_server.py --sync treats as
# authoritative, so running --sync against an unaligned lock would silently
# check aw-server-rust back out at the OLD revision and undo step 2.
LOCK_ALIGNED=0
# Every aw-server-rust git dep in aw-tauri's lock *at TAURI_REV* pins SERVER_SHA.
lock_at_server() {
    local lock total at
    lock=$(git -C aw-tauri show "$TAURI_REV:src-tauri/Cargo.lock" 2>/dev/null) || return 1
    total=$(printf '%s\n' "$lock" | grep -c "aw-server-rust.git?branch=master#" || true)
    at=$(printf '%s\n' "$lock" | grep -c "aw-server-rust.git?branch=master#$SERVER_SHA" || true)
    [ "$total" != 0 ] && [ "$total" = "$at" ]
}
# With either module skipped or held, neither checkout may be relocked or
# --sync'd; the pair is judged as it is and committed only if it already fits.
PAIR_FIXED=0
if in_skip aw-tauri || in_skip aw-server-rust || held aw-tauri || held aw-server-rust; then PAIR_FIXED=1; fi
if [ ! -e aw-server-rust/.git ] || [ ! -e aw-tauri/.git ]; then
    echo "  skipped (aw-server-rust or aw-tauri has no checkout)"
elif [ "$PAIR_FIXED" = 1 ]; then
    echo "  aw-tauri or aw-server-rust is skipped/held; judging the lock at the pointers to be committed (aw-tauri ${TAURI_REV:0:7}, aw-server-rust ${SERVER_SHA:0:7})"
    if lock_at_server; then LOCK_ALIGNED=1; echo "  aligned"; fi
elif [ "$DRY" = 1 ] && dry_bumped aw-server-rust; then
    # Step 1 would commit a nested pointer in aw-server-rust, so the real
    # run relocks to a commit that does not exist yet — or, under
    # --no-push, cannot relock at all (that commit would stay local-only).
    if [ "$PUSH" = 1 ]; then
        echo "  [dry-run] aw-server-rust would get a new commit (nested bump); would relock aw-tauri to it and commit the lock"
        LOCK_ALIGNED=1
        DRY_BUMPED="$DRY_BUMPED aw-tauri"
    else
        warn "skipped: aw-server-rust would get a new commit (nested bump) that --no-push leaves local-only; cargo can only relock to a revision on GitHub"
    fi
elif lock_at_server; then
    echo "  $LOCK already at ${SERVER_SHA:0:7} for every aw-* crate"
    LOCK_ALIGNED=1
elif [ "$PUSH" = 0 ]; then
    warn "skipped: cargo can only relock to a revision on GitHub, and --no-push may leave ${SERVER_SHA:0:7} local-only"
elif ! git -C aw-server-rust branch -r --contains "$SERVER_SHA" | grep -q 'origin/master'; then
    warn "skipped: aw-server-rust ${SERVER_SHA:0:7} is not on origin/master yet (push it first)"
elif [ "$DRY" = 1 ]; then
    echo "  [dry-run] would relock aw-server-rust git deps to ${SERVER_SHA:0:7}:"
    # crates whose [[package]] source is the aw-server-rust git repo
    awk '/^\[\[package\]\]/{n=""} /^name = /{n=$3} /^source = .*aw-server-rust\.git/{print "    " n}' "$LOCK" | sort -u
    echo "  [dry-run] would: commit in aw-tauri: \"build(deps): updated cargo locks\""
    LOCK_ALIGNED=1
    DRY_BUMPED="$DRY_BUMPED aw-tauri"    # the lock commit moves the aw-tauri pointer too
else
    # This pair was clean at preflight. Undo only our uncommitted relock on
    # abort (including EOF/q in confirm), so a retry is not blocked as dirty.
    restore_relock() {
        if [ "$(git hash-object "$LOCK" 2>/dev/null)" = "$relock_worktree" ] &&
            [ "$(git -C aw-tauri rev-parse :src-tauri/Cargo.lock 2>/dev/null)" = "$relock_index" ]; then
            git -C aw-tauri checkout -q HEAD -- src-tauri/Cargo.lock
        else
            warn "Cargo.lock changed after relocking; preserving working and staged edits"
        fi
    }
    # Capture even a failed cargo update so its partial changes can be undone.
    relock_status=0
    (cd aw-tauri/src-tauri && cargo update -q -p aw-server --precise "$SERVER_SHA") || relock_status=$?
    relock_worktree=$(git hash-object "$LOCK")
    relock_index=$(git -C aw-tauri rev-parse :src-tauri/Cargo.lock)
    trap restore_relock EXIT
    [ "$relock_status" = 0 ] || exit "$relock_status"
    stale=$(grep "aw-server-rust.git?branch=master#" "$LOCK" | grep -vc "#$SERVER_SHA" || true)
    if [ "$stale" != 0 ]; then
        echo "some aw-server-rust crates did not relock to ${SERVER_SHA:0:7}:" >&2
        grep -B3 "aw-server-rust.git?branch=master#" "$LOCK" | grep -E 'name|source' | grep -v "#$SERVER_SHA" >&2
        exit 1
    fi
    git -C aw-tauri diff --stat -- src-tauri/Cargo.lock | sed 's/^/    /'
    if confirm "commit in aw-tauri: \"build(deps): updated cargo locks\" (aw-server-rust -> ${SERVER_SHA:0:7})?"; then
        run aw-tauri add -- src-tauri/Cargo.lock
        relock_index=$relock_worktree
        run aw-tauri commit -q -m "build(deps): updated cargo locks

aw-server-rust -> $SERVER_SHA"
        trap - EXIT
        push_master aw-tauri
        LOCK_ALIGNED=1
    else
        # A dirty, uncommitted lock would pass the checker here and vanish in
        # CI. Restore it so the tree matches what will actually be built.
        restore_relock
        trap - EXIT
        warn "aw-tauri lock commit declined"
    fi
fi

# ---------------------------------------------------------------- 4. bundle

step "4/4 bundle: align, validate, commit"
WEBUI_ALIGNED=1
if webui_unknown; then
    echo "  [dry-run] would compare aw-webui in aw-server, aw-server-rust and aw-tauri after the nested bumps, and leave all three out of the commit if they differ"
elif ! same_webui; then
    WEBUI_ALIGNED=0
    warn "aw-server, aw-server-rust and aw-tauri would not have the same aw-webui; leaving all three pointers out of this commit"
fi
VERSION=""
if [ "$SERVER_SHA" != none ]; then
    VERSION=$(git -C aw-server-rust show "$SERVER_SHA:aw-server/Cargo.toml" | sed -n 's/^version = "\(.*\)"/\1/p' | head -1)
fi
if [ "$LOCK_ALIGNED" = 1 ] && [ "$WEBUI_ALIGNED" != 1 ]; then
    echo "  check_tauri_server.py skipped: it would fail on the different aw-webui commits"
elif [ "$LOCK_ALIGNED" = 1 ] && { [ "$PAIR_FIXED" = 1 ] || in_skip aw-server || held aw-server; }; then
    # The checker reads (and --sync moves) the checkouts, which are not the
    # pointers being committed here; the lock and aw-webui were compared at those above.
    echo "  check_tauri_server.py skipped: verified at the gitlinks instead (aw-server-rust $VERSION @ ${SERVER_SHA:0:7})"
elif [ "$LOCK_ALIGNED" = 1 ] && [ "$DRY" != 1 ] && webui_elsewhere; then
    echo "  check_tauri_server.py skipped: an aw-webui checkout is not at its parent's pointer, and the pointers were compared above"
elif [ "$LOCK_ALIGNED" = 1 ]; then
    if [ "$DRY" = 1 ]; then
        echo "  [dry-run] would run: check_tauri_server.py --sync && check_tauri_server.py $VERSION"
    else
        python3 scripts/check_tauri_server.py --sync | sed 's/^/  /'
        python3 scripts/check_tauri_server.py "$VERSION" | sed 's/^/  /'
    fi
else
    # Not aligned: --sync would check aw-server-rust back out at the lock's
    # old revision. Skip it, and do not commit a server pointer the Tauri
    # lock does not match — a release would fail check_tauri_server.py.
    warn "Tauri lock is NOT aligned with aw-server-rust ${SERVER_SHA:0:7}; skipping --sync and leaving the aw-server-rust and aw-tauri pointers out of this commit"
fi

CHANGED=""
for m in $DIRECT; do
    in_skip "$m" && continue
    case " $HELD " in *" $m "*) warn "$m: fast-forward was refused above; its pointer is left out of this commit"; continue ;; esac
    # Unaligned: neither pointer may move alone — a new aw-tauri whose lock
    # pins a different server revision fails check_tauri_server.py in CI.
    if [ "$LOCK_ALIGNED" != 1 ]; then case "$m" in aw-server-rust|aw-tauri) continue ;; esac; fi
    # Likewise for the web interface: the three move together or not at all.
    if [ "$WEBUI_ALIGNED" != 1 ]; then case "$m" in aw-server|aw-server-rust|aw-tauri) continue ;; esac; fi
    pointer_changed . "$m" && CHANGED="$CHANGED $m"
done
if [ -z "$CHANGED" ]; then
    echo "  no submodule pointers changed; nothing to commit"
else
    git diff --submodule=log -- $CHANGED | sed 's/^/    /'

    # Guard: every pointer we are about to commit must already be on GitHub,
    # otherwise the bundle's CI fails checking out an unpushed submodule SHA.
    NEED_PUSH=""
    for m in $CHANGED; do unpushed "$m" && NEED_PUSH="$NEED_PUSH $m"; done
    NEED_PUSH=$(push_order $NEED_PUSH)
    BLOCKED=0
    if [ -n "$NEED_PUSH" ]; then
        warn "these submodule commits are not on GitHub yet:$(printf ' %s' $NEED_PUSH)"
        if [ "$PUSH" = 1 ] && confirm "push them first, in this order:$(printf ' %s' $NEED_PUSH)?"; then
            for m in $NEED_PUSH; do run "$m" push -q origin master; echo "  $m: pushed $(git -C "$m" rev-parse --short HEAD)"; done
        else
            BLOCKED=1
        fi
    fi

    if [ "$BLOCKED" = 1 ]; then
        warn "bundle commit skipped: push the submodules above first, then re-run"
    elif confirm "commit in bundle: \"build(deps): updated submodules\" ($(echo $CHANGED | wc -w | tr -d ' ') pointer(s))?"; then
        run . add -- $CHANGED
        run . commit -q -m "build(deps): updated submodules"
        push_master .
    fi
fi

# Under --no-push (or declined pushes) say exactly what must be pushed, and
# in what order, so CI never sees a pointer to a commit it cannot fetch.
if [ "$DRY" = 0 ]; then
    TODO=""
    for m in $(git submodule --quiet foreach --recursive 'echo $displaypath'); do
        skipped "$m" && continue
        unpushed "$m" && TODO="$TODO $m"
    done
    if [ -n "$TODO" ] || unpushed .; then
        step "push order still required"
        n=0
        for m in $(push_order $TODO); do n=$((n+1)); echo "  $n. git -C $m push origin master"; done
        unpushed . && { n=$((n+1)); echo "  $n. git push origin master   # bundle, last"; }
    fi
fi

step "done"
echo "submodule branches after:"
./scripts/submodule-branch.sh 2>/dev/null | sed 's/^/  /'   # skipped modules may have no checkout
