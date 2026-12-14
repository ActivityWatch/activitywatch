#!/usr/bin/bash

# Fail fast
set -e
# Verbose commands for CI verification
set -x

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERSION="$("$SCRIPT_DIR/getversion.sh")"
# Strip the research tag suffix: the edition gets its own filename token, and
# a bare "-research" in the Debian version field would parse as a revision.
VERSION="${VERSION%-research}"
VERSION_NUM="${VERSION#v}"
# Validate before using the tag in paths, sed replacements or privileged cleanup.
if [[ ! $VERSION_NUM =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.dev-[0-9a-z]+)?$ ]]; then
    echo "Unsafe or unsupported version: $VERSION" >&2
    exit 1
fi
EDITION=""
if [[ $AW_RESEARCH_EDITION == "true" ]]; then
    EDITION="-research"
fi
# Debian sorts "0.14.0b5" above "0.14.0"; a tilde before the pre-release
# marker sorts it below, so a beta/rc .deb upgrades to the final release.
# Dev builds after a final tag (0.14.0.dev-<hash>) are newer and keep no tilde.
# Keep epoch 1 on ALL future builds: it migrates users from the old, incorrectly
# ordered epoch-0 beta versions (e.g. 0.14.4b1) to both the next beta and final.
# The epoch is control metadata only; staging and download names stay unchanged.
DEB_UPSTREAM="$(echo "$VERSION_NUM" | sed -E 's/^([0-9]+(\.[0-9]+)*)(a|b|rc)([0-9])/\1~\3\4/')"
# dpkg splits a version at its last hyphen, so ".dev-<hash>" would make the
# hash the Debian revision and order two nightlies by hash. Put the commit
# time ahead of the hash instead (0.14.0.dev+<unix-time>.<hash>): newer
# commits sort higher. SOURCE_DATE_EPOCH overrides the commit time.
if [[ $DEB_UPSTREAM =~ ^(.*)\.dev-([0-9a-z]+)$ ]]; then
    DEV_BASE="${BASH_REMATCH[1]}"
    DEV_HASH="${BASH_REMATCH[2]}"
    DEV_TIME="${SOURCE_DATE_EPOCH:-$(git -C "$SCRIPT_DIR" log -1 --format=%ct 2>/dev/null || true)}"
    if [[ ! $DEV_TIME =~ ^[0-9]+$ ]]; then
        echo "Cannot order dev build $VERSION: no commit time (set SOURCE_DATE_EPOCH)" >&2
        exit 1
    fi
    DEB_UPSTREAM="${DEV_BASE}.dev+${DEV_TIME}.${DEV_HASH}"
fi
DEB_VERSION="1:${DEB_UPSTREAM}"
echo "Version (with v): $VERSION"
echo "Version (without v): $VERSION_NUM"
echo "Debian version: $DEB_VERSION"
PKGDIR="activitywatch_$VERSION_NUM"

# Package tools
sudo apt-get install sed jdupes wget

if [ -d "$PKGDIR" ]; then
    sudo rm -rf -- "$PKGDIR"
fi

# .deb meta files
mkdir -p $PKGDIR/DEBIAN
# activitywatch's install location
mkdir -p $PKGDIR/opt
# Allows aw-qt to autostart.
mkdir -p $PKGDIR/etc/xdg/autostart
# Allows users to manually start aw-qt from their start menu.
mkdir -p $PKGDIR/usr/share/applications

# While storing the control file in a variable here, dumping it in a file is so unnecessarily
# complicated that it's easier to just dump move and sed.
cp ./scripts/package/deb/control $PKGDIR/DEBIAN/control
sed -i "s/SCRIPT_VERSION_HERE/${DEB_VERSION}/" $PKGDIR/DEBIAN/control

# Verify the file content
cat $PKGDIR/DEBIAN/control
# The entire opt directory (should) consist of dist/activitywatch/*

cp -r dist/activitywatch/ $PKGDIR/opt/

# Hard link duplicated libraries
# (I have no idea what this is for)
jdupes -L -r -S -Xsize-:1K $PKGDIR/opt/

sudo chown -R root:root $PKGDIR

# Prepare the .desktop file
sudo sed -i 's!Exec=aw-qt!Exec=/opt/activitywatch/aw-qt!' $PKGDIR/opt/activitywatch/aw-qt.desktop
sudo cp $PKGDIR/opt/activitywatch/aw-qt.desktop $PKGDIR/etc/xdg/autostart/
sudo cp $PKGDIR/opt/activitywatch/aw-qt.desktop $PKGDIR/usr/share/applications/

dpkg-deb --build $PKGDIR
sudo mv activitywatch_${VERSION_NUM}.deb dist/activitywatch${EDITION}-${VERSION}-linux-x86_64.deb
