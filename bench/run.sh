#!/usr/bin/env bash
# Measures Bloodbank and MongoDB one after the other under the same conditions in containers.
#   bench/run.sh [rounds] [targets…]     result: CSV on stdout
# Targets: blood, mongo-wildcard (index on all fields, like Bloodbank), mongo (only the needed
# indexes), blood-cluster and mongo-cluster (three servers, writes confirmed by a majority), and
# mongo-cluster-strict, where a majority also confirms every read (read concern linearizable), as in Bloodbank.
# Columns: target, workload, clients, operations/s, p50 ms, p99 ms
set -euo pipefail
cd "$(dirname "$0")/.."
rounds=${1:-3}; shift || true
targets=("$@"); [ ${#targets[@]} -gt 0 ] || targets=(blood mongo-wildcard mongo blood-cluster mongo-cluster mongo-cluster-strict)
# Its own names, so that several runs do not get in the way of each other.
net=bbank-bench-$$ name=bbank-bench-$$-

(cd bench/load && CGO_ENABLED=0 GOOS=linux GOARCH="$(docker version -f '{{.Server.Arch}}')" go build -o ../../.bench/load .)
[ -n "${IMAGE:-}" ] || docker build -q -t bloodbank . >&2
clean() { for i in 0 1 2; do docker rm -f -v $name$i >/dev/null 2>&1 || true; docker volume rm $name$i >/dev/null 2>&1 || true; done; }
trap 'clean; docker network rm $net >/dev/null 2>&1 || true' EXIT
docker network create $net >/dev/null 2>&1 || true

for _ in $(seq "$rounds"); do
  for target in "${targets[@]}"; do
    clean
    case $target in *-cluster*) servers="0 1 2" limits="--cpus ${CPUS_CLUSTER:-4} --memory 3g" ;; *) servers=0 limits="--cpus ${CPUS:-8} --memory 4g" ;; esac
    addr=
    for i in $servers; do
      run="docker run -d --name $name$i --hostname $name$i --network $net $limits -v $name$i:"
      case $target in
        blood) $run/data -e BLOODBANK_KEY=bench ${IMAGE:-bloodbank} ;;
        blood-cluster) $run/data -e BLOODBANK_KEY=bench ${IMAGE:-bloodbank} --id "$i" --peers "${name}0:7071,${name}1:7071,${name}2:7071" ;;
        mongo-cluster*) $run/data/db mongo:8 --quiet --bind_ip_all --replSet rs ;;
        *) $run/data/db mongo:8 --quiet --bind_ip_all ;;
      esac >/dev/null
      case $target in blood*) addr=$addr,$name$i:7070 ;; *) addr=$addr,$name$i:27017 ;; esac
    done
    addr=${addr#,}
    # A server that starts for the first time needs a few seconds.
    case $target in blood*) for i in $servers; do
      until docker run --rm --network $net --entrypoint bash debian:trixie-slim -c "exec 3<>/dev/tcp/$name$i/7070" 2>/dev/null; do sleep 0.3; done
    done ;; esac
    if [[ $target == mongo-cluster* ]]; then
      members=$(for i in 0 1 2; do printf '{_id:%s,host:"%s%s:27017"},' $i $name $i; done)
      until docker exec ${name}0 mongosh --quiet --eval "rs.initiate({_id:'rs',members:[$members]}).ok" >/dev/null 2>&1; do sleep 0.3; done
      until docker exec ${name}0 mongosh --quiet --eval 'quit(db.hello().primary ? 0 : 1)' >/dev/null 2>&1; do sleep 0.3; done
      addr="$addr/?replicaSet=rs"
    fi
    docker run --rm --network $net --cpus ${CPUS_CLIENT:-4} -v "$PWD/.bench/load:/load:ro" debian:trixie-slim \
      /load -target "$target" -addr "$addr" -seconds "${SECONDS_EACH:-2}" -only "${ONLY:-}" || { docker logs --tail 20 ${name}0 >&2; exit 1; }
  done
done
