#!/usr/bin/env python3
"""
GW Instek GPP-4323 control panel -- Stage 3 (modes, combined output, load, presets, Wh/Ah)

Standard library only, except the Graphs tab, which needs matplotlib
(pip install matplotlib). Runs on Windows and Linux.
Talks SCPI over a raw TCP socket (default 192.168.24.10:1026).

Safety behaviour:
  * Connecting never writes anything to the supply (read-only queries only).
  * Closing the window never changes output state.
  * Setpoints are clamped to each channel's rated range before sending.
  * Reconnecting only reads state back; commands queued during an outage are
    discarded so a stale click can never fire after the link returns.

Tracking (TRACK n) and load-mode commands follow the GPP user manual; the load
CV/CC *level* commands are inferred (see CMD). All SCPI strings live in the
CMD table below. If a command misbehaves on your
unit, fix it there (and use the raw console at the bottom to experiment).
"""

import collections
import csv
import json
import math
import os
import queue
import re
import select
import socket
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

try:
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.figure import Figure
    HAVE_MPL = True
except ImportError:
    HAVE_MPL = False

DEFAULT_HOST = "192.168.24.10"
DEFAULT_PORT = 1026
POLL_PAUSE_S = 0.2          # pause between full measurement cycles
SOCKET_TIMEOUT_S = 2.0
LOG_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
PRESET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")
HISTORY_MAX = 40000         # plot samples kept per channel
PLOT_WINDOWS = {"30 s": 30, "1 min": 60, "5 min": 300, "15 min": 900, "1 h": 3600}
LOG_INTERVALS = {"0.5 s": 0.5, "1 s": 1.0, "2 s": 2.0, "5 s": 5.0, "10 s": 10.0}
CH_COLORS = {1: "#1f77b4", 2: "#ff7f0e", 3: "#2ca02c", 4: "#d62728"}
MAX_CONSEC_TIMEOUTS = 3     # this many unanswered queries in a row = link lost
RECONNECT_BASE_S = 2.0      # retry delay grows by this much per attempt...
RECONNECT_MAX_S = 15.0      # ...up to this cap

# channel -> (max volts, max amps)
CHANNELS = {1: (32.0, 3.0), 2: (32.0, 3.0), 3: (5.0, 1.0), 4: (15.0, 1.0)}

CMD = {
    "idn":      "*IDN?",
    "set_v":    ":SOURce{ch}:VOLTage {val:.3f}",
    "set_i":    ":SOURce{ch}:CURRent {val:.3f}",
    "get_v":    ":SOURce{ch}:VOLTage?",
    "get_i":    ":SOURce{ch}:CURRent?",
    "meas_v":   ":MEASure{ch}:VOLTage?",
    "meas_i":   ":MEASure{ch}:CURRent?",
    "set_out":  ":OUTPut{ch}:STATe {state}",
    "get_out":  ":OUTPut{ch}:STATe?",
    "track":    "TRACK{n}",                  # 0 independent, 1 series, 2 parallel
    "load":     ":LOAD{ch}:{kind} {state}",  # kind = CV | CC | CR, state = ON | OFF
    "set_cr":   ":LOAD{ch}:RESistor {val:.3f}",
    "get_mode": ":MODE{ch}?",                # reports CV/CC/CR Load when in load mode
}

# Load CV / CC levels reuse set_v / set_i (inferred, not confirmed in the manual).
TRACK_NAMES = {0: "independent", 1: "series", 2: "parallel"}
LOAD_MODES = {"Source": None, "Load CV": "CV", "Load CC": "CC", "Load CR": "CR"}
LOAD_UNITS = {"CV": "V", "CC": "A", "CR": "ohm"}


def pair_limits(track):
    """Combined (V, A) limit of CH1+CH2: series doubles V, parallel doubles A."""
    vmax, imax = CHANNELS[1]
    if track == 1:
        return vmax * 2, imax
    if track == 2:
        return vmax, imax * 2
    return vmax, imax

_NUM = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def to_float(text):
    m = _NUM.search(text or "")
    return float(m.group()) if m else None


def parse_mode_reply(reply):
    """Interpret a :MODE<n>? reply -> (load_kind, track).

    Observed on a GPP-4323: IND = independent source mode; CV / CC / CR = that
    load mode. SER / PAR for tracking are assumed by analogy (not yet observed).
    (None, None) means unrecognised."""
    up = reply.strip().upper()
    for k in ("CV", "CC", "CR"):
        if up == k or (k in up and "LOAD" in up):
            return k, None
    if up.startswith("IND"):
        return None, 0
    if up.startswith("SER"):
        return None, 1
    if up.startswith("PAR"):
        return None, 2
    return None, None


RED, SLATE = "#c0392b", "#4a5568"


def flat_button(parent, text, command, bg=SLATE):
    """Same look as ALL OUTPUTS OFF: solid colour, white text."""
    return tk.Button(parent, text=text, command=command, bg=bg, fg="white",
                     activebackground=bg, activeforeground="white", padx=8, pady=3)


def to_bool(text):
    return (text or "").strip().upper() in ("1", "ON", "TRUE")


# --------------------------------------------------------------------------
# Instrument link
# --------------------------------------------------------------------------
class ScpiLink:
    def __init__(self, host, port, timeout=SOCKET_TIMEOUT_S):
        self.host, self.port, self.timeout = host, int(port), timeout
        self.sock = None
        self.buf = b""

    def open(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=3.0)
        self.sock.settimeout(self.timeout)
        self.buf = b""

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _drain(self):
        """Discard stale bytes (e.g. a late reply after a timeout)."""
        while select.select([self.sock], [], [], 0)[0]:
            if not self.sock.recv(4096):
                raise ConnectionError("connection closed by instrument")
        self.buf = b""

    def write(self, cmd):
        self.sock.sendall(cmd.encode("ascii") + b"\n")

    def query(self, cmd):
        self._drain()
        self.write(cmd)
        while b"\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed by instrument")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode("ascii", errors="replace").strip()


