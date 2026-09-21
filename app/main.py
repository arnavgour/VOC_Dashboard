"""FastAPI app: REST control plane + WebSocket sample stream + static dashboard."""

import argparse
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import List, Optional, Set

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .collector import Collector
from .config import settings
from .influx import InfluxWriter
from .serial_source import SerialSource, SimulatedSource, list_ports

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("voc")

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")

influx = InfluxWriter(settings)
collector = Collector(settings, influx)

_clients: Set[WebSocket] = set()
_loop: Optional[asyncio.AbstractEventLoop] = None
_outbox: Optional[asyncio.Queue] = None
_source = None


def _broadcast_from_thread(message: dict) -> None:
    """Hand a message from the serial thread to the asyncio side."""
    if _loop and _outbox:
        try:
            _loop.call_soon_threadsafe(_outbox.put_nowait, message)
        except RuntimeError:
            pass


async def _fanout() -> None:
    assert _outbox is not None
    while True:
        message = await _outbox.get()
        for client in list(_clients):
            try:
                await client.send_json(message)
            except Exception:
                _clients.discard(client)


def _make_source():
    if os.getenv("VOC_SIMULATE") == "1":
        return SimulatedSource(
            settings.field_names, collector.on_sample, collector.on_raw, collector.on_status
        )
    if not settings.serial_port:
        collector.on_status("error", "SERIAL_PORT is not set (or start with --simulate)")
        return None
    return SerialSource(
        settings.serial_port,
        settings.serial_baud,
        settings.field_names,
        collector.on_sample,
        collector.on_raw,
        collector.on_status,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loop, _outbox, _source
    _loop = asyncio.get_running_loop()
    _outbox = asyncio.Queue(maxsize=2000)
    collector.broadcast = _broadcast_from_thread

    os.makedirs(settings.data_dir, exist_ok=True)
    influx.start()
    if not influx.enabled:
        log.warning("InfluxDB is not configured; data will only be saved to CSV")

    fanout = asyncio.create_task(_fanout())
    _source = _make_source()
    if _source:
        _source.start()

    yield

    fanout.cancel()
    if _source:
        _source.stop()
    collector.stop_session()
    influx.stop()


app = FastAPI(title="VOC Dashboard", lifespan=lifespan)


class LabelBody(BaseModel):
    item: str
    notes: Optional[str] = None


class RecordBody(BaseModel):
    item: Optional[str] = None
    notes: Optional[str] = None
    duration_s: Optional[float] = None


@app.get("/api/status")
def get_status():
    return collector.status()


@app.get("/api/ports")
def get_ports() -> List[dict]:
    return list_ports()


@app.post("/api/label")
def post_label(body: LabelBody):
    collector.set_label(body.item, body.notes)
    return collector.status()


@app.post("/api/record/start")
def post_record_start(body: RecordBody):
    try:
        session = collector.start_session(body.item, body.notes, body.duration_s)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    log.info("recording '%s' -> %s", session.item, session.csv_path)
    _broadcast_from_thread({"type": "session", "session": session.as_dict(), "recording": True})
    return session.as_dict()


@app.post("/api/record/stop")
def post_record_stop():
    session = collector.stop_session()
    _broadcast_from_thread({"type": "session", "session": None, "recording": False})
    return session.as_dict() if session else {"stopped": False}


@app.get("/api/recordings")
def get_recordings():
    return collector.list_recordings()


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    _clients.add(ws)
    try:
        await ws.send_json({"type": "status_full", "status": collector.status()})
        while True:
            await ws.receive_text()  # keepalive; the client never sends commands
    except WebSocketDisconnect:
        pass
    finally:
        _clients.discard(ws)


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


def cli() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="VOC Dashboard")
    parser.add_argument("-p", "--port", dest="serial_port", help="serial port (overrides .env)")
    parser.add_argument("-b", "--baud", dest="baud", type=int, help="baud rate")
    parser.add_argument("--simulate", action="store_true", help="generate fake data, no hardware")
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--http-port", type=int, default=settings.port)
    parser.add_argument("--list-ports", action="store_true", help="print serial ports and exit")
    args = parser.parse_args()

    if args.list_ports:
        for port in list_ports():
            print("  {device} : {description} [{hwid}]".format(**port))
        return

    if args.serial_port:
        settings.serial_port = args.serial_port
    if args.baud:
        settings.serial_baud = args.baud
    if args.simulate:
        os.environ["VOC_SIMULATE"] = "1"

    print(f"\nDashboard: http://{args.host}:{args.http_port}")
    uvicorn.run(app, host=args.host, port=args.http_port, log_level="info")


if __name__ == "__main__":
    cli()
