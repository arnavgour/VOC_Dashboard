"""Wio Terminal LCD protocol used by lcd_control.py.

The dashboard already owns USB serial, so these helpers only format commands.
They are written through SerialSource.write_line — never by opening a second port.

  DISPLAY_ON / DISPLAY_OFF   backlight
  TAKEOVER / RELEASE         Python owns the framebuffer until RELEASE
  PING                       keep TAKEOVER alive (board drops it if ping stops)
  CLEAR                      blank the screen
  TEXT:<row>:<text>          rows 0-8, ~26 characters
  MSG:<text>                 13-char Arduino-mode status line
  PRED:<conf>:<item>         prediction card (voc_sensor.ino); conf -1 = listening.
                             Sketches without PRED ignore it and show the TEXT rows.
"""

from typing import Callable, Optional, Tuple

SendFn = Callable[[str], bool]

PING_INTERVAL_S = 3.0
TEXT_WIDTH = 26
MSG_WIDTH = 13
TEXT_ROWS = 9
BAR_WIDTH = 20


def clip(text: str, width: int) -> str:
    return (text or "").replace("\n", " ").replace("\r", " ")[:width]


def confidence_level(conf: int) -> str:
    if conf >= 70:
        return "HIGH"
    if conf >= 40:
        return "MEDIUM"
    return "LOW"


class WioLcd:
    def __init__(self, send: Optional[SendFn] = None):
        self.send_fn = send
        self._last_rows = {}
        self._last_pred: Optional[Tuple[str, int]] = None

    def bind(self, send: Optional[SendFn]) -> None:
        self.send_fn = send

    def send(self, cmd: str) -> bool:
        if not self.send_fn:
            return False
        return bool(self.send_fn(str(cmd).rstrip("\r\n")))

    def on(self) -> bool:
        return self.send("DISPLAY_ON")

    def off(self) -> bool:
        return self.send("DISPLAY_OFF")

    def takeover(self) -> bool:
        return self.send("TAKEOVER")

    def release(self) -> bool:
        return self.send("RELEASE")

    def ping(self) -> bool:
        return self.send("PING")

    def clear(self) -> bool:
        self._last_rows = {}
        self._last_pred = None
        return self.send("CLEAR")

    def message(self, text: str) -> bool:
        return self.send("MSG:" + clip(text, MSG_WIDTH))

    def text(self, row: int, text: str) -> bool:
        row = int(row)
        if row < 0 or row >= TEXT_ROWS:
            return False
        clipped = clip(text, TEXT_WIDTH)
        if self._last_rows.get(row) == clipped:
            return True
        self._last_rows[row] = clipped
        return self.send(f"TEXT:{row}:{clipped}")

    def enable_classify(self) -> bool:
        """Take the screen for the Classify tab."""
        self._last_rows = {}
        self._last_pred = None
        ok = self.on()
        ok = self.takeover() and ok
        ok = self.clear() and ok
        return self.show_prediction(None) and ok

    def disable(self) -> bool:
        self._last_rows = {}
        self._last_pred = None
        self.release()
        return self.off()

    def show_prediction(self, prediction: Optional[dict]) -> bool:
        """Show only the top prediction and its confidence."""
        if prediction and prediction.get("item"):
            item = clip(str(prediction["item"]).replace(":", " ").strip(), TEXT_WIDTH)
            conf = max(0, min(100, int(round(float(prediction.get("confidence") or 0)))))
        else:
            item, conf = "", -1
        if self._last_pred == (item, conf):
            return True
        self._last_pred = (item, conf)

        ok = self.send(f"PRED:{conf}:{item}")
        if conf < 0:
            rows = {0: "CLASSIFY", 2: "Listening...", 4: "", 6: ""}
        else:
            bar = "#" * max(1, int(round(conf * BAR_WIDTH / 100)))
            rows = {
                0: "CLASSIFY",
                2: item.upper(),
                4: f"{bar}  {conf}%",
                6: f"Confidence: {confidence_level(conf)}",
            }
        for row, text in rows.items():
            ok = self.text(row, text) and ok
        return ok
