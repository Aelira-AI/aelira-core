#!/bin/bash
set -euo pipefail

# Online, signed-APT preparation. /source-input and /provenance are writable.
# Every network step names itself on the container stream, carries its own
# timeout, and tees its output to the stream as well as to its provenance
# log, so a slow or stalled mirror is bounded and visible instead of silent.
# The completion marker below is this script's last action: the acceptance
# harness treats the marker, not the container exit, as success, because a
# leftover child wedged in-kernel on a degraded archive.ubuntu.com socket
# has been observed to hold an attached docker run open long after every
# step here had completed (issue #1035).
arch="$(dpkg --print-architecture)"
test "${AELIRA_EXPAT_HOST_ARCH:-}" = "$arch"
case "$(uname -m):$arch" in aarch64:arm64|x86_64:amd64) ;; *) exit 1 ;; esac
# Index diet for amd64 (issue #1053): binary indexes keep the base-image
# component set (quilt and devscripts, both build inputs, ship in universe),
# while SOURCE indexes are restricted to main -- the only source package
# this recipe resolves is expat 2.7.4-1ubuntu0.5 (resolute-security and
# resolute-updates pockets). A blanket deb-src over every component made
# each update below carry the universe and multiverse source indexes
# (~16 MB and ~2 MB compressed) that nothing here reads, which is what
# pushed the pinned-snapshot update past its bound on slow snapshot
# windows. Trim the stanzas to main, then re-add the remaining components
# as binary-only stanzas. The trim and re-add run ONLY on the amd64
# ubuntu.com layout: the arm64 ports file carries the same Components
# string, and applying the trim there removed the universe BINARY indexes
# as well, so the arm64 tool install died with the error "Package quilt
# has no installation candidate" in run 45626985603. arm64 keeps the
# stock stanza layout for binaries and gets its source from the pinned
# stanza appended after the tool install below.
if grep -q '^URIs: http://archive.ubuntu.com/ubuntu/$' /etc/apt/sources.list.d/ubuntu.sources; then
  sed -i -e 's/^Types: deb$/Types: deb deb-src/' -e 's/^Components: main universe restricted multiverse$/Components: main/' /etc/apt/sources.list.d/ubuntu.sources
  cat >> /etc/apt/sources.list.d/ubuntu.sources <<'AELIRA-BINARY-REST'

Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: resolute resolute-updates resolute-backports
Components: restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: http://security.ubuntu.com/ubuntu/
Suites: resolute-security
Components: restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
AELIRA-BINARY-REST
fi

export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C

# Turn a degraded mirror fetch into a bounded, retried failure: 20 seconds
# per connection attempt on either transport (the pinned snapshot is https;
# with only the http key set it sat on apt's 300-second default), five
# attempts per URI. Note the option key: Acquire::Retries is the key
# documented in apt.conf(5), and apt silently ignores keys it does not
# define -- the previous APT::Acquire::Retries spelling was such a key, so
# apt retried nothing at this layer and every step below leaned solely on
# its outer timeout. Acquire::Retries::Delay is honored only by builds
# that define it and ignored elsewhere.
apt_opts=(-o Acquire::Retries=5 -o Acquire::Retries::Delay=10 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20)

# run_step <label> <timeout-seconds> <provenance-log> <command...>
# The provenance log keeps its existing name and contract; the same output
# also reaches the container stream so the console shows the running step.
run_step() {
  local label=$1 limit=$2 log=$3 status=0
  shift 3
  echo "expat-prepare: $label: starting (timeout ${limit}s)"
  timeout -k 30 "$limit" "$@" 2>&1 | tee "$log" || status=$?
  if (( status != 0 )); then
    echo "expat-prepare: $label: FAILED with status $status" >&2
    tail -n 20 "$log" >&2 || true
    exit "$status"
  fi
  echo "expat-prepare: $label: done"
}

