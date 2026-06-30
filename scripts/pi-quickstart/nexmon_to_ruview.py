#!/usr/bin/env python3
"""nexmon_csi  →  RuView bridge.

Decodes Channel State Information produced by **nexmon_csi** on a Raspberry Pi
(BCM43455c0 — Pi 4 / 3B+ / Zero 2 W) and re-emits it as RuView's ESP32 binary
CSI frames (ADR-018, magic 0xC5110001) over UDP, so the RuView sensing server
treats the Pi as if it were an ESP32-S3 CSI node.

Data path:
    nexmon firmware  --(UDP :5500, magic 0x1111)-->  this bridge
    this bridge      --(UDP :5005, magic 0xC5110001)--> RuView sensing server

Three input modes:
    --live              sniff live via `tcpdump -i <iface> dst port 5500` (default)
    --pcap FILE         decode a previously captured .pcap and stream it
    --udp-in PORT       bind a UDP socket (only if your build delivers CSI to the IP stack)

Stdlib only — no numpy — so it runs on a clean Raspberry Pi OS install.

Example:
    sudo python3 nexmon_to_ruview.py --live --iface wlan0 --server 127.0.0.1:5005

Target frame format (must match parse_esp32_frame in the sensing server):
    [0..3]   magic 0xC5110001 (u32 LE)
    [4]      node_id (u8)
    [5]      n_antennas (u8)
    [6]      n_subcarriers (u8)           <-- single byte: keep <= 255 (use 20 MHz = 64)
    [8..9]   freq_mhz (u16 LE)
    [10..13] sequence (u32 LE)
    [14]     rssi (i8)
    [15]     noise_floor (i8)
    [16..19] reserved
    [20..]   n_antennas * n_subcarriers * (I:i8, Q:i8)
"""

import argparse
import math
import socket
import struct
import subprocess
import sys
import time

RUVIEW_MAGIC = 0xC5110001
NEXMON_MAGIC = b"\x11\x11"          # nexmon_csi UDP payload magic
# Subcarrier counts we consider "plausible" when validating a magic candidate.
PLAUSIBLE_NSUB = {52, 56, 64, 80, 114, 128, 242, 256}


# ──────────────────────────────────────────────────────────────────────────
# nexmon CSI payload decode (BCM43455c0 — int16 complex)
# ──────────────────────────────────────────────────────────────────────────
def decode_nexmon_payload(buf):
    """Find the nexmon CSI block in `buf` and return (rssi_dbm, seq, complex_list).

    Scans for the 0x1111 magic and validates by payload geometry, so it tolerates
    whatever link-layer headers (radiotap / 802.11 / LLC / IP / UDP) precede it.
    Returns None if no valid CSI block is found.
    """
    start = 0
    best = None
    while True:
        idx = buf.find(NEXMON_MAGIC, start)
        if idx < 0:
            break
        start = idx + 1
        body = len(buf) - idx - 18          # bytes available after the 18-byte header
        if body <= 0 or body % 4 != 0:
            continue
        nsub = body // 4
        if nsub < 8 or nsub > 256:
            continue
        # Prefer a candidate whose subcarrier count is a known WiFi width.
        score = 0 if nsub in PLAUSIBLE_NSUB else 1
        if best is None or score < best[0]:
            best = (score, idx, nsub)
        if score == 0:
            break

    if best is None:
        return None

    _, idx, nsub = best
    # Header (little-endian): magic(2) rssi(i8) fctl(u8) mac(6) seq(u16) css(u16)
    #                          chanspec(u16) chipver(u16)
    rssi = struct.unpack_from("b", buf, idx + 2)[0]
    seq = struct.unpack_from("<H", buf, idx + 10)[0]
    iq_off = idx + 18
    # int16 pairs; BCM43455c0 stores them directly (no float decode needed).
    raw = struct.unpack_from("<%dh" % (nsub * 2), buf, iq_off)
    # nexcsi convention: imag first, then real. Amplitude is order-independent;
    # phase sign may flip, which downstream variance/amplitude features tolerate.
    comp = [(raw[2 * k + 1], raw[2 * k]) for k in range(nsub)]   # (real, imag)
    return rssi, seq, comp


# ──────────────────────────────────────────────────────────────────────────
# RuView (ADR-018) frame encode
# ──────────────────────────────────────────────────────────────────────────
def encode_ruview_frame(node_id, freq_mhz, seq, rssi, comp):
    """Pack one nexmon CSI sample as an ADR-018 ESP32 CSI frame (bytes)."""
    nsub = len(comp)
    # The server reads n_subcarriers as a single byte — decimate to fit if needed
    # (happens only at 80 MHz/256 subcarriers; 20 MHz/64 is the recommended width).
    if nsub > 255:
        stride = (nsub + 254) // 255
        comp = comp[::stride]
        nsub = len(comp)

    # Scale int16 I/Q down into int8 range, preserving relative subcarrier structure.
    peak = 1.0
    for re, im in comp:
        peak = max(peak, abs(re), abs(im))
    scale = 120.0 / peak

    rssi_i8 = max(-128, min(-1, rssi if rssi < 0 else -rssi))   # dBm convention

    hdr = bytearray(20)
    struct.pack_into("<I", hdr, 0, RUVIEW_MAGIC)
    hdr[4] = node_id & 0xFF
    hdr[5] = 1                                   # n_antennas
    hdr[6] = nsub & 0xFF                         # n_subcarriers (u8)
    struct.pack_into("<H", hdr, 8, freq_mhz & 0xFFFF)
    struct.pack_into("<I", hdr, 10, seq & 0xFFFFFFFF)
    struct.pack_into("b", hdr, 14, rssi_i8)
    struct.pack_into("b", hdr, 15, -95)          # noise_floor placeholder

    iq = bytearray(nsub * 2)
    for k, (re, im) in enumerate(comp):
        iq[2 * k] = struct.pack("b", _clamp_i8(re * scale))[0]
        iq[2 * k + 1] = struct.pack("b", _clamp_i8(im * scale))[0]
    return bytes(hdr) + bytes(iq)


