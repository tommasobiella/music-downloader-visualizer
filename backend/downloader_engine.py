import logging
import os
import shutil
import ssl
import subprocess
import sys
import threading
import urllib.request
import zipfile

import yt_dlp

logger = logging.getLogger("aether.downloader")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "Downloaded_Tracks")
CANZONI_TXT = os.path.join(BASE_DIR, "canzoni.txt")
BIN_DIR = os.path.join(BASE_DIR, "bin")

AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".opus"}


class _DownloadCancelled(Exception):
    """Raised internally when a user cancels an active batch download."""


def find_ffmpeg_tool(tool_name="ffmpeg"):
    exe = f"{tool_name}.exe" if os.name == "nt" else tool_name
    found = shutil.which(tool_name)
    if found:
        return found

    local_bin = os.path.join(BIN_DIR, exe)
    if os.path.isfile(local_bin):
        return local_bin

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        winget_root = os.path.join(local_app, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(winget_root):
            for root, _, files in os.walk(winget_root):
                for f in files:
                    if f.lower() == exe.lower():
                        return os.path.join(root, f)
    return None


def download_file_robust(url, target_path):
    if shutil.which("curl"):
        try:
            subprocess.run(["curl", "-L", "-f", "-s", url, "-o", target_path], check=True)
            if os.path.exists(target_path) and os.path.getsize(target_path) > 5000:
                return True
        except Exception:
            pass
    ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(url, context=ctx) as response, open(target_path, "wb") as out_file:
        shutil.copyfileobj(response, out_file)
    return True


def ensure_ffmpeg():
    existing = find_ffmpeg_tool("ffmpeg")
    if existing:
        return os.path.dirname(existing)

    os.makedirs(BIN_DIR, exist_ok=True)
    if sys.platform == "win32":
        url = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
        binary_names = ["ffmpeg.exe", "ffprobe.exe"]
    elif sys.platform == "darwin":
        url = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-macos-universal-gpl.zip"
        binary_names = ["ffmpeg", "ffprobe"]
    else:
        url = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz"
        binary_names = ["ffmpeg", "ffprobe"]

    logger.info("Download FFmpeg in corso...")
    ffmpeg_archive = os.path.join(BIN_DIR, "ffmpeg_pkg.zip")
    try:
        download_file_robust(url, ffmpeg_archive)
        with zipfile.ZipFile(ffmpeg_archive, "r") as zip_ref:
            for member in zip_ref.namelist():
                base_name = os.path.basename(member)
                if base_name in binary_names:
                    target_path = os.path.join(BIN_DIR, base_name)
                    with zip_ref.open(member) as source, open(target_path, "wb") as target:
                        shutil.copyfileobj(source, target)
                    if sys.platform != "win32":
                        os.chmod(target_path, 0o755)
        if os.path.exists(ffmpeg_archive):
            os.remove(ffmpeg_archive)
        return BIN_DIR
    except Exception as e:
        logger.warning(f"Impossibile scaricare FFmpeg automaticamente: {e}")
        return None


def download_single_track(query_or_url, index=None, total=None, ffmpeg_location=None, quality="320", add_numbering=True, progress_callback=None, cancel_event=None):
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    query = query_or_url.strip()
    if not query or query.startswith("#"):
        return True, "Saltato"

    if cancel_event is not None and cancel_event.is_set():
        raise _DownloadCancelled()

    if not (query.startswith("http://") or query.startswith("https://")):
        search_target = f"ytsearch1:{query} audio"
    else:
        search_target = query

    out_template = os.path.join(DOWNLOAD_DIR, "%(title)s.%(ext)s")
    if add_numbering and index is not None and total is not None:
        pad_len = 2 if total < 100 else 3
        idx_str = str(index).zfill(pad_len)
        out_template = os.path.join(DOWNLOAD_DIR, f"{idx_str} - %(title)s.%(ext)s")

    def ydl_hook(d):
        if cancel_event is not None and cancel_event.is_set():
            raise _DownloadCancelled()
        if progress_callback and d["status"] == "downloading":
            p_str = d.get("_percent_str", "").replace("%", "").strip()
            try:
                progress_callback(float(p_str), f"Download: {p_str}%")
            except _DownloadCancelled:
                raise
            except Exception:
                pass
        elif progress_callback and d["status"] == "finished":
            progress_callback(95.0, "Conversione MP3 & tag ID3...")

    ydl_opts = {
        "format": "bestaudio/bestaudio*/best",
        "outtmpl": out_template,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "progress_hooks": [ydl_hook],
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(quality)},
            {"key": "FFmpegMetadata", "add_metadata": True},
            {"key": "EmbedThumbnail", "already_have_thumbnail": False},
        ],
        "writethumbnail": True,
    }
    if ffmpeg_location:
        ydl_opts["ffmpeg_location"] = ffmpeg_location

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(search_target, download=True)
            return True, info.get("title", query)
    except _DownloadCancelled:
        raise
    except Exception as first_err:
        if "Requested format is not available" in str(first_err):
            try:
                fallback_opts = dict(ydl_opts)
                fallback_opts["format"] = "best/bestaudio*"
                fallback_opts["extractor_args"] = {"youtube": {"player_client": ["android", "web"]}}
                with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                    info = ydl.extract_info(search_target, download=True)
                    return True, info.get("title", query)
            except _DownloadCancelled:
                raise
            except Exception as fallback_err:
                logger.exception(f"Errore download '{query}' (anche fallback): {fallback_err}")
                return False, str(fallback_err)
        logger.exception(f"Errore download '{query}': {first_err}")
        return False, str(first_err)


