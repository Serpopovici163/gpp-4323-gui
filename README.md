# GPP-4323 Control Panel

A cross-platform desktop GUI for the **GW Instek GPP-4323** four-channel programmable DC power supply, talking SCPI over the supply's LAN port. It runs on Windows and Linux, is a single Python file, and needs nothing beyond the standard library (plus optional `matplotlib` for live graphs).

It was written because the vendor software was hard to get running, and it is designed to be used comfortably over a flaky link such as a VPN: it detects dropped connections, shows stale data as stale, and reconnects on its own.

> **Unofficial.** This project is not affiliated with or endorsed by GW Instek. It can switch outputs on and change the supply's operating mode. Read [Safety notes](#safety-notes) and try it on something non-critical first.

<!-- Add a screenshot here, e.g. ![Main window](docs/screenshot.png) -->

## Features

- **Four channel panels** with live voltage, current and power, setpoint entry (clamped to each channel's rating), and a per-channel output toggle.
- **CV/CC indicator** per channel, derived in software from the measured current versus the current limit (with hysteresis).
- **Independent / series / parallel** CH1+CH2 operation. In series or parallel, CH1 and CH2 controls are greyed out and a centre box takes over:
  - combined **Set V** and **Limit A**, limited to the combined range (64 V / 3 A in series, 32 V / 6 A in parallel),
  - the quantity that adds across the pair is split evenly and the other is copied, so CH1 and CH2 always receive equal setpoints,
  - combined V / I / W and Wh / Ah readouts, alongside the individual channel values.
- **Load mode** (CV / CC / CR) on CH1 and CH2, with a level entry for each mode. Series/parallel is blocked unless both CH1 and CH2 are known to be in source mode, and load mode is blocked while tracking.
- **Wh / Ah accumulation** per channel and for the combined output, with a reset button.
- **Live graphs** in a separate window: voltage and current for all channels, selectable time window (30 s to 1 h), per-channel visibility, pause and clear. Data keeps buffering while the window is closed.
- **CSV logging** to `logs/YYYYMMDD/gpp4323_YYYYmmdd_HHMMSS.csv`, one new file per started log, at a selectable interval (0.5 s to 10 s).
- **Presets**: save and load setpoints plus the CH1/CH2 mode as JSON files.
- **Connection supervision**: heartbeat via the normal polling, drop detection, automatic reconnect with backoff, and a live link indicator showing per-query latency.
- **ALL OUTPUTS OFF** button and a **raw SCPI console** for anything the GUI doesn't cover.

## Requirements

- Python 3.8 or newer with `tkinter`
  - Windows and macOS installers include it. On Debian/Ubuntu: `sudo apt install python3-tk`
- Optional, for the Graphs window: `pip install matplotlib`
  - Without it, everything else works and the Graphs window shows an install hint.
- A GPP-4323 with its LAN interface enabled and reachable from your machine.

## Quick start

1. On the supply, set up its LAN interface (IP address, etc.) as described in the GPP user manual, and make sure your computer can reach it.
2. Run the script:

   ```
   python gpp4323_gui.py
   ```

3. Enter the supply's IP address, leave the port at `1026` (the supply's raw SCPI socket), and click **Connect**.

The default host in the entry box is just a placeholder from the author's lab. Change it in the window, or edit `DEFAULT_HOST` near the top of the script.

## Using it

### Channel panels

Each panel shows the measured voltage, current and power, with the **Set V** and **Limit A** entries below. Press Enter or **Set** to apply. Values outside the channel's rating are clamped and the status bar says so. The output button toggles that channel and shows the supply's reported state.

### CH1 / CH2 mode box

The radio buttons in the centre box switch between independent, series and parallel. Changing mode asks for confirmation and turns CH1 and CH2 off first. When in series or parallel, use the combined **Set V** / **Limit A** in the same box. If the two channels' setpoints ever differ (for example straight after a mode change), the box shows a warning until you press Set.

### Load mode (CH1 / CH2)

Each of those panels has a **Source / Load CV / Load CC / Load CR** selector. In a load mode, a level entry appears for the corresponding value (V, A or ohm). The channel's output is turned off before the mode changes. When connecting, the GUI queries the mode of both channels and prints the replies in the console.

### Graphs

**Graphs...** opens the plot window. The x-axis is seconds relative to now, and lines break across connection outages instead of drawing through them.

### Logging

Pick an interval and click **Start logging...**. Nothing is written until you do. Each start creates a new file inside a folder named for the day, next to the script. If the link drops, rows keep being written with `link=down` and blank values, so gaps are visible in the data.

CSV columns:

