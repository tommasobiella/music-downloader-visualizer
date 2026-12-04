import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from logging.handlers import RotatingFileHandler

# Ensure pythonw.exe (windowless launch on Windows) never crashes on None stdout/stderr
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")
WEBVIEW_DATA_DIR = os.path.join(BASE_DIR, ".webview_data")
os.makedirs(LOGS_DIR, exist_ok=True)
os.makedirs(WEBVIEW_DATA_DIR, exist_ok=True)

DEFAULT_VISUAL_SETTINGS = {
    "brightness": 1.0,
    "pushForce": 0.0,
    "turbulence": 1.0,
    "splashScale": 1.0,
    "persistence": 1.0,
    "saturation": 1.0,
    "stereoSpread": 1.0,
    "hardPan": True,
    "showLegend": False,
    "gain": 1.2,
}


def _load_settings():
    data = dict(DEFAULT_VISUAL_SETTINGS)
    if os.path.isfile(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                for k in DEFAULT_VISUAL_SETTINGS:
                    if k in saved:
                        data[k] = saved[k]
        except Exception as e:
            logger.warning(f"Impossibile leggere settings.json: {e}")
    return data


def _save_settings(payload: dict):
    merged = _load_settings()
    for k, default_val in DEFAULT_VISUAL_SETTINGS.items():
        if k in payload:
            val = payload[k]
            merged[k] = bool(val) if isinstance(default_val, bool) else float(val)
    tmp_path = SETTINGS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2)
    os.replace(tmp_path, SETTINGS_FILE)
    return merged

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        RotatingFileHandler(os.path.join(LOGS_DIR, "app.log"), maxBytes=2_000_000, backupCount=2, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("aether.server")

from backend.audio_engine import UnifiedAudioEngine
from backend.downloader_engine import DOWNLOAD_DIR, DownloadManager
from backend.stem_engine import STEMS_LIBRARY_DIR, StemLibraryManager

app = FastAPI(title="Music Downloader / Visualizer", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

downloader = DownloadManager()
stems = StemLibraryManager()
audio = UnifiedAudioEngine()
audio.gain_multiplier = float(_load_settings().get("gain", 1.2))
_webview_window = None
_is_fullscreen = False

TEMP_UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "aether_uploads")
os.makedirs(TEMP_UPLOAD_DIR, exist_ok=True)


def _open_in_os(path):
    os.makedirs(path, exist_ok=True)
    norm = os.path.normpath(path)
    if sys.platform == "win32":
        subprocess.Popen(["explorer.exe", norm])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", norm])
    else:
        subprocess.Popen(["xdg-open", norm])


class VisualSettingsPayload(BaseModel):
    brightness: float | None = None
    pushForce: float | None = None
    turbulence: float | None = None
    splashScale: float | None = None
    persistence: float | None = None
    saturation: float | None = None
    stereoSpread: float | None = None
    hardPan: bool | None = None
    showLegend: bool | None = None
    gain: float | None = None


class DownloadRequest(BaseModel):
    tracks: list[str]
    quality: str = "320"
    addNumbering: bool = True


class FilenameRequest(BaseModel):
    filename: str
    autoDetect: bool = True
    selectedStems: list[str] = []


class OpenFolderRequest(BaseModel):
    target: str
    trackId: str | None = None


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))


app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/api/health")
def api_health():
    return {
        "ok": True,
        "gpu": stems.hardware_label(),
        "liveAvailable": bool(audio.devices),
        "downloadsDir": DOWNLOAD_DIR,
        "stemsDir": STEMS_LIBRARY_DIR,
    }


@app.get("/api/settings")
def api_get_settings():
    return _load_settings()


@app.post("/api/settings")
def api_save_settings(payload: VisualSettingsPayload):
    saved = _save_settings(payload.model_dump(exclude_none=True))
    if "gain" in saved:
        audio.gain_multiplier = float(saved["gain"])
    return saved


@app.post("/api/settings/reset")
def api_reset_settings():
    tmp_path = SETTINGS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(DEFAULT_VISUAL_SETTINGS, f, indent=2)
    os.replace(tmp_path, SETTINGS_FILE)
    audio.gain_multiplier = float(DEFAULT_VISUAL_SETTINGS["gain"])
    return dict(DEFAULT_VISUAL_SETTINGS)