class DownloadManager:
    def __init__(self):
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        self.lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.ffmpeg_location = find_ffmpeg_tool("ffmpeg")
        self.ffmpeg_dir = os.path.dirname(self.ffmpeg_location) if self.ffmpeg_location else None
        self.state = {
            "status": "idle",
            "progress": 0.0,
            "message": "Pronto per il download",
            "currentTrack": "",
            "completed": 0,
            "total": 0,
            "results": [],
        }

    def get_status(self):
        with self.lock:
            return dict(self.state)

    def cancel_batch(self):
        self.cancel_event.set()
        with self.lock:
            if self.state["status"] == "running":
                self.state["status"] = "cancelled"
                self.state["message"] = "Download annullato dall'utente."
                self.state["currentTrack"] = ""
                return True
            return False

    def start_batch(self, tracks, quality="320", add_numbering=True):
        clean_tracks = [t.strip() for t in tracks if t.strip() and not t.strip().startswith("#")]
        if not clean_tracks:
            raise ValueError("Inserisci almeno un titolo o link.")

        with self.lock:
            if self.state["status"] == "running":
                raise RuntimeError("Un download è già in corso.")
            self.cancel_event.clear()
            self.state = {
                "status": "running",
                "progress": 2.0,
                "message": "Preparazione download...",
                "currentTrack": clean_tracks[0],
                "completed": 0,
                "total": len(clean_tracks),
                "results": [],
            }

        threading.Thread(
            target=self._run_worker,
            args=(clean_tracks, str(quality), bool(add_numbering)),
            daemon=True,
        ).start()
        return self.get_status()

    def _run_worker(self, tracks, quality, add_numbering):
        if not self.ffmpeg_dir:
            self.ffmpeg_dir = ensure_ffmpeg()

        total = len(tracks)
        success_count = 0
        results = []

        def mark_cancelled():
            with self.lock:
                self.state["status"] = "cancelled"
                self.state["message"] = "Download annullato dall'utente."
                self.state["currentTrack"] = ""

        for idx, track in enumerate(tracks, start=1):
            if self.cancel_event.is_set():
                mark_cancelled()
                return

            with self.lock:
                self.state["currentTrack"] = track
                self.state["message"] = f"[{idx}/{total}] Ricerca: {track}..."
                self.state["progress"] = round(((idx - 1) / total) * 100.0, 1)

            def on_prog(pct, msg):
                if self.cancel_event.is_set():
                    raise _DownloadCancelled()
                overall = ((idx - 1) / total) * 100.0 + (pct / 100.0) * (100.0 / total)
                with self.lock:
                    self.state["progress"] = round(min(99.0, overall), 1)
                    self.state["message"] = f"[{idx}/{total}] {msg} ({track})"

            try:
                ok, res_msg = download_single_track(
                    track,
                    index=idx,
                    total=total,
                    ffmpeg_location=self.ffmpeg_dir,
                    quality=quality,
                    add_numbering=add_numbering,
                    progress_callback=on_prog,
                    cancel_event=self.cancel_event,
                )
            except _DownloadCancelled:
                mark_cancelled()
                return

            if ok:
                success_count += 1
            results.append({"query": track, "ok": ok, "message": res_msg})
            with self.lock:
                self.state["completed"] = idx
                self.state["results"] = list(results)

        if self.cancel_event.is_set():
            mark_cancelled()
            return

        with self.lock:
            self.state["status"] = "done"
            self.state["progress"] = 100.0
            self.state["currentTrack"] = ""
            self.state["message"] = f"Completato: {success_count}/{total} brani salvati."

    def list_tracks(self):
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        items = []
        for name in os.listdir(DOWNLOAD_DIR):
            ext = os.path.splitext(name)[1].lower()
            if ext not in AUDIO_EXTS:
                continue
            full = os.path.join(DOWNLOAD_DIR, name)
            if not os.path.isfile(full):
                continue
            items.append({
                "filename": name,
                "sizeBytes": os.path.getsize(full),
                "updatedAt": os.path.getmtime(full),
            })
        items.sort(key=lambda x: x["updatedAt"], reverse=True)
        return items

    def resolve_safe_path(self, filename):
        base = os.path.basename(filename)
        full = os.path.abspath(os.path.join(DOWNLOAD_DIR, base))
        if not full.startswith(os.path.abspath(DOWNLOAD_DIR) + os.sep):
            raise ValueError("Percorso non valido")
        if not os.path.isfile(full):
            raise FileNotFoundError("File non trovato")
        return full

    def delete_track(self, filename):
        full = self.resolve_safe_path(filename)
        os.remove(full)
        return True

    def read_canzoni_txt(self):
        if os.path.isfile(CANZONI_TXT):
            with open(CANZONI_TXT, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        return ""
