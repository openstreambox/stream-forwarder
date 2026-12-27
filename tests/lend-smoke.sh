#!/bin/bash
# Checks the lending role end to end: settings and host-fallback checks, two policy-routed lines with the image's own
# moblink-streamer, packet counts per interface, real egress counts during continuous traffic across route loss with
# and without host unreachable fallback, 50 ms and 220 ms (first-packet) flaps, carrier loss, immunity to unrelated
# interface/container churn, address bounce recovery, server 503/incomplete/malformed tolerance, silent-listener URL
# rotation, clean stream teardown, fast exit-0 stop while server hangs, persistent locked line UUIDs, and adding or
# killing lend beside an older running forwarder in the same compose project.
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
  if [ "$?" -ne 0 ]; then
    docker logs --timestamps "$name-lend" >&2 || true
  fi
  docker compose -p "$name-iso" -f "$here/docker-compose.yml" -f "$here/lend.yml" -f "$work/iso.yml" \
    down -v --remove-orphans > /dev/null 2>&1 || true
  for c in lend lend2 lend3 phone net receiver router churn; do
    docker rm -f "$name-$c" > /dev/null 2>&1 || true
  done
  for n in lan line1 line2 wan churn; do
    docker network rm "$name-$n" > /dev/null 2>&1 || true
  done
  docker volume rm "$name-state" > /dev/null 2>&1 || true
  docker rmi -f "$name-fwd:old" "$name-lend:new" > /dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

hardened=(--read-only --cap-drop ALL --security-opt no-new-privileges:true)
run_check() {
  docker run --rm --network none "${hardened[@]}" --entrypoint /usr/bin/python3 "$@" "$image" /usr/local/bin/lend.py check
}

# 1. Settings check, distinct compose image tag, and binary version (no network, read-only, nobody).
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
compose_imgs=$(docker compose -f "$here/docker-compose.yml" -f "$here/lend.yml" config --format json |
  python3 -c 'import json,sys; s=json.load(sys.stdin)["services"]; print(s["forwarder"]["image"], s["lend"]["image"])')
