#!/usr/bin/env bash
# Misst Bloodbank und MongoDB nacheinander unter gleichen Bedingungen in Containern.
#   bench/run.sh [Durchläufe] [Ziele…]     Ergebnis: CSV auf stdout
# Spalten: Ziel, Arbeitslast, Clients, Vorgänge/s, p50 ms, p99 ms
set -euo pipefail
cd "$(dirname "$0")/.."
rounds=${1:-3}; shift || true
targets=("$@"); [ ${#targets[@]} -gt 0 ] || targets=(blood mongo-wildcard mongo)
net=bbank-bench db=bbank-bench-db vol=bbank-bench-data
limits=(--cpus 8 --memory 4g)

(cd bench/load && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o ../../.bench/load .)
docker build -q -t bloodbank -f bench/Dockerfile . >&2
clean() { docker rm -f $db >/dev/null 2>&1 || true; docker volume rm $vol >/dev/null 2>&1 || true; }
trap 'clean; docker network rm $net >/dev/null 2>&1 || true' EXIT
docker network create $net >/dev/null 2>&1 || true

for _ in $(seq "$rounds"); do
  for target in "${targets[@]}"; do
    clean
    if [ "$target" = blood ]; then
      docker run -d --name $db --network $net "${limits[@]}" -v $vol:/data bloodbank ${BBANK_ARGS:-} >/dev/null
      addr=$db:7070
    else
      docker run -d --name $db --network $net "${limits[@]}" -v $vol:/data/db mongo:8 --quiet --bind_ip_all >/dev/null
      addr=$db:27017
    fi
    docker run --rm --network $net --cpus 6 -v "$PWD/.bench/load:/load:ro" debian:trixie-slim \
      /load -target "$target" -addr "$addr" -seconds "${SECONDS_EACH:-2}" -only "${ONLY:-}" || { docker logs --tail 20 $db >&2; exit 1; }
  done
done
