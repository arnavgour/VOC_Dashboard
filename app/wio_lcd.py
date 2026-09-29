"""Wio Terminal LCD protocol used by lcd_control.py.

The dashboard already owns USB serial, so these helpers only format commands.
They are written through SerialSource.write_line — never by opening a second port.

  DISPLAY_ON / DISPLAY_OFF   backlight
  TAKEOVER / RELEASE         Python owns the framebuffer until RELEASE
  PING                       keep TAKEOVER alive (board drops it if ping stops)
  CLEAR                      blank the screen
  TEXT:<row>:<text>          rows 0-8, ~26 characters
  MSG:<text>                 13-char Arduino-mode status line
"""

from typing import Callable, Optional

SendFn = Callable[[str], bool]

PING_INTERVAL_S = 3.0
TEXT_WIDTH = 26
MSG_WIDTH = 13
TEXT_ROWS = 9


def clip(text: str, width: int) -> str:
    return (text or "").replace("\n", " ").replace("\r", " ")[:width]


class WioLcd:
    def __init__(self, send: Optional[SendFn] = None):
        self.send_fn = send
        self._last_rows = {}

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
        ok = self.on()
        ok = self.takeover() and ok
        ok = self.clear() and ok
        ok = self.text(0, "CLASSIFY") and ok
        ok = self.text(2, "Listening") and ok
        return ok

    def disable(self) -> bool:
        self._last_rows = {}
        self.release()
        return self.off()

    def show_prediction(self, prediction: Optional[dict]) -> bool:
        if prediction and prediction.get("item"):
            item = clip(str(prediction["item"]), TEXT_WIDTH)
            conf = float(prediction.get("confidence") or 0)
            ranking = prediction.get("ranking") or []
            second = ""
            if len(ranking) > 1:
                other = ranking[1]
                second = clip(
                    f"{other.get('item', '')} {float(other.get('confidence') or 0):.0f}%",
                    TEXT_WIDTH,
                )
            return all(
                (
                    self.text(0, "CLASSIFY"),
                    self.text(2, item),
                    self.text(4, f"{conf:.0f}%"),
                    self.text(6, second),
                )
            )
        return all(
            (
                self.text(0, "CLASSIFY"),
                self.text(2, "Listening"),
                self.text(4, ""),
                self.text(6, ""),
            )
        )