# apt_opts gains the outage fallback flag below; source_index records which
# source acquisition path this run takes: 1 = pinned source indexes (the
# norm), 0 = snapshot pool files fetched directly because the source
# indexes refused. Both paths end at the same reviewed inputs.sha256.
source_index=1

# try_step shares run_step's shape but returns the status instead of
# aborting, so a bounded fallback can follow a failed step.
try_step() {
  local label=$1 limit=$2 log=$3 status=0
  shift 3
  echo "expat-prepare: $label: starting (timeout ${limit}s)"
  timeout -k 30 "$limit" "$@" 2>&1 | tee "$log" || status=$?
  if (( status != 0 )); then
    echo "expat-prepare: $label: failed with status $status (fallback follows)" >&2
    tail -n 20 "$log" >&2 || true
    return "$status"
  fi
  echo "expat-prepare: $label: done"
}

# retry_step <label> <attempts> <per-attempt-timeout> <provenance-log> <command...>
# try_step's shape retried a bounded number of times, run_step's shape when
# the bound is used up (same loud exit with the last status, so no gate is
# weakened -- only a hard per-attempt timeout becomes a soft one). This is
# the layer the 2026-12-10 amd64 degradation defeated: run 48482391217 saw
# the tool install make real progress (100+ fetches, several 'Ign' retries)
# and then lose the WHOLE step to its single 1800s timeout with status 124,
# because a single attempt -- however long -- cannot survive a mirror that
# serves 200s while throttling sustained throughput. Each attempt reuses the
# previous one's /var/cache/apt partials, so a retry resumes instead of
# restarting. Attempt 2+ writes its log to <log>.retryN so the provenance
# keeps every attempt visible.
retry_step() {
  local label=$1 attempts=$2 limit=$3 log=$4 status=0 attempt=1 attempt_log
  shift 4
  while :; do
    if (( attempt == 1 )); then
      attempt_log="$log"
    else
      attempt_log="$log.retry$attempt"
    fi
    status=0
    try_step "$label (attempt $attempt/$attempts)" "$limit" "$attempt_log" "$@" || status=$?
    if (( status == 0 )); then
      return 0
    fi
    if (( attempt >= attempts )); then
      echo "expat-prepare: $label: FAILED with status $status after $attempts attempts" >&2
      exit "$status"
    fi
    echo "expat-prepare: $label: retrying in 30s (attempt $(( attempt + 1 ))/$attempts)"
    sleep 30
    attempt=$(( attempt + 1 ))
  done
}

