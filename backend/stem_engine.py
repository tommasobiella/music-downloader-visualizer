import hashlib
import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid

import numpy as np

from backend.downloader_engine import find_ffmpeg_tool

logger = logging.getLogger("aether.stems")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STEMS_LIBRARY_DIR = os.path.join(BASE_DIR, "Stems_Library")
TIMELINE_VERSION = 3
STEM_KEYS = ("drums", "bass", "other", "vocals", "guitar", "piano")
EXTRA_OTHER_NAMES = ("strings", "brass", "synth")
ALL_EXPORT_NAMES = STEM_KEYS + EXTRA_OTHER_NAMES

NOTE_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
PROF_MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88], dtype=np.float32)
PROF_MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17], dtype=np.float32)
PROF_MAJ = (PROF_MAJ - PROF_MAJ.mean()) / PROF_MAJ.std()
PROF_MIN = (PROF_MIN - PROF_MIN.mean()) / PROF_MIN.std()
COF_HUES = np.array([((pc * 7) % 12) / 12.0 for pc in range(12)], dtype=np.float32)
COF_ANGLES = COF_HUES * (2.0 * math.pi)

_MODEL_CACHE = None
_MODEL_LOCK = threading.Lock()
_GPU_SEMAPHORE = threading.Semaphore(1)


class _JobCancelled(Exception):
    """Raised internally when a user cancels an active or queued stem separation job."""


def _select_torch_device(torch_mod):
    if torch_mod.cuda.is_available():
        return "cuda"
    mps_backend = getattr(torch_mod.backends, "mps", None)
    if mps_backend is not None and mps_backend.is_available():
        return "mps"
    return "cpu"


def extract_track_name(file_path, fallback_name="Brano"):
    clean_fallback = os.path.splitext(os.path.basename(fallback_name))[0].strip()
    clean_fallback = re.sub(r"^\d{2,3}\s*-\s*", "", clean_fallback).strip()
    if clean_fallback.lower() in ("audio", "track", "") or clean_fallback.startswith("Brano"):
        clean_fallback = "Brano"
    try:
        ffprobe_bin = find_ffmpeg_tool("ffprobe") or "ffprobe"
        res = subprocess.run(
            [ffprobe_bin, "-v", "quiet", "-print_format", "json", "-show_format", file_path],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        tags = json.loads(res.stdout or "{}").get("format", {}).get("tags", {})
        lower_tags = {k.lower(): str(v).strip() for k, v in tags.items() if v}
        title = lower_tags.get("title", "")
        artist = lower_tags.get("artist", "")
        if title:
            if artist and artist.lower() not in title.lower() and " - " not in title and artist.lower() not in ("alternative italian music", "various artists"):
                return f"{artist} - {title}".strip()
            return title.strip()
    except Exception:
        pass
    return clean_fallback or "Brano"


def sanitize_folder_name(name):
    cleaned = re.sub(r'[<>:"/\\|?*]+', "", name).strip(" .")
    return cleaned[:90] or "Brano"


def folder_id(folder_name):
    return hashlib.sha256(folder_name.encode("utf-8")).hexdigest()[:16]


def decode_audio_ffmpeg(file_path, target_sr=44100):
    ffmpeg_bin = find_ffmpeg_tool("ffmpeg") or "ffmpeg"
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-i", file_path,
        "-f", "f32le",
        "-acodec", "pcm_f32le",
        "-ac", "2",
        "-ar", str(target_sr),
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, check=True)
    pcm = np.frombuffer(res.stdout, dtype=np.float32)
    return pcm.reshape(-1, 2).T.copy(), target_sr


def _get_demucs_model(device):
    global _MODEL_CACHE
    with _MODEL_LOCK:
        if _MODEL_CACHE is not None:
            return _MODEL_CACHE
        from demucs.pretrained import get_model
        try:
            model = get_model("htdemucs_6s")
        except (OSError, ConnectionError, RuntimeError) as exc:
            raise RuntimeError(
                "Impossibile scaricare il modello HTDemucs (~180 MB): verifica la connessione internet al primo utilizzo."
            ) from exc
        model.to(device)
        model.eval()
        _MODEL_CACHE = model
        return model


