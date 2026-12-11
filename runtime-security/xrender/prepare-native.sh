#!/usr/bin/env bash
# Online preparation in a pinned Ubuntu image; all build runs are offline.
# Every network step names itself on the container stream, carries its own
# timeout, and tees its output to the stream as well as to its provenance
# log, so a slow or stalled mirror is bounded and visible instead of silent.
# The completion marker at the end is this script's last action: the build
# harness treats the marker, not the container exit, as success, because a
# leftover child wedged in-kernel on a degraded archive.ubuntu.com socket
# has been observed to hold an attached docker run open long after every
# step here had completed (issues #1035, #1037).
set -euo pipefail
arch=$(dpkg --print-architecture)
case "$(uname -m):$arch" in aarch64:arm64|x86_64:amd64) ;; *) exit 1 ;; esac
test "${AELIRA_XRENDER_HOST_ARCH:-}" = "$arch"
export DEBIAN_FRONTEND=noninteractive LC_ALL=C TZ=UTC
dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' > /provenance/base-packages.tsv
# Binary indexes keep the base image full component set (the X11 build
# dependencies and toolchain resolve across main and universe), but
# SOURCE indexes are restricted to main: the only source package this
# recipe resolves is libxrender 1:0.9.12-1build1 (resolute/main), and a
# blanket deb-src over every component made each update below carry the
# universe and multiverse source indexes (~16 MB and ~2 MB compressed)
# that nothing here reads -- what pushed the pinned-snapshot update past
# its bound on slow snapshot windows. Trim the stanzas to main, then
# re-add the remaining components as binary-only stanzas. The trim and
# re-add run ONLY on the amd64 ubuntu.com layout: the arm64 ports file
# carries the same Components string, and trimming there removed the
# universe BINARY indexes too, which made the arm64 tool install fail
# with the error "Package quilt has no installation candidate" in run
# 45626985603. The ports archive is small enough that arm64 keeps the
# stock stanza layout verbatim.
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
else
  # arm64 keeps main's behavior: flip the stock stanzas to include
  # sources and leave components untouched. The ports archive is small
  # enough to carry both index kinds, and no ubuntu-ports snapshot
  # exists (snapshot.ubuntu.com answers 401), so the pinned libxrender
  # source below must come from live ports indexes. Removing the flip
  # here left arm64 without any deb-src and killed source fetch.
  sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources
fi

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
  echo "xrender-prepare: $label: starting (timeout ${limit}s)"
  timeout -k 30 "$limit" "$@" 2>&1 | tee "$log" || status=$?
  if (( status != 0 )); then
    echo "xrender-prepare: $label: FAILED with status $status" >&2
    tail -n 20 "$log" >&2 || true
    exit "$status"
  fi
  echo "xrender-prepare: $label: done"
}

# try_step shares run_step's shape but returns the status instead of
# aborting, so a bounded fallback can follow a failed step. source_index
# records the acquisition path: 1 = pinned source indexes (the norm),
# 0 = snapshot pool files fetched directly because the source indexes
# refused. Both paths end at the same reviewed inputs.sha256.
try_step() {
  local label=$1 limit=$2 log=$3 status=0
  shift 3
  echo "xrender-prepare: $label: starting (timeout ${limit}s)"
  timeout -k 30 "$limit" "$@" 2>&1 | tee "$log" || status=$?
  if (( status != 0 )); then
    echo "xrender-prepare: $label: failed with status $status (fallback follows)" >&2
    tail -n 20 "$log" >&2 || true
    return "$status"
  fi
  echo "xrender-prepare: $label: done"
}

# retry_step <label> <attempts> <per-attempt-timeout> <provenance-log> <command...>
# try_step's shape retried a bounded number of times, run_step's shape when
# the bound is used up (same loud exit with the last status, so no gate is
# weakened -- only a hard per-attempt timeout becomes a soft one). This is
# the layer the 2026-12-10 amd64 degradation defeated: the amd64 prepare of
# run 48482391217 died inside online-preparation against the throttled
# snapshot during a window when the sibling expat recipe lost its tool
# install to a single-attempt 124; every apt acquisition step here had one
# attempt and no working apt-level retry. Partials in /var/cache/apt carry
# across attempts, so a retry resumes the download rather than restarting
# it. Attempt 2+ writes its log to <log>.retryN so the provenance keeps
# every attempt visible.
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
      echo "xrender-prepare: $label: FAILED with status $status after $attempts attempts" >&2
      exit "$status"
    fi
    echo "xrender-prepare: $label: retrying in 30s (attempt $(( attempt + 1 ))/$attempts)"
    sleep 30
    attempt=$(( attempt + 1 ))
  done
}
source_index=1