# Reproducibility pin. The Ubuntu source version below and this snapshot
# stamp move together and must be re-pinned in the same change; the pair
# verified on 2026-12-08 is 20261208T000000Z plus 2.7.4-1ubuntu0.5,
# because Ubuntu superseded 2.7.4-1ubuntu0.4 in the live pockets and the
# arm64 lane died with "Version 2.7.4-1ubuntu0.4 ... not found" in run
# 47938800561. Evidence paths for the pair:
# https://snapshot.ubuntu.com/ubuntu/20261208T000000Z/dists/resolute-security/main/binary-amd64/Packages
# offers libexpat1 2.7.4-1ubuntu0.5, and the same suite's source/Sources
# offers the expat source with exactly the hashes recorded in
# inputs.sha256. Override the stamp with AELIRA_EXPAT_UBUNTU_SNAPSHOT; an
# explicitly empty value keeps the live mirrors, which is the
# offline-reviewer contract. Note the plain ${VAR-default}: an empty
# override must stay empty rather than fall back to the default stamp.
# arm64 has no snapshot available for its binary indexes:
# snapshot.ubuntu.com answers ubuntu-ports with HTTP 401 (probed again
# 2026-11-29), so arm64 keeps the live ports mirrors and the pinned
# libexpat1 version below is what ports offers today; when Ubuntu
# supersedes that version the install fails loudly and version and stamp
# move together in one change. The arm64 SOURCE still comes from the
# pinned snapshot: source packages are architecture-independent, so a
# source-only stanza on the amd64 snapshot tree (added below, after the
# tool install supplies the TLS bundle) serves both architectures the
# same signed bytes. Re-verified 2026-12-08 in the pinned base image on
# both platforms: at stamp 20261208T000000Z libexpat1 and the expat source
# are carried at 2.7.4-1ubuntu0.5 in resolute-security and
# resolute-updates, the live ports give the same version to the arm64
# binaries, and the tool install resolves alongside ca-certificates
# 20261130ubuntu0.26.04.1 and openssl 3.5.5-1ubuntu3.8.
snapshot_stamp="${AELIRA_EXPAT_UBUNTU_SNAPSHOT-20261208T000000Z}"
if [[ "$arch" = amd64 && -n "$snapshot_stamp" ]]; then
  # The CA bundle baked into the pinned base image fails certificate
  # verification against snapshot.ubuntu.com. Lift trust with one round
  # trip to the live http mirrors (install/upgrade ca-certificates,
  # whose postinst reruns update-ca-certificates), then rewrite the
  # sources to the pinned https snapshot. Every fetch after this block
  # is timestamp-pinned and carries Acquire::https::CAInfo so apt uses
  # the freshly regenerated bundle rather than any stale default.
  # Two bounded attempts each. These hit the LIVE mirrors while the
  # snapshot carries everything else, but a single 300s timeout here loses
  # the whole prepare just the same, so a transient failure gets a resume.
  retry_step 'apt-get update for CA bootstrap' 2 300 /provenance/ca-bootstrap-update.log \
    apt-get "${apt_opts[@]}" update
  retry_step 'ca-certificates from live mirrors' 2 300 /provenance/ca-bootstrap-install.log \
    apt-get "${apt_opts[@]}" install -y ca-certificates
  sed -i "s|^URIs: http://archive.ubuntu.com/ubuntu/$|URIs: https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/|; s|^URIs: http://security.ubuntu.com/ubuntu/$|URIs: https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/|" \
    /etc/apt/sources.list.d/ubuntu.sources
  grep '^URIs:' /etc/apt/sources.list.d/ubuntu.sources | tee /provenance/snapshot-pin.txt
  apt_opts+=(-o Acquire::https::CAInfo=/etc/ssl/certs/ca-certificates.crt)
fi

dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' > /provenance/base-packages.tsv
# A degraded snapshot source index must not kill an otherwise healthy
# prepare. During the 2026-12-10 snapshot.ubuntu.com outage every
# timestamp served 404 for source/Sources while binary indexes stayed
# available (run 48199593048 died on the 404 for
# resolute-updates/main/source/Sources). On the pinned flow, retry with
# binary indexes only; the pinned source then arrives from the snapshot
# pool below, verified against the reviewed inputs.sha256 either way. The
# live-mirror reviewer contract keeps failing loudly here.
if ! try_step 'apt-get update' 900 /provenance/apt-update.log \
  apt-get "${apt_opts[@]}" update; then
  if [[ "$arch" = amd64 && -n "$snapshot_stamp" ]]; then
    echo "expat-prepare: pinned-snapshot update failed; retrying with binary indexes only (source-index outage mode)"
    sed -i 's/^Types: deb deb-src$/Types: deb/' /etc/apt/sources.list.d/ubuntu.sources
    source_index=0
    retry_step 'apt-get update (binary indexes only)' 2 900 /provenance/apt-update-binary.log \
      apt-get "${apt_opts[@]}" update
  else
    exit 1
  fi