def _clamp_i8(x):
    return max(-127, min(127, int(round(x))))


# ──────────────────────────────────────────────────────────────────────────
# pcap stream reader (shared by --live tcpdump pipe and --pcap file)
# ──────────────────────────────────────────────────────────────────────────
def iter_pcap_packets(stream):
    """Yield raw packet bytes from a classic pcap stream (file or tcpdump -w -)."""
    gh = _read_exact(stream, 24)
    if not gh:
        return
    magic = struct.unpack_from("<I", gh, 0)[0]
    if magic in (0xA1B2C3D4, 0xA1B23C4D):
        endian = "<"
    elif magic in (0xD4C3B2A1, 0x4D3CB2A1):
        endian = ">"
    else:
        raise ValueError("not a pcap stream (magic 0x%08X)" % magic)
    rec = struct.Struct(endian + "IIII")
    while True:
        hdr = _read_exact(stream, 16)
        if not hdr or len(hdr) < 16:
            return
        _, _, incl_len, _ = rec.unpack(hdr)
        data = _read_exact(stream, incl_len)
        if not data or len(data) < incl_len:
            return
        yield data


def _read_exact(stream, n):
    out = bytearray()
    while len(out) < n:
        chunk = stream.read(n - len(out))
        if not chunk:
            break
        out.extend(chunk)
    return bytes(out)


# ──────────────────────────────────────────────────────────────────────────
# Sources
# ──────────────────────────────────────────────────────────────────────────
def source_live(iface):
    proc = subprocess.Popen(
        ["tcpdump", "-i", iface, "-U", "-w", "-", "dst", "port", "5500"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        for pkt in iter_pcap_packets(proc.stdout):
            yield pkt
    finally:
        proc.terminate()


def source_pcap(path):
    with open(path, "rb") as f:
        for pkt in iter_pcap_packets(f):
            yield pkt


def source_udp(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    while True:
        data, _ = sock.recvfrom(4096)
        yield data


# ──────────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="nexmon_csi -> RuView CSI bridge")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true",
                      help="sniff live with tcpdump (default; needs root)")
    mode.add_argument("--pcap", metavar="FILE", help="decode a captured .pcap")
    mode.add_argument("--udp-in", type=int, metavar="PORT",
                      help="bind a UDP socket for CSI delivered to the IP stack")
    ap.add_argument("--iface", default="wlan0", help="capture interface (--live)")
    ap.add_argument("--server", default="127.0.0.1:5005",
                    help="RuView sensing-server UDP host:port")
    ap.add_argument("--node-id", type=int, default=0)
    ap.add_argument("--freq-mhz", type=int, default=2412,
                    help="channel centre freq advertised in the frame header")
    ap.add_argument("--max-rate", type=float, default=200.0,
                    help="max frames/sec forwarded (throttle)")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    host, _, port = args.server.partition(":")
    dst = (host, int(port or 5005))
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    if args.pcap:
        packets = source_pcap(args.pcap)
        label = "pcap %s" % args.pcap
    elif args.udp_in:
        packets = source_udp(args.udp_in)
        label = "udp :%d" % args.udp_in
    else:
        packets = source_live(args.iface)
        label = "live %s (tcpdump)" % args.iface

    print("[bridge] source=%s  ->  RuView %s:%d" % (label, dst[0], dst[1]),
          file=sys.stderr)

    sent = decoded = seen = 0
    min_dt = 1.0 / args.max_rate if args.max_rate > 0 else 0.0
    last = 0.0
    t0 = time.time()
    try:
        for pkt in packets:
            seen += 1
            res = decode_nexmon_payload(pkt)
            if res is None:
                continue
            rssi, seq, comp = res
            decoded += 1
            now = time.time()
            if min_dt and (now - last) < min_dt:
                continue
            last = now
            frame = encode_ruview_frame(args.node_id, args.freq_mhz, seq, rssi, comp)
            out.sendto(frame, dst)
            sent += 1
            if args.verbose and sent % 50 == 0:
                print("[bridge] sent=%d decoded=%d seen=%d nsub=%d rssi=%d"
                      % (sent, decoded, seen, len(comp), rssi), file=sys.stderr)
            elif not args.verbose and sent % 500 == 0:
                rate = sent / max(now - t0, 1e-3)
                print("[bridge] forwarded %d frames (%.0f/s)" % (sent, rate),
                      file=sys.stderr)
    except KeyboardInterrupt:
        pass
    finally:
        print("[bridge] stop: sent=%d decoded=%d seen=%d" % (sent, decoded, seen),
              file=sys.stderr)
        if decoded == 0 and seen > 0:
            print("[bridge] WARNING: saw packets but decoded no CSI — check that "
                  "nexmon CSI is enabled (setup-nexmon.sh) and the magic matches.",
                  file=sys.stderr)


if __name__ == "__main__":
    main()