# === 1. DOWNLOADER ENDPOINTS ===
@app.post("/api/download/start")
def api_download_start(req: DownloadRequest):
    try:
        return downloader.start_batch(req.tracks, quality=req.quality, add_numbering=req.addNumbering)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))


@app.post("/api/download/cancel")
def api_download_cancel():
    downloader.cancel_batch()
    return downloader.get_status()


@app.get("/api/download/status")
def api_download_status():
    return downloader.get_status()


@app.get("/api/downloads")
def api_downloads_list():
    return {"dir": DOWNLOAD_DIR, "tracks": downloader.list_tracks()}


@app.delete("/api/downloads/{filename:path}")
def api_downloads_delete(filename: str):
    try:
        downloader.delete_track(filename)
        return {"ok": True}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File non trovato")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/canzoni-txt")
def api_canzoni_txt():
    return {"content": downloader.read_canzoni_txt()}


# === 2. STEM SPLITTER ENDPOINTS ===
async def _save_upload_temp(upload: UploadFile):
    ext = os.path.splitext(upload.filename or "audio.mp3")[1].lower() or ".mp3"
    fd, tmp_path = tempfile.mkstemp(suffix=ext, dir=TEMP_UPLOAD_DIR)
    os.close(fd)
    with open(tmp_path, "wb") as out:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
    return tmp_path


@app.post("/api/stems/analyze")
async def api_stems_analyze(
    file: UploadFile = File(...),
    autoDetect: str = Form("true"),
    selectedStems: str = Form(""),
):
    tmp_path = await _save_upload_temp(file)
    auto = autoDetect.strip().lower() not in ("false", "0", "no")
    chosen = [s.strip().lower() for s in selectedStems.split(",") if s.strip()]
    return stems.start_job(
        tmp_path,
        file.filename or "Brano.mp3",
        cleanup_temp=True,
        selected_stems=chosen or None,
        auto_detect=auto,
    )


