#!/bin/bash
# Checks the lending role end to end: settings check, two policy-routed lines with the image's own moblink-streamer,
# packet counts per interface, no leak over the default route when a line loses its route, address bounce recovery,
# server outage tolerance, port/password change with URL failover, clean stream teardown, fast stop while the server
# hangs, persistent line UUIDs, and isolation from a running forwarder in the same compose project.
# usage: tests/lend-smoke.sh image
set -euo pipefail
shopt -s inherit_errexit
image=${1:?usage: tests/lend-smoke.sh image}
here=$(cd "$(dirname "$0")/.." && pwd)
mediamtx=bluenviron/mediamtx:1.22.1@sha256:6f34ff2cb70de9822abf090b51e9a99cebf90f763b764e2364931df9cc27219a
name=lend-smoke-$$
work=$(mktemp -d)
# Pick a high /16 octet unlikely to collide with existing bridges.
octet=$((200 + ($$ % 40)))
lan_net="10.$octet.0"
line1_net="10.$octet.1"
line2_net="10.$octet.2"
wan_net="10.$octet.99"
fail() { echo "FAIL: $*" >&2 && exit 1; }

cleanup() {
  docker compose -p "$name-iso" -f "$here/docker-compose.yml" -f "$here/lend.yml" -f "$work/iso.yml" \
    down -v --remove-orphans > /dev/null 2>&1 || true
  for c in lend lend2 phone net receiver router; do
    docker rm -f "$name-$c" > /dev/null 2>&1 || true
  done
  for n in lan line1 line2 wan; do
    docker network rm "$name-$n" > /dev/null 2>&1 || true
  done
  docker volume rm "$name-state" > /dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

hardened=(--read-only --cap-drop ALL --security-opt no-new-privileges:true)
run_check() {
  docker run --rm --network none "${hardened[@]}" --entrypoint /usr/bin/python3 "$@" "$image" /usr/local/bin/lend.py check
}

# 1. Settings check and binary version (no network, read-only, nobody).
run_check -e LEND_ADDRESSES="192.0.2.10 cell-a, 192.0.2.11 cell-b" \
  -e LEND_URL="https://control.example/lend" -e LEND_TOKEN="smoke-secret-token" ||
  fail "lend check refused valid server settings"
run_check -e LEND_ADDRESSES="192.0.2.10 cell-a" \
  -e LEND_STREAM_URL="ws://192.0.2.20:7777" -e LEND_PASSWORD="smoke-password" ||
  fail "lend check refused valid fixed settings"
said=$(run_check -e LEND_ADDRESSES="192.0.2.10 cell-a" \
  -e LEND_URL="http://control.example/lend" -e LEND_TOKEN="smoke-secret-token") &&
  fail "lend check allowed non-localhost http://"
[ "$said" = "LEND_URL has to use https:// (http:// is only allowed for localhost)" ] ||
  fail "unexpected check error: $said"
grep -q "smoke-secret-token" <<< "$said" && fail "lend check leaked token"
docker run --rm --network none "${hardened[@]}" --entrypoint moblink-relay "$image" --version
echo "ok: lend settings check"

# 2. Isolated multi-network topology (internal networks: nothing touches the host's internet or Wi-Fi).
docker network create --internal --subnet "$lan_net.0/24" "$name-lan" > /dev/null
docker network create --internal --subnet "$line1_net.0/24" "$name-line1" > /dev/null
docker network create --internal --subnet "$line2_net.0/24" "$name-line2" > /dev/null
docker network create --internal --subnet "$wan_net.0/24" "$name-wan" > /dev/null
docker volume create "$name-state" > /dev/null

# Router forwarding between lan/line1/line2 and wan.
docker run -d --name "$name-router" --cap-add NET_ADMIN --sysctl net.ipv4.ip_forward=1 \
  --network "$name-lan" --ip "$lan_net.254" -u 0 --entrypoint sleep "$image" infinity > /dev/null
docker network connect --ip "$line1_net.254" "$name-line1" "$name-router"
docker network connect --ip "$line2_net.254" "$name-line2" "$name-router"
docker network connect --ip "$wan_net.254" "$name-wan" "$name-router"

# UDP echo + per-source-IP packet counter receiver on wan.
docker run -d --name "$name-receiver" --cap-add NET_ADMIN \
  --network "$name-wan" --ip "$wan_net.2" -u 0 --entrypoint /bin/bash "$image" -c "
ip route replace default via $wan_net.254
exec python3 -u -c '
import json, socket, threading
from collections import Counter
counts = Counter()
lock = threading.Lock()
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind((\"0.0.0.0\", 5000))
def write_counts():
    with lock:
        data = dict(counts)
    open(\"/tmp/counts.json.new\", \"w\").write(json.dumps(data))
    import os; os.replace(\"/tmp/counts.json.new\", \"/tmp/counts.json\")
write_counts()
while True:
    data, addr = sock.recvfrom(2048)
    with lock:
        counts[addr[0]] += 1
    write_counts()
    sock.sendto(b\"ok:\" + data if len(data) % 2 else b\"ok\" + data, addr)
'" > /dev/null

# Network holder for lend: configures policy routing and runs the stub HTTP control server on localhost:18080.
docker run -d --name "$name-net" --cap-add NET_ADMIN \
  --network "$name-lan" --ip "$lan_net.10" -u 0 --entrypoint sleep "$image" infinity > /dev/null
docker network connect --ip "$line1_net.10" "$name-line1" "$name-net"
docker network connect --ip "$line2_net.10" "$name-line2" "$name-net"

docker exec "$name-net" /bin/bash -c "
set -eu
dev_of() { ip -4 -o addr show | awk -v ip=\"\$1\" '\$4 ~ \"^\" ip \"/\" { print \$2; exit }'; }
lan_dev=\$(dev_of $lan_net.10)
line1_dev=\$(dev_of $line1_net.10)
line2_dev=\$(dev_of $line2_net.10)
printf '%s\n' \"\$lan_dev\" > /tmp/lan_dev
printf '%s\n' \"\$line1_dev\" > /tmp/line1_dev
printf '%s\n' \"\$line2_dev\" > /tmp/line2_dev
ip route replace default via $lan_net.254 dev \"\$lan_dev\"
ip route replace default via $line1_net.254 dev \"\$line1_dev\" table 101
ip rule add from $line1_net.10 lookup 101
ip route replace default via $line2_net.254 dev \"\$line2_dev\" table 102
ip rule add from $line2_net.10 lookup 102
"

line1_dev=$(docker exec "$name-net" cat /tmp/line1_dev)
line2_dev=$(docker exec "$name-net" cat /tmp/line2_dev)

stream_id="11111111-2222-4333-8444-555555555555"
set_stub() {
  docker exec -i "$name-net" /bin/bash -c 'cat > /tmp/stub-state.json.new && mv /tmp/stub-state.json.new /tmp/stub-state.json' <<< "$1"
}
set_stub "{\"status\":200,\"hang\":false,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"name\":\"Cam 1\",\"urls\":[\"ws://$lan_net.2:7777\"],\"password\":\"smoke-pw-1\"}]}}"

docker exec -d "$name-net" python3 -u -c '
import http.server, json, time
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n).decode()
        with open("/tmp/stub-posts.jsonl", "a") as fh:
            fh.write(json.dumps({"auth": self.headers.get("Authorization", ""), "body": json.loads(raw)}) + "\n")
        cfg = json.loads(open("/tmp/stub-state.json").read())
        if cfg.get("hang"):
            time.sleep(60)
            return
        body = json.dumps(cfg["body"]).encode() if cfg["status"] == 200 else b"unavailable"
        self.send_response(cfg["status"])
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", 18080), H).serve_forever()
'

# Phone container running the image's own moblink-streamer.
docker run -d --name "$name-phone" --cap-add NET_ADMIN --device /dev/net/tun \
  --network "$name-lan" --ip "$lan_net.2" -u 0 --entrypoint sleep "$image" infinity > /dev/null
docker exec "$name-phone" ip route replace default via "$lan_net.254"
docker exec -d "$name-phone" moblink-streamer --name phone --id phone --password smoke-pw-1 \
  --no-log-timestamps --websocket-server-port 7777 --destination-address "$wan_net.2" --destination-port 5000

# The real hardened lend container sharing $name-net's network namespace.
docker run -d --name "$name-lend" "${hardened[@]}" --init \
  --network "container:$name-net" \
  -v "$name-state:/var/lib/stream-forwarder" \
  -e LEND_ADDRESSES="$line1_net.10 cell-a, $line2_net.10 cell-b" \
  -e LEND_URL="http://localhost:18080/lend" \
  -e LEND_TOKEN="smoke-token-secret" \
  --entrypoint /usr/bin/python3 "$image" /usr/local/bin/lend.py > /dev/null

# Helpers to query receiver counts, interface TX packets, last POST, and send UDP via a relay TUN on phone.
recv_count() {
  docker exec "$name-receiver" python3 -c "import json,sys; print(json.load(open('/tmp/counts.json')).get(sys.argv[1], 0))" "$1"
}
tx_packets() {
  docker exec "$name-net" cat "/sys/class/net/$1/statistics/tx_packets"
}
last_post() {
  docker exec "$name-net" tail -n 1 /tmp/stub-posts.jsonl 2> /dev/null || true
}
relay_pids() {
  docker exec "$name-lend" pgrep -x moblink-relay 2> /dev/null | sort || true
}
wait_for_states() {
  local want_a=$1 want_b=$2
  for _ in $(seq 30); do
    local line ok
    line=$(last_post)
    if [ -n "$line" ]; then
      ok=$(python3 -c '
import json, sys
d = json.loads(sys.argv[1])["body"]["lines"]
by_name = {x["name"]: x["to"].get(sys.argv[2], "") for x in d}
print("yes" if by_name.get("cell-a") == sys.argv[3] and by_name.get("cell-b") == sys.argv[4] else "no")
' "$line" "$stream_id" "$want_a" "$want_b")
      [ "$ok" = yes ] && return 0
    fi
    sleep 0.5
  done
  docker logs "$name-lend"
  fail "did not reach expected line states ($want_a, $want_b); last post: $(last_post)"
}
send_via_tun() {
  local suffix=$1 count=$2
  docker exec "$name-phone" python3 -c '
import re, socket, subprocess, sys, time
suffix, count, dst = sys.argv[1], int(sys.argv[2]), sys.argv[3]
out = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "up"], text=True)
src = None
for line in out.splitlines():
    m = re.match(r"^\d+:\s+(\S+)\s+inet\s+([0-9.]+)/", line)
    if m and m.group(1).endswith("-" + suffix):
        src = m.group(2)
        break
assert src, f"no TUN for {suffix}: {out}"
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind((src, 0))
s.settimeout(2.0)
got = 0
for i in range(count):
    payload = f"{suffix}:{i:04d}".encode()
    if len(payload) % 2:
        payload += b"."
    s.sendto(payload, (dst, 5000))
    data, _ = s.recvfrom(2048)
    if data == b"ok" + payload:
        got += 1
assert got == count, f"got {got}/{count} echoes on {suffix}"
' "$suffix" "$count" "$wan_net.2"
}

# Scenario 1: both lines connect and carry packets over their own interfaces.
wait_for_states waits waits
for _ in $(seq 20); do
  tuns=$(docker exec "$name-phone" ip -4 -o addr show up)
  grep -q -- '-cell-a ' <<< "$tuns" && grep -q -- '-cell-b ' <<< "$tuns" && break
  sleep 0.5
done
tx1_before=$(tx_packets "$line1_dev")
tx2_before=$(tx_packets "$line2_dev")
r1_before=$(recv_count "$line1_net.10")
r2_before=$(recv_count "$line2_net.10")
send_via_tun cell-a 20
send_via_tun cell-b 20
tx1_after=$(tx_packets "$line1_dev")
tx2_after=$(tx_packets "$line2_dev")
r1_after=$(recv_count "$line1_net.10")
r2_after=$(recv_count "$line2_net.10")
rdef=$(recv_count "$lan_net.10")
[ $((tx1_after - tx1_before)) -ge 20 ] || fail "line1 TX packets did not grow: $tx1_before -> $tx1_after"
[ $((tx2_after - tx2_before)) -ge 20 ] || fail "line2 TX packets did not grow: $tx2_before -> $tx2_after"
[ $((r1_after - r1_before)) -ge 20 ] || fail "receiver did not see 20 packets from line1"
[ $((r2_after - r2_before)) -ge 20 ] || fail "receiver did not see 20 packets from line2"
[ "$rdef" -eq 0 ] || fail "receiver saw $rdef packets from default route"
echo "ok: both lines carried 20/20 packets on their own interfaces (line1 +$((tx1_after - tx1_before)), line2 +$((tx2_after - tx2_before)), default $rdef)"

# Record persistent line UUIDs from the first container.
ids_first=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1])["body"]["lines"]; print(",".join(x["id"] for x in d))' "$(last_post)")

# Scenario 2: line2 loses its route (falls through to default route if not stopped) -> pauses, 0 packets leak.
docker exec "$name-net" ip route del default table 102
wait_for_states waits ""
[ "$(relay_pids | wc -l)" -eq 1 ] || fail "expected 1 relay when line2 has no route"
r2_paused=$(recv_count "$line2_net.10")
rdef_paused=$(recv_count "$lan_net.10")
send_via_tun cell-a 10
[ "$(recv_count "$line2_net.10")" -eq "$r2_paused" ] || fail "packets leaked from line2 while paused"
[ "$(recv_count "$lan_net.10")" -eq "$rdef_paused" ] || fail "packets leaked over default route while line2 paused"
echo "ok: line without route pauses with zero default-route leak"

# Restore line2's route -> comes back by itself.
docker exec "$name-net" ip route add default via "$line2_net.254" dev "$line2_dev" table 102
wait_for_states waits waits
for _ in $(seq 20); do
  tuns=$(docker exec "$name-phone" ip -4 -o addr show up)
  grep -q -- '-cell-b ' <<< "$tuns" && break
  sleep 0.5
done
r2_before=$(recv_count "$line2_net.10")
send_via_tun cell-b 10
[ $(($(recv_count "$line2_net.10") - r2_before)) -ge 10 ] || fail "line2 did not carry traffic after route return"
echo "ok: line2 recovered after route return"

# Scenario 3: line2 address disappears and returns -> comes back by itself and forwards traffic.
docker exec "$name-net" ip addr del "$line2_net.10/24" dev "$line2_dev"
wait_for_states waits ""
docker exec "$name-net" /bin/bash -c "ip addr add $line2_net.10/24 dev $line2_dev && ip route replace default via $line2_net.254 dev $line2_dev table 102"
wait_for_states waits waits
for _ in $(seq 20); do
  tuns=$(docker exec "$name-phone" ip -4 -o addr show up)
  grep -q -- '-cell-b ' <<< "$tuns" && break
  sleep 0.5
done
r2_before=$(recv_count "$line2_net.10")
send_via_tun cell-b 10
[ $(($(recv_count "$line2_net.10") - r2_before)) -ge 10 ] || fail "line2 did not carry traffic after address bounce"
echo "ok: line2 recovered after address bounce"

# Scenario 4: server returns 503 -> running relays unchanged and traffic continues.
pids_before=$(relay_pids)
set_stub '{"status":503,"hang":false,"body":{}}'
sleep 7
pids_after=$(relay_pids)
[ "$pids_before" = "$pids_after" ] || fail "relays changed during server 503 ($pids_before -> $pids_after)"
send_via_tun cell-a 10
send_via_tun cell-b 10
echo "ok: server 503 changed nothing"

# Scenario 5: new port and password under same stream ID, with dead first URL -> failover & reconnect.
docker exec "$name-phone" pkill -x moblink-streame || true
sleep 0.5
docker exec -d "$name-phone" moblink-streamer --name phone --id phone --password smoke-pw-2 \
  --no-log-timestamps --websocket-server-port 7778 --destination-address "$wan_net.2" --destination-port 5000
set_stub "{\"status\":200,\"hang\":false,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"name\":\"Cam 1\",\"urls\":[\"ws://$lan_net.99:7778\",\"ws://$lan_net.2:7778\"],\"password\":\"smoke-pw-2\"}]}}"
for _ in $(seq 30); do
  pids_now=$(relay_pids)
  [ -n "$pids_now" ] && [ "$pids_now" != "$pids_before" ] && [ "$(wc -l <<< "$pids_now")" -eq 2 ] && break
  sleep 0.5
done
wait_for_states waits waits
for _ in $(seq 20); do
  tuns=$(docker exec "$name-phone" ip -4 -o addr show up)
  grep -q -- '-cell-a ' <<< "$tuns" && grep -q -- '-cell-b ' <<< "$tuns" && break
  sleep 0.5
done
send_via_tun cell-a 10
send_via_tun cell-b 10
echo "ok: new port, password and second answering URL taken up"

# Scenario 6: stream ends -> leaves no relay process behind.
set_stub '{"status":200,"hang":false,"body":{"to":[]}}'
for _ in $(seq 25); do
  [ -z "$(relay_pids)" ] && break
  sleep 0.5
done
[ -z "$(relay_pids)" ] || fail "relays left behind after stream ended: $(relay_pids)"
echo "ok: ended stream left no relay processes"

# Scenario 7: stopping container while server hangs ends fast and never logs secrets.
set_stub "{\"status\":200,\"hang\":false,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"name\":\"Cam 1\",\"urls\":[\"ws://$lan_net.2:7778\"],\"password\":\"smoke-pw-2\"}]}}"
wait_for_states waits waits
set_stub '{"status":200,"hang":true,"body":{}}'
sleep 1
t0=$(date +%s)
docker stop -t 10 "$name-lend" > /dev/null
t1=$(date +%s)
elapsed=$((t1 - t0))
[ "$elapsed" -le 5 ] || fail "stopping lend while server hung took ${elapsed}s"
lend_logs=$(docker logs "$name-lend" 2>&1)
for secret in smoke-token-secret smoke-pw-1 smoke-pw-2; do
  grep -qF "$secret" <<< "$lend_logs" && fail "secret leaked into lend logs"
done
echo "ok: stop while server hung finished in ${elapsed}s with no secrets in logs"

# Scenario 8: container recreate with same lend-state volume keeps the exact same line UUIDs.
docker exec "$name-net" rm -f /tmp/stub-posts.jsonl
set_stub '{"status":200,"hang":false,"body":{"to":[]}}'
docker run -d --name "$name-lend2" "${hardened[@]}" --init \
  --network "container:$name-net" \
  -v "$name-state:/var/lib/stream-forwarder" \
  -e LEND_ADDRESSES="$line1_net.10 cell-a, $line2_net.10 cell-b" \
  -e LEND_URL="http://localhost:18080/lend" \
  -e LEND_TOKEN="smoke-token-secret" \
  --entrypoint /usr/bin/python3 "$image" /usr/local/bin/lend.py > /dev/null
for _ in $(seq 20); do
  [ -n "$(last_post)" ] && break
  sleep 0.5
done
ids_second=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1])["body"]["lines"]; print(",".join(x["id"] for x in d))' "$(last_post)")
[ "$ids_first" = "$ids_second" ] || fail "line UUIDs changed across recreate: $ids_first vs $ids_second"
echo "ok: persistent line UUIDs kept across recreate ($ids_second)"

# Scenario 9: killing lend in the same compose project changes nothing for a running forwarder.
cat > "$work/iso.yml" << EOF
services:
  mediamtx:
    image: $mediamtx
    networks: [iso]
  receiver:
    image: $image
    networks: [iso]
    entrypoint: ["ffmpeg", "-nostdin", "-hide_banner", "-i", "srt://0.0.0.0:4000?mode=listener&passphrase=iso-passphrase-1", "-f", "null", "-"]
  publisher:
    image: $image
    networks: [iso]
    depends_on: [mediamtx]
    entrypoint: ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-c:a", "aac", "-f", "flv", "rtmp://mediamtx:1935/iso"]
  forwarder:
    image: $image
    network_mode: ""
    networks: [iso]
    environment:
      STREAM: iso
      MODE: srt
      SOURCE_URL: rtmp://mediamtx:1935/iso
      SRT_URL: srt://receiver:4000?streamid=iso&passphrase=iso-passphrase-1
  lend:
    image: $image
    network_mode: ""
    networks: [iso]
    environment:
      LEND_ADDRESSES: 192.0.2.10 cell-a
      LEND_STREAM_URL: ws://192.0.2.20:7777
      LEND_PASSWORD: iso-lend-password
networks:
  iso:
    internal: true
EOF
compose=(docker compose -p "$name-iso" -f "$here/docker-compose.yml" -f "$here/lend.yml" -f "$work/iso.yml")
"${compose[@]}" up -d --no-build > /dev/null
fwd_cid=$("${compose[@]}" ps -q forwarder)
for _ in $(seq 30); do
  sleep 1
  metrics=$(docker exec "$fwd_cid" cat /run/forwarder/metrics 2> /dev/null || true)
  rlog=$("${compose[@]}" logs receiver 2>&1 || true)
  grep -qx 'stream_forwarder_state 2' <<< "$metrics" && grep -q 'Video: h264' <<< "$rlog" && break
done
grep -qx 'stream_forwarder_state 2' <<< "$metrics" || fail "forwarder did not reach state 2 in compose isolation test"
ffmpeg_pid_before=$(docker exec "$fwd_cid" pgrep -x ffmpeg)
sent_before=$(docker exec "$fwd_cid" cat /run/forwarder/sent)
"${compose[@]}" kill lend > /dev/null
sleep 4
fwd_cid_after=$("${compose[@]}" ps -q forwarder)
ffmpeg_pid_after=$(docker exec "$fwd_cid" pgrep -x ffmpeg)
sent_after=$(docker exec "$fwd_cid" cat /run/forwarder/sent)
metrics_after=$(docker exec "$fwd_cid" cat /run/forwarder/metrics)
[ "$fwd_cid" = "$fwd_cid_after" ] || fail "forwarder container changed when lend was killed"
[ "$ffmpeg_pid_before" = "$ffmpeg_pid_after" ] || fail "forwarder ffmpeg restarted when lend was killed"
grep -qx 'stream_forwarder_state 2' <<< "$metrics_after" || fail "forwarder left state 2 when lend was killed"
[ "$sent_after" -gt "$sent_before" ] || fail "forwarder stopped sending when lend was killed ($sent_before -> $sent_after)"
echo "ok: killing lend in same compose project left running forwarder untouched ($sent_before -> $sent_after bytes)"
