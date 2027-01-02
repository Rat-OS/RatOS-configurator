#!/usr/bin/env python3
"""Flow ratio test for Klipper/RatOS: finds the highest flow ratio that leaves no excess plastic.

Started by the FLOW_RATIO_TEST macro. It detaches itself so that the macro can end, then drives the
printer through Klipper's own socket.
--check verifies Klipper, accelerometer, path and graph without moving or heating."""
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

OUTPUT = os.path.expanduser("~/printer_data/config/flow_ratio_test")
LOG = os.path.expanduser("~/printer_data/logs/flow_ratio_test.log")
MAX_FLOW_LOG = os.path.expanduser("~/printer_data/logs/max_flow_test.log")      # locked by MAX_FLOW_TEST while it runs
ACCELEROMETERS = ("adxl345", "lis2dw", "lis3dh", "mpu9250", "icm20948", "beacon")
SOCKETS = [os.path.expanduser("~/printer_data/comms/klippy.sock"), "/tmp/klippy_uds"]
SOLID = 5                    # layers of every block, all with lines along Y: the excess always piles up in the same place
WIDE, LONG = 15, 25          # lines, size of a block
LANES = (-6, -2, 2, 6)       # lines from the middle: one pass each, the hot nozzle irons the plastic
EDGE = 3                     # lines: the last one, closed in by the wall, is the first to rise
WIPER = 5                    # lines: narrow block on the left, not measured, it cleans the nozzle
WIPER_FLOW = BASE_FLOW = 0.95
RUN = 12                     # mm before and after the blocks, to speed up and slow down
PAD = 10                     # mm of base on the left, where the nozzle oozes
RETRACT, OOZE = 6, 15        # mm of filament, s of waiting
HOVER, IDLE = 5, 5           # mm above the blocks and number of the empty passes: hanging strings must not touch
FREQUENCY = 30 / 0.65        # Hz of the lines under the nozzle, far from the usual resonances
BAND = (20, 70)              # Hz
FINEST = 0.005
LOWEST, HIGHEST = 0.7, 1.3    # flow ratios
LONGEST_GAP = 0.02           # s without samples in a pass, a last line takes 0.07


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
    """Records accelerometer and toolhead moves, both on Klipper's print clock."""
    def __init__(self, chip):
        super().__init__(daemon=True)
        kind, name = chip.split()[0], chip.split()[-1]
        self.acc, self.moves, self.error = [], {}, None
        self.klipper = Klipper()
        if kind == "beacon":
            self.klipper.send("beacon/dump_accel", {"sensor": "" if name == "beacon" else name, "response_template": {"q": "acc"}})
        else:
            self.klipper.send("%s/dump_%s" % (kind, kind), {"sensor": name, "response_template": {"q": "acc"}})
        self.klipper.send("motion_report/dump_trapq", {"name": "toolhead", "response_template": {"q": "moves"}})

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
                elif m.get("q") == "moves":              # time, duration, speed, acceleration, position, direction
                    self.moves.update({d[0]: d[:4] + d[4] + d[5] for d in p["data"]})
        except Exception as e:
            self.error = str(e)

    def data(self):
        acc = np.concatenate(self.acc[:]) if self.acc else np.zeros((0, 4))
        return acc, np.array(sorted(list(self.moves.values()))).reshape(-1, 10)


