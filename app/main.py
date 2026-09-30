"""FastAPI app: REST control plane + WebSocket sample stream + static dashboard."""

print("Starting VOC Dashboard…", flush=True)

import argparse
import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager
from typing import List, Optional, Set

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .classifier import SmellClassifier, available_models, normalize_model_type
from .collector import Collector, is_cloud_recording
from .config import settings
from .store import CloudStore
from .serial_source import SerialSource, SimulatedSource, list_ports, resolve_serial_port

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("voc")

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")

cloud = CloudStore(settings)
classifier = SmellClassifier(settings)
collector = Collector(settings, cloud)
collector.predict_fn = classifier.predict

_clients: Set[WebSocket] = set()
_loop: Optional[asyncio.AbstractEventLoop] = None
_outbox: Optional[asyncio.Queue] = None
_source = None
_generation = 0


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


def _stop_source() -> None:
    global _source
    if _source:
        if hasattr(_source, "write_line"):
            _source.write_line("RELEASE")
            _source.write_line("DISPLAY_OFF")
        _source.stop()
        _source.join(timeout=3)
        _source = None
    collector.bind_device_write(None)


def _guarded(generation: int):
    """Callbacks that go quiet once their source has been superseded.

    A stopping thread emits a final "stopped" status, which would otherwise
    land after the replacement source has already reported its own state.
    """

    def wrap(fn):
        def inner(*args):
            if generation == _generation:
                fn(*args)

        return inner

    return wrap


def _start_source(mode: str, port: Optional[str] = None) -> None:
    """Swap the live sample source. Safe to call while the server is running."""
    global _source, _generation
    _generation += 1
    _stop_source()

    # Never let a session straddle two sources; the data would be meaningless.
    collector.stop_session()
    collector.reset_stream()
    collector.source_mode = mode

    guard = _guarded(_generation)
    on_sample = guard(collector.on_sample)
    on_raw = guard(collector.on_raw)
    on_status = guard(collector.on_status)

    if mode == "simulate":
        def _current_label() -> str:
            session = collector.session
            return session.item if session else collector.item

        _source = SimulatedSource(
            settings.field_names,
            on_sample,
            on_raw,
            on_status,
            label_fn=_current_label,
        )
    else:
        if port:
            settings.serial_port = port
        settings.serial_port = resolve_serial_port(settings.serial_port)
        if not settings.serial_port:
            on_status("error", "no serial port selected")
            return
        _source = SerialSource(
            settings.serial_port,
            settings.serial_baud,
            settings.field_names,
            on_sample,
            on_raw,
            on_status,
        )
    collector.bind_device_write(getattr(_source, "write_line", None))
    _source.start()
    if collector.lcd_enabled:
        collector._sync_lcd()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loop, _outbox, _source
    _loop = asyncio.get_running_loop()
    _outbox = asyncio.Queue(maxsize=2000)
    collector.broadcast = _broadcast_from_thread

    def _on_session_end(session) -> None:
        _broadcast_from_thread(
            {
                "type": "session",
                "session": None,
                "recording": False,
                "pending": None,
                "saved": session.as_dict(),
            }
        )
        if session.samples > 0:
            # Keep the scope last chosen on the Classify tab (version + breath mode).
            classifier.train_async(
                lambda status: _broadcast_from_thread({"type": "model", "model": status}),
                version=classifier.trained_version,
            )

    collector.on_session_end = _on_session_end

    os.makedirs(settings.data_dir, exist_ok=True)
    cloud.start()
    if not cloud.enabled:
        log.warning("Supabase is not configured; data will only be saved to CSV")
    def _train_if_no_saved_model() -> None:
        classifier.wait_loaded()
        if not classifier.ready:
            classifier.train_async(lambda status: _broadcast_from_thread({"type": "model", "model": status}))

    threading.Thread(target=_train_if_no_saved_model, name="voc-startup-train", daemon=True).start()

    fanout = asyncio.create_task(_fanout())
    _start_source("simulate" if os.getenv("VOC_SIMULATE") == "1" else "serial")

    yield

    fanout.cancel()
    _stop_source()
    collector.stop_session()
    cloud.stop()


