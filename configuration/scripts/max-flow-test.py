#!/usr/bin/env python3
"""Maximum volumetric flow test for Klipper/RatOS: finds the flow at which the extruder skips its first step.

Started by the MAX_FLOW_TEST macro. It detaches itself so that the macro can end, then drives the
printer through Klipper's own socket.
--check verifies Klipper, accelerometer and graph without moving or heating."""
import argparse
import fcntl
import json
import math
import os
import re
import socket
import sys
import threading
import time
import traceback

import numpy as np

OUTPUT = os.path.expanduser("~/printer_data/config/max_flow_test")
ACCELEROMETERS = ("adxl345", "lis2dw", "lis3dh", "mpu9250", "icm20948", "beacon")
LOG = os.path.expanduser("~/printer_data/logs/max_flow_test.log")
SOCKETS = [os.path.expanduser("~/printer_data/comms/klippy.sock"), "/tmp/klippy_uds"]
RADIUS = 40                  # mm
SEGMENTS = 200               # per turn, 1.26 mm: with longer ones Klipper slows down at every corner
TURN = 2 * math.pi * RADIUS
ACCEL = 7500
RISE = 1 / 38.6              # mm3/s gained for every mm3 printed
RESERVE = 350                # mm3: at first the nozzle lives on plastic that is already molten, a skip in here reads high
CEILING = 60                 # mm3/s, when END_FLOW is not given
# shortcut: margins come from eight recordings on one toolhead (noise up to 3.4x the background, skips from 6.4x)
OVER_NOISE = 3               # a skip is 3 times the noise learned in the first turns
MIN_THRESHOLD = 4            # times the background, even on a very quiet machine
SETTLE_TURNS = (2, 4)        # least and most turns at START_FLOW while the heater catches up with fan and plastic
SETTLED = 0.5                # degrees from the target
SETTLE_TIME = 3              # s spent within SETTLED before the ramp starts, whatever the nozzle and the flow
LONGEST_GAP = 0.1            # s without samples in the ramp, 8 ms is normal: more could hide a skip
MARGINS = (10, 15, 20)
SUGGESTED = 15


class Klipper:
    """One connection to Klipper's API socket: messages are JSON ended by 0x03."""
    def __init__(self):
        path = next((p for p in SOCKETS if os.path.exists(p)), None)
        if path is None:
            raise RuntimeError("Klipper socket not found")
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(path)
        self.buffer = b""
        self.count = 0

    def send(self, method, params):
        self.count += 1
        self.sock.sendall(json.dumps({"id": self.count, "method": method, "params": params}).encode() + b"\x03")
        return self.count

    def receive(self):
        while b"\x03" not in self.buffer:
            data = self.sock.recv(65536)
            if not data:
                raise ConnectionError("Klipper closed the connection")
            self.buffer += data
        message, self.buffer = self.buffer.split(b"\x03", 1)
        return json.loads(message)

    def call(self, method, **params):
        number = self.send(method, params)
        while True:
            m = self.receive()
            if m.get("id") == number:
                if "error" in m:
                    raise RuntimeError(m["error"].get("message", str(m["error"])))
                return m["result"]

    def gcode(self, script):
        self.call("gcode/script", script=script)

    def printing(self):
        status = self.call("objects/query", objects={"print_stats": ["state"]})["status"]
        return status["print_stats"]["state"] in ("printing", "paused")

    def say(self, text, error=False):
        self.gcode('RESPOND TYPE=%s MSG="%s"' % ("error" if error else "command", text.replace('"', "'")))