class Test:
    """Geometry and path, scaled on the nozzle."""
    def __init__(self, settings, nozzle, layer, lowest, highest, step, speed):
        self.nozzle = nozzle
        self.filament = math.pi * settings["extruder"]["filament_diameter"] ** 2 / 4
        self.line, self.base = 0.65 / 0.6 * nozzle, 0.5 * nozzle     # the base does not follow LAYER_HEIGHT: a thin one may not stick
        self.layer = layer or 0.5 * nozzle
        if not 0.25 * nozzle - 1e-6 <= self.layer <= 0.75 * nozzle + 1e-6:
            raise RuntimeError("LAYER_HEIGHT must be from %.2f to %.2f with this nozzle" % (0.25 * nozzle, 0.75 * nozzle))
        self.gap, self.border = 5 * nozzle, 2
        self.wide, self.long, self.wiper = WIDE * self.line, LONG * self.line, WIPER * self.line
        self.top = self.base + SOLID * self.layer
        self.speed, self.slow = speed, min(30, speed)
        self.sweep = FREQUENCY * self.line               # mm/s of the passes
        self.accel = min(3000, settings["printer"]["max_accel"])
        x, y = settings["stepper_x"], settings["stepper_y"]
        middle = (x["position_min"] + x["position_max"]) / 2
        self.y = (y["position_min"] + y["position_max"]) / 2
        flows = [round(lowest + i * step, 4) for i in range(int((highest - lowest) / step + 1e-6) + 1)]
        if not 4 <= len(flows) <= 8:
            raise RuntimeError("MIN, MAX and STEP give %d blocks, they must be from 4 to 8" % len(flows))
        first = middle - (len(flows) * (self.wide + self.gap) - self.gap) / 2
        self.blocks = [(first + i * (self.wide + self.gap), q) for i, q in enumerate(flows)]
        self.start, self.end = first - RUN, self.blocks[-1][0] + self.wide + RUN
        self.left = first - self.gap - self.wiper - self.border - PAD
        if self.left < x["position_min"] + 10 or self.end > x["position_max"] - 10:
            raise RuntimeError("the blocks do not fit on the bed, use fewer")

    def begin(self, extruder, bed):
        return ("START_PRINT EXTRUDER_TEMP=%d EXTRUDER_OTHER_LAYER_TEMP=%d BED_TEMP=%d CHAMBER_TEMP=0 TOTAL_LAYER_COUNT=%d"
                " X0=%.1f Y0=%.1f X1=%.1f Y1=%.1f" % (extruder, extruder, bed, 1 + SOLID, self.left, self.y - 30, self.end, self.y + 30))

    def draw(self, points, flow, speed, z, height):
        """One continuous line through the points, with a small lift and retraction around it."""
        e = self.line * height * flow / self.filament
        lines = ["G0 Z%.3f F900" % (z + 0.5), "G0 X%.3f Y%.3f F12000" % points[0], "G0 Z%.3f F900" % z, "G1 E0.6 F1800", "G1 F%.0f" % (speed * 60)]
        lines += ["G1 X%.3f Y%.3f E%.5f" % (*b, e * math.dist(a, b)) for a, b in zip(points, points[1:])]
        return lines + ["G1 E-0.6 F1800"]

    def loop(self, x, y, wide, long):
        m = self.line / 2
        return [(x + m, y + m), (x + wide - m, y + m), (x + wide - m, y + long - m), (x + m, y + long - m), (x + m, y + m)]

    def fill(self, x, y, wide, long, density=1, flat=False):
        """Back and forth, lines along Y from left to right, or along X when flat."""
        across, along = (long, wide) if flat else (wide, long)
        n, points = round(across * density / self.line), []
        for i in range(n):
            c, ends = (i + 0.5) * across / n, (self.line / 2, along - self.line / 2)
            points += [(x + s, y + c) if flat else (x + c, y + s) for s in (ends[::-1] if i % 2 else ends)]
        return points

    def path(self):
        b, w = self.border, self.line
        y, right = self.y - self.long / 2, self.blocks[-1][0] + self.wide + b
        lines = ["SET_VELOCITY_LIMIT ACCEL=%d" % self.accel, "M220 S100", "M221 S100", "G90", "M83", "G1 E-0.6 F1800"]
        # the frame goes first: the ends of the base lines need something to hold on to
        for m in (2 * w, w):
            lines += self.draw(self.loop(self.left - m, y - b - m, right - self.left + 2 * m, self.long + 2 * b + 2 * m), 1, self.slow, self.base, self.base)
        # gaps as wide as the lines: an uneven first layer has room for its excess
        lines += self.draw(self.fill(self.left, y - b, right - self.left, self.long + 2 * b, 0.5, True), BASE_FLOW, self.slow, self.base, self.base)
        lines.append("M106 S128")
        for k in range(1, 1 + SOLID):
            z = self.base + k * self.layer
            for x, wide, q in [(self.blocks[0][0] - self.gap - self.wiper, self.wiper, WIPER_FLOW)] + [(x, self.wide, q) for x, q in self.blocks]:
                lines += self.draw(self.loop(x, y, wide, self.long), q, self.speed, z, self.layer)
                lines += self.draw(self.fill(x + w, y + w, wide - 2 * w, self.long - 2 * w), q, self.speed, z, self.layer)
        return lines

    def ooze(self):
        """Lets the nozzle drip above the pad. Fan off: it shakes the toolhead during the passes."""
        return ["M107", "G1 E-%.1f F1800" % (RETRACT - 0.6), "G0 Z%.3f F900" % (self.top + 1),
                "G0 X%.3f Y%.3f F9000" % (self.left + PAD / 2, self.y - self.long / 2), "G4 P%d" % (OOZE * 1000), "M400"]

    def sweeps(self):
        """One pass per lane level with the top, at once: a waiting nozzle drips. Then the empty passes for the noise."""
        for lane, lift in [(n, 0) for n in LANES] + [(0, HOVER)] * IDLE:
            yield ["G0 Z%.3f F900" % (self.top + 1), "G0 X%.3f Y%.3f F9000" % (self.start, self.y + lane * self.line),
                   "G0 Z%.3f F300" % (self.top + lift), "G4 P200", "G0 X%.3f F%.0f" % (self.end, self.sweep * 60),
                   "G4 P100", "G0 Z%.3f F900" % (self.top + 1), "M400"]