fi
# The TLS bundle package is installed here because on arm64 the
# source-only snapshot stanza added next is an https fetch, and the arm64
# base image has no current bundle of its own.
# The 900s bound was overrun by consecutive attempts during the
# 2026-12-10 snapshot-service degradation window (throughput 5-100 kB/s; apt
# was mid-unpack of the devscripts recommends chain with no apt errors). The
# identical step died with status 124 on run 46866921206 and again on
# 48482391217 (the console showed Get:112 about 29 minutes into the step,
# 'Ign' lines interleaved), a branch that does not touch this recipe, so
# the bound - not the pin - was the binding constraint. Doubling it once
# (issue #1035) was still one attempt; a mirror that answers 200 while
# throttling sustained throughput defeats ANY single bound, so the step is
# now three bounded attempts of 1200s with a 30s backoff. Partials in
# /var/cache/apt carry across attempts, so a retry resumes the download
# rather than restarting it. Budget: the prepare marker wall is 75 minutes
# (prepare_deadline = container start + 4500 in native-acceptance.sh; a stopgap raised from 2700 until the PR #1137 deb cache lands),
# inside the job's 150-minute timeout-minutes. The step ceiling (3*1200 +
# 2*30 = 3660s) can overrun that wall exactly as the old single 1800s
# attempt already did once the update above is counted; the wall stays the
# final bound, fires long before the job cap, and names the stalled step
# through the latest provenance file. Every inner attempt (1200s) fails
# and retries well before either outer bound, which is what a transient
# throttle window needs.
retry_step 'install build tooling and libexpat1' 3 1200 /provenance/tool-install.log \
  apt-get "${apt_opts[@]}" install -y ca-certificates dpkg-dev quilt devscripts python3 binutils libexpat1=2.7.4-1ubuntu0.5
if [[ "$arch" = arm64 ]]; then
  if [[ -n "$snapshot_stamp" ]]; then
    source_uri="https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/"
    apt_opts+=(-o Acquire::https::CAInfo=/etc/ssl/certs/ca-certificates.crt)
  else
    source_uri="http://ports.ubuntu.com/ubuntu-ports/"
  fi
  printf '\nTypes: deb-src\nURIs: %s\nSuites: resolute-updates resolute-security\nComponents: main\nSigned-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n' "$source_uri" >> /etc/apt/sources.list.d/ubuntu.sources
  grep '^URIs:' /etc/apt/sources.list.d/ubuntu.sources > /provenance/snapshot-pin.txt
  # Same outage tolerance as the amd64 update above: if the pinned source
  # stanza is what apt-get update chokes on, drop it (it is the file's
  # last stanza) and continue; the pinned source arrives from the same
  # snapshot's pool paths below.
  if ! try_step 'apt-get update with pinned source indexes' 900 /provenance/apt-update-sources.log \
    apt-get "${apt_opts[@]}" update; then
    if [[ -z "$snapshot_stamp" ]]; then
      exit 1
    fi
    echo "expat-prepare: pinned source-index update failed; continuing with binary indexes only (source-index outage mode)"
    sed -i '/^Types: deb-src$/,$d' /etc/apt/sources.list.d/ubuntu.sources
    source_index=0
    retry_step 'apt-get update (binary indexes only)' 2 900 /provenance/apt-update-binary.log \
      apt-get "${apt_opts[@]}" update
  fi
fi
cd /source-input
# Source acquisition has two paths and one authority. With the snapshot
# source indexes healthy (the norm) apt resolves the exact pinned version
# through them. During a source-index outage the three pinned input files
# are fetched straight from the snapshot's pool paths with per-file
# retries -- the arm64 lane of run 48199593048 lost the job to 503s on
# these very pool files arriving through apt, hence the bounded attempts
# here. Either path ends at sha256sum -c against the reviewed
# inputs.sha256 on the next line, so a moved or corrupted file fails the
# build exactly as before.
if (( source_index )); then
  retry_step 'download expat 2.7.4-1ubuntu0.5 source' 3 600 /provenance/source-fetch.log \
    apt-get "${apt_opts[@]}" source --download-only expat=2.7.4-1ubuntu0.5
