#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
#
# A qualifying scale run on a fresh, rented, disposable Linux server
# (notes/plans/e7-qualifying-run.md holds the steps). Run it as root, on a Debian or an Ubuntu
# with systemd that serves nothing else, and delete the server after `collect`.
#
#   bootstrap_scale.sh prepare COMMIT [REPOSITORY]   Docker, uv, Python, Node 24, the checkout at
#                                                    that full commit hash, the images by digest
#   bootstrap_scale.sh start PROFILE                 the whole schedule, as a service that a
#                                                    reboot starts again where it was
#   bootstrap_scale.sh status                        the last stages, and how the service is
#   bootstrap_scale.sh stop                          stop it; `start` goes on from there
#   bootstrap_scale.sh collect                       the reports and records in one archive
#   bootstrap_scale.sh reset                         drop a stopped run's databases and set its
#                                                    records aside, so that another can start
#
# PROFILE is a path in the checkout, e.g. tests/baselines/scale-profiles/qualifying.json. The
# runner refuses one that is not that commit's own, or a machine the profile does not describe,
# before any work. There is no password, key or token here and none is asked for: the repository
# is public, and the run makes its own disposable database password, which `collect` leaves out.
set -eu
umask 022

BASE=${SCALE_BASE:-/srv/mendari-scale}
UNITS=${SCALE_UNITS:-/etc/systemd/system}
FSTAB=${SCALE_FSTAB:-/etc/fstab}
REPOSITORY=https://github.com/mendari-hq/mendari.git
OWNER=mendari-scale
UNIT=mendari-scale.service
CHECKOUT=$BASE/checkout
WORK=$BASE/run
NODE=v24.24.0  # the one the workflows pin
NODE_DIST=https://nodejs.org/dist/$NODE
TOOLS=$BASE/tools
RUN_PATH=$TOOLS:$TOOLS/node/bin:/usr/local/bin:/usr/bin:/bin

say() { printf '%s\n' "$*" >&2; }
die() { say "refused: $*"; exit 2; }

usage() {
  sed -n '3,23s/^# \{0,1\}//p' "$0" >&2
  exit 2
}

# The runner's own account, with nothing of this shell's environment.
as_owner() {
  runuser -u "$OWNER" -- env -i HOME="$BASE/home" PATH="$RUN_PATH" LANG=C.UTF-8 "$@"
}

server_only() {
  [ "$(uname -s)" = Linux ] || die "this needs a Linux server"
  [ "$(id -u)" = 0 ] || die "run this as root, on a server that serves nothing else"
  command -v systemctl > /dev/null || die "this needs systemd"
  cd /  # the runner's account cannot read root's own folder
}

install_system() {
  command -v apt-get > /dev/null || die "this needs a Debian or an Ubuntu"
  # An upgrade that starts by itself would be in the measurements, and so would swap. Both stay
  # off after a reboot, through which the run goes on by itself: a masked unit starts for nobody.
  set -- apt-daily.timer apt-daily-upgrade.timer apt-daily.service apt-daily-upgrade.service \
    unattended-upgrades.service swap.target
  systemctl mask "$@"
  systemctl stop "$@" || true  # one that is not installed is not running
  if [ -f "$FSTAB" ]; then
    awk '$1 !~ /^#/ && $3 == "swap" { printf "# " } { print }' "$FSTAB" > "$FSTAB.scale"
    cat "$FSTAB.scale" > "$FSTAB"
    rm "$FSTAB.scale"
  fi
  swapoff -a
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -q -y --no-install-recommends ca-certificates curl docker.io git procps xz-utils
  systemctl enable --now docker.service
  if ! id "$OWNER" > /dev/null 2>&1; then
    useradd --system --home-dir "$BASE/home" --groups docker --shell /usr/sbin/nologin "$OWNER"
  fi
  mkdir -p "$BASE/home" "$TOOLS" "$CHECKOUT" "$WORK"
  chown "$OWNER": "$BASE" "$BASE/home" "$TOOLS" "$CHECKOUT" "$WORK"
}

# The whole hash names the whole content, wherever it is fetched from.
check_out() {
  as_owner git init -q "$CHECKOUT"
  as_owner git -C "$CHECKOUT" fetch -q --depth 1 "$2" "$1"
  as_owner git -C "$CHECKOUT" checkout -q --detach "$1"
  [ "$(as_owner git -C "$CHECKOUT" rev-parse HEAD)" = "$1" ] || die "another commit came"
  [ -z "$(as_owner git -C "$CHECKOUT" status --porcelain)" ] || die "the checkout is not clean"
}

# uv from the image the engine's own Dockerfile pins by digest.
install_uv() {
  image=$(sed -n 's/^FROM \(ghcr\.io\/astral-sh\/uv:[^ ]*@sha256:[0-9a-f]\{64\}\) AS uv$/\1/p' \
    "$CHECKOUT/Dockerfile")
  [ -n "$image" ] || die "the Dockerfile pins no uv"
  docker pull -q "$image"
  made=$(docker create "$image")
  docker cp "$made:/uv" "$TOOLS/uv"
  docker rm "$made" > /dev/null
  chmod 755 "$TOOLS/uv"
}

