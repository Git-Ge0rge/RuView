# RuView on a Raspberry Pi — real CSI via nexmon_csi

Turn a Raspberry Pi into a **real Channel State Information (CSI) sensor** for RuView,
so you get the genuine capabilities (presence, motion, breathing/heart rate) instead
of the RSSI-only fallback — **without buying an ESP32**.

> **Works on:** Raspberry Pi **4 / 3B+ / Zero 2 W** (Broadcom **BCM43455c0** WiFi chip).
> **Does NOT work on:** Pi 5 (CYW43455, unsupported by nexmon_csi), Pi Zero W / older.
> Check your chip: `cat /proc/cpuinfo | grep Model`.

## How it fits together

A consumer WiFi chip does not normally expose CSI. **nexmon_csi** patches the Pi's
WiFi firmware to dump per-subcarrier CSI. RuView's sensing server, however, expects
CSI in the **ESP32 ADR-018 binary format** on UDP `:5005`. The bridge in this folder
translates between the two:

```
 Your router  ──radio──▶  Pi WiFi (nexmon_csi firmware)
                              │  UDP :5500, magic 0x1111, int16 CSI
                              ▼
              nexmon_to_ruview.py  (decode → re-encode)
                              │  UDP :5005, magic 0xC5110001, int8 I/Q (ADR-018)
                              ▼
              RuView sensing server  ──▶  Web UI  http://<pi>:3000
```

The Pi is the **receiver**; your existing router is the **illuminator**. You do not
modify the router.

---

## Stage 0 — Smoke test (5 min, no firmware needed)

Confirm the RuView stack runs on your Pi at all, using simulated data. The Docker
image is multi-arch (arm64), so it runs natively on a 64-bit Pi OS.

```bash
docker run --rm -p 3000:3000 ruvnet/wifi-densepose:latest --source simulate
# open http://<pi-ip>:3000  — you should see the live dashboard with synthetic data
```

VS Code: **Run Task → "RuView Pi: 0 · Docker smoke test (simulated)"**.

If this works, the rest is just feeding it real CSI.

---

## Stage 1 — Flash nexmon_csi firmware (one-time, ~30–60 min)

This is the only heavy step, and it comes from the upstream nexmon project — not
from RuView. Follow the official guide for your kernel:

- nexmon_csi: <https://github.com/seemoo-lab/nexmon_csi>
- Pre-built images for common Pi/kernel combos are often linked from that repo's
  issues and from the Nexmon CSI community (search your exact `uname -r`).

The essential outcome of Stage 1: the commands `makecsiparams` and `nexutil` exist,
and your `wlan0` runs the patched firmware. Verify:

```bash
uname -a                      # note your kernel — firmware must match it
which makecsiparams nexutil   # both must resolve
```

> Tip: keep a second network path (Ethernet, or a USB WiFi dongle) for SSH, because
> putting `wlan0` into CSI/monitor mode drops its normal connection.

---

## Stage 2 — Enable CSI extraction

Firmware flashed? Configure which channel to listen on. **Use the channel your
router is on** (check with `iw dev` on another device, or your router admin page),
and keep **20 MHz** bandwidth (→ 64 subcarriers, which fits RuView's frame format).

```bash
sudo bash scripts/pi-quickstart/setup-nexmon.sh --channel 1 --bw 20
# optional: lock onto ONE transmitter to cut noise:
#   sudo bash scripts/pi-quickstart/setup-nexmon.sh --channel 1 --bw 20 --mac AA:BB:CC:DD:EE:FF
```

Verify CSI packets are actually flowing:

```bash
sudo tcpdump -i wlan0 dst port 5500 -nn -c 10   # should print ~10 packets quickly
```

VS Code: **"RuView Pi: 1 · Enable nexmon CSI"** then **"RuView Pi: verify CSI is flowing"**.

No packets? Generate some WiFi traffic on that channel (ping your router from a
phone) and re-check the channel number.

---

## Stage 3 — Run RuView live

Two long-running processes: the server and the bridge.

```bash
# Terminal 1 — RuView server (listens on UDP :5005, serves UI on :3000)
docker run --rm --network host ruvnet/wifi-densepose:latest \
    --source esp32 --udp-port 5005 --http-port 3000

# Terminal 2 — bridge (nexmon CSI → RuView frames)
sudo python3 scripts/pi-quickstart/nexmon_to_ruview.py --live --iface wlan0 \
    --server 127.0.0.1:5005 -v
```

Then open **http://<pi-ip>:3000**. With the bridge forwarding frames, the dashboard
flips from "offline" to live and presence/motion/vitals start populating.

VS Code one-click: **"RuView Pi: ▶ Full live sensing (server + bridge)"**.

> `--network host` is required so the container can receive the bridge's UDP frames
> on `127.0.0.1:5005`.

---

## Offline / debugging path

Capture a few seconds and replay it — useful for verifying the decode without
fighting live timing:

```bash
sudo timeout 10 tcpdump -i wlan0 -w /tmp/ruview-csi.pcap dst port 5500
python3 scripts/pi-quickstart/nexmon_to_ruview.py --pcap /tmp/ruview-csi.pcap -v
```

(VS Code: "Record 10s of CSI to pcap" → "Replay pcap → RuView".)

---

## What you get vs. an ESP32 mesh

| Capability | Single Pi (nexmon) | 3+ ESP32 mesh |
|---|---|---|
| Presence / occupancy | ✅ | ✅ |
| Motion / activity | ✅ | ✅ |
| Breathing & heart rate | ✅ (stationary subject) | ✅ |
| Through-wall range | limited (single viewpoint) | better (multistatic fusion) |
| 17-keypoint pose | ✗ (needs multi-node geometry) | ✅ |

A single Pi is a great way to prove the technology with hardware you already own.
For pose estimation and longer through-wall range you eventually want multiple
spatially-separated CSI nodes (the place ESP32s become cost-effective at ~$9 each).

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Bridge: "saw packets but decoded no CSI" | nexmon CSI not actually enabled — re-run Stage 2; confirm `tcpdump ... port 5500` shows traffic |
| `makecsiparams: command not found` | Stage 1 incomplete — firmware/tools not installed |
| UI stays "offline" | Server not on `--network host`, or bridge `--server` host:port wrong |
| Decoded count high but UI flat | wrong channel (no one transmitting) — set channel to your router's, add traffic |
| SSH drops when enabling CSI | expected — use Ethernet/USB-WiFi for the control session |

The bridge is stdlib-only Python 3 (no numpy), so nothing to install beyond what
ships with Raspberry Pi OS.
