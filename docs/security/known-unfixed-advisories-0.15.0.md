# Known unfixed advisories in v0.15.0

The v0.15.0 API image is built on Debian 13. The image scanner reports the
advisories below as HIGH with no fixed version available in Debian trixie,
and none can be resolved by updating packages inside the pinned image. Each
is reviewed, recorded here, and accepted by the release gate only while its
review is current (`.trivy-unfixed-dispositions.json`, reviewed 2026-12-04,
reviews 2026-12-04 and 2026-12-08, review window closing 2027-02-02). All of them remain visible in the
published scan reports.

## ImageMagick (7.1.1.43+dfsg1-1+deb13u15)

Upstream fixed the earlier eight advisories in 7.1.2-36 and the two December
2026 advisories (CVE-2026-151153 and CVE-2026-151767) in 7.1.2-38. Debian
trixie ships 7.1.1.43+dfsg1-1+deb13u15, its tracker lists the source package
as affected with no fixed version, and no DSA exists. Issue [1078](https://github.com/Aelira-AI/aelira-core/issues/1078)
tracks the upgrade and closes when a Debian trixie build carrying the upstream
fixes is available to the pinned snapshot.

ImageMagick runs only inside LaTeXML's `latexmlpost`, on graphics embedded in
authored LaTeX. The shipped `/etc/ImageMagick-7/policy.xml` denies every
coder except `{PNG,JPEG,JPG}` read-write and `{EPS,PDF,PAM}` read, and the
document validator's magic-byte allowlist (png, jpeg, gif, webp, pdf, html,
xml, latex) rejects other inputs before ImageMagick is invoked; upload
routes that handle images use Pillow, not ImageMagick.

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-140370 | `imagemagick`, `imagemagick-7-common`, `imagemagick-7.q16`, `libimage-magick-perl`, `libimage-magick-q16-perl`, `libmagickcore-7.q16-10`, `libmagickwand-7.q16-10` | Not affected — `vulnerable_code_not_in_execute_path` | Heap overflow in the MAC (MacroImage) decoder. The MAC coder is denied by the shipped policy; `.mac` bytes are rejected by the document validator's magic-byte allowlist before ImageMagick runs, and no application code names the MAC format. The vulnerable decoder cannot be entered. |
| CVE-2026-140374 | the same seven packages | Affected — resource-limit containment | MSVG resource exhaustion. The MSVG parser is compiled into `libMagickCore`, so no policy denies the code's presence; the policy does deny the SVG/MVG coders, closing the file-driven entry point. Residual exposure is bounded by in-policy resource limits — memory 256MiB, map 512MiB, disk 1GiB, time 50s, 2 threads, list length 32 — `MAGICK_TIME_LIMIT=50`, the 60-second `latexmlpost` timeout, and the worker container's memory limit. Denial of service only, no integrity or confidentiality impact; accepted pending the 7.1.2-36 upgrade, on the containment pattern recorded for CVE-2026-109260. |
| CVE-2026-140372 | the same seven packages | Not affected — `vulnerable_code_not_in_execute_path` | Heap over-read in the HEIC decoder. The HEIC/HEIF coder is denied by the shipped policy and HEIC container bytes are rejected by the document validator's magic-byte allowlist before ImageMagick runs, so the decoder cannot be entered. |
| CVE-2026-140373 | the same seven packages | Affected — sandbox containment | Heap overflow in the PostScript decoder. `EPS` and `PDF` reads are policy-permitted by design on the LaTeXML graphics path, so the decoder is reachable from crafted authored documents; execution is confined to the LaTeX sandbox (`MAGICK_TIME_LIMIT=50`, the 60-second `latexmlpost` timeout, the policy resource limits above, and the worker container memory limit), on the containment pattern recorded for CVE-2026-109260 and CVE-2026-140374. Accepted pending the 7.1.2-36 upgrade. |
| CVE-2026-140378 | the same seven packages | Not affected — `vulnerable_code_not_in_execute_path` | Uninitialized pointer dereference in the MSL decoder. MSL is entered only through an explicit `msl:` specifier or script file, which no application code names; the shipped policy denies the coder and the magic-byte allowlist rejects other inputs before ImageMagick runs. |
| CVE-2026-140360 | the same seven packages | Affected — resource-limit containment | Policy bypass in sub image search: a missing check lets the operation exceed the configured time limit, causing resource-consumption denial of service. Any overrun is bounded by `MAGICK_TIME_LIMIT=50`, the 60-second `latexmlpost` timeout, the policy resource limits above (memory 256MiB, map 512MiB, disk 1GiB, time 50s, 2 threads, list length 32), and the worker container memory limit. Denial of service only, no integrity or confidentiality impact; accepted pending the 7.1.2-36 upgrade, on the containment pattern recorded for CVE-2026-140374. |
| CVE-2026-140363 | the same seven packages | Not affected — `vulnerable_code_not_in_execute_path` | Heap buffer overflow in the EXR decoder, triggered by an EXR image with large dimensions. The EXR coder is denied by the shipped policy and EXR container bytes are rejected by the document validator's magic-byte allowlist before ImageMagick runs, so the decoder cannot be entered. |
| CVE-2026-140364 | the same seven packages | Not affected — `vulnerable_code_not_in_execute_path` | Heap buffer over-write in the ICON decoder via crafted ICON images. The ICON coder is denied by the shipped policy and ICON container bytes are rejected by the document validator's magic-byte allowlist before ImageMagick runs, so the decoder cannot be entered. |
| CVE-2026-151153 | the same seven packages | Not affected — `vulnerable_code_not_in_execute_path` | Infinite loop in `ReadFITSImage()` (`coders/fits.c`) via crafted compressed FITS images. The FITS coder is denied by the shipped policy (`rights="none" pattern="*"`) and FITS bytes are rejected by the document validator's magic-byte allowlist before ImageMagick runs, so the decoder cannot be entered. Reviewed 2026-12-19. |
| CVE-2026-151767 | the same seven packages | Not affected — `vulnerable_code_not_in_execute_path` | Uncontrolled resource consumption in the MVG decoder (`DrawPatternPath()`) via crafted MVG pattern tiles. The MVG coder is denied by the shipped policy (`rights="none" pattern="*"`) and MVG inputs are rejected by the document validator's magic-byte allowlist before ImageMagick runs, so the decoder cannot be entered. Reviewed 2026-12-19. |

