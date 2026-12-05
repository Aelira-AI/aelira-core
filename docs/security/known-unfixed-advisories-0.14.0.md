# Known unfixed advisories in v0.14.0

The v0.14.0 API image is built on Debian 13. The image scanner reports the
advisories below as HIGH. Neither has a fix in Debian trixie: the security
tracker lists both as vulnerable for `trixie` and for `trixie (security)`
at openssl 3.5.9-1~deb13u1, and the tracker records the trixie answer as
postponed, to be fixed along with a future update. They therefore cannot be
resolved by updating packages in the image. Each one is reviewed, listed
here, and accepted by the release gate only while its review is current
(`.trivy-unfixed-dispositions.json`, reviewed 2026-11-29, expires
2027-03-19). Every finding stays in the published scan reports.

## OpenSSL QUIC findings

The image ships OpenSSL as the TLS library behind the Python, Node and curl
clients and the Uvicorn listener. It runs no QUIC endpoint: no component
opens a QUIC connection and no UDP port is served, so the QUIC protocol
state the two advisories below affect is never allocated.

| CVE | Packages | Review | Rationale |
| --- | --- | --- | --- |
| CVE-2026-107494 | openssl, libssl3t64, openssl-provider-legacy | not_affected (vulnerable_code_not_in_execute_path) | Unbounded growth of the RETIRE_CONNECTION_ID frame sending queue in OpenSSL QUIC endpoint code. No QUIC connection is opened or accepted anywhere in the image, so the queue never exists. |
| CVE-2026-124709 | openssl, libssl3t64, openssl-provider-legacy | not_affected (vulnerable_code_not_in_execute_path) | Unbounded memory retention in the OpenSSL QUIC server for rejected streams. The image runs no QUIC server and no QUIC client, so the stream state is never allocated. |

## Retired from the v0.9.12 list

The fourteen MIT krb5 findings listed in
`known-unfixed-advisories-0.9.12.md` gained Debian trixie fixes: this
release moves the apt snapshot stamp to `20261128T000000Z` and installs
`krb5` 1.21.3-5+deb13u2, which fixes them, together with `gpgme1.0`
1.24.2-3+deb13u1, which fixes CVE-2026-129975. The corresponding
disposition rows are retired from `.trivy-unfixed-dispositions.json`
because the image now ships the fixed versions.