else
  # One outer attempt by design: a heredoc-fed script cannot be replayed
  # across retry_step attempts (a second attempt would read an empty
  # stdin and exit 0 without fetching anything), so the durability lives
  # inside the script -- nine per-file attempts with 20s waits, carried by
  # the 900s outer bound. sha256sum -c below stays the authority either
  # way.
  run_step 'fetch pinned expat source from the snapshot pool' 900 /provenance/source-pool-fetch.log \
    python3 - "https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/" main/e/expat <<'AELIRA-POOL-FETCH'
import pathlib, sys, time, urllib.request
base, directory = sys.argv[1], sys.argv[2]
for line in pathlib.Path("/recipe/inputs.sha256").read_text().splitlines():
    parts = line.split()
    if len(parts) != 2:
        continue
    name = parts[1]
    url = base.rstrip("/") + "/pool/" + directory + "/" + name
    for attempt in range(1, 10):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read()
            pathlib.Path(name).write_bytes(data)
            print(f"fetched {name} ({len(data)} bytes)", flush=True)
            break
        except Exception as error:
            print(f"attempt {attempt}/9 for {name} failed: {error}", flush=True)
            time.sleep(20)
    else:
        sys.exit(f"pinned snapshot pool unreachable for {name}")
AELIRA-POOL-FETCH
fi
sha256sum -c /recipe/inputs.sha256 > /provenance/source-hashes.log
retry_step 'install build dependencies' 3 900 /provenance/build-dep.log \
  apt-get "${apt_opts[@]}" build-dep -y ./expat_2.7.4-1ubuntu0.5.dsc
dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' > /provenance/toolchain-packages.tsv
# The base digest retains its original packages. Save every added/upgraded
# package so the frozen toolchain can be reconstructed after runner teardown.
awk -F '\t' 'NR == FNR {base[$1] = $2 FS $3; next}
  !($1 in base) || base[$1] != $2 FS $3' \
  /provenance/base-packages.tsv /provenance/toolchain-packages.tsv \
  > /provenance/toolchain-delta.tsv
mkdir -p /provenance/toolchain-debs
cd /provenance/toolchain-debs
# Each package download is bounded at 300 seconds per package, four at a
# time, with two bounded attempts per package. The serial loop was the amd64
# failure mode of run 45626985603: on a slow snapshot window serving 5-190
# kB/s it was still fetching more than 35 minutes after container start, and
# the harness marker wall killed a prepare that was otherwise healthy.
# Parallel workers cannot share one apt lock or partial-download directory,
# hence the per-spec Dir::Cache::archives under mktemp; finished .deb files
# still land in this directory. The per-spec mktemp is created ONCE so the
# second attempt resumes the first attempt's partial file instead of
# restarting it. A failure names the spec that died, and apt's own
# Acquire::Retries=5 with Acquire::http::Timeout=20 still kills a truly dead
# connection in about 100 seconds. The shared append log may interleave
# worker output.
# Stopgap reuse (retire when the pin-keyed deb cache tracked via PR #1137
# lands and removes these online fetches): before any network call each
# worker probes /var/cache/apt/archives for the .deb the install steps
# above already left there -- the archive filename is the pool filename,
# ${pkg}_${version}_${arch}.deb with the version verbatim (epoch colons
# included) and also with the epoch colon replaced by an underscore. On a
# hit the worker copies it with cp -f into /provenance/toolchain-debs and
# records the spec as source=cache in /provenance/toolchain-debs-reuse.txt;
# a miss downloads exactly as before and records source=download. Nothing
# between the install steps and this section empties that archive cache
# directory, so the hits are genuine files the installs fetched (and the
# container filesystem is ephemeral either way). The sha256 manifest below
# and every downstream provenance check run over /provenance/toolchain-debs
# regardless of where a .deb came from, so this only removes bytes off the
# network; it never changes which bytes are trusted.
# Parsing contract for the worker: the spec (name:arch=version) reaches the
# worker as its $0 -- the trailing SPEC argument that xargs -I substitutes.
# It must NOT be written literally into the worker script text: xargs
# performs TEXTUAL substitution on every argument, so '${SPEC%%:*}' in the
# script body arrives at bash already broken apart by the spec's own colon
# (e.g. '${adduser:all=3.153ubuntu1%%:*}'), the package name is lost, every
# probe then looks up '_version_arch.deb', every lookup misses, and the
# cache reuse never happens. With the spec in $0 the script text never
# contains SPEC: pkg=${spec%%:*} takes the name up to the FIRST colon, and
# the remainder after the first colon splits at the FIRST '=' into arch and
# version, so an epoch version like 1:1.18.1-3build1 keeps its colon (the
# verbatim candidate libfoo_1:1.18.1-3build1_amd64.deb and the underscored
# libfoo_1_1.18.1-3build1_amd64.deb). Reuse lines record the full original
# spec string read from $0.
echo 'expat-prepare: toolchain downloads: starting (2 attempts of 300s per package, 4 parallel)'
while IFS="$(printf '\t')" read -r package version architecture; do
  printf '%s:%s=%s\n' "$package" "$architecture" "$version"