# That Node from its own site, checked against the sums published there. The report records its
# version, and the lock's hash of everything the verifier is built from.
install_node() {
  case $(uname -m) in
    x86_64) arch=x64 ;;
    aarch64) arch=arm64 ;;
    *) die "no Node for this machine" ;;
  esac
  fetched=$(mktemp -d)
  curl -fsS --proto '=https' -o "$fetched/sums" "$NODE_DIST/SHASUMS256.txt"
  line=$(grep -F "  node-$NODE-linux-$arch.tar.xz" "$fetched/sums")
  name=${line##* }
  curl -fsS --proto '=https' -o "$fetched/$name" "$NODE_DIST/$name"
  (cd "$fetched" && printf '%s\n' "$line" | sha256sum -c --quiet -)
  rm -rf "$TOOLS/node"
  mkdir "$TOOLS/node"
  tar -xJf "$fetched/$name" -C "$TOOLS/node" --strip-components 1 --no-same-owner
  rm -rf "$fetched"
}

prepare() {
  printf '%s\n' "$1" | grep -Eq '^[0-9a-f]{40}$' || die "give the commit's whole hash"
  server_only
  install_system
  check_out "$1" "$2"
  install_uv
  install_node
  as_owner sh -c 'cd "$1" && uv sync --frozen --python 3.12' sh "$CHECKOUT"
  # The second verifier is built offline in the run, from what this leaves in npm's cache.
  # shellcheck disable=SC2016  # $1 is the inner shell's
  as_owner sh -c 'd=$(mktemp -d) && cp "$1"/package.json "$1"/package-lock.json "$d" &&
    cd "$d" && npm ci --no-audit --no-fund --ignore-scripts && rm -rf "$d"' \
    sh "$CHECKOUT/verifiers/log"
  # The run starts containers with --pull=never: only these two images, by digest.
  as_owner sh -c 'cd "$1" && .venv/bin/python -c "
from tests.support.bench_scale_store import POOLER, postgres_image
print(postgres_image(), POOLER, sep=chr(10))"' sh "$CHECKOUT" > "$BASE/images"
  while read -r image; do docker pull -q "$image"; done < "$BASE/images"
  say "ready: $(as_owner git -C "$CHECKOUT" rev-parse HEAD)"
}

start() {
  printf '%s\n' "$1" | grep -Eq '^[A-Za-z0-9._/-]+$' || die "give the profile's path"
  server_only
  [ -f "$CHECKOUT/$1" ] || die "the checkout holds no such profile"
  # A reboot starts the same command again, and the runner goes on where it was. An ended run
  # started again does nothing but judge its records.
  cat > "$UNITS/$UNIT" << EOF
[Unit]
Description=Mendari scale run
Requires=docker.service
After=docker.service

[Service]
User=$OWNER
WorkingDirectory=$CHECKOUT
Environment=HOME=$BASE/home PATH=$RUN_PATH LANG=C.UTF-8
ExecStart=$CHECKOUT/.venv/bin/python scripts/qualify_scale.py run --profile $1 --work $WORK
KillMode=mixed
TimeoutStopSec=300
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable -q "$UNIT"
  systemctl restart --no-block "$UNIT"
  say "started: follow it with '$0 status'"
}

status() {
  systemctl show -p ActiveState -p SubState -p ExecMainStatus "$UNIT"
  journalctl -u "$UNIT" -n 20 --no-pager -o cat
}

# Records and the servers' own logs. Never a database, and never the database's password.
collect() {
  [ -f "$WORK/report.json" ] || die "no report yet"
  to=$BASE/scale-report.tar.gz
  set -- run.json report.json stages
  [ ! -d "$WORK/logs" ] || set -- "$@" logs
  tar -czf "$to" -C "$WORK" "$@"
  (cd "$BASE" && sha256sum scale-report.tar.gz)
}

# Only once nothing runs. The records stay on the server, in a folder of their own.
reset() {
  ! systemctl is-active -q "$UNIT" || die "stop the run first"
  [ -f "$WORK/run.json" ] || die "there is no run"
  as_owner sh -c 'cd "$1" && .venv/bin/python scripts/qualify_scale.py clean --work "$2"' \
    sh "$CHECKOUT" "$WORK"
  aside=$WORK-$(date -u +%Y%m%dT%H%M%SZ)
  mv "$WORK" "$aside"
  mkdir "$WORK"
  chown "$OWNER": "$WORK"
  say "set aside: $aside"
}

case "${1:-}" in
  prepare) [ $# -ge 2 ] && [ $# -le 3 ] || usage; prepare "$2" "${3:-$REPOSITORY}" ;;
  start) [ $# -eq 2 ] || usage; start "$2" ;;
  status) [ $# -eq 1 ] || usage; server_only; status ;;
  stop) [ $# -eq 1 ] || usage; server_only; systemctl disable --now "$UNIT" ;;
  collect) [ $# -eq 1 ] || usage; collect ;;
  reset) [ $# -eq 1 ] || usage; server_only; reset ;;
  *) usage ;;
esac
