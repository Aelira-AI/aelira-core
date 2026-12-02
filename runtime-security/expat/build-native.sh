#!/bin/sh
set -eu

# Run inside the frozen Ubuntu 26.04 builder on a native runner.
# The host architecture is asserted by the outer harness before Docker starts.
arch="$(dpkg --print-architecture)"
case "$arch" in arm64|amd64) ;; *) echo "Unsupported package architecture: $arch" >&2; exit 1 ;; esac
case "$(uname -m):$arch" in aarch64:arm64|x86_64:amd64) ;; *) echo "Container kernel/package architecture mismatch" >&2; exit 1 ;; esac
test "${AELIRA_EXPAT_HOST_ARCH:-}" = "$arch" || { echo "Native host architecture assertion missing or mismatched" >&2; exit 1; }
(cd /recipe && sha256sum -c patches.sha256)
umask 022
export TZ=UTC LC_ALL=C.UTF-8
if test "${AELIRA_EXPAT_PREINSTALLED_BUILD_DEPS:-0}" = 1; then
  # Build twice with the same already provisioned image and no network.
  command -v dpkg-source >/dev/null
  command -v quilt >/dev/null
else
  sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq dpkg-dev quilt devscripts >/work/tool-install.log 2>&1
fi
cd /work
if test -f /source-input/expat_2.7.4-1ubuntu0.4.dsc; then
  cp /source-input/expat_2.7.4-1ubuntu0.4.dsc .
  cp /source-input/expat_2.7.4.orig.tar.gz .
  cp /source-input/expat_2.7.4-1ubuntu0.4.debian.tar.xz .
  printf '%s\n' 'Using saved Ubuntu source inputs' >source-fetch.log
else
  apt-get source --download-only expat=2.7.4-1ubuntu0.4 >source-fetch.log 2>&1
fi
sha256sum -c /recipe/inputs.sha256
if test "${AELIRA_EXPAT_PREINSTALLED_BUILD_DEPS:-0}" != 1; then
  apt-get build-dep -y -qq ./expat_2.7.4-1ubuntu0.4.dsc >build-dep.log 2>&1
fi
dpkg-source -x expat_2.7.4-1ubuntu0.4.dsc >source-unpack.log 2>&1
cd expat-2.7.4
dpkg-checkbuilddeps
# Anchor archive metadata to the authenticated Ubuntu source release date.
# The local changelog date may be ahead of UTC wall time during preparation;
# dpkg-deb clamps newer mtimes but leaves earlier build-time mtimes unchanged.
export SOURCE_DATE_EPOCH="$(date -u -d "$(dpkg-parsechangelog -S Date)" +%s)"
# No Aelira patch is applied on top of 2.7.4-1ubuntu0.4. The Debian
# patch queue of 2.7.4-1ubuntu0.4 (verified in the pinned snapshot at
# https://snapshot.ubuntu.com/ubuntu/20261202T000000Z/pool/main/e/expat/
# expat_2.7.4-1ubuntu0.4.debian.tar.xz, sha256-pinned by inputs.sha256)
# lists debian/patches/CVE-2026-93990-1.patch, CVE-2026-93990-2.patch,
# CVE-2026-102633.patch and CVE-2026-77214.patch, alongside the newer CVE
# stack 0.4 adds — Ubuntu applied the same
# upstream fixes this recipe used to backport (see the table in README.md),
# so the historical copies in this directory (kept, manifest still verified
# by sha256sum -c patches.sha256 above) are no longer layered on: applying
# them on top would fail with "Reversed (or previously applied) patch" and
# the Ubuntu copies already carry the upstream regression tests.
{
  cat <<'EOF'
expat (2.7.4-1ubuntu0.4+aelira1) resolute; urgency=medium

  * Rebase on Ubuntu 2.7.4-1ubuntu0.4, whose own patch stack contains the
    upstream fixes for CVE-2026-93990, CVE-2026-102633 and CVE-2026-77214;
    the Aelira backports of those CVEs were upstreamed into Ubuntu and are
    no longer applied separately.
  * Retain Ubuntu's existing security patches and build configuration.

 -- Aelira <security@aelira.ai>  Mon, 12 Oct 2026 00:00:00 +0000

EOF
  cat debian/changelog
} >debian/changelog.new
mv debian/changelog.new debian/changelog
# dpkg-deb honors SOURCE_DATE_EPOCH; dpkg-source stores Debian file mtimes.
# Normalize those archive mtimes without changing any source file bytes.
find debian -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
dpkg-source -b . >../source-package-build.log 2>&1
DEB_BUILD_OPTIONS=parallel=4 dpkg-buildpackage -b -us -uc >../package-build.log 2>&1
make -C build check >../upstream-tests.log 2>&1
sha256sum "../libexpat1_2.7.4-1ubuntu0.4+aelira1_${arch}.deb" ../expat_2.7.4-1ubuntu0.4+aelira1.dsc ../expat_2.7.4-1ubuntu0.4+aelira1.debian.tar.xz >../output-sha256.txt