def analyse(acc, moves, test):
    """Vibration along X on the last lines, m/s2, one row per lane and one column per block, without the noise; the threshold; number of empty passes."""
    runs, touching, idle = [], [], []
    for t, duration, v, a, x, y, z, rx, _, _ in moves:
        if rx > 0.999 and z < test.top + HOVER + 0.3 and abs(y - test.y) < 0.7 * test.long and abs(max(v, v + a * duration) - test.sweep) < 1:
            if runs and t - runs[-1][-1][0] - runs[-1][-1][1] < 0.01:
                runs[-1].append((t, duration, v, a, x, z))
            else:
                runs.append([(t, duration, v, a, x, z)])
    for run in runs:
        if sum(d * v + a * d * d / 2 for _, d, v, a, _, _ in run) < 0.9 * (test.end - test.start):
            continue
        begin, end = run[0][0], run[-1][0] + run[-1][1]
        s = acc[(acc[:, 0] >= begin) & (acc[:, 0] < end)]
        if len(s) < 100 or np.diff(s[:, 0], prepend=begin, append=end).max() > LONGEST_GAP:
            raise RuntimeError("accelerometer data missing during a pass, no result")
        m = np.array(run)[np.searchsorted([q[0] for q in run], s[:, 0], side="right") - 1]
        u = s[:, 0] - m[:, 0]
        x = m[:, 4] + m[:, 2] * u + m[:, 3] * u * u / 2
        f = np.fft.rfft(s[:, 1] - s[:, 1].mean())
        hz = np.fft.rfftfreq(len(s), (s[-1, 0] - s[0, 0]) / (len(s) - 1))
        f[(hz < BAND[0]) | (hz > BAND[1])] = 0
        e = (np.fft.irfft(f, len(s)) / 1000) ** 2
        ends = [b + test.wide for b, _ in test.blocks]
        (idle if run[0][5] > test.top + 0.5 else touching).append([e[(x >= q - EDGE * test.line) & (x < q)].mean() for q in ends])
    if not touching or not idle:
        raise RuntimeError("the passes were not found in the recording, no result")
    # how much two blocks differ without touching, 95% of the times: below this, contact and noise look the same
    pairs = [abs(p[i] - p[j]) for p in idle for i in range(len(p)) for j in range(i)]
    return np.sqrt(np.maximum(0, np.array(touching) - np.mean(idle))), float(np.percentile(pairs, 95)) ** 0.5, len(idle)


def choose(flows, values, threshold):
    """The last block below the threshold and the flow where the line crosses it, None if it never does."""
    below = [i for i, v in enumerate(values) if v <= threshold]
    if not below or below[-1] == len(flows) - 1:
        return None
    i = below[-1]
    return flows[i], flows[i] + (threshold - values[i]) / (values[i + 1] - values[i]) * (flows[i + 1] - flows[i])


def command(args, lowest, highest, step):
    shift = max(0, LOWEST - lowest) - max(0, highest - HIGHEST)      # moved and not cut: fewer than 4 blocks are refused
    lowest, highest = lowest + shift, highest + shift
    return "FLOW_RATIO_TEST NOZZLE=%g EXTRUDER_TEMP=%d BED_TEMP=%d MIN=%g MAX=%g STEP=%g SPEED=%g%s%s" % (
        args.nozzle, args.extruder, args.bed, round(lowest, 4), round(highest, 4), step, args.speed, " LAYER_HEIGHT=%g" % args.layer if args.layer else "", ' FILAMENT="%s"' % args.filament if args.filament else "")


