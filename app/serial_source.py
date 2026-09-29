"""Sources of sensor samples: the Wio Terminal over USB serial, or a simulator."""

import logging
import math
import queue
import random
import sys
import threading
import time
from typing import Callable, Dict, List, Optional

import serial
import serial.tools.list_ports

log = logging.getLogger(__name__)

SampleCallback = Callable[[Dict[str, float]], None]
StatusCallback = Callable[[str, Optional[str]], None]
RawCallback = Callable[[str], None]


SEEED_VID = 0x2886  # Seeed Studio, i.e. the Wio Terminal
WIO_SETTLE_S = 2.0  # USB CDC open resets the Wio; display.py waits this long too
ACK_LINES = {"OK", "ACK", "READY", "PONG"}


def _scan_ports() -> List[Dict[str, object]]:
    ports = []
    for p in serial.tools.list_ports.comports():
        name = (p.device or "").lower()
        desc = (p.description or "").lower()
        if p.vid == SEEED_VID:
            rank = 0
        elif any(token in name for token in ("usbmodem", "usbserial", "ttyacm", "ttyusb")):
            rank = 1
        elif name.startswith("com") and "bluetooth" not in desc and "bth" not in desc:
            rank = 1
        else:
            rank = 2
        ports.append(
            {
                "device": p.device,
                "description": p.description or "",
                "hwid": p.hwid or "",
                "likely": rank < 2,
                "_rank": rank,
            }
        )
    ports.sort(key=lambda p: (p["_rank"], p["device"]))
    for p in ports:
        del p["_rank"]
    return ports