read -r fwd_cfg_img lend_cfg_img <<< "$compose_imgs"
[ "$fwd_cfg_img" != "$lend_cfg_img" ] || fail "lend.yml shares image tag with forwarder: $lend_cfg_img"
echo "ok: lend settings check (forwarder=$fwd_cfg_img, lend=$lend_cfg_img)"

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
import json, os, socket, threading
from collections import Counter
counts = Counter()
lock = threading.Lock()
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind((\"0.0.0.0\", 5000))
def write_counts():
    with lock:
        data = dict(counts)
    open(\"/tmp/counts.json.new\", \"w\").write(json.dumps(data))
    os.replace(\"/tmp/counts.json.new\", \"/tmp/counts.json\")
write_counts()
while True:
    data, addr = sock.recvfrom(2048)
    with lock:
        counts[addr[0]] += 1
    write_counts()
    sock.sendto(b\"ok:\" + data if len(data) % 2 else b\"ok\" + data, addr)
'" > /dev/null

# Network holder for lend: policy routing + veth bridge for real carrier-loss testing on line2 + stub control server.
docker run -d --name "$name-net" --cap-add NET_ADMIN \
  --network "$name-lan" --ip "$lan_net.10" -u 0 --entrypoint sleep "$image" infinity > /dev/null
docker network connect --ip "$line1_net.10" "$name-line1" "$name-net"
docker network connect --ip "$line2_net.10" "$name-line2" "$name-net"

docker exec "$name-net" /bin/bash -c "
set -eu
dev_of() { ip -4 -o addr show | awk -v ip=\"\$1\" '\$4 ~ \"^\" ip \"/\" { print \$2; exit }'; }
lan_dev=\$(dev_of $lan_net.10)
line1_dev=\$(dev_of $line1_net.10)
line2_raw=\$(dev_of $line2_net.10)
ip link add br2 type bridge
ip link add line2a type veth peer name line2b
ip addr flush dev \"\$line2_raw\"
ip link set \"\$line2_raw\" master br2 up
ip link set line2b master br2 up
ip link set br2 up
ip link set line2a up
ip addr add $line2_net.10/24 dev line2a
printf '%s\n' \"\$lan_dev\" > /tmp/lan_dev
printf '%s\n' \"\$line1_dev\" > /tmp/line1_dev
printf '%s\n' line2a > /tmp/line2_dev
printf '%s\n' \"\$line2_raw\" > /tmp/line2_raw
ip route replace default via $lan_net.254 dev \"\$lan_dev\"
ip route replace default via $line1_net.254 dev \"\$line1_dev\" table 101
ip route replace unreachable default metric 1000 table 101
ip rule add pref 100 from $line1_net.10 lookup 101
ip route replace default via $line2_net.254 dev line2a table 102
ip rule add pref 101 from $line2_net.10 lookup 102
"

lan_dev=$(docker exec "$name-net" cat /tmp/lan_dev)
line1_dev=$(docker exec "$name-net" cat /tmp/line1_dev)
line2_dev=$(docker exec "$name-net" cat /tmp/line2_dev)
line2_raw=$(docker exec "$name-net" cat /tmp/line2_raw)

# Check host fallback warning: table 102 currently lacks unreachable default -> warns only for cell-b.
warn_out=$(docker run --rm --network "container:$name-net" "${hardened[@]}" \
  -e LEND_ADDRESSES="$line1_net.10 cell-a, $line2_net.10 cell-b" \
  -e LEND_URL="http://localhost:18080/lend" -e LEND_TOKEN="smoke-token-secret" \
  --entrypoint /usr/bin/python3 "$image" /usr/local/bin/lend.py check 2>&1)
grep -q "warning: line cell-b ($line2_net.10) has no unreachable fallback route in table 102" <<< "$warn_out" ||
  fail "expected fallback warning for cell-b, got: $warn_out"
grep -q "cell-a" <<< "$warn_out" && fail "unexpected fallback warning for guarded cell-a: $warn_out"
docker exec "$name-net" ip route replace unreachable default metric 1000 table 102
clean_out=$(docker run --rm --network "container:$name-net" "${hardened[@]}" \
  -e LEND_ADDRESSES="$line1_net.10 cell-a, $line2_net.10 cell-b" \
  -e LEND_URL="http://localhost:18080/lend" -e LEND_TOKEN="smoke-token-secret" \
  --entrypoint /usr/bin/python3 "$image" /usr/local/bin/lend.py check 2>&1)
[ -z "$clean_out" ] || fail "expected no fallback warning after adding unreachable default, got: $clean_out"
echo "ok: lend check warns without host fallback and is silent with it here"

stream_id="11111111-2222-4333-8444-555555555555"
set_stub() {
  docker exec -i "$name-net" /bin/bash -c 'cat > /tmp/stub-state.json.new && mv /tmp/stub-state.json.new /tmp/stub-state.json' <<< "$1"
}
set_stub "{\"status\":200,\"hang\":false,\"short_by\":0,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"name\":\"Cam 1\",\"urls\":[\"ws://$lan_net.2:7777\"],\"password\":\"smoke-pw-1\"}]}}"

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
            open("/tmp/entered-hang", "w").close()
            time.sleep(60)
            return
        body = json.dumps(cfg["body"]).encode() if cfg["status"] == 200 else b"unavailable"
        short_by = int(cfg.get("short_by", 0))
        self.send_response(cfg["status"])
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body) + short_by))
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

# Helpers to query receiver counts, interface TX packets, last POST, relay PIDs, and send UDP via a relay TUN.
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
relay_pid_for() {
  docker exec "$name-lend" python3 -c '
import glob, sys
want = "--name=" + sys.argv[1]
for p in sorted(glob.glob("/proc/[0-9]*/cmdline")):
    try:
        parts = open(p, "rb").read().decode("utf-8", "replace").split("\0")
    except OSError:
        continue
    if parts and parts[0].endswith("moblink-relay") and want in parts:
        print(p.split("/")[2])
        break
' "$1"
}
wait_for_states() {
  local want_a=$1 want_b=$2
  for _ in $(seq 40); do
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
  fail "did not reach expected line states ($want_a, $want_b); last post: $(last_post)"
}
wait_for_tun() {
  local suffix=$1 tuns
  for _ in $(seq 30); do
    tuns=$(docker exec "$name-phone" ip -4 -o addr show up)
    grep -q -- "-$suffix " <<< "$tuns" && return 0
    sleep 0.3
  done
  fail "TUN for $suffix did not appear"
}
send_via_tun() {
  local suffix=$1 count=$2
  docker exec "$name-phone" python3 -c '
import re, socket, subprocess, sys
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
start_continuous_cell_b() {
  local count=$1 interval=$2
  docker exec "$name-phone" python3 -c "
import errno, socket, subprocess, time
def addresses():
    return subprocess.check_output(['ip', '-4', '-o', 'addr'], text=True).splitlines()
src = next(l.split()[3].split('/')[0] for l in addresses() if '-cell-b ' in l)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind((src, 0))
for sent in range($count):
    try:
        s.sendto(b'streamflow', ('$wan_net.2', 5000))
    except OSError as err:
        if err.errno != errno.ENETUNREACH or not sent or any('inet ' + src + '/' in l for l in addresses()):
            raise
        print('sender lost its tunnel after', sent, 'packets:', err)
        break
    time.sleep($interval)
" &
  sender=$!
}

# Scenario 1: both lines connect and carry packets over their own interfaces.
wait_for_states waits waits
wait_for_tun cell-a
wait_for_tun cell-b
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

ids_first=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1])["body"]["lines"]; print(",".join(x["id"] for x in d))' "$(last_post)")

# Scenario 2: count actual egress before route deletion through the first ten recovered echoes.
check_route_loss() {
  local fallback=$1 capture
  docker exec "$name-net" rm -f /tmp/cap-ready /tmp/cap-stop
  docker exec "$name-net" python3 -c "
import collections, os, socket, time
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
s.settimeout(0.1)
src = socket.inet_aton('$line2_net.10')
dst = socket.inet_aton('$wan_net.2')
out = collections.Counter()
recovered = 0
end = time.monotonic() + 60
open('/tmp/cap-ready', 'w').close()
while not os.path.exists('/tmp/cap-stop'):
    assert time.monotonic() < end, 'capture timed out'
    try:
        pkt, info = s.recvfrom(2048)
    except socket.timeout:
        continue
    if info[2] != 4 or len(pkt) < 42 or pkt[23] != 17 or pkt[26:30] != src or pkt[30:34] != dst:
        continue
    if int.from_bytes(pkt[36:38], 'big') == 5000:
        out[info[0]] += 1
        if info[0] == '$line2_raw' and pkt[42:].startswith(b'cell-b:'):
            recovered += 1
print('fallback=$fallback egress:', dict(out), 'recovered:', recovered)
assert out['$line2_raw'] > recovered and recovered == 10, 'missing initial or recovered traffic'
assert '$fallback' == 'off' or not out['$lan_dev'], 'traffic escaped via default'
" &
  capture=$!
  for _ in {1..30}; do
    docker exec "$name-net" test -e /tmp/cap-ready && break
    sleep 0.1
  done
  docker exec "$name-net" test -e /tmp/cap-ready || fail "egress capture did not start"
  start_continuous_cell_b 1200 0.001
  sleep 0.25
  docker exec "$name-net" ip route del default via "$line2_net.254" dev "$line2_dev" table 102
  wait "$sender"
  wait_for_states waits ""
  [ "$(relay_pids | wc -l)" -eq 1 ] || fail "expected one relay during route loss"
  send_via_tun cell-a 10
  docker exec "$name-net" ip route replace default via "$line2_net.254" dev "$line2_dev" table 102
  wait_for_states waits waits
  wait_for_tun cell-b
  send_via_tun cell-b 10
  docker exec "$name-net" touch /tmp/cap-stop
  wait "$capture"
}
check_route_loss on
docker exec "$name-net" ip route del unreachable default metric 1000 table 102
check_route_loss off
pid_a_before=$(relay_pid_for cell-a)
pid_b_before=$(relay_pid_for cell-b)
[ -n "$pid_a_before" ] && [ -n "$pid_b_before" ] || fail "missing relay before fallback restoration"
docker exec "$name-net" ip route replace unreachable default metric 1000 table 102
sleep 0.5
[ "$(relay_pid_for cell-b)" = "$pid_b_before" ] || fail "restoring a lower-priority fallback restarted cell-b"

# Scenario 3a: 50 ms rule flap during active traffic -> cell-b recovers, cell-a untouched.
start_continuous_cell_b 400 0.002
sleep 0.15
docker exec "$name-net" sh -ec "ip rule add pref 80 from $line2_net.10 unreachable; sleep 0.05; ip rule del pref 80"
wait "$sender"
for _ in $(seq 30); do
  pid_b_now=$(relay_pid_for cell-b)
  [ -n "$pid_b_now" ] && [ "$pid_b_now" != "$pid_b_before" ] && break
  sleep 0.2
done
[ "$(relay_pid_for cell-a)" = "$pid_a_before" ] || fail "50 ms flap on cell-b restarted cell-a"
[ -n "$pid_b_now" ] && [ "$pid_b_now" != "$pid_b_before" ] || fail "50 ms flap on cell-b did not restart cell-b"
wait_for_states waits waits
wait_for_tun cell-b
send_via_tun cell-a 5
send_via_tun cell-b 5
echo "ok: 50 ms rule flap restarted only cell-b ($pid_b_before -> $(relay_pid_for cell-b)) and both lines carry traffic"

# Scenario 3b: 220 ms rule flap hitting the very first packet of a fresh relay -> cell-b recovers and carries traffic.
docker exec "$name-phone" pkill -x moblink-streame
sleep 0.4
docker exec -d "$name-phone" moblink-streamer --name phone --id phone --password smoke-pw-1 \
  --no-log-timestamps --websocket-server-port 7777 --destination-address "$wan_net.2" --destination-port 5000
wait_for_states waits waits
wait_for_tun cell-a
wait_for_tun cell-b
pid_a_fresh=$(relay_pid_for cell-a)
pid_b_fresh=$(relay_pid_for cell-b)
[ -n "$pid_a_fresh" ] && [ -n "$pid_b_fresh" ] || fail "missing relay before first packet"
tun_b_ip=$(docker exec "$name-phone" python3 -c "
import subprocess
print(next(l.split()[3].split('/')[0] for l in subprocess.check_output(['ip', '-4', '-o', 'addr'], text=True).splitlines() if '-cell-b ' in l))
")
# Hold only the supervisor. The relay must receive the marked packet while its policy rejects the destination.
supervisor=$(docker exec "$name-lend" pgrep -P 1 -x python3)
docker exec "$name-lend" kill -STOP "$supervisor"
docker exec "$name-phone" python3 -c "
import socket
trigger = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
trigger.bind(('$lan_net.2', 5001))
trigger.settimeout(5)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(('$tun_b_ip', 0))
open('/tmp/armed', 'w').close()
trigger.recv(1)
sent = s.sendto(b'firstpkt', ('$wan_net.2', 5000))
assert sent == 8
" &
first_sender=$!
for _ in {1..30}; do
  docker exec "$name-phone" test -e /tmp/armed && break
  sleep 0.05
done
docker exec "$name-phone" test -e /tmp/armed || fail "first sender did not start"
docker exec "$name-net" python3 -c "
import socket, subprocess, time
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
s.bind(('$lan_dev', 0))
trigger = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
rule = ['pref', '80', 'from', '$line2_net.10', 'unreachable']
subprocess.run(['ip', 'rule', 'add', *rule], check=True)
start = time.monotonic()
trigger.sendto(b'x', ('$lan_net.2', 5001))
while True:
    s.settimeout(max(0.001, start + 0.22 - time.monotonic()))
    pkt = s.recv(2048)
    elapsed = time.monotonic() - start
    assert elapsed < 0.22, 'missing marker during loss'
    if pkt[23] == 17 and pkt[26:30] == socket.inet_aton('$lan_net.2') and b'firstpkt' in pkt[42:]:
        print('first packet observed during loss at %.3f ms' % (elapsed * 1000))
        break
time.sleep(max(0, start + 0.22 - time.monotonic()))
subprocess.run(['ip', 'rule', 'del', *rule], check=True)
"
wait "$first_sender"
docker exec "$name-lend" kill -CONT "$supervisor"
for _ in $(seq 30); do
  pid_b_now=$(relay_pid_for cell-b)
  [ -n "$pid_b_now" ] && [ "$pid_b_now" != "$pid_b_fresh" ] && break
  sleep 0.2
done
[ -n "$pid_b_now" ] && [ "$pid_b_now" != "$pid_b_fresh" ] || fail "220 ms first-packet flap did not restart cell-b"
[ "$(relay_pid_for cell-a)" = "$pid_a_fresh" ] || fail "first-packet flap restarted cell-a"
wait_for_states waits waits
wait_for_tun cell-b
send_via_tun cell-a 5
send_via_tun cell-b 5
echo "ok: 220 ms first-packet flap restarted only cell-b ($pid_b_fresh -> $pid_b_now), both lines echoed 5/5"

# Scenario 3c: carrier loss while administratively UP (veth peer down/up) -> pauses and recovers.
pid_a_car=$(relay_pid_for cell-a)
docker exec "$name-net" ip link set line2b down
wait_for_states waits ""
[ "$(relay_pid_for cell-a)" = "$pid_a_car" ] || fail "carrier loss on cell-b restarted cell-a"
docker exec "$name-net" ip link set line2b up
wait_for_states waits waits
wait_for_tun cell-b
send_via_tun cell-b 5
echo "ok: carrier loss on line2 paused and recovered automatically"

# Scenario 3d: unrelated container start/stop and address renewal on another interface -> 0 restarts.
pid_a_churn=$(relay_pid_for cell-a)
pid_b_churn=$(relay_pid_for cell-b)
docker network create --internal "$name-churn" > /dev/null
docker run -d --name "$name-churn" --network "$name-churn" --entrypoint sleep "$image" 30 > /dev/null
docker exec "$name-net" /bin/bash -ec "
ip link add dummy9 type dummy
ip link set dummy9 up
ip addr add 10.250.9.10/24 dev dummy9
ip addr replace 10.250.9.10/24 dev dummy9
ip addr del 10.250.9.10/24 dev dummy9
ip addr add 10.250.9.11/24 dev dummy9
ip link del dummy9
for i in 1 2 3 4; do
  ip route add 198.51.100.\$i/32 dev $line2_dev table 199
  sleep 0.45
done
"
docker rm -f "$name-churn" > /dev/null
docker network rm "$name-churn" > /dev/null
sleep 2
[ "$(relay_pid_for cell-a)" = "$pid_a_churn" ] || fail "unrelated churn restarted cell-a"
[ "$(relay_pid_for cell-b)" = "$pid_b_churn" ] || fail "unrelated churn restarted cell-b"
echo "ok: unrelated container, address and same-device route changes caused 0 restarts"

# Scenario 3e: line2 address disappears and returns -> recovers and forwards traffic.
docker exec "$name-net" ip addr del "$line2_net.10/24" dev "$line2_dev"
wait_for_states waits ""
docker exec "$name-net" /bin/bash -c "ip addr add $line2_net.10/24 dev $line2_dev && ip route replace default via $line2_net.254 dev $line2_dev table 102 && ip route replace unreachable default metric 1000 table 102"
wait_for_states waits waits
wait_for_tun cell-b
r2_before=$(recv_count "$line2_net.10")
send_via_tun cell-b 10
[ $(($(recv_count "$line2_net.10") - r2_before)) -ge 10 ] || fail "line2 did not carry traffic after address bounce"
echo "ok: line2 recovered after address bounce"

# Scenario 4: server 503, truncated Content-Length and malformed URL change nothing.
pids_before=$(relay_pids)
set_stub '{"status":503,"hang":false,"short_by":0,"body":{}}'
sleep 6
[ "$pids_before" = "$(relay_pids)" ] || fail "relays changed during server 503"
set_stub '{"status":200,"hang":false,"short_by":5,"body":{"to":[]}}'
sleep 6
[ "$pids_before" = "$(relay_pids)" ] || fail "relays changed on truncated Content-Length"
set_stub "{\"status\":200,\"hang\":false,\"short_by\":0,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"name\":\"Cam 1\",\"urls\":[\"unavailable\"],\"password\":\"smoke-pw-1\"}]}}"
sleep 6
[ "$pids_before" = "$(relay_pids)" ] || fail "relays changed on malformed URL"
set_stub "{\"status\":200,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"urls\":[\"ws://$lan_net.2:7778\",\"ws://[::1\"],\"password\":\"smoke-pw-2\"}]}}"
sleep 6
[ "$pids_before" = "$(relay_pids)" ] || fail "relays changed on malformed alternate URL"
send_via_tun cell-a 10
send_via_tun cell-b 10
echo "ok: server 503, truncated body and malformed URL kept running relays intact"

# Scenario 5: new port and password with a silent TCP listener as URL 1 -> rotates to working URL 2.
docker exec "$name-phone" pkill -x moblink-streame
sleep 0.4
docker exec -d "$name-phone" python3 -c '
import socket, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", 7779))
s.listen(8)
conns = []
while True:
    c, _ = s.accept()
    conns.append(c)
'
docker exec -d "$name-phone" moblink-streamer --name phone --id phone --password smoke-pw-2 \
  --no-log-timestamps --websocket-server-port 7778 --destination-address "$wan_net.2" --destination-port 5000
set_stub "{\"status\":200,\"hang\":false,\"short_by\":0,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"name\":\"Cam 1\",\"urls\":[\"ws://$lan_net.2:7779\",\"ws://$lan_net.2:7778\"],\"password\":\"smoke-pw-2\"}]}}"
# The previous login also reported waits. Observe the silent listener before accepting a new login.
wait_for_states connecting connecting
wait_for_states waits waits
wait_for_tun cell-a
wait_for_tun cell-b
send_via_tun cell-a 10
send_via_tun cell-b 10
echo "ok: new port, password and rotation past silent TCP listener to second URL succeeded"

# Scenario 6: stream ends -> leaves no relay process behind.
set_stub '{"status":200,"hang":false,"short_by":0,"body":{"to":[]}}'
for _ in $(seq 25); do
  [ -z "$(relay_pids)" ] && break
  sleep 0.5
done
[ -z "$(relay_pids)" ] || fail "relays left behind after stream ended: $(relay_pids)"
echo "ok: ended stream left no relay processes"

# Scenario 7: wait for hang marker with live relays, stop fast with exit code 0, and never log secrets.
docker exec "$name-net" rm -f /tmp/stub-posts.jsonl
set_stub "{\"status\":200,\"hang\":false,\"short_by\":0,\"body\":{\"to\":[{\"id\":\"$stream_id\",\"name\":\"Cam 1\",\"urls\":[\"ws://$lan_net.2:7778\"],\"password\":\"smoke-pw-2\"}]}}"
wait_for_states waits waits
docker exec "$name-net" rm -f /tmp/entered-hang
set_stub '{"status":200,"hang":true,"short_by":0,"body":{}}'
for _ in $(seq 100); do
  docker exec "$name-net" test -e /tmp/entered-hang && break
  sleep 0.1
done
docker exec "$name-net" test -e /tmp/entered-hang || fail "stub never entered hang before stop"
[ "$(relay_pids | wc -l)" -eq 2 ] || fail "expected 2 live relays while server hung"
t0=$(date +%s)
docker stop -t 10 "$name-lend" > /dev/null
t1=$(date +%s)
elapsed=$((t1 - t0))
exit_info=$(docker inspect --format '{{.State.Status}} {{.State.ExitCode}}' "$name-lend")
[ "$elapsed" -le 5 ] || fail "stopping lend while server hung took ${elapsed}s"
[ "$exit_info" = "exited 0" ] || fail "unexpected exit state after hung stop: $exit_info"
lend_logs=$(docker logs "$name-lend" 2>&1)
for secret in smoke-token-secret smoke-pw-1 smoke-pw-2; do
  grep -qF "$secret" <<< "$lend_logs" && fail "secret leaked into lend logs"
done
echo "ok: stop during verified hang finished in ${elapsed}s ($exit_info) with no secrets in logs"

# Scenario 8: recreate keeps UUIDs, and a second container on the same volume is refused by the lock.
docker exec "$name-net" rm -f /tmp/stub-posts.jsonl
set_stub '{"status":200,"hang":false,"short_by":0,"body":{"to":[]}}'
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
docker run -d --name "$name-lend3" "${hardened[@]}" --init \
  --network "container:$name-net" \
  -v "$name-state:/var/lib/stream-forwarder" \
  -e LEND_ADDRESSES="$line1_net.10 cell-a, $line2_net.10 cell-b" \
  -e LEND_URL="http://localhost:18080/lend" \
  -e LEND_TOKEN="smoke-token-secret" \
  --entrypoint /usr/bin/python3 "$image" /usr/local/bin/lend.py > /dev/null
for _ in $(seq 20); do
  lend3_logs=$(docker logs "$name-lend3" 2>&1)
  grep -q "already locked" <<< "$lend3_logs" && break
  sleep 0.2
done
lend3_logs=$(docker logs "$name-lend3" 2>&1)
grep -q "already locked" <<< "$lend3_logs" || fail "second container on same state volume was not refused"
echo "ok: persistent UUIDs kept across recreate ($ids_second) and duplicate volume mount refused"

# Scenario 9: adding lend (--no-deps --build lend) beside an older running forwarder and killing lend leaves it alone.
mkdir -p "$work/old-fwd" "$work/new-lend"
printf 'FROM %s\nLABEL test.role=older-forwarder\n' "$image" > "$work/old-fwd/Dockerfile"
printf 'FROM %s\nLABEL test.role=newer-lend\n' "$image" > "$work/new-lend/Dockerfile"
docker build -q -t "$name-fwd:old" "$work/old-fwd" > /dev/null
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
    image: $name-fwd:old
    network_mode: ""
    networks: [iso]
    environment:
      STREAM: iso
      MODE: srt
      SOURCE_URL: rtmp://mediamtx:1935/iso
      SRT_URL: srt://receiver:4000?streamid=iso&passphrase=iso-passphrase-1
  lend:
    build: $work/new-lend
    image: $name-lend:new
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
"${compose[@]}" up -d --no-build mediamtx receiver publisher forwarder > /dev/null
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

# Add lend with --no-deps --build lend beside the running older forwarder.
"${compose[@]}" up -d --no-deps --build lend > /dev/null
sleep 3
[ "$("${compose[@]}" ps -q forwarder)" = "$fwd_cid" ] || fail "adding lend recreated running forwarder"
[ "$(docker exec "$fwd_cid" pgrep -x ffmpeg)" = "$ffmpeg_pid_before" ] || fail "adding lend restarted forwarder ffmpeg"
sent_after_add=$(docker exec "$fwd_cid" cat /run/forwarder/sent)
[ "$sent_after_add" -gt "$sent_before" ] || fail "forwarder stopped sending when lend was added"

# Kill lend and verify forwarder keeps streaming untouched.
"${compose[@]}" kill lend > /dev/null
sleep 4
[ "$("${compose[@]}" ps -q forwarder)" = "$fwd_cid" ] || fail "forwarder container changed when lend was killed"
[ "$(docker exec "$fwd_cid" pgrep -x ffmpeg)" = "$ffmpeg_pid_before" ] || fail "forwarder ffmpeg restarted when lend was killed"
grep -qx 'stream_forwarder_state 2' <<< "$(docker exec "$fwd_cid" cat /run/forwarder/metrics)" || fail "forwarder left state 2 when lend was killed"
sent_after_kill=$(docker exec "$fwd_cid" cat /run/forwarder/sent)
[ "$sent_after_kill" -gt "$sent_after_add" ] || fail "forwarder stopped sending when lend was killed ($sent_after_add -> $sent_after_kill)"
echo "ok: adding and killing lend beside older forwarder left it untouched ($sent_before -> $sent_after_add -> $sent_after_kill bytes)"