class Worker(threading.Thread):
    """Owns the socket. GUI submits jobs; results come back via out_q.

    Supervision: every poll query doubles as a heartbeat. If
    MAX_CONSEC_TIMEOUTS queries in a row go unanswered (or the socket errors),
    the link is declared lost and, if auto_reconnect is set, re-opened with
    backoff.
    """

    def __init__(self, host, port, out_q, auto_reconnect):
        super().__init__(daemon=True)
        self.link = ScpiLink(host, port)
        self.out = out_q
        self.jobs = queue.Queue()
        self.stop_evt = threading.Event()
        self.link_up = threading.Event()
        self.auto_reconnect = auto_reconnect    # threading.Event owned by GUI
        self.timeouts = 0

    def submit(self, kind, **kw):
        self.jobs.put((kind, kw))

    def stop(self):
        self.stop_evt.set()

    def emit(self, *event):
        self.out.put(event)

    def q(self, key, **kw):
        """Query; None on a single timeout, ConnectionError after repeated ones."""
        try:
            reply = self.link.query(CMD[key].format(**kw))
        except socket.timeout:
            self.timeouts += 1
            if self.timeouts >= MAX_CONSEC_TIMEOUTS:
                raise ConnectionError(
                    f"no reply from supply ({self.timeouts} timeouts in a row)")
            return None
        self.timeouts = 0
        return reply

    def flush_jobs(self):
        """Drop queued commands so nothing stale fires after an outage."""
        try:
            while True:
                self.jobs.get_nowait()
        except queue.Empty:
            pass

    def connect_and_sync(self):
        self.link.open()
        self.timeouts = 0
        idn = self.q("idn") or "(no *IDN? reply)"
        for ch in CHANNELS:             # read-only sync; writes nothing
            self.read_setpoints(ch)
            self.read_output(ch)
        modes = []
        for ch in (1, 2):               # load/source mode; reply echoed to console
            kind, trk, _ = self.read_mode(ch)
            self.emit("load", ch, kind or (None if trk is not None else "?"))   # "?" = unknown
            modes.append((kind, trk))
        if any(k for k, _ in modes):
            self.emit("track", 0)       # load mode only exists in independent mode
        elif modes[0][1] is not None and modes[0][1] == modes[1][1]:
            self.emit("track", modes[0][1])
        self.flush_jobs()
        self.link_up.set()
        self.emit("connected", idn)

    def serve(self):
        while not self.stop_evt.is_set():
            try:
                kind, kw = self.jobs.get(timeout=0.02)
                self.handle(kind, **kw)
                continue
            except queue.Empty:
                pass
            self.poll_cycle()
            self.stop_evt.wait(POLL_PAUSE_S)

    def run(self):
        attempt = 0
        while not self.stop_evt.is_set():
            try:
                self.connect_and_sync()
                attempt = 0
                self.serve()            # returns only when stopped
            except Exception as exc:    # noqa: BLE001
                reason = str(exc) or type(exc).__name__
            else:
                reason = "Disconnected"
            self.link_up.clear()
            self.link.close()
            self.flush_jobs()
            if self.stop_evt.is_set() or not self.auto_reconnect.is_set():
                break
            attempt += 1
            delay = min(RECONNECT_BASE_S * attempt, RECONNECT_MAX_S)
            self.emit("link_lost",
                      f"{reason} -- retrying (attempt {attempt}) in {delay:g}s")
            self.stop_evt.wait(delay)
        self.emit("disconnected",
                  "Disconnected" if self.stop_evt.is_set() else f"Link lost: {reason}")

    # ---- helpers ----
    def read_setpoints(self, ch):
        v = to_float(self.q("get_v", ch=ch))
        i = to_float(self.q("get_i", ch=ch))
        if v is not None:
            self.emit("setpoint", ch, "v", v)
        if i is not None:
            self.emit("setpoint", ch, "i", i)

    def read_mode(self, ch):
        """Query the work mode. Returns (load_kind, track, reply): load_kind is
        CV/CC/CR for a load mode; track is 0/1/2 when the reply names a source
        topology; both None if unrecognised. reply is None on a timeout (not
        counted toward link loss)."""
        cmd = CMD["get_mode"].format(ch=ch)
        try:
            reply = self.link.query(cmd)
        except socket.timeout:
            return None, None, None
        self.emit("console", f"[{cmd}] -> {reply}")
        kind, track = parse_mode_reply(reply)
        return kind, track, reply

    def read_output(self, ch):
        s = self.q("get_out", ch=ch)
        if s is not None:
            self.emit("out", ch, to_bool(s))

    def poll_cycle(self):
        t0, n = time.monotonic(), 0
        for ch in CHANNELS:
            if not self.jobs.empty() or self.stop_evt.is_set():
                return                  # let user actions through quickly
            v = to_float(self.q("meas_v", ch=ch))
            i = to_float(self.q("meas_i", ch=ch))
            if v is not None and i is not None:
                self.emit("meas", ch, v, i, time.time())
            self.read_output(ch)
            n += 3
        self.emit("latency", (time.monotonic() - t0) / n * 1000.0)

    def handle(self, kind, **kw):
        if kind == "set_v":
            self.link.write(CMD["set_v"].format(ch=kw["ch"], val=kw["val"]))
            self.read_setpoints(kw["ch"])
        elif kind == "set_i":
            self.link.write(CMD["set_i"].format(ch=kw["ch"], val=kw["val"]))
            self.read_setpoints(kw["ch"])
        elif kind == "out":
            st = "ON" if kw["on"] else "OFF"
            self.link.write(CMD["set_out"].format(ch=kw["ch"], state=st))
            self.read_output(kw["ch"])
        elif kind == "all_off":
            for ch in CHANNELS:
                self.link.write(CMD["set_out"].format(ch=ch, state="OFF"))
            for ch in CHANNELS:
                self.read_output(ch)
        elif kind == "set_track":
            for ch in (1, 2):           # never switch topology with outputs on
                self.link.write(CMD["set_out"].format(ch=ch, state="OFF"))
            self.stop_evt.wait(0.2)
            self.link.write(CMD["track"].format(n=kw["n"]))
            self.stop_evt.wait(0.3)
            self.emit("track", kw["n"])
            for ch in (1, 2):
                self.read_setpoints(ch)
                self.read_output(ch)
        elif kind == "set_load":
            ch, new, prev = kw["ch"], kw["new"], kw["prev"]
            self.link.write(CMD["set_out"].format(ch=ch, state="OFF"))
            # prev "?" = state unknown, so clear every load mode to guarantee source
            for k in (("CV", "CC", "CR") if prev == "?" else (prev,) if prev else ()):
                if k != new:
                    self.link.write(CMD["load"].format(ch=ch, kind=k, state="OFF"))
            if new:
                self.link.write(CMD["load"].format(ch=ch, kind=new, state="ON"))
            self.stop_evt.wait(0.3)
            got, trk, reply = self.read_mode(ch)
            if got:
                final = got             # reply says load
            elif trk is not None:
                final = None            # reply says source
            else:
                final = new             # unrecognised / no reply: trust our command
            self.emit("load", ch, final)
            if final != new:
                self.emit("note", f"CH{ch}: asked for {new or 'source'} but the supply "
                                  f"reports {final or 'source'}")
            elif new and got is None and trk is None:
                self.emit("note", f"CH{ch}: could not confirm load mode from reply "
                                  f"{reply!r}; assuming {new} - check the front panel")
            self.read_output(ch)
            self.read_setpoints(ch)
        elif kind == "set_load_level":
            key = {"CV": "set_v", "CC": "set_i", "CR": "set_cr"}[kw["new"]]
            self.link.write(CMD[key].format(ch=kw["ch"], val=kw["val"]))
            self.emit("load_level", kw["ch"], kw["new"], kw["val"])
        elif kind == "raw":
            cmd = kw["cmd"]
            if "?" in cmd:
                try:
                    self.emit("console", f"<- {self.link.query(cmd)}")
                except socket.timeout:
                    self.emit("console", "<- (no response / timeout)")
            else:
                self.link.write(cmd)


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class ChannelPanel(ttk.LabelFrame):
    def __init__(self, parent, ch, app):
        vmax, imax = CHANNELS[ch]
        super().__init__(parent, text=f" CH{ch}  ({vmax:g} V / {imax:g} A) ")
        self.ch, self.app, self.vmax, self.imax = ch, app, vmax, imax
        self.out_on = False
        self.v_set = self.i_set = self.v_meas = self.i_meas = None
        self.cc = False
        self.mode = "--"
        self.load_kind = None

        big = ("Courier", 22, "bold")
        self.v_lbl = ttk.Label(self, text="--.--- V", font=big, width=9, anchor="e")
        self.i_lbl = ttk.Label(self, text="-.---- A", font=big, width=9, anchor="e")
        self.p_lbl = ttk.Label(self, text="--.-- W", font=("Courier", 12), anchor="e")
        self.v_lbl.grid(row=0, column=0, columnspan=3, sticky="e", padx=8, pady=(6, 0))
        self.i_lbl.grid(row=1, column=0, columnspan=3, sticky="e", padx=8)
        self.mode_lbl = tk.Label(self, text="--", width=5, bg="#d9d9d9", fg="gray40",
                                 font=("Courier", 12, "bold"))
        self.mode_lbl.grid(row=2, column=0, sticky="w", padx=8, pady=(0, 6))
        self.p_lbl.grid(row=2, column=1, columnspan=2, sticky="e", padx=8, pady=(0, 6))

        self.v_var, self.i_var = tk.StringVar(), tk.StringVar()
        self.energy_lbl = ttk.Label(self, text="0.0000 Wh   0.0000 Ah", font=("Courier", 10))
        self.energy_lbl.grid(row=3, column=0, columnspan=3, sticky="e", padx=8, pady=(0, 4))
        self.wh = self.ah = 0.0
        self.last_t = self.last_p = self.last_i = None

        self.src_widgets = []
        for row, (txt, var, kind) in enumerate(
                (("Set V:", self.v_var, "v"), ("Limit A:", self.i_var, "i")), start=4):
            ttk.Label(self, text=txt).grid(row=row, column=0, sticky="w", padx=8)
            e = ttk.Entry(self, textvariable=var, width=9)
            e.grid(row=row, column=1, padx=4, pady=2)
            e.bind("<Return>", lambda _e, k=kind: self.apply(k))
            b = ttk.Button(self, text="Set", width=5, command=lambda k=kind: self.apply(k))
            b.grid(row=row, column=2, padx=(0, 8))
            self.src_widgets += [e, b]

        self.out_btn = tk.Button(self, text="OUTPUT OFF", width=14, relief="raised",
                                 command=self.toggle_output)
        self.out_btn.grid(row=6, column=0, columnspan=3, padx=8, pady=8)
        self.set_output_state(False)

        self.load_cb = None
        if ch in (1, 2):
            lrow = ttk.Frame(self)
            lrow.grid(row=7, column=0, columnspan=3, padx=8, pady=(0, 8), sticky="we")
            self.load_var = tk.StringVar(value="Source")
            self.load_cb = ttk.Combobox(lrow, textvariable=self.load_var, width=9,
                                        values=list(LOAD_MODES), state="readonly")
            self.load_cb.pack(side="left")
            self.load_cb.bind("<<ComboboxSelected>>", self.on_load_select)
            self.load_unit = ttk.Label(lrow, text="level")
            self.load_unit.pack(side="left", padx=(8, 2))
            self.load_level_var = tk.StringVar()
            self.load_entry = ttk.Entry(lrow, textvariable=self.load_level_var,
                                        width=7, state="disabled")
            self.load_entry.pack(side="left")
            self.load_entry.bind("<Return>", lambda _e: self.on_load_level())
            self.load_btn = ttk.Button(lrow, text="Set", width=4, state="disabled",
                                       command=self.on_load_level)
            self.load_btn.pack(side="left", padx=2)

    def apply(self, kind):
        vmax, imax = CHANNELS[self.ch]
        var, limit, name = ((self.v_var, vmax, "voltage") if kind == "v"
                            else (self.i_var, imax, "current"))
        try:
            val = float(var.get())
        except ValueError:
            self.app.set_status(f"CH{self.ch}: '{var.get()}' is not a number")
            return
        clamped = min(max(val, 0.0), limit)
        if clamped != val:
            self.app.set_status(f"CH{self.ch}: {name} clamped to {clamped:g}")
            var.set(f"{clamped:g}")
        self.app.send("set_v" if kind == "v" else "set_i", ch=self.ch, val=clamped)

    def toggle_output(self):
        self.app.send("out", ch=self.ch, on=not self.out_on)

    def set_output_state(self, on):
        self.out_on = on
        self.update_mode()
        if on:
            self.out_btn.config(text="OUTPUT ON", bg="#2e9e44", fg="white",
                                activebackground="#2e9e44")
        else:
            self.out_btn.config(text="OUTPUT OFF", bg="#d9d9d9", fg="black",
                                activebackground="#d9d9d9")

    def set_stale(self, stale):
        fg = "gray60" if stale else ""
        for lbl in (self.v_lbl, self.i_lbl, self.p_lbl):
            lbl.config(foreground=fg)
        if stale:
            self.v_meas = self.i_meas = None
            self.last_t = None
            self.mode = "--"
            self.mode_lbl.config(text="--", bg="#d9d9d9", fg="gray40")
            self.out_btn.config(
                text=f"{'ON' if self.out_on else 'OFF'} (stale)", state="disabled")
        else:
            self.out_btn.config(state="normal")
            self.set_output_state(self.out_on)

    def apply_track(self, track):
        vmax, imax = CHANNELS[self.ch]
        locked = self.ch in (1, 2) and track in (1, 2)
        role = f", {TRACK_NAMES[track]}" if locked else ""
        self.config(text=f" CH{self.ch}  ({vmax:g} V / {imax:g} A{role}) ")
        for w in self.src_widgets:      # CH1/CH2 are driven from the centre box in tracking
            w.config(state="disabled" if locked else "normal")
        if self.load_cb is not None:
            self.load_cb.config(state="disabled" if track in (1, 2) else "readonly")

    def on_load_select(self, _event=None):
        kind = LOAD_MODES[self.load_var.get()]
        if kind == self.load_kind:
            return
        if kind and self.app.track in (1, 2):
            self.app.set_status("Load mode is not available in series/parallel tracking")
        elif self.app.send("set_load", ch=self.ch, new=kind, prev=self.load_kind):
            return                       # selector updates when the supply answers
        self.set_load_state(self.load_kind)      # revert the selector

    def is_source(self):
        """True only when this channel is known to be in source (power) mode."""
        return self.load_kind is None

    def set_load_state(self, kind):
        self.load_kind = kind        # None = source, CV/CC/CR = load, "?" = unknown
        if self.load_cb is not None:
            self.load_var.set("Unknown" if kind == "?" else
                              next(n for n, k in LOAD_MODES.items() if k == kind))
            on = kind in LOAD_UNITS
            self.load_unit.config(text=f"level ({LOAD_UNITS[kind]})" if on else "level")
            st = "normal" if on else "disabled"
            self.load_entry.config(state=st)
            self.load_btn.config(state=st)
        self.update_mode()

    def on_load_level(self):
        kind = self.load_kind
        if kind not in LOAD_UNITS:
            return
        try:
            val = float(self.load_level_var.get())
        except ValueError:
            self.app.set_status(f"CH{self.ch}: load level is not a number")
            return
        vmax, imax = CHANNELS[self.ch]
        lo, hi = {"CV": (1.5, vmax), "CC": (0.0, imax), "CR": (1.0, 1000.0)}[kind]
        clamped = min(max(val, lo), hi)
        if clamped != val:
            self.app.set_status(f"CH{self.ch}: load level clamped to {clamped:g}")
            self.load_level_var.set(f"{clamped:g}")
        self.app.send("set_load_level", ch=self.ch, new=kind, val=clamped)

    def set_load_level(self, val):
        if self.load_cb is not None:
            self.load_level_var.set(f"{val:g}")

    def accumulate(self, v, i, t):
        """Trapezoidal Wh / Ah from measured samples; skips gaps over 10 s."""
        if self.out_on and self.last_t is not None and 0 < t - self.last_t <= 10.0:
            dt_h = (t - self.last_t) / 3600.0
            self.wh += 0.5 * (self.last_p + v * i) * dt_h
            self.ah += 0.5 * (self.last_i + i) * dt_h
        self.last_t, self.last_p, self.last_i = t, v * i, i
        self.energy_lbl.config(text=f"{self.wh:.4f} Wh   {self.ah:.4f} Ah")

    def reset_energy(self):
        self.wh = self.ah = 0.0
        self.last_t = None
        self.energy_lbl.config(text="0.0000 Wh   0.0000 Ah")

    def set_meas(self, v, i, t):
        self.v_lbl.config(text=f"{v:6.3f} V")
        self.i_lbl.config(text=f"{i:6.4f} A")
        self.p_lbl.config(text=f"{v * i:5.2f} W")
        self.v_meas, self.i_meas = v, i
        self.accumulate(v, i, t)
        self.update_mode()

    def set_setpoint(self, kind, val):
        (self.v_var if kind == "v" else self.i_var).set(f"{val:g}")
        if kind == "v":
            self.v_set = val
        else:
            self.i_set = val
        self.update_mode()

    def update_mode(self):
        """CV/CC is derived in software: the output is on and measured current
        has reached the current limit => CC, otherwise CV. Hysteresis keeps the
        indicator from flickering at the boundary."""
        if self.load_kind in LOAD_UNITS:
            self.mode = f"L-{self.load_kind}"
            self.mode_lbl.config(text=self.mode, bg="#d68910", fg="white")
            return
        if not self.out_on:
            self.mode, self.cc = "OFF", False
        elif self.i_set is None or self.i_meas is None:
            self.mode = "--"
        else:
            lim = self.i_set
            enter = lim - max(0.005, 0.02 * lim)
            leave = lim - max(0.010, 0.05 * lim)
            self.cc = self.i_meas >= (leave if self.cc else enter)
            self.mode = "CC" if self.cc else "CV"
        bg, fg = {"OFF": ("#d9d9d9", "black"), "CV": ("#2e9e44", "white"),
                  "CC": ("#c0392b", "white"), "--": ("#d9d9d9", "gray40")}[self.mode]
        self.mode_lbl.config(text=self.mode, bg=bg, fg=fg)


