#!/usr/bin/env bash
# Enable nexmon_csi CSI extraction on a Raspberry Pi (BCM43455c0: Pi 4 / 3B+ / Zero 2 W).
#
# PREREQUISITE: nexmon_csi firmware must already be flashed. This script does NOT
# flash firmware — it only configures CSI extraction once the patched firmware is
# installed. See scripts/pi-quickstart/README.md (Stage 1) for the flashing steps,
# or https://github.com/seemoo-lab/nexmon_csi.
#
# Requires: makecsiparams, nexutil (both from the nexmon_csi build), tcpdump, iw.
# Run with root: sudo bash setup-nexmon.sh --channel 1 --bw 20
set -euo pipefail

IFACE="wlan0"
CHANNEL="1"
BW="20"          # 20 MHz -> 64 subcarriers (fits the server's u8 subcarrier field)
CORES="1"        # -C core bitmask
NSS="1"          # -N spatial-stream bitmask
MACFILTER=""     # optional: lock onto one transmitter, e.g. AA:BB:CC:DD:EE:FF

usage() { grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

while [ $# -gt 0 ]; do
  case "$1" in
    --iface)   IFACE="$2"; shift 2;;
    --channel) CHANNEL="$2"; shift 2;;
    --bw)      BW="$2"; shift 2;;
    --cores)   CORES="$2"; shift 2;;
    --nss)     NSS="$2"; shift 2;;
    --mac)     MACFILTER="$2"; shift 2;;
    -h|--help) usage;;
    *) echo "unknown arg: $1" >&2; exit 1;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "error: run as root (sudo)" >&2; exit 1
fi

for bin in makecsiparams nexutil tcpdump iw; do
  command -v "$bin" >/dev/null 2>&1 || {
    echo "error: '$bin' not found. Did you build/install nexmon_csi? See README Stage 1." >&2
    exit 1
  }
done

echo "[nexmon] interface=$IFACE channel=$CHANNEL bw=${BW}MHz cores=$CORES nss=$NSS"
ifconfig "$IFACE" up

if [ -n "$MACFILTER" ]; then
  PARAM="$(makecsiparams -c "${CHANNEL}/${BW}" -C "$CORES" -N "$NSS" -m "$MACFILTER")"
  echo "[nexmon] filtering on TX MAC $MACFILTER"
else
  PARAM="$(makecsiparams -c "${CHANNEL}/${BW}" -C "$CORES" -N "$NSS")"
fi

echo "[nexmon] applying CSI params..."
nexutil -I"$IFACE" -s500 -b -l34 -v"$PARAM"
ifconfig "$IFACE" up

# Add a monitor interface so the firmware dumps CSI frames we can sniff.
PHY="$(iw dev "$IFACE" info | awk '/wiphy/ {printf "phy%s", $2}')"
if ! iw dev | grep -q "mon0"; then
  iw phy "$PHY" interface add mon0 type monitor 2>/dev/null || true
  ip link set mon0 up 2>/dev/null || true
fi

echo "[nexmon] CSI enabled. Verify with:"
echo "    sudo tcpdump -i $IFACE dst port 5500 -nn -c 5"
echo "[nexmon] then start the bridge:"
echo "    sudo python3 scripts/pi-quickstart/nexmon_to_ruview.py --live --iface $IFACE"