app = FastAPI(title="VOC Dashboard", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class LabelBody(BaseModel):
    item: str
    notes: Optional[str] = None


class RecordBody(BaseModel):
    item: Optional[str] = None
    notes: Optional[str] = None
    duration_s: Optional[float] = None
    version: Optional[str] = None


class SaveBody(BaseModel):
    item: Optional[str] = None
    notes: Optional[str] = None
    version: Optional[str] = None


class TrainBody(BaseModel):
    version: Optional[str] = None
    human_dataset: bool = False
    model_type: Optional[str] = None  # "auto" | "random_forest" | "lda"; None keeps the last choice


class SourceBody(BaseModel):
    mode: str  # "simulate" | "serial"
    port: Optional[str] = None


class DeleteRecordingBody(BaseModel):
    filename: str


class DeleteItemBody(BaseModel):
    name: str


class LcdBody(BaseModel):
    enabled: bool


@app.get("/api/status")
def get_status():
    payload = collector.status()
    payload["model"] = classifier.status()
    return payload


@app.get("/api/ports")
def get_ports() -> List[dict]:
    return list_ports()


@app.post("/api/source")
def post_source(body: SourceBody):
    if body.mode not in ("simulate", "serial"):
        raise HTTPException(status_code=400, detail="mode must be 'simulate' or 'serial'")
    _start_source(body.mode, body.port)
    log.info("source switched to %s%s", body.mode, f" ({body.port})" if body.port else "")
    return collector.status()


@app.post("/api/label")
def post_label(body: LabelBody):
    collector.set_label(body.item, body.notes)
    return collector.status()


@app.post("/api/lcd")
def post_lcd(body: LcdBody):
    result = collector.set_lcd(body.enabled)
    if body.enabled:
        collector.push_lcd_prediction(classifier.last_prediction)
    return result


@app.post("/api/record/start")
def post_record_start(body: RecordBody):
    try:
        session = collector.start_session(body.item, body.notes, body.duration_s, body.version)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    log.info("recording '%s' session %s", session.item, session.session_id)
    _broadcast_from_thread({"type": "session", "session": session.as_dict(), "recording": True, "pending": None})
    return session.as_dict()


@app.post("/api/record/stop")
def post_record_stop():
    session = collector.finish_recording()
    return session.as_dict() if session else {"stopped": False}


@app.post("/api/record/save")
def post_record_save(body: SaveBody = SaveBody()):
    try:
        session = collector.commit_pending(body.item, body.notes, body.version)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    if session is None:
        raise HTTPException(status_code=400, detail="no recording to save")
    return session.as_dict()


@app.post("/api/record/reject")
def post_record_reject():
    session = collector.reject_pending()
    return session.as_dict() if session else {"rejected": False}


@app.get("/api/recordings")
def get_recordings(version: Optional[str] = None, unversioned: bool = False):
    return collector.dataset_summary(version, unversioned)


@app.get("/api/items/{name}/download")
def download_item(name: str):
    try:
        preview = collector.preview_item(name, limit=20_000)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="item not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(preview.get("columns") or [])
    writer.writerows(preview.get("rows") or [])
    filename = f"{name}.csv"
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/items/{name}")
def get_item_preview(name: str, limit: int = 200):
    try:
        return collector.preview_item(name, limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="item not found")
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.get("/api/recordings/{filename}")
def get_recording_preview(filename: str, limit: int = 200):
    try:
        return collector.preview_recording(filename, limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="recording not found")
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


def _delete_recording(filename: str) -> dict:
    try:
        result = collector.delete_recording(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="recording not found")
    classifier.train_async(
        lambda status: _broadcast_from_thread({"type": "model", "model": status}),
        version=classifier.trained_version,
    )
    return result


def _delete_item(name: str) -> dict:
    try:
        result = collector.delete_item(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="item not found")
    classifier.train_async(
        lambda status: _broadcast_from_thread({"type": "model", "model": status}),
        version=classifier.trained_version,
    )
    return result


@app.post("/api/delete/recording")
def post_delete_recording(body: DeleteRecordingBody):
    return _delete_recording(body.filename)


@app.post("/api/delete/item")
def post_delete_item(body: DeleteItemBody):
    return _delete_item(body.name)


@app.delete("/api/recordings/{filename}")
def delete_recording(filename: str):
    return _delete_recording(filename)


@app.delete("/api/items")
def delete_item(name: str):
    return _delete_item(name)


@app.get("/api/recordings/{filename}/download")
def download_recording(filename: str):
    if is_cloud_recording(filename):
        try:
            preview = collector.preview_recording(filename, limit=20_000)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="recording not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        import csv
        import io

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(preview.get("columns") or [])
        writer.writerows(preview.get("rows") or [])
        return Response(
            buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    try:
        path = collector.recording_path(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="recording not found")
    return FileResponse(path, filename=filename, media_type="text/csv")


@app.get("/api/model")
def get_model():
    return classifier.status()


@app.post("/api/model/train")
def post_model_train(body: TrainBody = TrainBody()):
    if body.model_type is not None and normalize_model_type(body.model_type) is None:
        raise HTTPException(
            status_code=400,
            detail=f"model_type must be one of: {', '.join(m['id'] for m in available_models())}",
        )
    # Train in the background so a slow machine never leaves the request (and the
    # Retrain button) hanging; the result arrives over the WebSocket as a "model" message.
    classifier.train_async(
        lambda status: _broadcast_from_thread({"type": "model", "model": status}),
        version=body.version,
        human_dataset=body.human_dataset,
        model_type=body.model_type,
    )
    status = {**classifier.status(), "training": True}
    _broadcast_from_thread({"type": "model", "model": status})
    return status


@app.get("/api/model/versions")
def get_model_versions():
    return {"versions": classifier.list_versions()}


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
    return FileResponse(
        os.path.join(WEB_DIR, "index.html"),
        headers={"Cache-Control": "no-cache"},
    )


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

    url = f"http://{args.host}:{args.http_port}"
    print(f"\nDashboard is running. Open this in your browser:\n  {url}\n", flush=True)
    uvicorn.run(app, host=args.host, port=args.http_port, log_level="info")


if __name__ == "__main__":
    cli()