class LivePlot(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent)
        self.data = {ch: collections.deque(maxlen=HISTORY_MAX) for ch in CHANNELS}
        self.paused = tk.BooleanVar(value=False)
        self.win_var = tk.StringVar(value="1 min")

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=4)
        ttk.Label(bar, text="Window:").pack(side="left")
        ttk.Combobox(bar, textvariable=self.win_var, values=list(PLOT_WINDOWS),
                     width=7, state="readonly").pack(side="left", padx=4)
        self.show = {}
        for ch in CHANNELS:
            self.show[ch] = tk.BooleanVar(value=True)
            ttk.Checkbutton(bar, text=f"CH{ch}",
                            variable=self.show[ch]).pack(side="left", padx=4)
        ttk.Checkbutton(bar, text="Pause view", variable=self.paused).pack(side="left", padx=8)
        ttk.Button(bar, text="Clear", command=self.clear).pack(side="left")

        self.fig = None
        if not HAVE_MPL:
            ttk.Label(self, text="matplotlib not installed.\nRun: pip install matplotlib"
                      ).pack(pady=40)
            return
        self.fig = Figure(figsize=(8, 5), dpi=100, constrained_layout=True)
        self.ax_v = self.fig.add_subplot(211)
        self.ax_i = self.fig.add_subplot(212, sharex=self.ax_v)
        self.ax_v.set_ylabel("Voltage (V)")
        self.ax_i.set_ylabel("Current (A)")
        self.ax_i.set_xlabel("Time (s, 0 = now)")
        self.lines_v, self.lines_i = {}, {}
        for ch, col in CH_COLORS.items():
            self.lines_v[ch], = self.ax_v.plot([], [], color=col, label=f"CH{ch}")
            self.lines_i[ch], = self.ax_i.plot([], [], color=col, label=f"CH{ch}")
        self.ax_v.legend(loc="upper left", ncol=4, fontsize=8)
        for ax in (self.ax_v, self.ax_i):
            ax.grid(True, alpha=0.3)
        self.canvas = FigureCanvasTkAgg(self.fig, master=self)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.after(500, self.redraw)

    def add_point(self, ch, t, v, i):
        self.data[ch].append((t, v, i))

    def add_gap(self, t):
        """NaN sample so the line breaks across an outage."""
        for ch in CHANNELS:
            self.data[ch].append((t, math.nan, math.nan))

    def clear(self):
        for d in self.data.values():
            d.clear()

    def redraw(self):
        if self.fig is not None and not self.paused.get() and self.winfo_ismapped():
            now = time.time()
            win = PLOT_WINDOWS[self.win_var.get()]
            for ch in CHANNELS:
                pts = [p for p in self.data[ch] if p[0] >= now - win] if self.show[ch].get() else []
                xs = [p[0] - now for p in pts]
                self.lines_v[ch].set_data(xs, [p[1] for p in pts])
                self.lines_i[ch].set_data(xs, [p[2] for p in pts])
            self.ax_v.set_xlim(-win, 0)
            for ax in (self.ax_v, self.ax_i):
                ax.relim()
                ax.autoscale_view(scalex=False)
            self.canvas.draw_idle()
        self.after(500, self.redraw)


