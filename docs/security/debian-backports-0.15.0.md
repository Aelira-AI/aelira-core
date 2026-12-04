# Rebuilt Debian Expat for 0.15.0

The API and development images run on Debian 13 (trixie). Debian has no fixed
trixie package for CVE-2026-137992 in `libexpat1`: the pinned image scanner
reports `libexpat1 2.9.0-1~deb13u1` as HIGH with no fixed version, and no DSA
covers it. Upstream merged the fix on 2026-11-27 toward milestone 2.12.0,
which no release has reached; Ubuntu carries the identical fix as a source
patch (USN-9276-1). From 0.15.0 the image build rebuilds Debian's own source
package with the fix and installs the result in the same build step that
first installs the stock package, so no image layer holds the unpatched
library. The rebuild machinery is the one described in the
[0.10.0 backport document](debian-backports-0.10.0.md).

| Package | Debian source | Rebuilt version | Fixes |
| --- | --- | --- | --- |
| `libexpat1` | `2.9.0-1~deb13u1` | `...+deb13u1+aelira1` | CVE-2026-137992 |

The recipe also builds the source's other two binary packages, `expat` and
`libexpat1-dev`; `install-backports.sh` replaces any of them that is
installed and refuses mixed versions, so the green image build proves no
other `expat` source package ships at the stock version. The Debian
`libexpat1-udeb` package is excluded at build time by the `noudeb` profile
(the source's Package-List marks it `profile=!noudeb`), mirroring how the
retired zlib recipe used `nobiarch`.

## The advisory and the patch

CVE-2026-137992 (CVSS v3.1 7.5 HIGH, CWE-407, published 2026-11-27; NVD
range libexpat through 2.11.0 — trixie ships 2.9.0): `defineAttribute()` in
`lib/xmlparse.c` guards its duplicate-name lookup with `if (value || isId)`,
so repeated non-ID `#IMPLIED`/`#REQUIRED` ATTLIST declarations for one element
in an internal DTD subset slip past it; each duplicate is then rescanned in
`storeAtts()`, so a crafted document forces quadratic CPU consumption.

Upstream commit
[`accoab524822d6191bc2ddbeeb7f01e0a56c37fc`](https://github.com/libexpat/libexpat/commit/accoab524822d6191bc2ddbeeb7f01e0a56c37fc)
("Fix incomplete attribute list duplicate detection", Sebastian Pipping,
merged 2026-11-27) drops the guard so the duplicate lookup runs on every
`defineAttribute()` call. It is merged for milestone 2.12.0, which is not
released, and Ubuntu applies the same change as a packaging patch in
USN-9276-1 rather than in a release either. The upstream diff was written
against a newer `defineAttribute()` whose surrounding declarations differ
(`bool` vs `XML_Bool`), so it is shipped here hand-rebased onto the 2.9.0
shape: `patches/CVE-2026-137992.patch` changes 10 lines of context into 9
inside that one function and applies to the quilt-applied tree with
`--fuzz=0` at offset 0. The rebase preserves the fix semantics exactly —
the same unconditional `lookup()` of `attId->name` in `type->defaultAttForName`
returning `1` on a hit, and the same `isId` handling moved outside it.

**Verified:** the hand-rebased patch applies at offset 0 with zero fuzz to
the dpkg-source tree with Debian's series applied, in the builder container,
before the package is built (the build refuses anything else). Ubuntu
USN-9276-1 shipping the identical fix corroborates the fix content.

**Not verified:** the upstream commit carries no OpenPGP signature; its
trust rests on the libexpat GitHub project over HTTPS and review of the
9-hunk-line diff.

## Where the sources come from

Every source file was fetched through the distribution's signed archive index
and is pinned by SHA-256 in `docker/debian-backports/expat/backport.conf`.

- The `.dsc`, upstream tarball and Debian packaging for `expat`
  `2.9.0-1~deb13u1` match the `Checksums-Sha256` in the `.dsc` itself, which
  was fetched through the trixie `main/source/Sources` index whose integrity
  is carried by the trixie `InRelease` — the same authentication chain as the
  0.10.0 recipes.
- The `.dsc` carries an inline OpenPGP signature by `carnil@debian.org`
  (RSA `4644409808C171E05531DDEE054CB8F31343CF44`, dated 2026-10-12). Debian
  developer keys are not in the archive keyring, so — as for the 0.9.13 and
  0.10.0 recipes — the signature was not independently verified; what binds
  these exact files to the archive is the checksum chain through the signed
  `Sources` index, which `dpkg-source` re-checks on every build.

## How this rebuild enters the image

Unlike libxml2, libX11 and libXrender — which arrive in the runtime stage —
`libexpat1` first enters the image in the `python-expat-base` stage, which
installs the pinned stock package to complete the CPython runtime closure.
The rebuild therefore replaces it inside that stage's own `RUN`, before the
layer that first installs it commits (the same install-in-one-`RUN` pattern
as 0.10.0), and the runtime stage's `install-backports.sh` run re-verifies
the same receipt alongside the other three packages. The pinned
`debian:trixie-slim` base carries no `libexpat1` of its own, so unlike the
retired zlib recipe this one needs no `preseeded` tolerance: no shipped
layer ever holds an unpatched `libexpat.so.1.13.0`.

`scripts/verify_final_python_packages.py expat` pins the installed
`libexpat1` to `2.9.0-1~deb13u1+aelira1`, checks `pyexpat` still reports
`expat_2.9.0`, and proves `pyexpat` resolves `libexpat.so.1` to
`/usr/lib/<multiarch>/libexpat.so.1.13.0`. `scripts/verify_debian_backports.ts`
requires exactly one image layer to carry that file with the receipt hash.

## What the patch proves, and what it does not

**Patch application and source review only.** These have no behavioural
control: this advisory is a CPU-exhaustion denial of service, so the only
meaningful control would be timing a quadratic parse before and after the
patch — impractical as a build gate — and the package's own test suite is
not run (builds use `nocheck`, as the other recipes do). The reviewed diff is
nine changed lines in one function with no header or symbol changes, so the
ABI and the symbols file are untouched by construction.

**Reachability.** None of this was shown to be reachable from user input in
this image. The application parses XML through CPython `pyexpat` with DTD
processing and external entities disabled and documents size- and
depth-limited, as the four sibling `libexpat1` dispositions in the
[0.9.12 advisories](known-unfixed-advisories-0.9.12.md) record; the rebuild
removes the need to rely on those arguments, as with the 0.10.0 rebuilds.
The consumers of the shared library in the API image are `pyexpat` and
`libfontconfig1` (its XML configuration parsing); `libxml2` and `libcups2t64`
do not link it (probed on the running production container, 2026-12-04, by
`DT_NEEDED` scan). Every consumer resolves `libexpat.so.1` to the rebuilt
library through the merged filesystem; the image checks enforce the receipt
hash on the installed file.

## Updating this rebuild

As with the other recipes: when Debian publishes a fixed trixie `expat`, the
scanner reports a fixed version, the inventory gate stops accepting the
rebuilt row, and installing the rebuild would be a downgrade, which the
install script refuses. Rebase the recipe on the new source — or drop it,
and the four sibling dispositions repin to it automatically — once the
Debian package carries the fix. When upstream 2.12.0 releases, rebase the
patch to the upstream original and drop the hand-rebase note.