## dpkg (`dpkg` 1.22.22)

| CVE | Package | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-91094 | `dpkg` | Not affected — `vulnerable_code_not_present` | Directory traversal in `dpkg-source` when unpacking 3.0 (quilt) Debian source packages with crafted `.pc` symlinks. Only base `dpkg` is installed in the runtime image; `dpkg-dev` and `dpkg-source` are not present, and the application never unpacks Debian source packages. Reviewed 2026-12-19. |

## MIT Kerberos 5 (`libgssapi-krb5-2`, `libk5crypto3`, `libkrb5-3`, `libkrb5support0` 1.21.3-5+deb13u2)

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-137717 | `libgssapi-krb5-2`, `libk5crypto3`, `libkrb5-3`, `libkrb5support0` | Not affected — `vulnerable_code_not_present` | Stack exhaustion in the MIT krb5 KDC when handling an `AS-REQ` with many padata elements (fixed upstream in 1.22.4; no Debian trixie fix yet). Only the krb5 client libraries are installed as transitive `curl`/GnuTLS dependencies; no KDC server binary or service is installed in the image. Reviewed 2026-12-19. |
| CVE-2026-144713 | `libgssapi-krb5-2`, `libk5crypto3`, `libkrb5-3`, `libkrb5support0` | Not affected — `vulnerable_code_not_in_execute_path` | Cross-realm Kerberos `auth_to_local` principal mapping bypass (fixed upstream in 1.22.4; no Debian trixie fix yet; tracked at [#1159](https://github.com/Aelira-AI/aelira-core/issues/1159)). Aelira Core uses zero Kerberos authentication, realms, or `auth_to_local` rules. Reviewed 2026-12-22. |
| CVE-2026-144715 | `libgssapi-krb5-2`, `libk5crypto3`, `libkrb5-3`, `libkrb5support0` | Not affected — `vulnerable_code_not_present` | Integer overflow in MIT krb5 `kadmind` set-key administrative handling (fixed upstream in 1.22.4; no Debian trixie fix yet; tracked at [#1169](https://github.com/Aelira-AI/aelira-core/issues/1169)). Only the krb5 client libraries are installed as transitive `curl`/GnuTLS dependencies; no `kadmind` or `krb5-admin-server` binary is installed in the image. Reviewed 2026-12-23. |

## Perl Clone (`libclone-perl` 0.47-1+b1)

Tracked at [#1187](https://github.com/Aelira-AI/aelira-core/issues/1187). Upstream CPAN `Clone` fixed both issues in `0.53`; Debian trixie ships `0.47-1+b1` with no fixed version available yet.

| CVE | Package | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-151077 | `libclone-perl` | Not affected — `vulnerable_code_not_in_execute_path` | Use-after-free in CPAN `Clone` before `0.53` when cloning Perl `threads::shared` arrays past recursion limits. `libclone-perl` is installed only as a transitive Perl/TeX Live tool dependency; no Perl process in Aelira Core clones untrusted or `threads::shared` structures. Reviewed 2026-12-26. |
| CVE-2026-151078 | `libclone-perl` | Not affected — `vulnerable_code_not_in_execute_path` | Use-after-free and type confusion in CPAN `Clone` before `0.53` when a tied `FETCH` frees a source during `Clone::clone`. `libclone-perl` is installed only as a transitive Perl/TeX Live tool dependency; no Perl process in Aelira Core invokes `Clone::clone` on untrusted or tied inputs. Reviewed 2026-12-26. |

## Mozilla NSS (`libnss3` 2:3.110-1+deb13u5)

Tracked at [#1169](https://github.com/Aelira-AI/aelira-core/issues/1169). Debian trixie ships `2:3.110-1+deb13u5` with no fixed version available yet.

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-149235 | `libnss3` | Affected — accepted pending Debian trixie fix (expires `2027-02-02`) | Race-condition use-after-free (denial of service) in Mozilla NSS libraries. In the API image, `libnss3` is installed only as a Playwright Chromium Linux certificate-store dependency (Chromium uses BoringSSL for TLS) and Poppler PDF signature dependency; no NSS network daemon is exposed and any worker crash is contained by job isolation and container restarts. Reviewed 2026-12-23. |

## GNU C Library (`libc-bin`, `libc6` 2.41-12+deb13u6)

Tracked at [#1159](https://github.com/Aelira-AI/aelira-core/issues/1159). Debian trixie ships `2.41-12+deb13u6` with no fixed version available yet.

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-146838 | `libc-bin`, `libc6` | Not affected — `vulnerable_code_not_in_execute_path` | Heap buffer overflow in `wcrtomb()`/`wcsrtombs()` due to `MB_CUR_MAX=1` under the `CP1255` (`yi_US`) locale (`GLIBC-SA-2026-0036`). The API container runs under `C.UTF-8`/`C` with no `yi_US` locale installed or selected, so the vulnerable locale path cannot be entered. Reviewed 2026-12-22. |

## SQLite (`libsqlite3-0` 3.46.1-7+deb13u2)

Tracked at [#1153](https://github.com/Aelira-AI/aelira-core/issues/1153). Debian trixie ships `3.46.1-7+deb13u2` with no fixed version available yet. Aelira Core uses PostgreSQL for persistence, never opens untrusted SQLite database files, and never uses the SQLite FTS5 extension (`libsqlite3-0` is installed only as a transitive OS and Python stdlib dependency).

| CVE | Package | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-154739 | `libsqlite3-0` | Not affected — `vulnerable_code_not_in_execute_path` | Heap buffer overflow in FTS5 `fts5ExprNearIsMatch()` via crafted `NEAR` queries on FTS5 tables (`pgsz=65536`). Aelira Core runs on PostgreSQL, never opens untrusted SQLite files, and does not use FTS5. Reviewed 2026-12-21. |
| CVE-2026-154740 | `libsqlite3-0` | Not affected — `vulnerable_code_not_in_execute_path` | Heap buffer overflow in FTS5 `fts5MergePrefixLists()` via malformed FTS5 indexes and prefix `MATCH` queries. Aelira Core runs on PostgreSQL, never opens untrusted SQLite files, and does not use FTS5. Reviewed 2026-12-21. |

## Pillow (`pillow` 13.0.0)

Tracked at [#1157](https://github.com/Aelira-AI/aelira-core/issues/1157). PyPI's latest Pillow release is `13.0.0` with no patched release available yet. Ignored in `pip-audit` (`--ignore-vuln CVE-2026-137940`) pending upstream fix, review window closing `2027-02-02`.

| CVE | Package | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-137940 | `pillow` | Not affected — `vulnerable_code_not_in_execute_path` | Integer overflow (`INT32_MIN / -1`) in `PIL.ImageMath` (`DIV_I`/`MOD_I` in `src/_imagingmath.c`) on crafted mode-`I` TIFFs (Medium, CVSS 4.7, DoS only). Verified via `git grep ImageMath src/`: Aelira Core never imports or invokes `PIL.ImageMath`. Reviewed 2026-12-22. |

## cups (`libcups2t64` 2.4.10-3+deb13u2)

| CVE | Package | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-34990 | `libcups2t64` | Not affected — `vulnerable_code_not_present` | Local race exploit in the `cupsd` daemon. The image installs no CUPS daemon: `cups`, `cups-daemon` and `cups-bsd` are absent and only the client library `libcups2t64` is present, pulled in by the texlive chain. A live probe of the running API container (2026-12-04) found no `cupsd` binary on `PATH`, no `cupsd` process, and no listener other than the Docker DNS resolver and the application's uvicorn on `:8000`. Same package and justification as CVE-2026-34980 in the [0.9.12 advisories](known-unfixed-advisories-0.9.12.md). Issue [1080](https://github.com/Aelira-AI/aelira-core/issues/1080) tracks a fixed Debian trixie upload; the upstream CUPS fix version was not re-verified during this review and is deliberately not cited. |

## Expat rebuild re-pins four sibling rows

The rebuild recorded in the [0.15.0 backport document](debian-backports-0.15.0.md)
moves installed `libexpat1` to `2.9.0-1~deb13u1+aelira1`. The four existing
not-affected dispositions for `libexpat1` (CVE-2026-113351, CVE-2026-115506,
CVE-2026-117610, CVE-2026-118370, reviewed in the
[0.9.12 advisories](known-unfixed-advisories-0.9.12.md)) keep their
justifications unchanged and re-pin in place to the rebuilt version. CVE-2026-137992 itself leaves this
document's scope: the rebuild gives it a receipt-bound fix, so the scanner
reports it Patched.

## Distro python3.13 tarfile/zipfile CLI (`python3.13` 3.13.5-2+deb13u5)

Reported by the scanner 2026-12-05 with no fixed version in the pinned apt
snapshot. Reviewed 2026-12-05, review window closing 2027-01-12.

The advisory describes privilege escalation through the `python -m tarfile` /
`python -m zipfile` command-line entry points: on a failed decompression the
CLI writes an extraction script that can shadow a stdlib module for later
runs of the same interpreter
([cpython#161705](https://github.com/python/cpython/issues/161705)). Entering
the vulnerable code requires invoking the distro `python3.13` interpreter's
tarfile or zipfile CLI on an attacker-controlled archive. The image's
application runtime is the python.org 3.14 build under `/usr/local` — every
application module path the Dockerfile installs and runs resolves under
`/usr/local/lib/python3.14/` — and the distro `python3.13` packages exist
only as a system-tool dependency. No process in the image executes
`python3.13 -m tarfile` or `python3.13 -m zipfile`, so the vulnerable CLI
path is never entered.

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-115791 | `python3.13`, `python3.13-minimal`, `libpython3.13-minimal`, `libpython3.13-stdlib` | Not affected — `vulnerable_code_not_in_execute_path` | Privilege escalation via stdlib shadowing on failed `python -m tarfile`/`python -m zipfile` extraction. Requires running the distro `python3.13` CLI on attacker-controlled archives; the application runtime is python.org 3.14 under `/usr/local` and no process invokes `python3.13 -m tarfile` or `python3.13 -m zipfile`. Reviewed 2026-12-05. |

## JSON::XS (`libjson-xs-perl` 4.040-1~deb13u1)

Reported by the scanner 2026-12-05: five HIGH decode-path resource flaws in
JSON::XS before 4.05 — memory exhaustion, leak and stack exhaustion around
the `allow_tags`, `incr_parse`, `decode_hv`, `decode_str` and `encode_rv`
paths. Debian trixie ships 4.040 with no fixed version and no DSA, so the
pinned snapshot carries 4.040-1~deb13u1. Reviewed 2026-12-05, review window
closing 2027-01-12.

Reported by the scanner 2026-12-10: two further HIGH flaws in the JSON::XS
incremental parsing API — CVE-2026-129113 (buffer-length underflow in
incr_skip after a top-level number) and CVE-2026-129114 (one-byte heap write
when appending a one-byte chunk in incr_parse). Both are fixed upstream only
in 4.05; Debian trixie has no fixed version, so the pinned snapshot still
carries 4.040-1~deb13u1. They fall under the same reachability analysis as
the 2026-12-05 batch. Reviewed 2026-12-10, review window closing 2027-01-12.

`libjson-xs-perl` is present in the image only as a TeX Live tool dependency
of the LaTeX pipeline. The flaws are reachable only from a Perl process that
hands attacker-controlled JSON to JSON::XS's decoder; no Perl process in the
image decodes untrusted JSON — the application decodes JSON in Python, and
the TeX Live Perl tools consume only the files of the authored document
pipeline, never JSON input. The vulnerable decode paths cannot be entered.

| CVE | Package | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-124536 | `libjson-xs-perl` | Not affected — `vulnerable_code_not_in_execute_path` | JSON::XS before 4.05 decode-path resource flaw; the module ships only as a TeX Live tool dependency and no Perl process in the image decodes untrusted JSON. Reviewed 2026-12-05. |
| CVE-2026-124539 | `libjson-xs-perl` | Not affected — `vulnerable_code_not_in_execute_path` | JSON::XS before 4.05 decode-path resource flaw; the module ships only as a TeX Live tool dependency and no Perl process in the image decodes untrusted JSON. Reviewed 2026-12-05. |
| CVE-2026-124540 | `libjson-xs-perl` | Not affected — `vulnerable_code_not_in_execute_path` | JSON::XS before 4.05 decode-path resource flaw; the module ships only as a TeX Live tool dependency and no Perl process in the image decodes untrusted JSON. Reviewed 2026-12-05. |
| CVE-2026-124541 | `libjson-xs-perl` | Not affected — `vulnerable_code_not_in_execute_path` | JSON::XS before 4.05 decode-path resource flaw; the module ships only as a TeX Live tool dependency and no Perl process in the image decodes untrusted JSON. Reviewed 2026-12-05. |
| CVE-2026-129115 | `libjson-xs-perl` | Not affected — `vulnerable_code_not_in_execute_path` | JSON::XS before 4.05 decode-path resource flaw; the module ships only as a TeX Live tool dependency and no Perl process in the image decodes untrusted JSON. Reviewed 2026-12-05. |
| CVE-2026-129113 | `libjson-xs-perl` | Not affected — `vulnerable_code_not_in_execute_path` | JSON::XS before 4.05 corrupts the incremental buffer length in `incr_skip` after a top-level number, so a later `incr_text` read can hit perl's uncatchable out-of-memory exit; the module ships only as a TeX Live tool dependency and no Perl process in the image decodes untrusted JSON or uses the incremental parsing API. Reviewed 2026-12-10. |
| CVE-2026-129114 | `libjson-xs-perl` | Not affected — `vulnerable_code_not_in_execute_path` | JSON::XS before 4.05 writes one byte past a heap buffer when appending a one-byte chunk in `incr_parse`; the module ships only as a TeX Live tool dependency and no Perl process in the image decodes untrusted JSON or uses the incremental parsing API. Reviewed 2026-12-10. |

## PyMuPDF 2.x trio (bundled MuPDF)

Recorded 2026-12-07 during the 0.15.0 issue triage. Unlike the sections
above, this is a dependency-owned disclosure rather than a Debian trixie
scanner disposition: the pinned `PyMuPDF==2.0` — with `pymupdf-layout==2.0`
and `pymupdf4llm==2.0` — carries MuPDF compiled into its wheel, so the
exposure is resolved by adopting a fixed upstream wheel, not by a Debian
upload. It has no row in `.trivy-unfixed-dispositions.json` and no accepted
gate disposition. Issue
[755](https://github.com/Aelira-AI/aelira-core/issues/755) tracks the
adoption and closes when a PyMuPDF release whose bundled MuPDF is 1.28.7 or
later has been verified and shipped.

Upstream fixed CVE-2026-112036 (double-free) in MuPDF 1.28.7, released
2026-11-28 (upstream bug 709768). Wheel forensics during the #755 review
verified that the MuPDF bundled in the pinned 2.0 wheels is older than
1.28.7. PyMuPDF 2.2 exists on PyPI, but its bundled MuPDF version has not
been verified, so the pin is deliberately not moved: adopting 2.2 without
verifying the bundled version would ship an unverified security claim. No
mitigation is claimed for this component.

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-112036 | `PyMuPDF`, `pymupdf-layout`, `pymupdf4llm` (wheel-bundled MuPDF) | Resolved post-0.15.0 (`PyMuPDF==2.3` bundles MuPDF `1.28.7`) | Double-free in MuPDF before 1.28.7 (upstream bug 709768, fix released 2026-11-28). Shipped 0.15.0 pinned `PyMuPDF==2.0` (MuPDF `< 1.28.7`). Wheel forensics on 2026-12-24 verified that `pymupdf-2.3-cp311-abi3-manylinux_2_28_aarch64.whl` and `pymupdf-2.3-cp311-abi3-manylinux_2_28_x86_64.whl` both bundle `libmupdf.so.28.7` (`MuPDF 1.28.7`), adopted in [#1171](https://github.com/Aelira-AI/aelira-core/issues/1171) (refs [#755](https://github.com/Aelira-AI/aelira-core/issues/755)). |

## FreeType (presence unverified)

Recorded 2026-12-07 with the PyMuPDF section above. FreeType
CVE-2026-95512 and CVE-2026-50811 are fixed upstream in FreeType 2.15.0.
Which FreeType copies the shipped artifacts carry — `freetype-py==2.5.1` is
a binding to a FreeType library resolved at runtime, and third-party wheels
can bundle their own `libfreetype` — and whether any of them is older than
2.15.0, has not been verified. No affected or not-affected disposition is
claimed here; the section records the open verification gap so the
advisories are visible in the 0.15.0 disclosure rather than silently
absent. Presence verification is tracked by issue
[755](https://github.com/Aelira-AI/aelira-core/issues/755).

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-95512 | FreeType copies shipped in the image (unenumerated) | Unverified — vulnerable presence not established | Fixed upstream in FreeType 2.15.0. The FreeType copies shipped in the image and their versions are unverified as of 2026-12-07, so neither exposure nor containment can be stated. Verification tracked at issue [755](https://github.com/Aelira-AI/aelira-core/issues/755). |
| CVE-2026-50811 | FreeType copies shipped in the image (unenumerated) | Unverified — vulnerable presence not established | Fixed upstream in FreeType 2.15.0. The FreeType copies shipped in the image and their versions are unverified as of 2026-12-07, so neither exposure nor containment can be stated. Verification tracked at issue [755](https://github.com/Aelira-AI/aelira-core/issues/755). |