class CsvLogger:
    def __init__(self, path):
        self.f = open(path, "w", newline="")
        self.w = csv.writer(self.f)
        hdr = ["timestamp", "link", "track", "COMB_V", "COMB_I", "COMB_W", "COMB_Wh", "COMB_Ah"]
        for ch in CHANNELS:
            hdr += [f"CH{ch}_V", f"CH{ch}_I", f"CH{ch}_W", f"CH{ch}_mode",
                    f"CH{ch}_Vset", f"CH{ch}_Iset", f"CH{ch}_Wh", f"CH{ch}_Ah"]
        self.w.writerow(hdr)
        self.f.flush()
        self.rows = 0

    @staticmethod
    def _fmt(x, nd):
        return "" if x is None else f"{x:.{nd}f}"

    def write(self, link_up, track, comb, panels):
        row = [datetime.now().isoformat(timespec="milliseconds"),
               "up" if link_up else "down", track]
        row += comb.log_fields(link_up)
        for p in panels.values():
            if link_up and p.v_meas is not None:
                row += [self._fmt(p.v_meas, 4), self._fmt(p.i_meas, 5),
                        self._fmt(p.v_meas * p.i_meas, 4), p.mode,
                        self._fmt(p.v_set, 3), self._fmt(p.i_set, 3),
                        self._fmt(p.wh, 5), self._fmt(p.ah, 5)]
            else:
                row += [""] * 8
        self.w.writerow(row)
        self.f.flush()
        self.rows += 1

    def close(self):
        try:
            self.f.close()
        except OSError:
            pass


