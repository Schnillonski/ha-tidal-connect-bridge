#!/bin/bash
# Tidal Connect bridge: starts mDNS, then the manager (sidebar page + one Tidal Connect device per chosen player).
set -u
log() { echo "[bridge] $*"; }

# The Tidal program is a 32-bit ARM program. A Raspberry Pi 4 or 5 runs it directly; x86_64 machines and
# 64-bit-only ARM ones (Apple Silicon, many servers) run it under qemu user emulation.
LOADER=/armhf/lib/ld-linux-armhf.so.3
LIBS=/armhf/lib/arm-linux-gnueabihf:/armhf/usr/lib/arm-linux-gnueabihf:/armhf/lib:/armhf/usr/lib
runs() { $1 $LOADER --library-path "$LIBS" /armhf/bin/true >/dev/null 2>&1; }
if runs ""; then
  export TIDAL_EMULATOR=""
elif runs qemu-arm-static; then
  export TIDAL_EMULATOR=qemu-arm-static
  log "this machine can't run 32-bit ARM programs itself: running Tidal Connect under emulation"
else
  log "ERROR: this machine cannot run the 32-bit Tidal Connect program, not even under emulation."
  sleep infinity
fi
if [ "$(getconf PAGESIZE)" != 4096 ]; then
  log "WARNING: this kernel uses $(getconf PAGESIZE)-byte memory pages. The Tidal Connect program needs 4096."
fi

# mDNS: the Tidal app finds devices through it
mkdir -p /run/dbus /run/avahi-daemon
rm -f /run/dbus/pid /run/avahi-daemon/pid
dbus-daemon --system --fork
sed -i -E \
  -e 's/^#?host-name=.*/host-name=tidal-connect-bridge/' \
  -e 's/^#?publish-workstation=.*/publish-workstation=no/' \
  -e 's/^#?publish-hinfo=.*/publish-hinfo=no/' \
  -e 's/^#?publish-addresses=.*/publish-addresses=no/' \
  /etc/avahi/avahi-daemon.conf
LAN_IF=$(awk '$2=="00000000"{print $1; exit}' /proc/net/route)
[ -n "$LAN_IF" ] && sed -i -E "s/^#?allow-interfaces=.*/allow-interfaces=$LAN_IF/" /etc/avahi/avahi-daemon.conf
avahi-daemon --daemonize --no-rlimits --no-drop-root || log "WARNING: avahi-daemon failed to start"

# The host's address, without the reverse entry (address -> name): only one mDNS service per machine can own that,
# and with a second one (another add-on) Avahi takes its own name for a duplicate and renames itself without end.
lan_ip() {
  python3 -c 'import fcntl, socket, struct, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
print(socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", sys.argv[1].encode()[:15]))[20:24]))' "$1" 2>/dev/null
}
announce_address() {
  local ip="" pid="" now
  while :; do
    now=$(lan_ip "${LAN_IF:-end0}")
    if [ -n "$now" ] && { [ "$now" != "$ip" ] || ! kill -0 "$pid" 2>/dev/null; }; then
      [ -n "$pid" ] && kill "$pid" 2>/dev/null
      avahi-publish-address -R tidal-connect-bridge.local "$now" >/dev/null 2>&1 &
      pid=$! ip=$now
    fi
    sleep 15
  done
}
announce_address &

exec python3 -u /manager.py