# Reproducibility pin: amd64 fetches come from a timestamped snapshot of
# the Ubuntu archive, so a mirror rotation or a pocket moving a pinned
# version cannot kill this job. Override the stamp with
# AELIRA_XRENDER_UBUNTU_SNAPSHOT; an explicitly empty value keeps the live
# mirrors, which is the offline-reviewer contract. arm64 stays live
# because snapshot.ubuntu.com serves ubuntu-ports with HTTP 401 (probed
# 2026-11-19): no ports snapshots exist to pin yet, so only amd64 can
# be stamped. Note the plain ${VAR-default}: an empty override must
# stay empty rather than fall back to the default stamp.
# The stamp must not lag the live pockets' CA-bootstrap packages: the
# block below installs ca-certificates (pulling openssl, libssl3t64 and
# openssl-provider-legacy with it) from the LIVE mirrors, and every
# package the builder adds over the pristine base lands in
# toolchain-delta.tsv, which verify-provenance.py requires to resolve
# in the pinned snapshot's signed indexes. When Ubuntu uploaded
# ca-certificates 20261130ubuntu0.26.04.1 to resolute-updates, the
# 20261118T120000Z stamp stopped carrying it and every amd64 prepare
# died at the toolchain download with "Can't find a source to download
# version '20261130ubuntu0.26.04.1' of 'ca-certificates:amd64'" (run
# 46812072881; reproduced 2026-12-02 in the pinned base image). Rotate
# this stamp whenever the live pockets ship a newer ca-certificates or
# openssl than it carries. Evidence: openssl/libssl3t64/
# openssl-provider-legacy 3.5.5-1ubuntu3.8 entered resolute-security on
# 2026-12-02 23:15 UTC, so the live ca-certificates bootstrap now demands
# a version the 20261202T000000Z stamp cannot resolve (runs 47053120653 /
# 47056511389 died in online-preparation). Verified 2026-12-03: stamp
# 20261203T000000Z carries openssl/libssl3t64/openssl-provider-legacy
# 3.5.5-1ubuntu3.8 in resolute-security plus ca-certificates
# 20261130ubuntu0.26.04.1, and libxrender1 1:0.9.12-1build1 in resolute.
snapshot_stamp="${AELIRA_XRENDER_UBUNTU_SNAPSHOT-20261203T000000Z}"

