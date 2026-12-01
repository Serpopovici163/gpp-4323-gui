#!/usr/bin/env python3
"""
GW Instek GPP-4323 control panel -- Stage 2 (control, CV/CC, graphs, logging)

Standard library only, except the Graphs tab, which needs matplotlib
(pip install matplotlib). Runs on Windows and Linux.
Talks SCPI over a raw TCP socket (default 192.168.24.10:1026).

Safety behaviour:
  * Connecting never writes anything to the supply (read-only queries only).
  * Closing the window never changes output state.
  * Setpoints are clamped to each channel's rated range before sending.
  * Reconnecting only reads state back; commands queued during an outage are
    discarded so a stale click can never fire after the link returns.

All SCPI strings live in the CMD table below. If a command misbehaves on your
unit, fix it there (and use the raw console at the bottom to experiment).
"""

import collections
import csv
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
from tkinter import ttk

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
}

_NUM = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def to_float(text):
    m = _NUM.search(text or "")
    return float(m.group()) if m else None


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
        for row, (txt, var, kind) in enumerate(
                (("Set V:", self.v_var, "v"), ("Limit A:", self.i_var, "i")), start=3):
            ttk.Label(self, text=txt).grid(row=row, column=0, sticky="w", padx=8)
            e = ttk.Entry(self, textvariable=var, width=9)
            e.grid(row=row, column=1, padx=4, pady=2)
            e.bind("<Return>", lambda _e, k=kind: self.apply(k))
            ttk.Button(self, text="Set", width=5,
                       command=lambda k=kind: self.apply(k)).grid(row=row, column=2, padx=(0, 8))

        self.out_btn = tk.Button(self, text="OUTPUT OFF", width=14, relief="raised",
                                 command=self.toggle_output)
        self.out_btn.grid(row=5, column=0, columnspan=3, padx=8, pady=8)
        self.set_output_state(False)

    def apply(self, kind):
        var, limit, name = ((self.v_var, self.vmax, "voltage") if kind == "v"
                            else (self.i_var, self.imax, "current"))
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
            self.mode = "--"
            self.mode_lbl.config(text="--", bg="#d9d9d9", fg="gray40")
            self.out_btn.config(
                text=f"{'ON' if self.out_on else 'OFF'} (stale)", state="disabled")
        else:
            self.out_btn.config(state="normal")
            self.set_output_state(self.out_on)

    def set_meas(self, v, i):
        self.v_lbl.config(text=f"{v:6.3f} V")
        self.i_lbl.config(text=f"{i:6.4f} A")
        self.p_lbl.config(text=f"{v * i:5.2f} W")
        self.v_meas, self.i_meas = v, i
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
        hdr = ["timestamp", "link"]
        for ch in CHANNELS:
            hdr += [f"CH{ch}_V", f"CH{ch}_I", f"CH{ch}_W", f"CH{ch}_mode",
                    f"CH{ch}_Vset", f"CH{ch}_Iset"]
        self.w.writerow(hdr)
        self.f.flush()
        self.rows = 0

    @staticmethod
    def _fmt(x, nd):
        return "" if x is None else f"{x:.{nd}f}"

    def write(self, link_up, panels):
        row = [datetime.now().isoformat(timespec="milliseconds"), "up" if link_up else "down"]
        for p in panels.values():
            if link_up and p.v_meas is not None:
                row += [self._fmt(p.v_meas, 4), self._fmt(p.i_meas, 5),
                        self._fmt(p.v_meas * p.i_meas, 4), p.mode,
                        self._fmt(p.v_set, 3), self._fmt(p.i_set, 3)]
            else:
                row += [""] * 6
        self.w.writerow(row)
        self.f.flush()
        self.rows += 1

    def close(self):
        try:
            self.f.close()
        except OSError:
            pass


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
        self.link_lbl.pack(side="left", padx=12)
        tk.Button(top, text="ALL OUTPUTS OFF", bg="#c0392b", fg="white",
                  activebackground="#c0392b",
                  command=lambda: self.send("all_off")).pack(side="right")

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
        ttk.Button(logbar, text="Graphs...", command=self.show_plot).pack(side="right")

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
        for n, ch in enumerate(CHANNELS):
            p = ChannelPanel(grid, ch, self)
            p.grid(row=n // 2, column=n % 2, padx=6, pady=6)
            self.panels[ch] = p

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
            self.logger.write(self.link_ok, self.panels)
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
        else:
            self.set_status("Link not up - command not sent")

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
                    for p in self.panels.values():
                        p.set_stale(False)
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
                    for p in self.panels.values():
                        p.set_stale(True)
                elif kind == "disconnected":
                    self.set_status(ev[1])
                    self.link_ok = False
                    self.plot.add_gap(time.time())
                    self.set_link("\u25cf Not connected", "gray50")
                    for p in self.panels.values():
                        p.set_stale(True)
                    self.conn_btn.config(text="Connect")
                elif kind == "meas":
                    self.panels[ev[1]].set_meas(ev[2], ev[3])
                    self.plot.add_point(ev[1], ev[4], ev[2], ev[3])
                elif kind == "out":
                    self.panels[ev[1]].set_output_state(ev[2])
                elif kind == "setpoint":
                    self.panels[ev[1]].set_setpoint(ev[2], ev[3])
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