class CombinedPanel(ttk.LabelFrame):
    """CH1/CH2 mode selector plus the combined output of the pair."""

    def __init__(self, parent, app):
        super().__init__(parent, text=" CH1 / CH2 mode ")
        self.app = app
        self.active = False
        self._track = -1
        self.v = self.i = self.p = None
        self.wh = self.ah = 0.0
        self.last_t = self.last_p = self.last_i = None

        for txt, val in (("Independent", 0), ("Series", 1), ("Parallel", 2)):
            ttk.Radiobutton(self, text=txt, value=val, variable=app.track_var,
                            command=app.on_track_select).pack(anchor="w", padx=10, pady=1)
        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=8, pady=6)
        self.v_var, self.i_var = tk.StringVar(), tk.StringVar()
        self.ctl = []
        for txt, var, kind in (("Set V:", self.v_var, "v"), ("Limit A:", self.i_var, "i")):
            row = ttk.Frame(self)
            row.pack(fill="x", padx=8, pady=1)
            ttk.Label(row, text=txt, width=8).pack(side="left")
            e = ttk.Entry(row, textvariable=var, width=8, state="disabled")
            e.pack(side="left", padx=2)
            e.bind("<Return>", lambda _e, k=kind: self.apply(k))
            b = ttk.Button(row, text="Set", width=4, state="disabled",
                           command=lambda k=kind: self.apply(k))
            b.pack(side="left")
            self.ctl += [e, b]
        self.limit_lbl = ttk.Label(self, text="", foreground="gray40")
        self.limit_lbl.pack(padx=8)
        self.warn = ttk.Label(self, text="", foreground="#c0392b")
        self.warn.pack(padx=8)
        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=8, pady=6)
        ttk.Label(self, text="Combined output").pack()
        big = ("Courier", 22, "bold")
        self.v_lbl = ttk.Label(self, text="--.--- V", font=big, width=9, anchor="e")
        self.v_lbl.pack(padx=8)
        self.i_lbl = ttk.Label(self, text="-.---- A", font=big, width=9, anchor="e")
        self.i_lbl.pack(padx=8)
        self.p_lbl = ttk.Label(self, text="--.-- W", font=("Courier", 12), anchor="e")
        self.p_lbl.pack(padx=8, pady=(0, 6))
        self.energy_lbl = ttk.Label(self, text="--", font=("Courier", 10))
        self.energy_lbl.pack(padx=8)
        self.note = ttk.Label(self, text="series / parallel only", foreground="gray40")
        self.note.pack(padx=8, pady=(6, 8))

    def clear_readout(self):
        self.v = self.i = self.p = None
        self.v_lbl.config(text="--.--- V")
        self.i_lbl.config(text="-.---- A")
        self.p_lbl.config(text="--.-- W")

    def set_track(self, track):
        changed = track != self._track      # keep Wh/Ah across reconnects
        self._track = track
        self.active = track in (1, 2)
        vmax, imax = pair_limits(track)
        self.note.config(text={1: "V = CH1 + CH2    I = CH1",
                               2: "V = CH1    I = CH1 + CH2"}.get(track, "series / parallel only"))
        self.limit_lbl.config(text=f"limit {vmax:g} V / {imax:g} A" if self.active else "")
        for w in self.ctl:
            w.config(state="normal" if self.active else "disabled")
        self.clear_readout()
        if changed:
            self.reset_energy()
        if self.active:
            panels = getattr(self.app, "panels", None)
            if panels:
                self.sync_setpoints(panels[1], panels[2])
        else:
            self.v_var.set("")
            self.i_var.set("")
            self.warn.config(text="")

    def apply(self, kind):
        """Set the combined V or A: the quantity that adds across the pair is split
        evenly, the other is copied, so CH1 and CH2 always get equal setpoints."""
        track = self.app.track
        if track not in (1, 2):
            return
        vmax, imax = pair_limits(track)
        var, limit, name = ((self.v_var, vmax, "voltage") if kind == "v"
                            else (self.i_var, imax, "current"))
        try:
            val = float(var.get())
        except ValueError:
            self.app.set_status(f"Combined {name}: not a number")
            return
        clamped = min(max(val, 0.0), limit)
        if clamped != val:
            self.app.set_status(f"Combined {name} clamped to {clamped:g}")
            var.set(f"{clamped:g}")
        split = (kind == "v") == (track == 1)   # series: V adds; parallel: A adds
        per = clamped / 2 if split else clamped
        for ch in (1, 2):
            self.app.send("set_v" if kind == "v" else "set_i", ch=ch, val=per)

    def sync_setpoints(self, p1, p2):
        """Show the combined setpoints implied by the two channels' setpoints."""
        if not self.active or None in (p1.v_set, p1.i_set, p2.v_set, p2.i_set):
            return
        if self.app.track == 1:
            v, i = p1.v_set + p2.v_set, p1.i_set
        else:
            v, i = p1.v_set, p1.i_set + p2.i_set
        self.v_var.set(f"{v:g}")
        self.i_var.set(f"{i:g}")
        differ = abs(p1.v_set - p2.v_set) > 1e-3 or abs(p1.i_set - p2.i_set) > 1e-3
        self.warn.config(text="CH1/CH2 setpoints differ - press Set" if differ else "")

    def reset_energy(self):
        self.wh = self.ah = 0.0
        self.last_t = None
        self.energy_lbl.config(text="0.0000 Wh   0.0000 Ah" if self.active else "--")

    def set_stale(self, stale):
        fg = "gray60" if stale else ""
        for lbl in (self.v_lbl, self.i_lbl, self.p_lbl, self.energy_lbl):
            lbl.config(foreground=fg)
        if stale:
            self.clear_readout()
            self.last_t = None

    def update(self, p1, p2, t):
        """Called once per poll cycle, after both CH1 and CH2 have been read."""
        if not self.active or p1.v_meas is None or p2.v_meas is None:
            return
        if self.app.track == 1:                      # series: voltages add, same current
            v, i = p1.v_meas + p2.v_meas, p1.i_meas
        else:                                        # parallel: same voltage, currents add
            v, i = p1.v_meas, p1.i_meas + p2.i_meas
        pw = v * i
        self.v, self.i, self.p = v, i, pw
        self.v_lbl.config(text=f"{v:6.3f} V")
        self.i_lbl.config(text=f"{i:6.4f} A")
        self.p_lbl.config(text=f"{pw:5.2f} W")
        if p1.out_on and self.last_t is not None and 0 < t - self.last_t <= 10.0:
            dt_h = (t - self.last_t) / 3600.0
            self.wh += 0.5 * (self.last_p + pw) * dt_h
            self.ah += 0.5 * (self.last_i + i) * dt_h
        self.last_t, self.last_p, self.last_i = t, pw, i
        self.energy_lbl.config(text=f"{self.wh:.4f} Wh   {self.ah:.4f} Ah")

    def log_fields(self, link_up):
        if self.active and link_up and self.v is not None:
            return [f"{self.v:.4f}", f"{self.i:.5f}", f"{self.p:.4f}",
                    f"{self.wh:.5f}", f"{self.ah:.5f}"]
        return [""] * 5


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("GPP-4323 Control")
        self.events = queue.Queue()
        self.worker = None
        self.auto_evt = threading.Event()
        self.auto_evt.set()
        self.auto_var = tk.BooleanVar(value=True)
        self.logger = None
        self.log_path = ""
        self.link_ok = False
        self.track = -1                 # -1 = unknown until the user sets a mode
        self.track_var = tk.IntVar(value=-1)

        top = ttk.Frame(self)
        top.pack(fill="x", padx=8, pady=6)
        ttk.Label(top, text="Host:").pack(side="left")
        self.host_var = tk.StringVar(value=DEFAULT_HOST)
        ttk.Entry(top, textvariable=self.host_var, width=16).pack(side="left", padx=4)
        ttk.Label(top, text="Port:").pack(side="left")
        self.port_var = tk.StringVar(value=str(DEFAULT_PORT))
        ttk.Entry(top, textvariable=self.port_var, width=6).pack(side="left", padx=4)
        self.conn_btn = ttk.Button(top, text="Connect", command=self.toggle_connection)
        self.conn_btn.pack(side="left", padx=8)
        ttk.Checkbutton(top, text="Auto-reconnect", variable=self.auto_var,
                        command=self.set_auto).pack(side="left")
        self.link_lbl = ttk.Label(top, text="\u25cf Not connected", foreground="gray50")
        self.link_lbl.pack(side="right", padx=8)

        logbar = ttk.Frame(self)
        logbar.pack(fill="x", padx=8)
        self.log_btn = ttk.Button(logbar, text="Start logging...", command=self.toggle_logging)
        self.log_btn.pack(side="left")
        ttk.Label(logbar, text="every").pack(side="left", padx=(8, 2))
        self.log_int = tk.StringVar(value="1 s")
        ttk.Combobox(logbar, textvariable=self.log_int, values=list(LOG_INTERVALS),
                     width=6, state="readonly").pack(side="left")
        self.log_info = ttk.Label(logbar, text="Not logging")
        self.log_info.pack(side="left", padx=10)

        # Graph window: created once and hidden/shown, so data keeps buffering
        # while it is closed and the history is there when it is reopened.
        self.plot_win = tk.Toplevel(self)
        self.plot_win.title("GPP-4323 Graphs")
        self.plot_win.geometry("900x600")
        self.plot = LivePlot(self.plot_win)
        self.plot.pack(fill="both", expand=True)
        self.plot_win.protocol("WM_DELETE_WINDOW", self.plot_win.withdraw)
        self.plot_win.withdraw()

        grid = ttk.Frame(self)
        grid.pack(padx=8)
        self.panels = {}
        for ch, (r, c) in {1: (0, 0), 2: (0, 2), 3: (1, 0), 4: (1, 2)}.items():
            p = ChannelPanel(grid, ch, self)
            p.grid(row=r, column=c, padx=6, pady=6)
            self.panels[ch] = p
        self.comb = CombinedPanel(grid, self)
        self.comb.grid(row=0, column=1, padx=6, pady=6, sticky="ns")

        box = ttk.Frame(grid)               # centre cell between CH3 and CH4
        box.grid(row=1, column=1, padx=6, pady=6, sticky="n")
        flat_button(box, "ALL OUTPUTS OFF", lambda: self.send("all_off"), RED).pack(fill="x", pady=2)
        flat_button(box, "Graphs...", self.show_plot).pack(fill="x", pady=2)
        flat_button(box, "Reset Wh/Ah", self.reset_energy).pack(fill="x", pady=2)
        ttk.Separator(box, orient="horizontal").pack(fill="x", pady=6)
        ttk.Label(box, text="Preset").pack(anchor="w")
        self.preset_var = tk.StringVar()
        self.preset_cb = ttk.Combobox(box, textvariable=self.preset_var, width=24)
        self.preset_cb.pack(fill="x", pady=2)
        prow = ttk.Frame(box)
        prow.pack(fill="x")
        for txt, cmd in (("Load", self.load_preset), ("Save", self.save_preset),
                         ("Delete", self.delete_preset)):
            flat_button(prow, txt, cmd).pack(side="left", expand=True, fill="x", padx=1, pady=2)
        self.refresh_presets()

        con = ttk.LabelFrame(self, text=" Raw SCPI console ")
        con.pack(fill="both", expand=True, padx=8, pady=4)
        self.log = tk.Text(con, height=7, state="disabled", font=("Courier", 10))
        self.log.pack(fill="both", expand=True, padx=4, pady=4)
        row = ttk.Frame(con)
        row.pack(fill="x", padx=4, pady=(0, 4))
        self.raw_var = tk.StringVar()
        e = ttk.Entry(row, textvariable=self.raw_var)
        e.pack(side="left", fill="x", expand=True)
        e.bind("<Return>", lambda _e: self.send_raw())
        ttk.Button(row, text="Send", command=self.send_raw).pack(side="left", padx=4)

        self.status = tk.StringVar(value="Not connected")
        ttk.Label(self, textvariable=self.status, relief="sunken",
                  anchor="w").pack(fill="x", side="bottom")

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(50, self.pump)

    # ---- plumbing ----
    def set_status(self, text):
        self.status.set(text)

    def set_link(self, text, color):
        self.link_lbl.config(text=text, foreground=color)

    def on_track_select(self):
        n = self.track_var.get()
        if n == self.track:
            return
        if n in (1, 2) and self.not_sources():
            self.set_status(self.not_sources())
        elif not messagebox.askokcancel(
                "Change mode", "Changing the CH1/CH2 mode turns both outputs off first. Continue?"):
            pass
        elif self.send("set_track", n=n):
            return                       # radio updates when the supply is switched
        self.track_var.set(self.track)

    def not_sources(self):
        """Reason series/parallel is blocked, or "" if CH1 and CH2 are both known sources."""
        bad = [c for c in (1, 2) if not self.panels[c].is_source()]
        if not bad:
            return ""
        names = " and ".join(f"CH{c}" for c in bad)
        state = "mode unknown" if all(self.panels[c].load_kind == "?" for c in bad) else "in load mode"
        return (f"Series/parallel blocked: {names} {state} - "
                "set both CH1 and CH2 to Source first")

    def set_all_stale(self, stale):
        for p in self.panels.values():
            p.set_stale(stale)
        self.comb.set_stale(stale)

    def set_track_state(self, n):
        self.track = n
        self.track_var.set(n)
        for p in self.panels.values():
            p.apply_track(n)
        self.comb.set_track(n)

    def reset_energy(self):
        for p in self.panels.values():
            p.reset_energy()
        self.comb.reset_energy()

    # ---- presets (setpoints + tracking mode; never touch output state) ----
    def preset_name(self):
        return re.sub(r"[^A-Za-z0-9 _.-]", "_", self.preset_var.get()).strip()

    def refresh_presets(self):
        try:
            names = sorted(os.path.splitext(f)[0] for f in os.listdir(PRESET_DIR)
                           if f.endswith(".json"))
        except OSError:
            names = []
        self.preset_cb.config(values=names)

    def save_preset(self):
        name = self.preset_name()
        if not name:
            self.set_status("Type a preset name first")
            return
        chans = {}
        for ch, p in self.panels.items():
            if p.v_set is None or p.i_set is None:
                self.set_status("Setpoints not read from the supply yet - connect first")
                return
            chans[str(ch)] = {"v": p.v_set, "i": p.i_set}
        path = os.path.join(PRESET_DIR, name + ".json")
        if os.path.exists(path) and not messagebox.askyesno(
                "Overwrite preset", f"Preset {name} already exists. Overwrite?"):
            return
        data = {"version": 1, "track": self.track if self.track in (0, 1, 2) else None,
                "channels": chans}
        try:
            os.makedirs(PRESET_DIR, exist_ok=True)
            with open(path, "w") as f:
                json.dump(data, f, indent=2)
        except OSError as exc:
            self.set_status(f"Cannot save preset: {exc}")
            return
        self.preset_var.set(name)
        self.refresh_presets()
        self.set_status(f"Preset saved: {path}")

    def load_preset(self):
        name = self.preset_name()
        path = os.path.join(PRESET_DIR, name + ".json")
        try:
            with open(path) as f:
                data = json.load(f)
            chans = {int(k): (float(d["v"]), float(d["i"]))
                     for k, d in data["channels"].items()}
            track = data.get("track")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.set_status(f"Cannot read preset {name or '(none)'}: {exc}")
            return
        if not (self.worker and self.worker.link_up.is_set()):
            self.set_status("Link not up - preset not applied")
            return
        if track in (0, 1, 2) and track != self.track:
            if track != 0 and self.not_sources():
                self.set_status(self.not_sources())
                return
            if not messagebox.askokcancel(
                    "Change mode", f"This preset switches CH1/CH2 to {TRACK_NAMES[track]} "
                    "mode and turns both outputs off first. Continue?"):
                return
            self.send("set_track", n=track)
        for ch, (v, i) in sorted(chans.items()):
            if ch not in CHANNELS:
                continue
            vmax, imax = CHANNELS[ch]
            self.send("set_v", ch=ch, val=min(max(v, 0.0), vmax))
            self.send("set_i", ch=ch, val=min(max(i, 0.0), imax))
        self.set_status(f"Preset {name} applied (output states unchanged unless the mode changed)")

    def delete_preset(self):
        name = self.preset_name()
        path = os.path.join(PRESET_DIR, name + ".json")
        if not name or not os.path.exists(path):
            self.set_status("No such preset")
            return
        if not messagebox.askyesno("Delete preset", f"Delete preset {name}?"):
            return
        try:
            os.remove(path)
        except OSError as exc:
            self.set_status(f"Cannot delete preset: {exc}")
            return
        self.preset_var.set("")
        self.refresh_presets()
        self.set_status(f"Preset deleted: {name}")

    def show_plot(self):
        self.plot_win.deiconify()
        self.plot_win.lift()

    @staticmethod
    def unique_path(folder, stem):
        """Never overwrite: add _1, _2, ... if a log with this name exists."""
        path = os.path.join(folder, stem + ".csv")
        n = 1
        while os.path.exists(path):
            path = os.path.join(folder, f"{stem}_{n}.csv")
            n += 1
        return path

    def toggle_logging(self):
        if self.logger:
            self.stop_logging()
            return
        now = datetime.now()
        folder = os.path.join(LOG_ROOT, now.strftime("%Y%m%d"))
        try:
            os.makedirs(folder, exist_ok=True)
            path = self.unique_path(folder, now.strftime("gpp4323_%Y%m%d_%H%M%S"))
            self.logger = CsvLogger(path)
        except OSError as exc:
            self.set_status(f"Cannot start logging: {exc}")
            return
        self.log_path = path
        self.set_status(f"Logging to {path}")
        self.log_btn.config(text="Stop logging")
        self.log_tick()

    def log_tick(self):
        if not self.logger:
            return
        try:
            self.logger.write(self.link_ok, TRACK_NAMES.get(self.track, "unknown"), self.comb, self.panels)
        except OSError as exc:
            self.set_status(f"Log write failed, logging stopped: {exc}")
            self.stop_logging()
            return
        self.log_info.config(
            text=f"{os.path.basename(self.log_path)}: {self.logger.rows} rows")
        self.after(int(LOG_INTERVALS[self.log_int.get()] * 1000), self.log_tick)

    def stop_logging(self):
        if self.logger:
            self.logger.close()
            self.set_status(f"Log saved: {self.log_path} ({self.logger.rows} rows)")
            self.logger = None
        self.log_btn.config(text="Start logging...")
        self.log_info.config(text="Not logging")

    def set_auto(self):
        (self.auto_evt.set if self.auto_var.get() else self.auto_evt.clear)()

    def log_line(self, text):
        self.log.config(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def send(self, kind, **kw):
        if self.worker and self.worker.link_up.is_set():
            self.worker.submit(kind, **kw)
            return True
        self.set_status("Link not up - command not sent")
        return False

    def send_raw(self):
        cmd = self.raw_var.get().strip()
        if cmd:
            self.log_line(f"-> {cmd}")
            self.send("raw", cmd=cmd)
            self.raw_var.set("")

    def toggle_connection(self):
        if self.worker and self.worker.is_alive():
            self.worker.stop()
            return
        try:
            port = int(self.port_var.get())
        except ValueError:
            self.set_status("Invalid port")
            return
        self.set_status(f"Connecting to {self.host_var.get()}:{port} ...")
        self.conn_btn.config(text="Disconnect")
        self.worker = Worker(self.host_var.get().strip(), port, self.events,
                             self.auto_evt)
        self.worker.start()

    def pump(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "connected":
                    self.set_status(f"Connected: {ev[1]}")
                    self.link_ok = True
                    self.set_link("\u25cf Connected", "#2e9e44")
                    self.set_all_stale(False)
                elif kind == "latency":
                    slow = ev[1] > 500
                    self.set_link(
                        f"\u25cf Link {'slow' if slow else 'OK'} ({ev[1]:.0f} ms/query)",
                        "#d68910" if slow else "#2e9e44")
                elif kind == "link_lost":
                    self.set_status(ev[1])
                    self.link_ok = False
                    self.plot.add_gap(time.time())
                    self.set_link("\u25cf Link lost", "#c0392b")
                    self.set_all_stale(True)
                elif kind == "disconnected":
                    self.set_status(ev[1])
                    self.link_ok = False
                    self.plot.add_gap(time.time())
                    self.set_link("\u25cf Not connected", "gray50")
                    self.set_all_stale(True)
                    self.conn_btn.config(text="Connect")
                elif kind == "meas":
                    self.panels[ev[1]].set_meas(ev[2], ev[3], ev[4])
                    if ev[1] == 2:           # CH1 was read just before CH2
                        self.comb.update(self.panels[1], self.panels[2], ev[4])
                    self.plot.add_point(ev[1], ev[4], ev[2], ev[3])
                elif kind == "out":
                    self.panels[ev[1]].set_output_state(ev[2])
                elif kind == "setpoint":
                    self.panels[ev[1]].set_setpoint(ev[2], ev[3])
                    if ev[1] in (1, 2):
                        self.comb.sync_setpoints(self.panels[1], self.panels[2])
                elif kind == "track":
                    self.set_track_state(ev[1])
                elif kind == "load":
                    self.panels[ev[1]].set_load_state(ev[2])
                elif kind == "load_level":
                    self.panels[ev[1]].set_load_level(ev[3])
                elif kind == "note":
                    self.set_status(ev[1])
                elif kind == "console":
                    self.log_line(ev[1])
        except queue.Empty:
            pass
        self.after(50, self.pump)

    def on_close(self):
        self.stop_logging()
        if self.worker:
            self.worker.stop()      # does not change output state
        self.destroy()


if __name__ == "__main__":
    App().mainloop()