# ---------------------------------------------------------------------------
# Stamp-keyed deb cache -- amd64 pinned-snapshot lanes only.
# snapshot.ubuntu.com is a months-long flaky single point (Ubuntu Discourse
# thread 84819, July-December 2026: 404/500/502/503 rotating between
# backends; Canonical staff confirmed in 2025 that the service is
# centralised with no status-page coverage), and snapshot pins are
# immutable: refetching the same .debs for every PR is traffic against the
# one service that keeps hurting this recipe for bytes that never change.
# When AELIRA_XRENDER_DEB_CACHE names a directory (the CI harness mounts
# the restored Actions cache at /deb-cache), a pinned amd64 run restores
# the .deb archives, apt lists and pinned source files captured by the
# first run at this stamp instead of fetching them; a miss runs the
# unchanged online path and populates the cache afterwards.
# Trust model: apt re-checks every .deb against the apt lists on install,
# and the cached lists ARE this stamp's indexes, signature-verified by the
# update that populated them (the same trust docker layer caches have always
# carried). cache-marker.json binds the cache to this exact stamp, arch and
# pinned libxrender version, and requires source_index==1, so a population
# from an outage-mode run is never trusted for the pinned-source contract.
# The Actions cache is repo-scoped transport: an attacker who can poison it
# can already edit this workflow. Every hit / miss / population decision is
# written to /provenance/deb-cache-status.txt, and a broken cache costs
# only the traffic back -- no build that would otherwise succeed is ever
# failed by this block.
# arm64 and empty-stamp (offline-reviewer) runs never see any of this: the
# harness sets the variable only for amd64, snapshot.ubuntu.com answers
# ubuntu-ports with 401, and caching the live ports debs by stamp could
# silently serve stale packages.
deb_cache="${AELIRA_XRENDER_DEB_CACHE:-}"
deb_cache_hit=0
cache_status=/provenance/deb-cache-status.txt
if [[ -n "$deb_cache" ]]; then
  echo "deb-cache: entry arch=$arch snapshot_stamp=${snapshot_stamp:-<empty>} mount=$deb_cache" > "$cache_status"
  if [[ "$arch" != amd64 || -z "$snapshot_stamp" || ! -d "$deb_cache" ]]; then
    echo "deb-cache: inactive (needs amd64, a non-empty stamp and a mounted directory); running the online path" >> "$cache_status"
  else
    cache_marker="$deb_cache/cache-marker.json"
    if [[ ! -f "$cache_marker" ]]; then
      echo "deb-cache: miss: cache-marker.json absent; running the online path, then populating" | tee -a "$cache_status"
    elif ! grep -qF "\"stamp\": \"$snapshot_stamp\", \"arch\": \"amd64\", \"libxrender\": \"1:0.9.12-1build1\"" "$cache_marker" \
      || ! grep -qF '"source_index": 1' "$cache_marker"; then
      echo "deb-cache: miss: marker does not match stamp=$snapshot_stamp arch=amd64 libxrender=1:0.9.12-1build1 source_index=1" | tee -a "$cache_status"
    elif [[ ! -f "$deb_cache/archives.sha256" || ! -f "$deb_cache/lists.sha256" ]]; then
      echo "deb-cache: miss: archives.sha256 or lists.sha256 manifest absent" | tee -a "$cache_status"
    elif ! (cd "$deb_cache/archives" && sha256sum --quiet -c "$deb_cache/archives.sha256"); then
      echo "deb-cache: miss: deb archive manifest verification failed" | tee -a "$cache_status"
    elif ! (cd "$deb_cache/lists" && sha256sum --quiet -c "$deb_cache/lists.sha256"); then
      echo "deb-cache: miss: apt lists manifest verification failed" | tee -a "$cache_status"
    elif ! (cd "$deb_cache/sources" && sha256sum --quiet -c /recipe/inputs.sha256); then
      echo "deb-cache: miss: pinned source files failed inputs.sha256 verification inside $deb_cache/sources" | tee -a "$cache_status"
    else
      deb_cache_hit=1
      echo "deb-cache: hit: marker, deb manifest, lists manifest and pinned sources all verified" | tee -a "$cache_status"
      # Restore the lists and archives the online flow would have produced.
      # apt verifies each .deb against these lists on install, so the cache
      # transport itself is not an integrity anchor (see trust model above).
      restore_ok=1
      try_step 'restore apt lists from deb cache' 120 /provenance/deb-cache-restore-lists.log \
        cp "$deb_cache"/lists/* /var/lib/apt/lists/ || restore_ok=0
      try_step 'restore apt archives from deb cache' 300 /provenance/deb-cache-restore-archives.log \
        cp "$deb_cache"/archives/*.deb /var/cache/apt/archives/ || restore_ok=0
      # The CA round-trip the online path makes to the live mirrors, served
      # locally: --no-download restricts apt to the restored archives, and
      # the ca-certificates postinst reruns update-ca-certificates, so the
      # TLS bundle is regenerated exactly as the live bootstrap does.
      try_step 'ca-certificates from deb cache (offline)' 300 /provenance/deb-cache-ca-install.log \
        apt-get -o Acquire::Retries=0 install -y --no-download ca-certificates || restore_ok=0
      if (( restore_ok )); then
        sed -i "s|^URIs: http://archive.ubuntu.com/ubuntu/$|URIs: https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/|; s|^URIs: http://security.ubuntu.com/ubuntu/$|URIs: https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/|" \
          /etc/apt/sources.list.d/ubuntu.sources
        grep '^URIs:' /etc/apt/sources.list.d/ubuntu.sources | tee /provenance/snapshot-pin.txt
        apt_opts+=(-o Acquire::https::CAInfo=/etc/ssl/certs/ca-certificates.crt)
        echo "deb-cache: hit path: sources pinned to the snapshot; the apt-get update steps stay skipped because the restored lists are this stamp's, verified when populated -- apt does not re-verify Release signatures without update, the standard docker-layer-cache trust model" >> "$cache_status"
      else
        deb_cache_hit=0
        echo "deb-cache: hit restore failed above; falling through to the unchanged online path" | tee -a "$cache_status"
      fi
    fi
  fi
fi

if [[ "$arch" = amd64 && -n "$snapshot_stamp" && "$deb_cache_hit" != 1 ]]; then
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
    apt-get "${apt_opts[@]}" update -o APT::Update::Error-Mode=any
  retry_step 'ca-certificates from live mirrors' 2 300 /provenance/ca-bootstrap-install.log \
    apt-get "${apt_opts[@]}" install -y ca-certificates
  sed -i "s|^URIs: http://archive.ubuntu.com/ubuntu/$|URIs: https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/|; s|^URIs: http://security.ubuntu.com/ubuntu/$|URIs: https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/|" \
    /etc/apt/sources.list.d/ubuntu.sources
  grep '^URIs:' /etc/apt/sources.list.d/ubuntu.sources | tee /provenance/snapshot-pin.txt
  apt_opts+=(-o Acquire::https::CAInfo=/etc/ssl/certs/ca-certificates.crt)
fi

# A degraded snapshot source index must not kill an otherwise healthy
# prepare. During the 2026-12-10 snapshot.ubuntu.com outage every
# timestamp served 404 for source/Sources while binary indexes stayed
# available (the amd64 Xrender job of run 48199593048 died in this
# online-preparation phase). On the pinned flow, retry with binary
# indexes only; the pinned source then arrives from the snapshot pool
# below, verified against the reviewed inputs.sha256 either way. The
# live-mirror reviewer contract keeps failing loudly here.
if (( deb_cache_hit )); then
  # The pinned lists were restored from the deb cache above; the pinned
  # URIs have nothing to refresh. The provenance log keeps its name.
  echo "xrender-prepare: apt-get update: skipped (deb cache hit; pinned lists restored from $deb_cache)" | tee /provenance/apt-update.log
elif ! try_step 'apt-get update' 900 /provenance/apt-update.log \
  apt-get "${apt_opts[@]}" update -o APT::Update::Error-Mode=any; then
  if [[ "$arch" = amd64 && -n "$snapshot_stamp" ]]; then
    echo "xrender-prepare: pinned-snapshot update failed; retrying with binary indexes only (source-index outage mode)"
    sed -i 's/^Types: deb deb-src$/Types: deb/' /etc/apt/sources.list.d/ubuntu.sources
    source_index=0
    # The amd64 failure of run 48482391217 was an exit 1 (apt-level index
    # failure, not a timeout) ~17 minutes into this online-preparation,
    # i.e. inside this update chain; a fallback that gets one attempt
    # inherits the same single point of failure, so it retries like every
    # other acquisition step.
    retry_step 'apt-get update (binary indexes only)' 2 900 /provenance/apt-update-binary.log \
      apt-get "${apt_opts[@]}" update -o APT::Update::Error-Mode=any
  else
    exit 1
  fi
fi
# The single 900s attempt died in the 2026-12-10 snapshot.ubuntu.com
# degradation window (amd64 online-preparation of run 48482391217) when the
# mirror answered 200 but throttled sustained throughput. Three bounded
# 900s attempts with 30s backoff; partial downloads carry across attempts.
# Budget: the prepare marker wall is 60 minutes (prepare_deadline =
# container start + 3600 in build.sh; a stopgap raised from 2100 until the PR #1137 deb cache lands), inside the job's 150-minute
# timeout-minutes. The step ceiling (3*900 + 2*30 = 2760s) can overrun
# that wall just as the old single attempt plus the update chain above it
# already could; the wall stays the final bound, fires before the job cap,
# and names the stalled step. Every inner attempt (900s) fails and retries
# well before either outer bound.
tool_install_status=1
if (( deb_cache_hit )); then
  # Offline-first: --no-download restricts apt to the restored archives
  # (each .deb still hash-checked against the pinned lists). If anything a
  # --no-download install needs is missing from the archives the install
  # fails, so the identical online retry_step below follows -- a cache that
  # cannot cover the closure costs a retry, never a red build.
  tool_install_status=0
  try_step 'install build tooling and libxrender from deb cache' 900 /provenance/tool-install-offline.log \
    apt-get "${apt_opts[@]}" -o Acquire::Retries=0 install -y --no-download --no-install-recommends \
    build-essential debhelper dpkg-dev fakeroot quilt python3 binutils \
    libxrender1=1:0.9.12-1build1 libxrender-dev=1:0.9.12-1build1 libx11-dev libxext-dev \
    xvfb x11-utils || tool_install_status=$?
  if (( tool_install_status != 0 )); then
    echo "deb-cache: offline tool install failed (status $tool_install_status); falling back to the online install" | tee -a "$cache_status"
  fi
fi
if (( tool_install_status != 0 )); then
  retry_step 'install build tooling and libxrender' 3 900 /provenance/tool-install.log \
    apt-get "${apt_opts[@]}" install -y --no-install-recommends \
    build-essential debhelper dpkg-dev fakeroot quilt python3 binutils \
    libxrender1=1:0.9.12-1build1 libxrender-dev=1:0.9.12-1build1 libx11-dev libxext-dev \
    xvfb x11-utils
fi
cd /source-input
# Two acquisition paths, one authority: healthy source indexes resolve the
# exact pinned version through apt; during a source-index outage the four
# pinned input files come straight from the snapshot's pool paths with
# per-file retries. Either path ends at sha256sum -c against the reviewed
# inputs.sha256 on the next line, unchanged.
if (( deb_cache_hit )); then
  # The pinned input files came with the cache and were verified against
  # /recipe/inputs.sha256 inside $deb_cache/sources in the cache check
  # above; copying them restores /source-input with zero network. The
  # sha256sum -c authority line below still runs, unchanged, on the bytes
  # that land in /source-input.
  run_step 'restore pinned source files from deb cache' 120 /provenance/deb-cache-source-copy.log \
    bash -c 'while read -r _digest name; do if [[ -n "$name" ]]; then cp "${AELIRA_XRENDER_DEB_CACHE}/sources/$name" /source-input/; fi; done < /recipe/inputs.sha256'
elif (( source_index )); then
  retry_step 'download libxrender 1:0.9.12-1build1 source' 3 600 /provenance/source-fetch.log \
    apt-get "${apt_opts[@]}" source --download-only libxrender=1:0.9.12-1build1
else
  # One outer attempt by design: a heredoc-fed script cannot be replayed
  # across retry_step attempts (a second attempt would read an empty
  # stdin and exit 0 without fetching anything), so the durability lives
  # inside the script -- nine per-file attempts with 20s waits, carried by
  # the 900s outer bound. The 48482391217 exit 1 (sys.exit(str) is exit 1)
  # fits this loop exhausting mid-outage. sha256sum -c below stays the
  # authority either way.
  run_step 'fetch pinned libxrender source from the snapshot pool' 900 /provenance/source-pool-fetch.log \
    python3 - "https://snapshot.ubuntu.com/ubuntu/${snapshot_stamp}/" main/libx/libxrender <<'AELIRA-POOL-FETCH'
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
build_dep_status=1
if (( deb_cache_hit )); then
  # Offline-first with the same shape as the tool install above: an
  # --no-download failure falls back to the identical online retry_step,
  # never to a red build.
  build_dep_status=0
  try_step 'install build dependencies from deb cache' 900 /provenance/build-dep-offline.log \
    apt-get "${apt_opts[@]}" -o Acquire::Retries=0 build-dep -y --no-download ./libxrender_0.9.12-1build1.dsc || build_dep_status=$?
  if (( build_dep_status != 0 )); then
    echo "deb-cache: offline build-dep failed (status $build_dep_status); falling back to the online install" | tee -a "$cache_status"
  fi
fi
if (( build_dep_status != 0 )); then
  retry_step 'install build dependencies' 3 900 /provenance/build-dep.log \
    apt-get "${apt_opts[@]}" build-dep -y ./libxrender_0.9.12-1build1.dsc
fi
dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' > /provenance/toolchain-packages.tsv
awk -F '\t' 'NR == FNR {base[$1] = $2 FS $3; next} !($1 in base) || base[$1] != $2 FS $3' \
  /provenance/base-packages.tsv /provenance/toolchain-packages.tsv \
  > /provenance/toolchain-delta.tsv
mkdir -p /provenance/toolchain-debs
cd /provenance/toolchain-debs
# Each package download is its own bounded step: 300 seconds per package,
# TWO bounded attempts, with the failure naming the package that could not
# be fetched. Large compiler debs need minutes on a mildly degraded mirror;
# the second attempt resumes the first one's partial file under
# /var/cache/apt/archives, and Acquire::Retries=5 with
# Acquire::http::Timeout=20 still kills a truly dead connection in about
# 100 seconds.
# On a deb cache hit, the toolchain debs are the very files the populating
# run downloaded from this stamp and hashed into the manifest verified above
# (apt encodes ':' in versions as %3a in .deb filenames). If every delta
# entry's .deb is present, copy them in and skip the fetch loop; if any is
# missing, fall through to the full existing loop -- simpler and safe,
# since the loop re-fetches under identical names.
toolchain_cached=0
if (( deb_cache_hit )); then
  toolchain_cached=1
  while IFS="$(printf '\t')" read -r package version architecture; do
    cache_deb="$deb_cache/archives/${package}_${version//:/%3a}_${architecture}.deb"
    if [[ -f "$cache_deb" ]]; then
      cp "$cache_deb" .
    else
      toolchain_cached=0
      echo "deb-cache: toolchain deb absent from cache: ${package}:${architecture}=$version" | tee -a "$cache_status"
      break
    fi
  done < /provenance/toolchain-delta.tsv
fi
if (( deb_cache_hit && toolchain_cached )); then
  echo "xrender-prepare: toolchain downloads: skipped (every delta deb present in the deb cache)" | tee -a "$cache_status"
else
  # Stopgap reuse (retire when the pin-keyed deb cache tracked via PR #1137
  # lands and removes these online fetches): before any network call each
  # spec probes /var/cache/apt/archives for the .deb the install steps above
  # already left there -- the archive filename is the pool filename,
  # ${pkg}_${version}_${arch}.deb with the version verbatim (epoch colons
  # included) and also with the epoch colon replaced by an underscore. On a
  # hit the .deb is copied with cp -f into /provenance/toolchain-debs and
  # the spec is recorded as source=cache in /provenance/toolchain-debs-reuse.txt;
  # a miss downloads exactly as before and records source=download. Nothing
  # between the install steps and this section empties that archive cache
  # directory, so the hits are genuine files the installs fetched (and the
  # container filesystem is ephemeral either way). The sha256 manifest below
  # and verify-provenance.py run over /provenance/toolchain-debs regardless
  # of where a .deb came from, so this only removes bytes off the network;
  # it never changes which bytes are trusted.
  echo 'xrender-prepare: toolchain downloads: starting (2 attempts of 300s per package)'
  while IFS="$(printf '\t')" read -r package version architecture; do
    # Parsing contract, identical to the expat worker: build the full spec
    # (name:arch=version) and parse it -- pkg=${spec%%:*} is the name up to
    # the FIRST colon, and the remainder after the first colon splits at the
    # FIRST '=' into arch and version, so an epoch version like
    # 1:0.9.12-1build1 keeps its colon (verbatim candidate
    # libxrender1_1:0.9.12-1build1_amd64.deb plus the underscored
    # libxrender1_1_0.9.12-1build1_amd64.deb). Names are spec_-prefixed so
    # the loop never clobbers $arch, which the completion marker below
    # prints. Reuse lines record the full original spec string.
    spec="$package:$architecture=$version"
    spec_pkg=${spec%%:*}
    spec_rest=${spec#*:}
    spec_arch=${spec_rest%%=*}
    spec_ver=${spec_rest#*=}
    cache_hit=
    for cand in "/var/cache/apt/archives/${spec_pkg}_${spec_ver}_${spec_arch}.deb" "/var/cache/apt/archives/${spec_pkg}_${spec_ver//:/_}_${spec_arch}.deb"; do
      if [ -f "$cand" ]; then cache_hit="$cand"; break; fi
    done
    if test -n "$cache_hit" && cp -f "$cache_hit" /provenance/toolchain-debs/; then
      echo "$spec source=cache" >> /provenance/toolchain-debs-reuse.txt
      continue
    fi
    status=0
    for attempt in 1 2; do
      status=0
      timeout -k 15 300 apt-get "${apt_opts[@]}" download "$spec" 2>&1 \
        | tee -a /provenance/toolchain-download.log || status=$?
      if (( status == 0 )); then
        break
      fi
      echo "xrender-prepare: toolchain download attempt $attempt failed for $package $version $architecture (status $status)"
      if (( attempt < 2 )); then
        sleep 15
      fi
    done
    if (( status != 0 )); then
      echo "xrender-prepare: toolchain download FAILED for $package $version $architecture (status $status)" >&2
      tail -n 20 /provenance/toolchain-download.log >&2 || true
      exit "$status"
    fi
    echo "$spec source=download" >> /provenance/toolchain-debs-reuse.txt
  done < /provenance/toolchain-delta.tsv
  echo 'xrender-prepare: toolchain downloads: done'
fi
find . -maxdepth 1 -type f -name '*.deb' -exec sha256sum {} + | sort \
  > /provenance/toolchain-debs.sha256
test -s /provenance/toolchain-debs.sha256
cp /usr/share/keyrings/ubuntu-archive-keyring.gpg /provenance/
cp /etc/apt/sources.list.d/ubuntu.sources /provenance/
apt-get indextargets > /provenance/apt-index-targets.txt
mkdir -p /provenance/apt-lists
find /var/lib/apt/lists -maxdepth 1 -type f \
  \( -name '*InRelease' -o -name '*_Sources*' -o -name '*_Packages*' \) \
  -exec cp {} /provenance/apt-lists/ \;
(cd /provenance/apt-lists && find . -type f -exec sha256sum {} + | sort) \
  > /provenance/apt-index-sha256.txt
python3 /recipe/verify-provenance.py > /provenance/signed-chain.log
# Best-effort deb cache population. Only a run that took the normal
# (non-outage) source path on the pinned snapshot writes the cache, and the
# marker is written LAST inside the chain, so a half-populated cache never
# looks valid. Nothing here may fail the build: a failed population costs
# the next run a miss, nothing more.
if [[ -n "$deb_cache" && -d "$deb_cache" && "$arch" = amd64 && -n "$snapshot_stamp" \
      && "$deb_cache_hit" != 1 && "$source_index" = 1 ]]; then
  copy_cached_inputs() {
    local digest name
    while read -r digest name; do
      if [[ -n "$name" ]]; then
        cp "/source-input/$name" "$deb_cache/sources/" || return 1
      fi
    done < /recipe/inputs.sha256
    ( cd "$deb_cache/sources" && sha256sum --quiet -c /recipe/inputs.sha256 )
  }
  populate_status=0
  {
    echo "deb-cache: populating $deb_cache at stamp $snapshot_stamp (source_index=1)"
    mkdir -p "$deb_cache/archives" "$deb_cache/lists" "$deb_cache/sources" &&
    find /var/cache/apt/archives -maxdepth 1 -type f -name '*.deb' -exec cp -t "$deb_cache/archives/" {} + &&
    ( cd "$deb_cache/archives" && find . -maxdepth 1 -type f -name '*.deb' -exec sha256sum {} + | sort > "$deb_cache/archives.sha256" ) &&
    test -s "$deb_cache/archives.sha256" &&
    find /var/lib/apt/lists -maxdepth 1 -type f \( -name '*InRelease' -o -name '*_Sources*' -o -name '*_Packages*' \) -exec cp -t "$deb_cache/lists/" {} + &&
    ( cd "$deb_cache/lists" && find . -maxdepth 1 -type f -exec sha256sum {} + | sort > "$deb_cache/lists.sha256" ) &&
    test -s "$deb_cache/lists.sha256" &&
    copy_cached_inputs &&
    printf '{"stamp": "%s", "arch": "amd64", "libxrender": "1:0.9.12-1build1", "source_index": 1, "prepared_utc": "%s"}\n' \
      "$snapshot_stamp" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$deb_cache/cache-marker.json"
  } >> "$cache_status" 2>&1 || populate_status=$?
  if (( populate_status == 0 )); then
    echo "deb-cache: population complete" | tee -a "$cache_status"
  else
    echo "deb-cache: population failed (status $populate_status); the next run will miss and repopulate" | tee -a "$cache_status"
  fi
fi
# Completion marker, always the final action. The harness polls for this
# file and, once present, releases the container with force rather than
# waiting for its exit; a wedged teardown child must not lose a run whose
# work completed.
sync
printf 'complete\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$arch" > /provenance/prepare-complete.txt
