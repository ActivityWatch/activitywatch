#!/usr/bin/env bash
# manylinux's Python 3.9 needs libcrypt.so.1, absent on Fedora without
# libxcrypt-compat. Each PyInstaller executable has its own library directory.
set -euo pipefail

if [ "$#" -ne 2 ] || [ ! -f "$1" ] || [ ! -d "$2" ]; then
    echo "Usage: $0 <build-host-libcrypt.so.1> <bundle-directory>" >&2
    exit 2
fi

source_library=$1
bundle=$2
runtimes=$(find "$bundle" -type f -name 'libpython*.so*' -exec dirname {} \; | sort -u)
if [ -z "$runtimes" ]; then
    echo "ERROR: no PyInstaller Python runtimes in $bundle" >&2
    exit 1
fi
while IFS= read -r runtime; do
    # Dereference the build-host symlink; its target name need not exist in
    # the bundle, and the loader specifically requests this SONAME.
    cp -L "$source_library" "$runtime/libcrypt.so.1"
done <<< "$runtimes"
