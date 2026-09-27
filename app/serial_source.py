"""Sources of sensor samples: the Wio Terminal over USB serial, or a simulator."""

import logging
import math
import random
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


def list_ports() -> List[Dict[str, object]]:
    """Serial ports, most plausible board first.

    macOS lists every paired Bluetooth device as a serial port. Those open
    successfully and then deliver nothing, which looks identical to a working
    connection, so rank the real USB devices above them.
    """
    ports = []
    for p in serial.tools.list_ports.comports():
        name = p.device.lower()
        if p.vid == SEEED_VID:
            rank = 0
        elif "usbmodem" in name or "usbserial" in name or "ttyacm" in name or "ttyusb" in name:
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

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            handle = None
            try:
                handle = serial.Serial(self.port, self.baud, timeout=1)
                self.on_status("connected", None)
                self._read_loop(handle)
            except (serial.SerialException, OSError) as exc:
                self.on_status("error", f"{self.port}: {exc}")
                self._stop.wait(3)
            finally:
                if handle and handle.is_open:
                    handle.close()
        self.on_status("stopped", None)

    def _read_loop(self, handle: serial.Serial) -> None:
        while not self._stop.is_set():
            raw = handle.readline()
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            self.on_raw(line)
            self._handle_line(line)

    def _handle_line(self, line: str) -> None:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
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