| Column | Meaning |
|---|---|
| `timestamp` | Local time, ISO 8601 with milliseconds |
| `link` | `up` or `down` |
| `track` | `independent`, `series`, `parallel` or `unknown` |
| `COMB_V`, `COMB_I`, `COMB_W`, `COMB_Wh`, `COMB_Ah` | Combined output (series/parallel only, otherwise blank) |
| `CHn_V`, `CHn_I`, `CHn_W` | Measured values for channel n |
| `CHn_mode` | `CV`, `CC`, `OFF`, `L-CV` / `L-CC` / `L-CR`, or `?` |
| `CHn_Vset`, `CHn_Iset` | Setpoints read back from the supply |
| `CHn_Wh`, `CHn_Ah` | Accumulated energy and charge |

Samples come from the most recent poll when the timer fires, so the four channels in one row can be a fraction of a second apart.

### Presets

Type a name in the preset box and click **Save** to store all four channels' setpoints and the current CH1/CH2 mode as `presets/<name>.json`. **Load** applies them. Loading a preset never turns an output on. If the preset needs a different CH1/CH2 mode, you are asked first, and CH1/CH2 outputs are turned off as part of the switch.

## Behaviour on an unreliable connection

- Every poll query doubles as a heartbeat. After 3 unanswered queries in a row the link is declared lost.
- The display greys out, output buttons are disabled, and a status line explains what happened.
- If **Auto-reconnect** is ticked (the default), it retries with a growing delay (2 s, 4 s, ... up to 15 s).
- Commands queued during an outage are discarded, so a stale click can never fire after the link returns.
- Reconnecting only reads state back. It never writes to the supply.
- A dropped link does not change the supply's outputs: they stay as they were. If you need outputs to drop when the connection is lost, that has to be handled on the supply side.

If reconnects keep failing for a while right after a drop and then succeed, the supply may still be holding the old socket.

## Safety notes

- Connecting writes nothing to the supply. Closing the window never changes output state.
- Setpoints are clamped to each channel's rating before they are sent.
- Mode changes (independent/series/parallel, source/load) turn the affected outputs off first.
- Series/parallel is blocked unless both CH1 and CH2 are known to be in source mode. If the mode is unknown after connecting, select **Source** on both channels first.
- The CV/CC badge and the Wh/Ah figures are computed in software from polled measurements. They are useful but are not instrument-grade readings.
- Verify settings before connecting a device under test, and use at your own risk.

## SCPI commands used

All command strings live in the `CMD` table near the top of the script, so adapting them is a one-line edit.

| Purpose | Command |
|---|---|
| Identify | `*IDN?` |
| Set / read voltage and current | `:SOURce<n>:VOLTage`, `:SOURce<n>:CURRent` (and `?` forms) |
| Measure | `:MEASure<n>:VOLTage?`, `:MEASure<n>:CURRent?` |
| Output on/off | `:OUTPut<n>:STATe`, `:OUTPut<n>:STATe?` |
| Independent / series / parallel | `TRACK0`, `TRACK1`, `TRACK2` |
| Load mode on/off | `:LOAD<n>:CV`, `:LOAD<n>:CC`, `:LOAD<n>:CR` with `ON` / `OFF` |
| Load CR level | `:LOAD<n>:RESistor` |
| Work mode query | `:MODE<n>?` |

Notes on what has and hasn't been confirmed:

- On the author's unit, `:MODE<n>?` replies `IND` in independent source mode and `CV` / `CC` / `CR` in the corresponding load modes. The replies for series and parallel are assumed to start with `SER` / `PAR` and have not been observed, so mode detection falls back to the GUI's own state if they don't match.
- The load **CV and CC levels** reuse `:SOURce<n>:VOLTage` / `:SOURce<n>:CURRent`. That is inferred from the manual rather than confirmed, so check it on your unit.
- If something misbehaves, the raw console at the bottom of the window is the quickest way to find the right command.

## Configuration

Constants at the top of `gpp4323_gui.py`:

| Constant | Purpose |
|---|---|
| `DEFAULT_HOST`, `DEFAULT_PORT` | Connection defaults |
| `CHANNELS` | Per-channel (max V, max A); edit for other GPP models |
| `POLL_PAUSE_S`, `SOCKET_TIMEOUT_S` | Polling pace and per-query timeout |
| `MAX_CONSEC_TIMEOUTS` | Unanswered queries before the link is declared lost |
| `RECONNECT_BASE_S`, `RECONNECT_MAX_S` | Reconnect backoff |
| `HISTORY_MAX` | Graph samples kept per channel |
| `LOG_ROOT`, `PRESET_DIR` | Where logs and presets are stored (next to the script by default) |

## Limitations

- Developed and used with a GPP-4323 over LAN only. Other GPP models share much of the command set but have different ratings and features, and are untested.
- No OVP/OCP controls, sequencing, or USB/serial transport.
- The CH1/CH2 mode is only read back at connect if the supply's reply is recognised. Changes made from the front panel while the GUI is running are not noticed.
- Update rate depends on your network: each poll cycle is a dozen or so request/response round trips.

## Contributing

Bug reports and pull requests are welcome, especially anything confirming or correcting the SCPI commands on other GPP units. Including the console output of `:MODE1?` / `:MODE2?` in each mode is very helpful.