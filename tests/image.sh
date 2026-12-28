#!/usr/bin/env bash
# Tests the container image: start, restart, stop, backup and restore.
#   tests/image.sh IMAGE
set -euo pipefail
image=$1 name=bbank-image-test-$$ files=$(mktemp -d)
clean() { docker rm -f -v "$name" >/dev/null 2>&1 || true; docker volume rm "$name" >/dev/null 2>&1 || true; rm -rf "$files"; }
trap clean EXIT
fail() { echo "ERROR: $1" >&2; docker logs --tail 20 "$name" >&2 || true; exit 1; }

start() {
  docker run -d --name "$name" -p 127.0.0.1::7070 -v "$name:/data" -e BLOODBANK_KEY=secret "$image" >/dev/null
  wait_healthy
}
wait_healthy() {
  for _ in $(seq 150); do
    if [ "$(docker inspect -f '{{.State.Health.Status}}' "$name")" = healthy ]; then
      url=http://$(docker port "$name" 7070/tcp)
      return
    fi
    sleep 0.2
  done
  fail "the container does not become healthy"
}
api() { curl -sS -H 'Authorization: Bearer secret' -H 'Content-Type: application/json' "$url$1" "${@:2}"; }
document() { api '/collections/c/docs/1?pk=p' | grep -q '"n":7' || fail "the document is missing $1"; }
# As the owner of the folder, because the image has a user of its own.
task() { docker run --rm --network "container:$name" --user "$(id -u)" -v "$files:/backup" -e BLOODBANK_KEY=secret "$image" "$@"; }

if message=$(docker run --rm "$image" 2>&1); then fail "it starts without a key"; fi
[[ $message == *"Set BLOODBANK_KEY"* ]] || fail "no helpful message without a key: $message"

start
[ "$(docker exec "$name" id -u)" != 0 ] || fail "it runs as root"
[ "$(curl -s -o /dev/null -w '%{http_code}' "$url/collections")" = 401 ] || fail "it answers without a key"
api /collections -d '{"name":"c","partition_key":"pk"}' >/dev/null
api /collections/c/docs -d '{"id":"1","pk":"p","n":7}' >/dev/null
document "after writing"
docker restart "$name" >/dev/null
wait_healthy
document "after a restart"
task backup /backup/db.backup
docker stop -t 30 "$name" >/dev/null
[ "$(docker inspect -f '{{.State.ExitCode}}' "$name")" = 0 ] || fail "it does not stop cleanly"

docker rm "$name" >/dev/null
docker volume rm "$name" >/dev/null
start
task restore /backup/db.backup
document "after restoring"
echo "image ok"
