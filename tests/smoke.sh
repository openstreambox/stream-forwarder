#!/bin/bash
# Checks a built image: the settings check of every mode, the other programs, and real streams. A test picture goes to
# MediaMTX, the forwarder sends it on in srt mode, and belacoder encodes it again with the pipeline of adapt. ffmpeg in
# the same image receives both over SRT with a passphrase.
# usage: tests/smoke.sh image
set -euo pipefail
image=${1:?usage: tests/smoke.sh image}
mediamtx=bluenviron/mediamtx:1.22.1@sha256:6f34ff2cb70de9822abf090b51e9a99cebf90f763b764e2364931df9cc27219a
name=smoke-$$
fail() { echo "FAIL: $*" >&2 && exit 1; }
containers=(mediamtx publisher receiver receiver-adapt srt adapt)
cleanup() {
  for c in "${containers[@]}"; do docker rm -f "$name-$c" > /dev/null 2>&1 || true; done
  docker network rm "$name" > /dev/null 2>&1 || true
}
trap cleanup EXIT

# As in docker-compose.yml
hardened=(--read-only --tmpfs /run/forwarder:mode=1777 --cap-drop ALL --security-opt no-new-privileges:true)
passphrase=smoke-test-passphrase
settings=(-e STREAM=ci -e SOURCE_URL=rtmp://mediamtx:1935/ci
  -e "SRT_URL=srt://receiver:4000?streamid=ci&passphrase=$passphrase"
  -e "SRTLA_URL=srtla://192.0.2.1:5000?streamid=ci&passphrase=$passphrase")
run() { docker run --rm --network none "${hardened[@]}" "$@"; }

for mode in off srt srtla adapt; do
  run "${settings[@]}" -e MODE=$mode "$image" check || fail "check refused MODE=$mode"
done
said=$(run "${settings[@]}" -e MODE=bogus "$image" check) && fail "check took MODE=bogus"
[ "$said" = "ci_mode has to be off, srt, srtla or adapt" ] || fail "check of MODE=bogus said: $said"
echo "ok: settings check"
run --entrypoint srtla_send "$image" -v
run --entrypoint moblink-streamer "$image" --version

# start NAME [docker run arguments]: a container in the test network, reachable as NAME
start() {
  local container=$1
  shift
  docker run -d --name "$name-$container" --network "$name" --network-alias "$container" "$@" > /dev/null
}
# received NAME: whether the receiver NAME got H.264 video and AAC sound
received() {
  local log
  log=$(docker logs "$name-$1" 2>&1)
  grep -q 'Video: h264' <<< "$log" && grep -q 'Audio: aac' <<< "$log"
}
receiver() {
  start "$1" --entrypoint ffmpeg "$image" -nostdin -hide_banner \
    -i "srt://0.0.0.0:4000?mode=listener&passphrase=$passphrase" -f null -
}

docker network create "$name" > /dev/null
start mediamtx "$mediamtx"
receiver receiver
receiver receiver-adapt
sleep 2
start publisher --entrypoint ffmpeg "$image" -nostdin -hide_banner -loglevel error \
  -re -f lavfi -i testsrc2=size=640x360:rate=30 -re -f lavfi -i sine=frequency=440:sample_rate=48000 \
  -c:v libx264 -preset ultrafast -g 60 -c:a aac -f flv rtmp://mediamtx:1935/ci
start srt "${hardened[@]}" "${settings[@]}" -e MODE=srt "$image"
# The forwarder in adapt writes the pipeline. Its srtla_send finds no receiver.
start adapt "${hardened[@]}" "${settings[@]}" -e MODE=adapt -e MAX_KBPS=2000 -e MIN_KBPS=500 -e FPS=30 "$image"

metrics=
for _ in $(seq 30); do
  sleep 2
  metrics=$(docker exec "$name-srt" cat /run/forwarder/metrics 2> /dev/null || true)
  grep -qx 'stream_forwarder_state 2' <<< "$metrics" && received receiver && break
done
bits=$(awk '$1 == "stream_forwarder_bits_per_second" { print int($2) }' <<< "$metrics")
if ! grep -qx 'stream_forwarder_state 2' <<< "$metrics" || ! received receiver || [ "${bits:-0}" -le 100000 ]; then
  docker logs "$name-srt"
  echo "$metrics"
  docker logs "$name-receiver"
  fail "the stream in srt mode did not arrive"
fi
echo "ok: srt mode sends $bits bit/s"

# Now that the source is there, belacoder runs a second time in the adapt container and sends straight to an SRT
# receiver, with the passphrase where forward.sh puts it.
docker exec -d -e SRT_PASSPHRASE="$passphrase" "$name-adapt" \
  belacoder /run/forwarder/pipeline receiver-adapt 4000 -l 2000 -b /run/forwarder/bitrate -s ci
for _ in $(seq 15); do
  sleep 2
  received receiver-adapt && break
done
received receiver-adapt || {
  docker logs "$name-receiver-adapt"
  fail "the stream of the adapt pipeline did not arrive"
}
echo "ok: adapt pipeline"