done < /provenance/toolchain-delta.tsv > /provenance/toolchain-specs.txt
fetch_status=0
xargs -a /provenance/toolchain-specs.txt -d '\n' -P 4 -I SPEC bash -c \
  'spec=$0; pkg=${spec%%:*}; rest=${spec#*:}; darch=${rest%%=*}; dver=${rest#*=}; for cand in "/var/cache/apt/archives/${pkg}_${dver}_${darch}.deb" "/var/cache/apt/archives/${pkg}_${dver//:/_}_${darch}.deb"; do if [ -f "$cand" ]; then cp -f "$cand" /provenance/toolchain-debs/ && echo "$spec source=cache" >> /provenance/toolchain-debs-reuse.txt && exit 0; fi; done; lockdir=$(mktemp -d); for attempt in 1 2; do if timeout -k 15 300 apt-get -o Acquire::Retries=5 -o Acquire::Retries::Delay=10 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 -o Acquire::https::CAInfo=/etc/ssl/certs/ca-certificates.crt -o Dir::Cache::archives="$lockdir" download "$spec" >> /provenance/toolchain-download.log 2>&1; then echo "$spec source=download" >> /provenance/toolchain-debs-reuse.txt; exit 0; fi; echo "expat-prepare: toolchain download attempt $attempt FAILED for $spec" >> /provenance/toolchain-download.log; sleep 15; done; exit 1' \
  SPEC \
  || fetch_status=$?
if (( fetch_status != 0 )); then
  echo "expat-prepare: toolchain downloads FAILED (status $fetch_status)" >&2
  tail -n 20 /provenance/toolchain-download.log >&2 || true
  exit "$fetch_status"
fi
echo 'expat-prepare: toolchain downloads: done'
find . -maxdepth 1 -type f -name '*.deb' -exec sha256sum {} + \
  > /provenance/toolchain-debs.unsorted.sha256
sort /provenance/toolchain-debs.unsorted.sha256 > /provenance/toolchain-debs.sha256
test -s /provenance/toolchain-debs.sha256
cp /usr/share/keyrings/ubuntu-archive-keyring.gpg /provenance/
cp /etc/apt/sources.list.d/ubuntu.sources /provenance/
apt-get indextargets > /provenance/apt-index-targets.txt
mkdir -p /provenance/apt-lists
find /var/lib/apt/lists -maxdepth 1 -type f \( -name '*InRelease' -o -name '*_Sources*' -o -name '*_Packages*' \) -exec cp {} /provenance/apt-lists/ \;
find /provenance/apt-lists -type f -exec sha256sum {} + > /provenance/apt-index-sha256.txt
# Completion marker, always the final action. The harness polls for this
# file and, once present, releases the container with force rather than
# waiting for its exit; a wedged teardown child must not lose a run whose
# work completed.
sync
printf 'complete\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$arch" > /provenance/prepare-complete.txt