class Recorder(threading.Thread):
    """Records accelerometer, extruder moves and temperature, all on Klipper's print clock."""
    def __init__(self, chip):
        super().__init__(daemon=True)
        kind, name = chip.split()[0], chip.split()[-1]
        self.acc, self.moves, self.temp, self.error = [], {}, [], None
        self.klipper = Klipper()
        if kind == "beacon":
            self.klipper.send("beacon/dump_accel", {"sensor": "" if name == "beacon" else name, "response_template": {"q": "acc"}})
        else:
            self.klipper.send("%s/dump_%s" % (kind, kind), {"sensor": name, "response_template": {"q": "acc"}})
        self.klipper.send("motion_report/dump_trapq", {"name": "extruder", "response_template": {"q": "moves"}})
        self.klipper.send("objects/subscribe", {"objects": {"extruder": ["temperature"]}, "response_template": {"q": "temp"}})

    def begin(self):
        self.start()
        time.sleep(1.5)
        if self.error or not self.acc:
            raise RuntimeError("accelerometer not working: %s" % (self.error or "no data"))

    def run(self):
        try:
            while True:
                m = self.klipper.receive()
                p = m.get("params", {})
                if "error" in m:
                    raise RuntimeError(m["error"].get("message", str(m["error"])))
                if m.get("q") == "acc":
                    if isinstance(p, list):              # Beacon sends bare samples, None for the unreadable ones
                        p = {"data": [x for x in p if x]}
                    if p.get("overflows"):
                        raise RuntimeError("accelerometer samples lost")
                    if p["data"]:
                        self.acc.append(np.array(p["data"], dtype=float))
                elif m.get("q") == "moves":
                    self.moves.update({d[0]: d[:4] for d in p["data"]})
                elif m.get("q") == "temp" and self.acc:
                    t = p["status"].get("extruder", {}).get("temperature")
                    if t:
                        self.temp.append((self.acc[-1][-1, 0], t))
        except Exception as e:
            self.error = str(e)

    def data(self):
        acc = np.concatenate(self.acc[:]) if self.acc else np.zeros((0, 4))
        moves = np.array(sorted(list(self.moves.values()))).reshape(-1, 4)
        if len(acc):
            moves = moves[moves[:, 0] >= acc[0, 0]]      # older moves belong to the priming line
        return acc, moves, np.array(self.temp[:]).reshape(-1, 2)


class Test:
    """Geometry and flow, scaled on the nozzle."""
    def __init__(self, settings, nozzle, start, end):
        self.filament = math.pi * settings["extruder"]["filament_diameter"] ** 2 / 4
        self.height, self.base = 0.8 * nozzle, 0.5 * nozzle
        self.section = 0.419 * (nozzle / 0.6) ** 2       # mm2, a line 1.75 nozzles wide
        self.x = (settings["stepper_x"]["position_min"] + settings["stepper_x"]["position_max"]) / 2
        self.y = (settings["stepper_y"]["position_min"] + settings["stepper_y"]["position_max"]) / 2
        self.accel = min(ACCEL, settings["printer"]["max_accel"])
        scv, s = settings["printer"]["square_corner_velocity"], math.cos(math.pi / SEGMENTS)
        corner = math.sqrt(scv ** 2 * (math.sqrt(2) - 1) * s / (1 - s))
        fastest = 0.9 * min(corner, settings["printer"]["max_velocity"]) * self.section
        self.start, self.end = start, min(end or CEILING, fastest)
        self.slow = min(30, 0.7 * start / self.section)  # base speed: always below the flow of the ramp

    def point(self, n, radius=RADIUS):
        a = 2 * math.pi * n / SEGMENTS
        return "X%.3f Y%.3f" % (self.x + radius * math.cos(a), self.y + radius * math.sin(a))

    def begin(self, extruder, bed):
        r = RADIUS + 5
        return ("START_PRINT EXTRUDER_TEMP=%d EXTRUDER_OTHER_LAYER_TEMP=%d BED_TEMP=%d CHAMBER_TEMP=0 TOTAL_LAYER_COUNT=1"
                " X0=%.1f Y0=%.1f X1=%.1f Y1=%.1f" % (extruder, extruder, bed, self.x - r, self.y - r, self.x + r, self.y + r))

    def foundation(self):
        """Two flat turns, then one that climbs while the plastic grows with it: the ramp starts on a full layer."""
        e, f = TURN / SEGMENTS * self.section / self.filament, self.slow * 60
        lines = ["SET_VELOCITY_LIMIT ACCEL=%d" % self.accel, "M220 S100", "M221 S100", "G90", "M83",
                 "G0 %s F12000" % self.point(0, RADIUS + 1), "G0 Z%.3f F600" % self.base]
        for radius in (RADIUS + 1, RADIUS):
            lines.append("G1 %s F%.0f" % (self.point(0, radius), f))
            lines += ["G1 %s E%.5f F%.0f" % (self.point(n, radius), e * self.base / self.height, f) for n in range(1, SEGMENTS + 1)]
        lines.append("M106 S255")
        lines += ["G1 %s Z%.4f E%.5f F%.0f" % (self.point(n), self.base + self.height * n / SEGMENTS, e * n / SEGMENTS, f)
                  for n in range(1, SEGMENTS + 1)]
        return "\n".join(lines)

    def spiral(self, n, flow):
        """Segment n after the foundation, climbing one line height per turn."""
        return "G1 %s Z%.4f E%.5f F%.0f" % (self.point(n), self.base + self.height * (1 + n / SEGMENTS),
                                            TURN / SEGMENTS * self.section / self.filament, flow / self.section * 60)

    def ramp(self, first=0):
        n, flow = 0, self.start
        while flow < self.end:
            n += 1
            yield self.spiral(first + n, flow)
            flow = self.start + n * TURN / SEGMENTS * self.section * RISE