def _stem_raw_rms(stereo_stem, sr, fps=60):
    hop = int(sr / fps)
    win = int(sr * 0.046)
    n_samples = stereo_stem.shape[1]
    n_frames = max(1, n_samples // hop)

    left = stereo_stem[0]
    right = stereo_stem[1]
    rms_l = np.zeros(n_frames, dtype=np.float32)
    rms_r = np.zeros(n_frames, dtype=np.float32)
    width = np.zeros(n_frames, dtype=np.float32)

    for i in range(n_frames):
        start = i * hop
        end = min(n_samples, start + win)
        seg_l = left[start:end]
        seg_r = right[start:end]
        if len(seg_l) == 0:
            continue
        rms_l[i] = math.sqrt(float(np.mean(seg_l * seg_l)))
        rms_r[i] = math.sqrt(float(np.mean(seg_r * seg_r)))
        mid = (seg_l + seg_r) * 0.5
        side = (seg_l - seg_r) * 0.5
        m_e = math.sqrt(float(np.mean(mid * mid)))
        s_e = math.sqrt(float(np.mean(side * side)))
        width[i] = min(1.0, s_e / (m_e + s_e + 1e-6) * 1.5)

    avg_rms = (rms_l + rms_r) * 0.5
    pan = np.clip((rms_r - rms_l) / (rms_r + rms_l + 1e-4), -1.0, 1.0)
    return avg_rms, pan, width


def _apply_hold_envelope(energy, fps=60, hold_sec=0.30, release_sec=0.25):
    out = np.zeros_like(energy)
    hold_frames = int(hold_sec * fps)
    release_k = math.exp(-1.0 / max(1.0, release_sec * fps))
    held = 0.0
    hold_cnt = 0
    for i, val in enumerate(energy):
        v = float(val)
        if v >= held * 0.72 and v > 0.06:
            held = held * 0.4 + v * 0.6
            hold_cnt = hold_frames
        elif hold_cnt > 0:
            hold_cnt -= 1
            held = max(v, held * 0.96)
        else:
            held = max(v, held * release_k)
        out[i] = held if held > 0.03 else 0.0
    return out


def _detect_single_onsets(signal, fps=60, threshold=0.18, refractory_sec=0.10):
    n = len(signal)
    onsets = np.zeros(n, dtype=np.float32)
    min_gap = max(1, int(refractory_sec * fps))
    last_hit = -min_gap * 2
    armed = True
    rolling = 0.0

    for i in range(n):
        v = float(signal[i])
        flux = max(0.0, v - rolling)
        rolling = rolling * 0.80 + v * 0.20
        if not armed and v < rolling * 0.88:
            armed = True
        if armed and (i - last_hit) >= min_gap and flux > threshold and v > threshold * 1.2:
            onsets[i] = min(1.0, flux * 2.2)
            last_hit = i
            armed = False
    return onsets


def _extract_drum_subbands(drums_stereo, sr, mix_ref, fps=60):
    hop = int(sr / fps)
    fft_size = 2048
    n_samples = drums_stereo.shape[1]
    n_frames = max(1, n_samples // hop)
    mono = (drums_stereo[0] + drums_stereo[1]) * 0.5
    window = np.hanning(fft_size).astype(np.float32)
    freqs = np.fft.rfftfreq(fft_size, d=1.0 / sr)

    m_kick = (freqs >= 30) & (freqs <= 115)
    m_snare = (freqs >= 150) & (freqs <= 2200)
    m_hat = (freqs >= 4500) & (freqs <= 15000)

    raw_kick = np.zeros(n_frames, dtype=np.float32)
    raw_snare = np.zeros(n_frames, dtype=np.float32)
    raw_hat = np.zeros(n_frames, dtype=np.float32)

    for i in range(n_frames):
        center = i * hop
        start = max(0, center - fft_size // 2)
        seg = mono[start:start + fft_size]
        if len(seg) < fft_size:
            seg = np.pad(seg, (0, fft_size - len(seg)))
        spec = np.abs(np.fft.rfft(seg * window)) / (fft_size * 0.25)
        raw_kick[i] = float(np.mean(spec[m_kick]))
        raw_snare[i] = float(np.mean(spec[m_snare]))
        raw_hat[i] = float(np.mean(spec[m_hat]))

    k_norm = raw_kick / max(0.015, float(np.percentile(raw_kick, 96)) if n_frames > 10 else 0.05)
    s_norm = raw_snare / max(0.008, float(np.percentile(raw_snare, 96)) if n_frames > 10 else 0.03)
    h_norm = raw_hat / max(0.004, float(np.percentile(raw_hat, 96)) if n_frames > 10 else 0.02)

    drum_max = float(np.percentile(raw_kick + raw_snare + raw_hat, 95)) if n_frames > 10 else 0.0
    if drum_max < mix_ref * 0.04:
        return [0.0] * n_frames, [0.0] * n_frames, [0.0] * n_frames

    kick_hits = _detect_single_onsets(k_norm, fps=fps, threshold=0.14, refractory_sec=0.13)
    snare_hits = _detect_single_onsets(s_norm, fps=fps, threshold=0.15, refractory_sec=0.11)
    hat_hits = _detect_single_onsets(h_norm, fps=fps, threshold=0.16, refractory_sec=0.095)
    return (
        [round(float(x), 3) for x in kick_hits],
        [round(float(x), 3) for x in snare_hits],
        [round(float(x), 3) for x in hat_hits],
    )


def _finalize_stem_features(name, raw_rms, pan, width, mix_ref, total_rms_per_frame, bass_hues=None, fps=60):
    n_frames = len(raw_rms)
    rel_global = raw_rms / max(0.01, mix_ref * 0.65)
    share = raw_rms / np.maximum(1e-5, total_rms_per_frame)

    active_mask = (rel_global > 0.065) & (share > 0.11)
    energy = np.where(active_mask, np.clip(rel_global, 0.0, 1.15), 0.0)

    if name in ("vocals", "other", "guitar", "piano"):
        energy = _apply_hold_envelope(energy, fps=fps, hold_sec=0.32 if name == "vocals" else 0.24, release_sec=0.25)

    if name == "bass":
        onsets = _detect_single_onsets(energy, fps=fps, threshold=0.10, refractory_sec=0.15)
        if bass_hues is not None:
            min_gap = int(0.15 * fps)
            last_hit = -min_gap
            for i in range(1, min(n_frames, len(bass_hues))):
                if energy[i] > 0.14 and (i - last_hit) >= min_gap:
                    diff = abs(((bass_hues[i] - bass_hues[i - 1] + 0.5) % 1.0) - 0.5)
                    if diff > 0.06:
                        onsets[i] = max(onsets[i], min(1.0, float(energy[i])))
                        last_hit = i
        pulse = onsets
    else:
        pulse = _detect_single_onsets(energy, fps=fps, threshold=0.14, refractory_sec=0.12)

    return {
        "e": [round(float(x), 3) for x in energy],
        "p": [round(float(x), 3) for x in pulse],
        "pan": [round(float(x), 3) for x in pan],
        "w": [round(float(x), 3) for x in width],
    }


def _compute_harmony_timeline(stereo_mix, sr, fps=60):
    hop = int(sr / fps)
    fft_size = 4096
    n_samples = stereo_mix.shape[1]
    n_frames = max(1, n_samples // hop)
    mono = (stereo_mix[0] + stereo_mix[1]) * 0.5
    window = np.hanning(fft_size).astype(np.float32)
    freqs = np.fft.rfftfreq(fft_size, d=1.0 / sr)

    harmonic_mask = (freqs >= 55.0) & (freqs <= 2000.0)
    h_freqs = freqs[harmonic_mask]
    midi = 69.0 + 12.0 * np.log2(h_freqs / 440.0)
    pcs = np.mod(np.round(midi).astype(np.int32), 12)
    bass_mask = h_freqs <= 220.0

    note_hues = []
    bass_hues = []
    chroma_total = np.zeros(12, dtype=np.float64)
    prev_n, prev_b = 0.55, 0.62

    def chroma_to_hue(chroma_vec, prev_h, smooth):
        tot = float(np.sum(chroma_vec))
        if tot <= 1e-9:
            return prev_h
        vx = float(np.sum(chroma_vec * np.cos(COF_ANGLES)))
        vy = float(np.sum(chroma_vec * np.sin(COF_ANGLES)))
        if math.hypot(vx, vy) <= 1e-9:
            return prev_h
        tgt = (math.atan2(vy, vx) / (2.0 * math.pi)) % 1.0
        diff = (tgt - prev_h + 0.5) % 1.0 - 0.5
        return (prev_h + diff * smooth) % 1.0

    for i in range(n_frames):
        center = i * hop
        start = max(0, center - fft_size // 2)
        seg = mono[start:start + fft_size]
        if len(seg) < fft_size:
            seg = np.pad(seg, (0, fft_size - len(seg)))
        spec = np.abs(np.fft.rfft(seg * window))
        mags = spec[harmonic_mask]
        weights = mags * mags

        c_inst = np.zeros(12, dtype=np.float32)
        c_bass = np.zeros(12, dtype=np.float32)
        np.add.at(c_inst, pcs, weights)
        np.add.at(c_bass, pcs[bass_mask], weights[bass_mask])

        chroma_total += c_inst
        prev_n = chroma_to_hue(c_inst, prev_n, 0.25)
        prev_b = chroma_to_hue(c_bass, prev_b, 0.20)
        note_hues.append(round(prev_n, 4))
        bass_hues.append(round(prev_b, 4))

    key_hue, key_valence, key_label = 0.58, 0.5, ""
    c_std = chroma_total.std()
    if c_std > 1e-6:
        c_z = (chroma_total - chroma_total.mean()) / c_std
        best_corr, best_pc, best_maj = -999.0, 0, True
        for pc in range(12):
            shifted = np.roll(c_z, -pc)
            cm = float(np.dot(shifted, PROF_MAJ))
            cn = float(np.dot(shifted, PROF_MIN))
            if cm > best_corr:
                best_corr, best_pc, best_maj = cm, pc, True
            if cn > best_corr:
                best_corr, best_pc, best_maj = cn, pc, False
        key_hue = round(float(COF_HUES[best_pc]), 4)
        key_valence = 1.0 if best_maj else 0.0
        key_label = f"{NOTE_NAMES[best_pc]} {'MAJ' if best_maj else 'MIN'}"

    return note_hues, bass_hues, key_hue, key_valence, key_label


def _build_timeline_dict(stems_np, stem_names, stereo, sr):
    fps = 60
    mix_rms, _, _ = _stem_raw_rms(stereo, sr, fps=fps)
    mix_ref = float(np.percentile(mix_rms, 95)) if len(mix_rms) > 10 else float(np.max(mix_rms))

    raw_by_stem = {name: _stem_raw_rms(stems_np[idx], sr, fps=fps) for idx, name in enumerate(stem_names)}
    min_len = min(len(raw_by_stem[name][0]) for name in stem_names)
    total_rms_per_frame = np.zeros(min_len, dtype=np.float32)
    for name in stem_names:
        total_rms_per_frame += raw_by_stem[name][0][:min_len]

    note_hues, bass_hues, key_hue, key_valence, key_label = _compute_harmony_timeline(stereo, sr, fps=fps)
    min_len = min(min_len, len(note_hues))

    timeline = {
        "version": TIMELINE_VERSION,
        "fps": fps,
        "duration": round(stereo.shape[1] / sr, 3),
        "stems": list(stem_names),
    }

    for name in stem_names:
        r_rms, r_pan, r_width = raw_by_stem[name]
        timeline[name] = _finalize_stem_features(
            name,
            r_rms[:min_len],
            r_pan[:min_len],
            r_width[:min_len],
            mix_ref,
            total_rms_per_frame[:min_len],
            bass_hues=bass_hues[:min_len] if name == "bass" else None,
            fps=fps,
        )

    drums_idx = list(stem_names).index("drums")
    kick_hits, snare_hits, hat_hits = _extract_drum_subbands(stems_np[drums_idx], sr, mix_ref, fps=fps)
    timeline["drums"]["kick"] = kick_hits[:min_len]
    timeline["drums"]["snare"] = snare_hits[:min_len]
    timeline["drums"]["hihat"] = hat_hits[:min_len]
    timeline["length"] = min_len
    timeline["noteHue"] = note_hues[:min_len]
    timeline["bassNoteHue"] = bass_hues[:min_len]
    timeline["keyHue"] = key_hue
    timeline["keyValence"] = key_valence
    timeline["keyLabel"] = key_label
    return timeline


def build_timeline_from_wav_folder(export_stems_dir):
    import soundfile as sf
    stems_list = []
    sr = 44100
    for name in STEM_KEYS:
        wav_path = os.path.join(export_stems_dir, f"{name}.wav")
        data, file_sr = sf.read(wav_path, dtype="float32", always_2d=True)
        sr = file_sr
        stems_list.append(data.T)

    min_samples = min(s.shape[1] for s in stems_list)
    stems_np = np.stack([s[:, :min_samples] for s in stems_list], axis=0)
    stereo = np.sum(stems_np, axis=0)
    timeline = _build_timeline_dict(stems_np, STEM_KEYS, stereo, sr)

    with open(os.path.join(export_stems_dir, "timeline.json"), "w", encoding="utf-8") as f:
        json.dump(timeline, f)
    return timeline


def _is_stem_active(stem_audio, mix_rms, name=""):
    """Returns True if a separated stem contains real musical content rather than silence/bleed."""
    rms = float(np.sqrt(np.mean(stem_audio * stem_audio)))
    peak = float(np.max(np.abs(stem_audio)))
    if name == "other":
        # Stricter anti-bleed gate for 'other' so guitar+vocals tracks do not export phantom bleed
        if peak < 0.025 or rms < 0.0055:
            return False
        if mix_rms > 1e-6 and rms < mix_rms * 0.085:
            return False
        return True
    if peak < 0.014 or rms < 0.0028:
        return False
    if mix_rms > 1e-6 and rms < mix_rms * 0.038:
        return False
    return True


def _classify_other_timbre(stereo_audio, sr=44100):
    """Classifies non-bleed 'other' stem into 'brass', 'strings', or 'synth'."""
    mono = (stereo_audio[0] + stereo_audio[1]) * 0.5
    n = len(mono)
    if n < 4096:
        return "synth"

    win = 2048
    hop = 2048
    freqs = np.fft.rfftfreq(win, d=1.0 / sr)
    hann = np.hanning(win).astype(np.float32)

    centroids = []
    brass_ratios = []
    rms_vals = []

    for start in range(0, n - win, hop * 4):
        seg = mono[start:start + win]
        rms = float(np.sqrt(np.mean(seg * seg)))
        if rms < 0.01:
            continue
        rms_vals.append(rms)
        spec = np.abs(np.fft.rfft(seg * hann))
        tot = float(np.sum(spec)) + 1e-9
        centroids.append(float(np.sum(freqs * spec)) / tot)
        brass_e = float(np.sum(spec[(freqs >= 650) & (freqs <= 3200)]))
        brass_ratios.append(brass_e / tot)

    if not centroids:
        return "synth"

    avg_cent = float(np.mean(centroids))
    avg_brass = float(np.mean(brass_ratios))
    env_cv = float(np.std(rms_vals) / (np.mean(rms_vals) + 1e-6)) if len(rms_vals) > 2 else 0.3

    if avg_brass > 0.44 and avg_cent > 1450.0 and env_cv > 0.28:
        return "brass"
    if avg_cent >= 900.0 and env_cv <= 0.36:
        return "strings"
    return "synth"


def analyze_file_to_folder(
    audio_path,
    export_stems_dir,
    track_name,
    progress_cb=None,
    selected_stems=None,
    auto_detect=True,
    cancel_event=None,
):
    import soundfile as sf
    import torch
    from demucs.apply import apply_model

    def check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise _JobCancelled()

    def report(pct, msg):
        check_cancel()
        if progress_cb:
            progress_cb(pct, msg)

    report(12, "Decodifica audio con FFmpeg...")
    stereo, sr = decode_audio_ffmpeg(audio_path, target_sr=44100)
    check_cancel()
    mix_rms = float(np.sqrt(np.mean(stereo * stereo)))

    device = _select_torch_device(torch)
    device_label = {"cuda": "RTX CUDA", "mps": "Apple MPS"}.get(device, "CPU")
    report(22, f"Caricamento HTDemucs 6-Stem ({device_label})...")
    model = _get_demucs_model(device)
    check_cancel()

    mix_tensor = torch.from_numpy(stereo).unsqueeze(0).to(device)
    ref_mean = mix_tensor.mean(dim=(1, 2), keepdim=True)
    ref_std = mix_tensor.std(dim=(1, 2), keepdim=True)
    norm_mix = (mix_tensor - ref_mean) / (ref_std + 1e-8)

    report(38, f"Separazione tracce su {device_label}...")
    check_cancel()
    with torch.no_grad():
        sources = apply_model(model, norm_mix, shifts=1, split=True, overlap=0.25, progress=False)
    check_cancel()
    sources = sources * (ref_std + 1e-8)
    stems_np = sources[0].cpu().numpy()
    stem_names = list(model.sources)

    # Decide which stems to save as WAV files
    other_label = "other"
    if selected_stems:
        allowed = set(selected_stems)
        keep_stems = [name for name in stem_names if name in allowed]
    elif auto_detect:
        keep_stems = [
            name for idx, name in enumerate(stem_names)
            if _is_stem_active(stems_np[idx], mix_rms, name=name)
        ]
        if not keep_stems:
            rms_list = [float(np.sqrt(np.mean(stems_np[i] * stems_np[i]))) for i in range(len(stem_names))]
            keep_stems = [stem_names[int(np.argmax(rms_list))]]
    else:
        keep_stems = list(stem_names)

    # Rename 'other' to its detected timbre ('brass', 'strings', or 'synth') when auto-detecting
    export_name_map = {name: name for name in stem_names}
    if auto_detect and "other" in keep_stems and "other" in stem_names:
        other_idx = stem_names.index("other")
        other_label = _classify_other_timbre(stems_np[other_idx], sr)
        export_name_map["other"] = other_label

    check_cancel()
    exported_names = [export_name_map[n] for n in keep_stems]
    report(72, f"Salvataggio {len(exported_names)} tracce ({', '.join(exported_names)})...")
    os.makedirs(export_stems_dir, exist_ok=True)
    # Clean any stale WAVs from previous runs
    for old_name in ALL_EXPORT_NAMES:
        old_wav = os.path.join(export_stems_dir, f"{old_name}.wav")
        if os.path.isfile(old_wav) and old_name not in exported_names:
            try:
                os.remove(old_wav)
            except Exception:
                pass

    keep_set = set(keep_stems)
    for idx, name in enumerate(stem_names):
        if name in keep_set:
            check_cancel()
            out_name = export_name_map[name]
            wav_path = os.path.join(export_stems_dir, f"{out_name}.wav")
            sf.write(wav_path, np.clip(stems_np[idx].T, -1.0, 1.0), sr, subtype="PCM_16")

    report(84, "Estrazione colpi batteria, note basso & armonia...")
    timeline = _build_timeline_dict(stems_np, stem_names, stereo, sr)
    check_cancel()
    with open(os.path.join(export_stems_dir, "timeline.json"), "w", encoding="utf-8") as f:
        json.dump(timeline, f)

    meta = {
        "id": folder_id(os.path.basename(export_stems_dir)),
        "trackName": track_name,
        "folderName": os.path.basename(export_stems_dir),
        "duration": timeline["duration"],
        "keyLabel": timeline["keyLabel"],
        "availableStems": exported_names,
        "otherLabel": other_label if "other" in keep_set else "",
        "version": TIMELINE_VERSION,
        "updatedAt": time.time(),
    }
    with open(os.path.join(export_stems_dir, "meta.json"), "w", encoding="utf-8") as mf:
        json.dump(meta, mf)

    report(100, f"Pronto! Salvate {len(exported_names)} tracce.")
    return meta, timeline


class StemLibraryManager:
    def __init__(self):
        os.makedirs(STEMS_LIBRARY_DIR, exist_ok=True)
        self.jobs = {}
        self.cancel_events = {}
        self.lock = threading.Lock()
        self._hw_label = None

    def hardware_label(self):
        if self._hw_label is not None:
            return self._hw_label
        # Fast GPU detection without loading PyTorch DLLs at startup
        nvidia_smi = shutil.which("nvidia-smi")
        if not nvidia_smi:
            for candidate in (
                r"C:\Windows\System32\nvidia-smi.exe",
                r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
            ):
                if os.path.isfile(candidate):
                    nvidia_smi = candidate
                    break
        if nvidia_smi:
            try:
                res = subprocess.run(
                    [nvidia_smi, "--query-gpu=name", "--format=csv,noheader"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
                )
                gpu_name = (res.stdout or "").strip().splitlines()[0].strip() if res.stdout else ""
                if gpu_name:
                    self._hw_label = f"GPU CUDA ({gpu_name})"
                    return self._hw_label
            except Exception:
                pass
        if sys.platform == "darwin" and platform.machine() == "arm64":
            self._hw_label = "Apple Silicon (MPS)"
            return self._hw_label
        self._hw_label = "CPU"
        return self._hw_label

    def list_tracks(self):
        os.makedirs(STEMS_LIBRARY_DIR, exist_ok=True)
        tracks = []
        for folder_name in os.listdir(STEMS_LIBRARY_DIR):
            exp_dir = os.path.join(STEMS_LIBRARY_DIR, folder_name)
            if not os.path.isdir(exp_dir):
                continue
            available = [s for s in ALL_EXPORT_NAMES if os.path.isfile(os.path.join(exp_dir, f"{s}.wav"))]
            if not available:
                continue
            detected_other = next((s for s in EXTRA_OTHER_NAMES if s in available), "other" if "other" in available else "")

            meta_path = os.path.join(exp_dir, "meta.json")
            tl_path = os.path.join(exp_dir, "timeline.json")
            try:
                if os.path.isfile(meta_path) and os.path.isfile(tl_path):
                    with open(meta_path, "r", encoding="utf-8") as mf:
                        meta = json.load(mf)
                    meta["id"] = folder_id(folder_name)
                    meta["folderName"] = folder_name
                    meta["availableStems"] = available
                    meta["otherLabel"] = detected_other
                    tracks.append(meta)
                    continue

                if not os.path.isfile(tl_path):
                    if len(available) == len(STEM_KEYS):
                        tl = build_timeline_from_wav_folder(exp_dir)
                    else:
                        continue
                else:
                    with open(tl_path, "r", encoding="utf-8") as tf:
                        tl = json.load(tf)

                meta = {
                    "id": folder_id(folder_name),
                    "trackName": folder_name,
                    "folderName": folder_name,
                    "duration": tl.get("duration", 0),
                    "keyLabel": tl.get("keyLabel", ""),
                    "availableStems": available,
                    "version": tl.get("version", TIMELINE_VERSION),
                    "updatedAt": os.path.getmtime(tl_path),
                }
                with open(meta_path, "w", encoding="utf-8") as mf:
                    json.dump(meta, mf)
                tracks.append(meta)
            except Exception as e:
                logger.warning(f"Errore lettura cartella stem {folder_name}: {e}")

        tracks.sort(key=lambda x: x.get("updatedAt", 0), reverse=True)
        return tracks

    def resolve_track_dir(self, track_id):
        if not os.path.isdir(STEMS_LIBRARY_DIR):
            return None
        for folder_name in os.listdir(STEMS_LIBRARY_DIR):
            if folder_id(folder_name) == track_id:
                full = os.path.join(STEMS_LIBRARY_DIR, folder_name)
                if os.path.isdir(full):
                    return full
        return None

    def delete_track(self, track_id, before_delete_cb=None):
        target = self.resolve_track_dir(track_id)
        if not target:
            raise FileNotFoundError("Brano non trovato")
        if before_delete_cb:
            before_delete_cb(track_id)
            time.sleep(0.08)
        shutil.rmtree(target)
        return True

    def cancel_job(self, job_id):
        with self.lock:
            ev = self.cancel_events.get(job_id)
            job = self.jobs.get(job_id)
            if ev is not None:
                ev.set()
            if job and job.get("status") in ("queued", "running"):
                job.update({
                    "status": "cancelled",
                    "progress": 0,
                    "message": "Separazione annullata dall'utente.",
                })
                return True
            return ev is not None

    def start_job(
        self,
        temp_audio_path,
        original_filename,
        cleanup_temp=True,
        selected_stems=None,
        auto_detect=True,
    ):
        job_id = uuid.uuid4().hex[:12]
        track_name = extract_track_name(temp_audio_path, original_filename)
        folder_name = sanitize_folder_name(track_name)
        export_dir = os.path.join(STEMS_LIBRARY_DIR, folder_name)
        tid = folder_id(folder_name)
        cancel_event = threading.Event()

        with self.lock:
            self.cancel_events[job_id] = cancel_event
            self.jobs[job_id] = {
                "jobId": job_id,
                "status": "queued",
                "progress": 5,
                "message": "Preparazione separazione Stem...",
                "trackId": tid,
                "trackName": track_name,
                "exportDir": export_dir,
            }

        def worker():
            def set_state(status, pct, msg):
                with self.lock:
                    self.jobs[job_id].update({
                        "status": status,
                        "progress": pct,
                        "message": msg,
                    })

            acquired = False
            try:
                if cancel_event.is_set():
                    raise _JobCancelled()

                acquired = _GPU_SEMAPHORE.acquire(blocking=False)
                if not acquired:
                    set_state("queued", 5, "In coda (attesa completamento altro brano)...")
                    while not acquired:
                        if cancel_event.is_set():
                            raise _JobCancelled()
                        acquired = _GPU_SEMAPHORE.acquire(timeout=0.25)

                if cancel_event.is_set():
                    raise _JobCancelled()

                analyze_file_to_folder(
                    temp_audio_path,
                    export_dir,
                    track_name,
                    progress_cb=lambda p, m: set_state("running", p, m),
                    selected_stems=selected_stems,
                    auto_detect=auto_detect,
                    cancel_event=cancel_event,
                )
                set_state("completed", 100, "Separazione completata!")
            except _JobCancelled:
                set_state("cancelled", 0, "Separazione annullata dall'utente.")
            except Exception as e:
                logger.exception(f"Errore separazione stem {track_name}: {e}")
                set_state("error", 0, str(e))
            finally:
                if acquired:
                    _GPU_SEMAPHORE.release()
                with self.lock:
                    self.cancel_events.pop(job_id, None)
                if cleanup_temp and os.path.isfile(temp_audio_path):
                    try:
                        os.remove(temp_audio_path)
                    except Exception:
                        pass

        threading.Thread(target=worker, daemon=True).start()
        return self.get_job(job_id)

    def get_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            return dict(job) if job else None