def report(args, flows, values, threshold):
    """Console lines with the result."""
    found, step, span = choose(flows, values, threshold), args.step, flows[-1] - flows[0]
    if not found and values[-1] <= threshold:
        if flows[-1] > HIGHEST - FINEST:
            return ["WARNING: no excess up to %.3f, the highest flow ratio this test can try. Check the nozzle size and the extruder calibration." % flows[-1]]
        return ["WARNING: no excess up to %.3f, the flow ratio is higher. Repeat with:" % flows[-1],
                command(args, flows[-1] - step, flows[-1] - step + span, step)]
    if not found:
        if flows[0] < LOWEST + FINEST:
            return ["WARNING: excess on every block from %.3f, the lowest flow ratio this test can try. Check that the filament is dry, the nozzle size and the extruder calibration." % flows[0]]
        return ["WARNING: excess on every block. Either the filament is wet, or the flow ratio is lower than %.3f. With dry filament repeat with:" % flows[0],
                command(args, flows[0] + step - span, flows[0] + step, step)]
    best, crossing = found
    lines = ["Best value found: %.3f" % best]
    if step > FINEST + 1e-6:
        finer = max(FINEST, step / 2)
        lines += ["Recommended: a finer test with STEP=%.3f between %.3f and %.3f" % (finer, best - step, best + 2 * step),
                  command(args, best - step, best + 2 * step, finer),
                  "Otherwise use the interpolated value: %.3f" % crossing]
    else:
        lines.append("Interpolated value: %.3f" % crossing)
    if best == flows[0]:
        lines.append("WARNING: the best value is the first block. Repeat with a lower MIN to be sure.")
    if any(v > threshold for v, q in zip(values, flows) if q < best):
        lines.append("WARNING: the nozzle also touched a block below the best value: dirt, strings or wet filament. Look at the blocks before using the result.")
    return lines


