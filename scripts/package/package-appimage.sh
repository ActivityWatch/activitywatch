#!/bin/bash
set -euo pipefail

LINUXDEPLOY_VERSION="1-alpha-20251107-1"
LINUXDEPLOY_URL="https://github.com/linuxdeploy/linuxdeploy/releases/download/${LINUXDEPLOY_VERSION}/linuxdeploy-x86_64.AppImage"
LINUXDEPLOY_SHA256="c20cd71e3a4e3b80c3483cef793cda3f4e990aca14014d23c544ca3ce1270b4d"

APPIMAGETOOL_VERSION="1.9.1"
APPIMAGETOOL_URL="https://github.com/AppImage/appimagetool/releases/download/${APPIMAGETOOL_VERSION}/appimagetool-x86_64.AppImage"
APPIMAGETOOL_SHA256="ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0"

fetch_verified() {
    local url="$1"
    local dest="$2"
    local expected_sha256="$3"

    if ! wget -O "$dest" "$url"; then
        rm -f "$dest"
        return 1
    fi
    if ! printf '%s  %s\n' "$expected_sha256" "$dest" | sha256sum -c -; then
        rm -f "$dest"
        echo "ERROR: SHA-256 verification failed for $dest" >&2
        return 1
    fi
    chmod +x "$dest"
}

# pick the latest zip
# NOTE: this assumes that the latest built zip is the only zip in the directory
shopt -s nullglob
zips=(./dist/*.zip)
shopt -u nullglob
if (( ${#zips[@]} == 0 )); then
    echo "ERROR: no zip archive found in ./dist/" >&2
    exit 1
fi
ZIP_FILE=$(printf '%s\n' "${zips[@]}" | sort -r | sed -n '1p')
unzip "$ZIP_FILE"

# fetch deps
fetch_verified "$LINUXDEPLOY_URL" "linuxdeploy-x86_64.AppImage" "$LINUXDEPLOY_SHA256"
fetch_verified "$APPIMAGETOOL_URL" "appimagetool-x86_64.AppImage" "$APPIMAGETOOL_SHA256"

# create AppRun
cp "$(dirname "$0")/AppRun" activitywatch/AppRun
if [[ "${AW_RESEARCH_EDITION:-}" == "true" ]]; then
    sed -i 's/^app_name=activitywatch$/app_name=activitywatch-research/' activitywatch/AppRun
fi
chmod a+x ./activitywatch/AppRun

# build appimage
./linuxdeploy-x86_64.AppImage --appdir activitywatch --executable ./activitywatch/aw-qt --output appimage --desktop-file ./activitywatch/aw-qt.desktop --icon-file ./activitywatch/media/logo/logo.png --icon-filename activitywatch
APPIMAGE_FILE=$(ls -1 | grep AppImage | grep -i ActivityWatch)
# Deliberately unversioned: the AppImage has kept this exact name across
# releases so the stable download URL keeps working, e.g.
# https://github.com/ActivityWatch/activitywatch/releases/latest/download/activitywatch-linux-x86_64.AppImage
EDITION=""
if [[ "${AW_RESEARCH_EDITION:-}" == "true" ]]; then
    EDITION="-research"
fi
cp -v "$APPIMAGE_FILE" "./dist/activitywatch${EDITION}-linux-x86_64.AppImage"