def settle(k, test, target):
    """Turns at constant flow until the temperature is back on target. Returns the segments printed."""
    n, since = 0, None
    while n < SETTLE_TURNS[1] * SEGMENTS:
        if k.printing():
            raise RuntimeError("a print was started during the test")
        # just below START_FLOW, so that the analysis leaves these turns out
        k.gcode("\n".join(test.spiral(n + i, 0.93 * test.start) for i in range(1, 26)))
        n += 25
        now, temperature = time.monotonic(), k.call("objects/query", objects={"extruder": ["temperature"]})["status"]["extruder"]["temperature"]
        if abs(temperature - target) > SETTLED:
            since = None
        elif since is None:
            since = now
        if n >= SETTLE_TURNS[0] * SEGMENTS and since is not None and now - since >= SETTLE_TIME:
            break
    else:
        k.say("WARNING: the extruder did not settle at %d °C (now %.1f), the result may be off. Consider a PID calibration at this temperature." % (target, temperature))
    return n


def turns(moves, lowest, filament, volume):
    """Start and duration of every turn of the ramp: moves joined together, always above the lowest flow."""
    found, done = [], 0
    for t, duration, v, a in moves:
        if min(v, v + a * duration) * filament < lowest:
            continue
        if found and abs(sum(found[-1]) - t) < 0.002 and done < volume:
            found[-1][1] = t + duration - found[-1][0]
        else:
            found.append([t, duration])
            done = 0
        done += (v + a * duration / 2) * duration * filament
    return [x for x in found if x[1] > 0.3]