def graph(path, test, args, rows, threshold):
    """Vibration of every block, contact threshold and result."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ink, muted, blue, red, green = "#0b0b0b", "#52514e", "#2a78d6", "#d8432b", "#1b8a4b"
    flows, values = [q for _, q in test.blocks], np.median(rows, 0)
    half = (flows[1] - flows[0]) / 2
    left, right = flows[0] - half, flows[-1] + half
    wide, top = right - left, 1.45 * max(2 * threshold, rows.max())
    fig, ax = plt.subplots(figsize=(14, 8), facecolor="#fcfcfb")
    for i, q in enumerate(flows):
        ax.axvspan(q - half, q + half, color="#cde2fb" if i % 2 else "#eaf3fe", lw=0, zorder=0)
    ax.plot(flows, rows.T, ls="", marker="o", ms=5, color=blue, alpha=0.45, zorder=3)
    ax.plot(flows, values, color=blue, lw=2.5, zorder=4)
    ax.axhline(threshold, color=muted, lw=1.2, ls=(0, (5, 4)), zorder=2)
    ax.text(left + wide * 0.006, threshold + top * 0.012, "contact threshold", fontsize=11, color=muted)
    found = choose(flows, values, threshold)
    if found:
        best, crossing = found
        ax.axvline(best, ymax=0.7, color=green, lw=2, ls=(0, (5, 3)), zorder=1)
        ax.axvline(crossing, ymax=0.7, color=red, lw=2, zorder=1)
        ax.plot([crossing], [threshold], marker="o", ms=9, color=red, zorder=5)
        ax.text(left + wide * 0.02, top * 0.96, "Best block: %.3f" % best, va="top", fontsize=15, weight="bold", color=green, zorder=6)
        ax.text(left + wide * 0.02, top * 0.89, "Interpolated: %.3f" % crossing, va="top", fontsize=15, weight="bold", color=red, zorder=6)
    else:
        ax.text((left + right) / 2, top * 0.9, "No excess found: raise MAX" if values[-1] <= threshold else "Excess on every block: wet filament, or lower MIN",
                ha="center", fontsize=16, weight="bold", color=ink)
    ax.set(ylim=(0, top), xlim=(left, right), xticks=flows)
    ax.set_xlabel("flow ratio", fontsize=13, weight="bold", color=ink)
    ax.set_ylabel("vibration on the last line, m/s²", fontsize=11, color=muted)
    ax.set_title("Flow ratio test" + (" - " + args.filament if args.filament else "") + " - %d °C" % args.extruder, loc="left", fontsize=18,
                 weight="bold", color=ink, pad=34)
    ax.text(0, 1.018, "Extruder %d °C  |  Bed %d °C  |  Nozzle %g mm  |  Layer %g mm  |  MIN %.3f  |  MAX %.3f  |  STEP %.3f  |  SPEED %g mm/s (%.1f mm³/s)" % (
        args.extruder, args.bed, test.nozzle, round(test.layer, 3), args.min, args.max, args.step, args.speed, test.speed * test.line * test.layer),
        transform=ax.transAxes, fontsize=11, color=muted)
    ax.tick_params(length=0, colors=muted, labelsize=11)
    ax.tick_params(axis="x", colors=ink, labelsize=12)
    for spine in ("top", "right", "left"):
        ax.spines[spine].set_visible(False)
    fig.savefig(path, dpi=100, bbox_inches="tight")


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
        test = Test(settings, args.nozzle, args.layer, args.min, args.max, args.step, args.speed)
        # a loose sensor cable must show up before heating
        recorder = Recorder(chip)
        recorder.begin()
        recorder.klipper.sock.close()
        if args.check:
            check(k, test, recorder, settings)
            return
        flows = [q for _, q in test.blocks]
        k.say("Flow ratio test: %d °C, %d blocks from %.3f to %.3f, left to right. Keep the bed empty and the nozzle clean." % (args.extruder, len(flows), flows[0], flows[-1]))
        configured = settings["extruder"]["nozzle_diameter"]
        if abs(configured - args.nozzle) > 0.001:
            k.say("WARNING: NOZZLE=%g but the printer configuration says %g. The test uses %g: if that is the nozzle you mounted, update the configuration too." % (args.nozzle, configured, args.nozzle))
        k.say("WARNING: the filament must be dry. With wet filament the result is wrong.")
        k.say("Do not touch the printer until the end: the accelerometer feels every bump.")
        started = False

        def send(lines):
            for n in range(0, len(lines), 24):
                if k.printing():
                    raise RuntimeError("a print was started during the test")
                k.gcode("\n".join(lines[n:n + 24]))
        if k.printing():                                 # again: the checks above took a while
            raise RuntimeError("a print is running")
        try:
            k.gcode(test.begin(args.extruder, args.bed))
            started = True
            send(test.path())
            send(test.ooze())
            recorder = Recorder(chip)
            recorder.begin()
            for sweep in test.sweeps():
                send(sweep)
                if recorder.error:
                    raise RuntimeError("accelerometer lost during the test: %s" % recorder.error)
            time.sleep(1)
            # before END_PRINT: what happens to the accelerometer from here on does not matter
            if recorder.error:
                raise RuntimeError("accelerometer lost during the test: %s" % recorder.error)
            acc, moves = recorder.data()
            recorder.klipper.sock.close()
        finally:
            if not k.printing():                         # never end a print that is not ours
                p = settings["printer"]
                k.gcode("TURN_OFF_HEATERS\nM107")        # first, in case END_PRINT fails
                k.gcode("SET_VELOCITY_LIMIT VELOCITY=%s ACCEL=%s" % (p["max_velocity"], p["max_accel"]))
                if started:
                    k.gcode("END_PRINT")
        label = re.sub(r"[^A-Za-z0-9]+", "_", args.filament).strip("_")
        file = "flow_ratio_%s%dC_%s.png" % (label + "_" if label else "", args.extruder, time.strftime("%Y-%m-%d-%H%M%S"))
        np.savez_compressed(LOG.replace(".log", ".npz"), acc=acc, moves=moves, blocks=np.array(test.blocks))       # the last recording, for bug reports
        rows, threshold, idle = analyse(acc, moves, test)
        if (len(rows), idle) != (len(LANES), IDLE):
            raise RuntimeError("only %d passes of %d were recorded, no result" % (len(rows) + idle, len(LANES) + IDLE))
        for line in report(args, flows, np.median(rows, 0), threshold):
            k.say(line)
        graph(os.path.join(OUTPUT, file), test, args, rows, threshold)
        url = "../server/files/config/flow_ratio_test/" + file
        k.say("%s<br><a href='%s' target='_blank'><img src='%s' width='100%%'></a>" % (file, url, url))
    except Exception as e:
        traceback.print_exc()
        k.say("Flow ratio test failed: %s" % e, error=True)
        raise SystemExit(1)


def simulate(test, limit):
    """A made-up recording where blocks above the limit stick out."""
    rng, acc, moves, t = np.random.default_rng(0), [], [], 10.0
    length = test.end - test.start
    for lane, lift in [(0, HOVER)] * IDLE + [(n, 0) for n in LANES]:
        times = np.arange(t, t + length / test.sweep, 1 / 3200)
        x, a = test.start + (times - t) * test.sweep, rng.normal(0, 300, (len(times), 3))
        for b, q in test.blocks:
            a[:, 0] += ((x > b) & (x < b + test.wide)) * (lift == 0) * max(0, q - limit) * 40000 * np.sin(2 * np.pi * x / test.line)
        acc.append(np.c_[times, a])
        moves.append([t, length / test.sweep, test.sweep, 0, test.start, test.y + lane * test.line, test.top + lift, 1, 0, 0])
        t += length / test.sweep + 1
    return np.concatenate(acc), np.array(moves)


def travel(test, settings):
    """Follows the whole path: always on the bed, never below what is already printed. Returns the plastic in mm3."""
    p, tall, plastic = None, 0, 0
    for line in test.path() + test.ooze() + [q for s in test.sweeps() for q in s]:
        if line[:3] not in ("G0 ", "G1 "):
            continue
        n = {a: float(v) for a, v in re.findall(r"([XYZE])(-?[\d.]+)", line)}
        q = {**(p or {"X": None, "Y": None, "Z": 9}), **{a: v for a, v in n.items() if a != "E"}}
        if q["X"] is not None:
            for a in "XY":
                s = settings["stepper_" + a.lower()]
                if not s["position_min"] < q[a] < s["position_max"]:
                    raise RuntimeError("the path leaves the bed: " + line)
            if p and (q["X"], q["Y"]) != (p["X"], p["Y"]):
                if q["Z"] < tall - 1e-6:
                    raise RuntimeError("the path goes through the blocks: " + line)
                if "E" in n:
                    tall, plastic = max(tall, q["Z"]), plastic + n["E"] * test.filament
        p = q
    return plastic


def check(k, test, recorder, settings):
    acc = recorder.data()[0]
    rate, plastic = (len(acc) - 1) / (acc[-1, 0] - acc[0, 0]), travel(test, settings)
    flows = [q for _, q in test.blocks]
    limit = (flows[1] + flows[2]) / 2
    begin = time.time()
    rows, threshold, idle = analyse(*simulate(test, limit), test)
    spent, found = time.time() - begin, choose(flows, np.median(rows, 0), threshold)
    args = argparse.Namespace(nozzle=test.nozzle, layer=0, extruder=245, bed=70, min=flows[0], max=flows[-1], step=flows[1] - flows[0], speed=test.speed, filament="self check")
    path = os.path.join(OUTPUT, "check.png")
    graph(path, test, args, rows, threshold)
    os.remove(path)
    ok = len(rows) == len(LANES) and idle == IDLE and found is not None and found[0] == flows[1]
    k.say("Flow ratio test check: %s. Accelerometer %.0f Hz, analysis %.2f s, %.0f mm³ of plastic, %.1f mm³/s, X%.0f-%.0f"
          % ("OK" if ok else "FAILED", rate, spent, plastic, test.speed * test.line * test.layer, test.left, test.end), error=not ok)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--nozzle", type=float, required=True)
    p.add_argument("--layer", type=float, default=0, help="mm, 0 = half the nozzle")
    p.add_argument("--extruder", type=int, default=245)
    p.add_argument("--bed", type=int, default=70)
    p.add_argument("--min", type=float, default=0.86)
    p.add_argument("--max", type=float, default=1.0)
    p.add_argument("--step", type=float, default=0.02)
    p.add_argument("--speed", type=float, default=60)
    p.add_argument("--filament", default="")
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    args.filament = re.sub(r"[<>;#]", "", args.filament).strip()
    if not (0.2 <= args.nozzle <= 1.2 and 170 <= args.extruder <= 320 and 0 <= args.bed <= 120 and LOWEST <= args.min < args.max <= HIGHEST
            and FINEST - 1e-6 <= args.step <= 0.1 and 20 <= args.speed <= 200):
        raise SystemExit("FLOW_RATIO_TEST: parameters out of range")
    locks = [os.open(f, os.O_WRONLY | os.O_CREAT, 0o644) for f in (LOG, MAX_FLOW_LOG)]     # MAX_FLOW_TEST must not run either
    try:
        for lock in locks:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("FLOW_RATIO_TEST: this test or MAX_FLOW_TEST is already running")
    # the macro holds Klipper's command queue until this process ends: the child goes on alone
    sys.stdout.flush()
    if os.fork():
        os._exit(0)
    os.setsid()
    os.ftruncate(locks[0], 0)
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(locks[0], 1)
    os.dup2(locks[0], 2)
    run(args)


if __name__ == "__main__":
    main()