@app.post("/api/stems/analyze-downloaded")
def api_stems_analyze_downloaded(req: FilenameRequest):
    try:
        full = downloader.resolve_safe_path(req.filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File non trovato")
    chosen = [s.strip().lower() for s in (req.selectedStems or []) if s.strip()]
    return stems.start_job(
        full,
        req.filename,
        cleanup_temp=False,
        selected_stems=chosen or None,
        auto_detect=req.autoDetect,
    )


@app.get("/api/stems/job/{job_id}")
def api_stems_job(job_id: str):
    job = stems.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job non trovato")
    return job


@app.post("/api/stems/job/{job_id}/cancel")
def api_stems_job_cancel(job_id: str):
    job = stems.cancel_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job non trovato")
    return job


@app.get("/api/stems/library")
def api_stems_library():
    return {"dir": STEMS_LIBRARY_DIR, "tracks": stems.list_tracks()}


@app.delete("/api/stems/library/{track_id}")
def api_stems_delete(track_id: str):
    def stop_if_active(tid):
        if audio.mode == "stem" and audio.active_stem_id == tid:
            audio.set_mode_live()

    try:
        stems.delete_track(track_id, before_delete_cb=stop_if_active)
        return {"ok": True}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Brano non trovato")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# === 3. VISUALIZER TRANSPORT ENDPOINTS ===
@app.post("/api/visualizer/play-stem/{track_id}")
def api_viz_play_stem(track_id: str):
    track_dir = stems.resolve_track_dir(track_id)
    if not track_dir:
        raise HTTPException(status_code=404, detail="Brano 6-Stem non trovato")
    tracks = stems.list_tracks()
    meta = next((t for t in tracks if t["id"] == track_id), None)
    name = meta["trackName"] if meta else os.path.basename(track_dir)
    audio.load_and_play_stem(track_id, track_dir, name)
    return {"ok": True, "trackName": name}


@app.post("/api/visualizer/play-direct")
async def api_viz_play_direct(file: UploadFile = File(...)):
    tmp_path = await _save_upload_temp(file)
    try:
        audio.load_and_play_direct(tmp_path, file.filename or "Audio", cleanup_source=True)
    except Exception:
        if os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise
    return {"ok": True, "trackName": file.filename}


@app.post("/api/visualizer/play-downloaded")
def api_viz_play_downloaded(req: FilenameRequest):
    try:
        full = downloader.resolve_safe_path(req.filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File non trovato")
    audio.load_and_play_direct(full, req.filename)
    return {"ok": True, "trackName": req.filename}


@app.post("/api/visualizer/live")
def api_viz_live():
    audio.set_mode_live()
    return {"ok": True}


@app.post("/api/window/fullscreen")
def api_window_fullscreen():
    global _is_fullscreen
    if _webview_window is None:
        return {"ok": True, "native": False, "fullscreen": False}
    _webview_window.toggle_fullscreen()
    _is_fullscreen = not _is_fullscreen
    return {"ok": True, "native": True, "fullscreen": _is_fullscreen}


@app.post("/api/open-folder")
def api_open_folder(req: OpenFolderRequest):
    if req.target == "downloads":
        _open_in_os(DOWNLOAD_DIR)
        return {"ok": True, "path": DOWNLOAD_DIR}
    if req.target == "stems":
        _open_in_os(STEMS_LIBRARY_DIR)
        return {"ok": True, "path": STEMS_LIBRARY_DIR}
    if req.target == "track" and req.trackId:
        d = stems.resolve_track_dir(req.trackId)
        if not d:
            raise HTTPException(status_code=404, detail="Cartella non trovata")
        _open_in_os(d)
        return {"ok": True, "path": d}
    raise HTTPException(status_code=400, detail="Destinazione non valida")


# === UNIFIED 60 HZ WEBSOCKET ===
@app.websocket("/ws/visualizer")
async def ws_visualizer(websocket: WebSocket):
    await websocket.accept()

    async def recv_loop():
        try:
            while True:
                msg = await websocket.receive_text()
                data = json.loads(msg)
                cmd = data.get("cmd")
                if cmd == "set_gain":
                    audio.gain_multiplier = float(data.get("gain", 1.2))
                elif cmd == "select_device":
                    audio.select_live_device(int(data.get("index")))
                elif cmd == "refresh_devices":
                    audio.refresh_devices()
                elif cmd == "set_mode_live":
                    audio.set_mode_live()
                elif cmd == "play":
                    audio.play()
                elif cmd == "pause":
                    audio.pause()
                elif cmd == "toggle_play":
                    audio.toggle_play()
                elif cmd == "seek":
                    audio.seek(float(data.get("time", 0.0)))
                elif cmd == "toggle_stem":
                    audio.toggle_stem(str(data.get("stem", "")))
                elif cmd == "solo_stem":
                    audio.solo_stem(str(data.get("stem", "")))
                elif cmd == "reset_stems":
                    audio.reset_stems()
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    recv_task = asyncio.create_task(recv_loop())
    try:
        while True:
            payload = audio.compute_frame()
            await websocket.send_text(json.dumps(payload))
            await asyncio.sleep(1.0 / 60.0)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        recv_task.cancel()


def _wait_for_server(host: str, port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def main():
    port = 18765
    host = "127.0.0.1"
    url = f"http://{host}:{port}/"
    logger.info(f"Avvio Music Downloader / Visualizer su {url}")

    no_ui = "--no-browser" in sys.argv
    force_browser = "--browser" in sys.argv

    if not no_ui and not force_browser:
        try:
            import webview
            global _webview_window

            config = uvicorn.Config(app, host=host, port=port, log_level="warning")
            server = uvicorn.Server(config)
            srv_thread = threading.Thread(target=server.run, daemon=True)
            srv_thread.start()

            _wait_for_server(host, port)
            _webview_window = webview.create_window(
                "Music Downloader / Visualizer",
                url,
                width=1360,
                height=860,
                min_size=(960, 640),
                background_color="#09090B",
            )
            webview.start(private_mode=False, storage_path=WEBVIEW_DATA_DIR)
            _webview_window = None
            server.should_exit = True
            return
        except Exception as exc:
            logger.warning(f"Finestra nativa pywebview non disponibile ({exc}), fallback su browser.")

    if not no_ui:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