def analyse(acc, moves, start, filament, volume):
    """Learned threshold, skips as (time, flow), and for every turn its times and vibration (times the background)."""
    def flow(t):
        return moves[np.searchsorted(moves[:, 0], t, side="right") - 1, 2] * filament
    rows, volumes, printed = [], [], 0
    if len(acc) < 2000 or not len(moves):
        return MIN_THRESHOLD, [], []
    window = max(4, round(0.004 * (len(acc) - 1) / (acc[-1, 0] - acc[0, 0])))      # samples in 4 ms
    for t, duration in turns(moves, start * 0.95, filament, volume):
        s = acc[(acc[:, 0] >= t) & (acc[:, 0] < t + duration)]
        if len(s) < 40 * window:
            continue
        # all three axes, relative to the background: neither strength nor orientation of the sensor matter
        d = np.diff(s[:, 1:4], axis=0)
        v = np.sqrt((d[:len(d) // window * window].reshape(-1, window, 3) ** 2).mean(axis=(1, 2)))
        v /= np.median(v)
        times = s[:len(v) * window:window, 0]
        volumes.append(printed + np.cumsum(flow(times)) * 0.004)
        printed = volumes[-1][-1]
        rows.append((times, v))
    if not rows:
        return MIN_THRESHOLD, [], []
    # the 95th percentile ignores skips that happen while learning
    learning = np.concatenate([v for _, v in rows])[np.concatenate(volumes) < RESERVE]
    threshold = max(MIN_THRESHOLD, OVER_NOISE * np.percentile(learning, 95))
    skips = []
    for times, v in rows:
        high = np.flatnonzero(v > threshold)
        skips += [(times[i], float(flow(times[i]))) for i in high[np.diff(high, prepend=-99) > 7]]
    return threshold, skips, rows


def complete(rows, ramp):
    """True if every turn of the ramp was analysed from start to end."""
    if not rows:
        return False
    seen = np.concatenate([times for times, _ in rows])
    return all(np.diff(seen[(seen >= t) & (seen <= t + duration)], prepend=t, append=t + duration).max() < LONGEST_GAP
               for t, duration in ramp)


def merge(stopped, skips):
    """The median of the last turn changes with later samples: what stopped the ramp stays, even if no longer found."""
    return [s for s in stopped if not skips or s[0] < skips[0][0]] + skips


def graph(path, moves, temp, threshold, skips, rows, filament, name, target):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MultipleLocator
    ink, muted, blue, red, green = "#0b0b0b", "#52514e", "#2a78d6", "#d8432b", "#1b8a4b"

    def flow(t):
        return np.interp(t, moves[:, 0], moves[:, 2] * filament)
    left, right = flow(rows[0][0][0]), flow(rows[-1][0][-1])
    wide = right - left
    top = 1.45 * max(2 * threshold, max(v.max() for _, v in rows))
    fig, (ax, low) = plt.subplots(2, 1, figsize=(14, 8), sharex=True, facecolor="#fcfcfb",
                                  gridspec_kw={"height_ratios": [4, 1], "hspace": 0.08})
    for a in (ax, low):
        for f in range(int(left), int(right) + 1):
            a.axvspan(f, f + 1, color="#cde2fb" if f % 2 else "#eaf3fe", lw=0, zorder=0)
    for t, v in rows:
        ax.plot(flow(t), v, color=blue, lw=1, zorder=3)
    ax.axhline(threshold, color=muted, lw=1.2, ls=(0, (5, 4)), zorder=2)
    ax.text(left + wide * 0.006, threshold + top * 0.012, "skip threshold", fontsize=11, color=muted)
    if skips:
        first = skips[0][1]
        best = first * (1 - SUGGESTED / 100)
        for a in (ax, low):
            a.axvline(first, color=red, lw=2, zorder=1)
            a.axvline(best, ymax=0.65 if a is ax else 1, color=green, lw=2, ls=(0, (5, 3)), zorder=1)
        ax.plot([f for _, f in skips], [top * 0.74] * len(skips), ls="", marker="v", ms=9, color=ink, zorder=5)
        # the result goes on the emptier side of the first skip
        side = -1 if first - left > wide / 2 else 1
        ax.text(first + side * wide * 0.012, top * 0.96, "First skip: %.1f mm³/s" % first, ha="right" if side < 0 else "left",
                va="top", fontsize=15, weight="bold", color=red, zorder=6)
        lines = "\n".join("%d%% margin: %.1f mm³/s%s" % (m, first * (1 - m / 100), "  (suggested)" if m == SUGGESTED else "")
                          for m in MARGINS)
        ax.text(first + side * wide * 0.02, top * 0.87, lines, ha="right" if side < 0 else "left", va="top", fontsize=12.5, color=ink,
                linespacing=1.5, zorder=6, bbox={"facecolor": "#fcfcfb", "edgecolor": green, "lw": 1.5, "boxstyle": "round,pad=0.5"})
        if best > left:
            ax.text(best - wide * 0.006, threshold + top * 0.04, "suggested\n%.1f" % best, ha="right", fontsize=11.5,
                    weight="bold", color=green, zorder=6)
    else:
        ax.text((left + right) / 2, top * 0.8, "No skip detected", ha="center", fontsize=16, weight="bold", color=ink)
    ax.set(ylim=(0, top), xlim=(left, right))
    ax.set_ylabel("vibration, times the background", fontsize=11, color=muted)
    ax.set_title("Max flow test" + (" - " + name if name else "") + " - %d °C" % target, loc="left", fontsize=18, weight="bold",
                 color=ink, pad=12)
    if len(temp):
        k = (temp[:, 0] >= rows[0][0][0]) & (temp[:, 0] <= rows[-1][0][-1])
        low.plot(flow(temp[k, 0]), temp[k, 1], color=blue, lw=2, zorder=3)
        if k.any():
            low.set_ylim(min(temp[k, 1].min(), target) - 2, max(temp[k, 1].max(), target) + 2)
    low.axhline(target, color=muted, lw=1.2, ls=(0, (5, 4)), zorder=2)
    low.set_ylabel("extruder, °C", fontsize=11, color=muted)
    low.set_xlabel("flow, mm³/s", fontsize=13, weight="bold", color=ink)
    low.xaxis.set_major_locator(MultipleLocator(1 if wide < 30 else 2))
    for a in (ax, low):
        a.tick_params(length=0, colors=muted, labelsize=11)
        for spine in ("top", "right", "left"):
            a.spines[spine].set_visible(False)
    low.tick_params(axis="x", colors=ink, labelsize=12)
    fig.savefig(path, dpi=100, bbox_inches="tight")


def report(skips, start):
    """Console lines with the result."""
    if not skips:
        return ["No skip detected: the extruder never lost a step in the tested range."]
    first = skips[0][1]
    lines = ["First skip detected at %.1f mm³/s" % first,
             "Suggested max volumetric speed: %.1f mm³/s (%d%% margin)" % (first * (1 - SUGGESTED / 100), SUGGESTED),
             " | ".join("%d%%: %.1f" % (m, first * (1 - m / 100)) for m in MARGINS) + " mm³/s"]
    if first - start < RESERVE * RISE:
        lines.append("WARNING: the skip came close to START_FLOW, so the value may read high. Repeat with a lower START_FLOW.")
    return lines


def run(args):
    k = Klipper()
    try:
        settings = k.call("objects/query", objects={"configfile": ["settings"]})["status"]["configfile"]["settings"]
        if k.printing():
            raise RuntimeError("a print is running")
        tester = settings.get("resonance_tester", {})
        chip = tester.get("accel_chip") or tester.get("accel_chip_x")
        if not chip or chip.split()[0] not in ACCELEROMETERS:
            raise RuntimeError("no supported accelerometer in [resonance_tester]")
        os.makedirs(OUTPUT, exist_ok=True)
        test = Test(settings, args.nozzle, args.start, args.end)
        if test.end - test.start < 2:
            raise RuntimeError("END_FLOW must be above START_FLOW (limit for this printer: %.0f mm³/s)" % test.end)
        # a loose sensor cable must show up before heating
        recorder = Recorder(chip)
        recorder.begin()
        recorder.klipper.sock.close()
        if args.check:
            check(k, test, recorder)
            return
        configured = settings["extruder"]["nozzle_diameter"]
        if abs(configured - args.nozzle) > 0.001:
            k.say("WARNING: NOZZLE=%g but the printer configuration says %g. The test uses %g: if that is the nozzle you mounted, update the configuration too." % (args.nozzle, configured, args.nozzle))
        k.say("Max flow test: %d °C, from %.0f mm³/s up. Keep the bed empty." % (args.extruder, test.start))
        k.say("Avoid any other vibration: do not touch the printer and make sure the spool turns freely, a bump can be read as a skip.")
        started = False
        if k.printing():                                 # again: the checks above took a while
            raise RuntimeError("a print is running")
        try:
            k.gcode(test.begin(args.extruder, args.bed))
            started = True
            recorder = Recorder(chip)
            recorder.begin()
            if k.printing():
                raise RuntimeError("a print was started during the test")
            k.gcode(test.foundation())
            moves = list(test.ramp(settle(k, test, args.extruder)))
            volume = TURN * test.section
            for n in range(0, len(moves), 24):           # 30 mm at a time, Klipper buffers about one second
                if k.printing():
                    raise RuntimeError("a print was started during the test")
                k.gcode("\n".join(moves[n:n + 24]))
                if recorder.error:
                    raise RuntimeError("accelerometer lost during the test: %s" % recorder.error)
                acc, done, _ = recorder.data()
                stopped = analyse(acc, done, test.start, test.filament, volume)[1]
                if stopped:
                    break
            k.gcode("G1 E-0.5 F1800\nG91\nG0 Z5 F600\nG90\nM400")
            time.sleep(1)
            # before END_PRINT: what happens to the accelerometer from here on does not matter
            if recorder.error:
                raise RuntimeError("accelerometer lost during the test: %s" % recorder.error)
            acc, moves, temp = recorder.data()
            recorder.klipper.sock.close()
        finally:
            if not k.printing():                         # never end a print that is not ours
                p = settings["printer"]
                k.gcode("TURN_OFF_HEATERS\nM107")        # first, in case END_PRINT fails
                k.gcode("SET_VELOCITY_LIMIT VELOCITY=%s ACCEL=%s" % (p["max_velocity"], p["max_accel"]))
                if started:
                    k.gcode("END_PRINT")
        threshold, skips, rows = analyse(acc, moves, test.start, test.filament, volume)
        if not complete(rows, turns(moves, test.start * 0.95, test.filament, volume)):
            raise RuntimeError("accelerometer data missing during the ramp, no result")
        skips = merge(stopped, skips)
        for line in report(skips, test.start):
            k.say(line)
        label = re.sub(r"[^A-Za-z0-9]+", "_", args.filament).strip("_")
        file = "max_flow_%s%dC_%s.png" % (label + "_" if label else "", args.extruder, time.strftime("%Y-%m-%d-%H%M%S"))
        graph(os.path.join(OUTPUT, file), moves, temp, threshold, skips, rows, test.filament, args.filament, args.extruder)
        url = "../server/files/config/max_flow_test/" + file
        k.say("%s<br><a href='%s' target='_blank'><img src='%s' width='100%%'></a>" % (file, url, url))
    except Exception as e:
        traceback.print_exc()
        k.say("Max flow test failed: %s" % e, error=True)
        raise SystemExit(1)


def check(k, test, recorder):
    acc = recorder.data()[0]
    rate = (len(acc) - 1) / (acc[-1, 0] - acc[0, 0])
    t = np.arange(0, 20, 1 / 3200)
    fake = np.c_[t, np.random.default_rng(0).normal(0, 200, (len(t), 3))]
    fake[48000:48020, 1] += [9000, -9000] * 10
    moves = np.array([[i * 0.1, 0.1, (18 + i * 0.1) / test.filament, 0] for i in range(200)])
    begin = time.time()
    threshold, skips, rows = analyse(fake, moves, 18, test.filament, 105)
    spent = time.time() - begin
    path = os.path.join(OUTPUT, "check.png")
    graph(path, moves, np.array([[x, 245.0] for x in range(20)]), threshold, skips, rows, test.filament, "self check", 245)
    os.remove(path)
    ok = len(skips) == 1 and abs(skips[0][1] - 33) < 0.2
    k.say("Max flow test check: %s. Accelerometer %.0f Hz, analysis %.2f s, %d ramp moves, up to %.0f mm³/s, center X%.0f Y%.0f"
          % ("OK" if ok else "FAILED", rate, spent, len(list(test.ramp())), test.end, test.x, test.y), error=not ok)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--nozzle", type=float, required=True)
    p.add_argument("--extruder", type=int, default=245)
    p.add_argument("--bed", type=int, default=70)
    p.add_argument("--start", type=float, default=18)
    p.add_argument("--end", type=float, default=0)
    p.add_argument("--filament", default="")
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    args.filament = re.sub(r"[<>;#]", "", args.filament).strip()
    if not (0.2 <= args.nozzle <= 1.2 and 170 <= args.extruder <= 320 and 0 <= args.bed <= 120 and 3 <= args.start <= 50 and (args.end == 0 or args.end > args.start)):
        raise SystemExit("MAX_FLOW_TEST: parameters out of range")
    log = os.open(LOG, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("MAX_FLOW_TEST: already running")
    # the macro holds Klipper's command queue until this process ends: the child goes on alone
    sys.stdout.flush()
    if os.fork():
        os._exit(0)
    os.setsid()
    os.ftruncate(log, 0)
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(log, 1)
    os.dup2(log, 2)
    run(args)


if __name__ == "__main__":
    main()
