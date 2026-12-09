#!/bin/bash
# Link the systemd user units shipped by the modules into ~/.config/systemd/user.
# Safe to run repeatedly; modules without a unit file are skipped with a warning.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$unit_dir"

for module in "aw-server" "aw-watcher-afk"; do
    unit="$repo_root/$module/misc/${module}.service"
    if [ ! -f "$unit" ]; then
        echo "warning: $unit not found (is the $module submodule checked out?), skipping" >&2
        continue
    fi
    ln -sfn "$unit" "$unit_dir/${module}.service"
    echo "linked $unit_dir/${module}.service"
done
