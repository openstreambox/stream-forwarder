#!/bin/bash
# Checks a built image: the settings check of every mode, the other programs, and real streams. A test picture goes to
# MediaMTX, the forwarder sends it on in srt mode, and belacoder encodes it again with the pipeline of adapt. ffmpeg in
# the same image receives both over SRT with a passphrase.
# usage: tests/smoke.sh image
set -euo pipefail
shopt -s inherit_errexit
image=${1:?usage: tests/smoke.sh image}
mediamtx=bluenviron/mediamtx:1.22.1@sha256:6f34ff2cb70de9822abf090b51e9a99cebf90f763b764e2364931df9cc27219a
name=smoke-$$
fail() { echo "FAIL: $*" >&2 && exit 1; }
containers=(mediamtx publisher receiver receiver-adapt srt adapt lines old-source old-receiver old)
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
said=$(run "${settings[@]}" -e MODE=srtla -e "ADDITIONAL_ADDRESSES=192.0.2.10 main" "$image" check) &&
  fail "check took the name main"
[ "$said" = "the name of entry 1 in ci_additional_addresses is taken: every name only once, and not main or second" ] ||
  fail "check of the name main said: $said"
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
# Named and weighted further lines. The addresses aren't the container's, so these lines stay down.
start lines "${hardened[@]}" "${settings[@]}" -e MODE=srtla -e "ADDITIONAL_ADDRESSES=192.0.2.10 cell-a 3, 192.0.2.11" \
  "$image"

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

uplinks=$(docker exec "$name-lines" cat /run/forwarder/uplinks)
main=$(head -n 1 <<< "$uplinks" | cut -d ' ' -f 1)
[ "$uplinks" = "$main 10
192.0.2.10 3
192.0.2.11 1" ] || fail "srtla_send got these lines: $uplinks"
log=$(docker logs "$name-lines" 2>&1)
grep -qF "lines: main $main weight 10, cell-a 192.0.2.10 weight 3, line 3 192.0.2.11 weight 1" <<< "$log" ||
  fail "the start of srtla did not list the lines: $log"
for _ in $(seq 10); do
  metrics=$(docker exec "$name-lines" cat /run/forwarder/metrics 2> /dev/null || true)
  grep -q 'line="cell-a"' <<< "$metrics" && break
  sleep 1
done
if ! grep -q 'line="cell-a"' <<< "$metrics" || ! grep -q 'line="line 3"' <<< "$metrics" ||
  grep -q 'line="second"' <<< "$metrics"; then
  fail "the metrics don't name the lines: $metrics"
fi
echo "ok: named lines"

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

# A source that runs for 24.9 days: 15 s into this stream the time in FLV falls from 2^31 ms to 0. This source is ffmpeg
# itself, because MediaMTX would end the connection there. Every picture has to arrive with its time, before and after.
start old-receiver --entrypoint ffprobe "$image" -v error -select_streams v -show_entries packet=pts_time -of csv=p=0 \
  "srt://0.0.0.0:4000?mode=listener&passphrase=$passphrase"
start old-source --entrypoint ffmpeg "$image" -nostdin -hide_banner -loglevel error \
  -re -f lavfi -i testsrc2=size=640x360:rate=30 -re -f lavfi -i sine=frequency=440:sample_rate=48000 \
  -c:v libx264 -preset superfast -bf 2 -g 60 -c:a aac -output_ts_offset 2147468 \
  -f flv -listen 1 rtmp://0.0.0.0:1935/ci
sleep 2
start old "${hardened[@]}" "${settings[@]}" -e MODE=srt -e SOURCE_URL=rtmp://old-source:1935/ci \
  -e "SRT_URL=srt://old-receiver:4000?passphrase=$passphrase" "$image"
for _ in $(seq 30); do
  sleep 2
  times=$(docker logs "$name-old-receiver" 2>&1)
  [ "$(wc -l <<< "$times")" -gt 900 ] && break
done
if [ "$(wc -l <<< "$times")" -le 900 ] || grep -q '^N/A' <<< "$times"; then
  docker logs "$name-old"
  fail "pictures without a time after 24.9 days: $(grep -c '^N/A' <<< "$times") of $(wc -l <<< "$times")"
fi
echo "ok: source of 24.9 days"