def list_ports(timeout_s: float = 4.0) -> List[Dict[str, object]]:
    """Serial ports, most plausible board first.

    comports() can block for a long time on Windows when Bluetooth devices are
    enumerated, so the scan runs with a timeout.
    """
    holder: List[List[Dict[str, object]]] = []

    def run() -> None:
        try:
            holder.append(_scan_ports())
        except Exception as exc:
            log.warning("serial port scan failed: %s", exc)
            holder.append([])

    thread = threading.Thread(target=run, name="list-ports", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive():
        log.warning("serial port scan timed out after %ss", timeout_s)
        return []
    return holder[0] if holder else []


def resolve_serial_port(preferred: str = "") -> str:
    """COM6 from a Windows .env is not a real device on macOS/Linux."""
    preferred = (preferred or "").strip()
    ports = list_ports()
    devices = {p["device"] for p in ports}
    if preferred in devices:
        return preferred
    windows_com = preferred.upper().startswith("COM") and preferred[3:].isdigit()
    if windows_com and sys.platform != "win32":
        log.warning("SERIAL_PORT=%s is a Windows name; picking a USB serial device instead", preferred)
        preferred = ""
    if preferred:
        return preferred
    for p in ports:
        if p.get("likely"):
            return str(p["device"])
    return preferred


def _looks_like_header(parts: List[str]) -> bool:
    for part in parts:
        try:
            float(part)
        except ValueError:
            return True
    return False


class SerialSource(threading.Thread):
    """Reads newline-delimited CSV from the Wio Terminal.

    A header line (any row containing a non-numeric token) redefines the column
    names, so the sketch may print it once at boot or before every burst.
    """

    def __init__(
        self,
        port: str,
        baud: int,
        default_columns: List[str],
        on_sample: SampleCallback,
        on_raw: RawCallback,
        on_status: StatusCallback,
    ):
        super().__init__(name="serial-source", daemon=True)
        self.port = port
        self.baud = baud
        self.columns = list(default_columns)
        self.on_sample = on_sample
        self.on_raw = on_raw
        self.on_status = on_status
        self._stop = threading.Event()
        self._out: "queue.Queue[str]" = queue.Queue(maxsize=64)
        self._ack_count = 0
        self._sample_count = 0

    def stop(self) -> None:
        self._stop.set()

    def write_line(self, line: str) -> bool:
        """Queue a Wio LCD command. Flushed on the read thread."""
        if self._stop.is_set():
            return False
        try:
            self._out.put_nowait(str(line).rstrip("\r\n"))
            return True
        except queue.Full:
            return False

    def run(self) -> None:
        while not self._stop.is_set():
            handle = None
            try:
                handle = serial.Serial(
                    self.port,
                    self.baud,
                    timeout=0.2,
                    write_timeout=1,
                )
                # Opening USB serial resets the Wio. Commands sent during boot
                # are dropped. lcd_control.py waits 2s first.
                if self._stop.wait(WIO_SETTLE_S):
                    break
                try:
                    handle.reset_input_buffer()
                    handle.reset_output_buffer()
                except (serial.SerialException, OSError):
                    pass
                self._ack_count = 0
                self._sample_count = 0
                self.on_status("connected", None)
                self._read_loop(handle)
            except (serial.SerialException, OSError) as exc:
                self.on_status("error", f"{self.port}: {exc}")
                self._stop.wait(3)
            finally:
                if handle and handle.is_open:
                    try:
                        self._flush_writes(handle)
                        handle.write(b"RELEASE\nDISPLAY_OFF\n")
                        handle.flush()
                    except (serial.SerialException, OSError):
                        pass
                    handle.close()
        self.on_status("stopped", None)

    def _flush_writes(self, handle: serial.Serial) -> None:
        while True:
            try:
                line = self._out.get_nowait()
            except queue.Empty:
                return
            try:
                handle.write((line + "\n").encode("utf-8"))
                handle.flush()
            except (serial.SerialException, OSError) as exc:
                log.warning("serial write failed: %s", exc)
                return

    def _read_loop(self, handle: serial.Serial) -> None:
        while True:
            self._flush_writes(handle)
            if self._stop.is_set():
                break
            raw = handle.readline()
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            self.on_raw(line)
            self._handle_line(line)

    def _handle_line(self, line: str) -> None:
        token = line.strip()
        if token.upper() in ACK_LINES:
            self._ack_count += 1
            if self._ack_count >= 2 and self._sample_count == 0:
                self.on_status(
                    "connected",
                    "Wio replies OK but is not sending sensor CSV. Flash "
                    "wio_terminal/voc_sensor.ino (LCD + VOC in one sketch), "
                    "then close Serial Monitor / display.py and reconnect USB.",
                )
            return
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            return
        if parts[0] in ("LCD", "PRED", "DISPLAY_ON", "DISPLAY_OFF", "TAKEOVER", "RELEASE", "PING", "CLEAR"):
            return
        if parts[0].startswith("TEXT") or parts[0].startswith("MSG"):
            return
        if _looks_like_header(parts):
            self.columns = parts
            return
        if len(parts) != len(self.columns):
            return
        try:
            values = [float(p) for p in parts]
        except ValueError:
            return
        self._sample_count += 1
        if self._sample_count == 1:
            self.on_status("connected", None)
        self.on_sample(dict(zip(self.columns, values)))


class SimulatedSource(threading.Thread):
    """Plausible fake readings so the dashboard can run without hardware."""

    def __init__(
        self,
        columns: List[str],
        on_sample: SampleCallback,
        on_raw: RawCallback,
        on_status: StatusCallback,
        rate_hz: float = 2.0,
        label_fn: Optional[Callable[[], str]] = None,
    ):
        super().__init__(name="sim-source", daemon=True)
        self.columns = list(columns)
        self.on_sample = on_sample
        self.on_raw = on_raw
        self.on_status = on_status
        self.label_fn = label_fn
        self.period = 1.0 / rate_hz
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def write_line(self, line: str) -> bool:
        return False

    def run(self) -> None:
        self.on_status("simulated", None)
        baselines = {
            "temp": 30.2, "humd": 41.0, "pres": 101.75, "co2": 11267.0,
            "voc1": 32881.0, "voc2": 2.49, "no2": 2.05, "eth": 2.71, "co": 2.76,
        }
        t = 0.0
        while not self._stop.is_set():
            # Shift the gas signature when a label is staged so simulated
            # classes are actually separable (otherwise RF just memorizes noise).
            label = self.label_fn() if self.label_fn else ""
            seed = sum(ord(ch) for ch in label) if label else 0
            sample = {}
            for i, name in enumerate(self.columns):
                base = baselines.get(name, 1.0)
                shift = ((seed * (i + 3)) % 17 - 8) / 80.0 * base if label else 0.0
                drift = math.sin(t / 7.0 + i) * base * 0.02
                noise = random.uniform(-base * 0.01, base * 0.01)
                sample[name] = round(base + shift + drift + noise, 2)
            self.on_raw(",".join(f"{sample[c]}" for c in self.columns))
            self.on_sample(sample)
            t += self.period
            self._stop.wait(self.period)
        self.on_status("stopped", None)
