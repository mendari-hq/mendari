#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# CI's Docker daemon asks Google's public cache of Docker Hub first (mirror.gcr.io), and Docker
# Hub itself for what the cache does not hold or when it does not answer.
#
# One change's CI starts some thirty Postgres and PgBouncer containers, each on a fresh machine
# and each a pull counted against one Docker Hub account: three pull requests in a row spent its
# limit, and every job that needed an image failed (2026-12-19).
#
# It changes where bytes come from, never which: every image CI names is pinned by its digest
# (tests/test_supply_chain.py), and Docker refuses content that does not hash to it.
set -euo pipefail

config=/etc/docker/daemon.json
current='{}'
if [ -s "$config" ]; then current="$(sudo cat "$config")"; fi
jq '."registry-mirrors" = ["https://mirror.gcr.io"]' <<<"$current" | sudo tee "$config.new" >/dev/null
sudo mv "$config.new" "$config"
sudo systemctl restart docker
docker info --format '{{json .RegistryConfig.Mirrors}}' | grep -F 'https://mirror.gcr.io/'
