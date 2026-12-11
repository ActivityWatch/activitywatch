#!/bin/bash
# Link the systemd user units shipped by the modules into ~/.config/systemd/user.
# Safe to run repeatedly; modules without a unit file are skipped with a warning.
# Preserve custom units, finish linking other modules, then report any refusals.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$unit_dir"
status=0

for module in "aw-server" "aw-watcher-afk"; do
    unit="$repo_root/$module/misc/${module}.service"
    if [ ! -f "$unit" ]; then
        echo "warning: $unit not found (is the $module submodule checked out?), skipping" >&2
        continue
    fi
    destination="$unit_dir/${module}.service"
    if [ -L "$destination" ] && { [ "$destination" -ef /dev/null ] || { [ -f "$destination" ] && [ ! -s "$destination" ]; }; }; then
        echo "error: refusing to replace $destination (service is masked)" >&2
        status=1
        continue
    fi
    if [ -e "$destination" ] && [ ! -L "$destination" ]; then
        echo "error: refusing to replace $destination (not a symlink)" >&2
        status=1
        continue
    fi
    if [ -L "$destination" ] && [ -e "$destination" ] && [ ! "$destination" -ef "$unit" ]; then
        echo "error: refusing to replace $destination (custom service symlink)" >&2
        status=1
        continue
    fi
    ln -sfn "$unit" "$destination"
    echo "linked $destination"
done
exit "$status"
