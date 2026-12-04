import ctypes
from ctypes import wintypes
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import numpy as np
import soundfile as sf

from backend.downloader_engine import find_ffmpeg_tool
from backend.stem_engine import (
    COF_ANGLES,
    COF_HUES,
    NOTE_NAMES,
    PROF_MAJ,
    PROF_MIN,
    STEM_KEYS,
)

logger = logging.getLogger("aether.audio")

try:
    import pyaudiowpatch as pa
    HAS_PYAUDIO = True
except Exception:
    pa = None
    HAS_PYAUDIO = False


def _get_windows_default_render_endpoint_id():
    """Fast native Win32 COM query returning the current default audio output endpoint ID."""
    if sys.platform != "win32":
        return ""
    try:
        ole32 = ctypes.oledll.ole32
        ole32.CoInitializeEx(None, 0x0)

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]
            def __init__(self, s):
                u = uuid.UUID(s)
                super().__init__(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))

        clsid = _GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")  # MMDeviceEnumerator
        iid = _GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")    # IMMDeviceEnumerator

        enum_ptr = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(enum_ptr))
        if hr != 0 or not enum_ptr.value:
            return ""
        try:
            vtable = ctypes.cast(ctypes.cast(enum_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
            release_enum = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
            get_default = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
            )(vtable[4])

            dev_ptr = ctypes.c_void_p()
            hr2 = get_default(enum_ptr, 0, 1, ctypes.byref(dev_ptr))  # eRender=0, eMultimedia=1
            if hr2 != 0 or not dev_ptr.value:
                return ""
            try:
                dev_vt = ctypes.cast(ctypes.cast(dev_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
                release_dev = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(dev_vt[2])
                get_id = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p))(dev_vt[5])
                id_ptr = ctypes.c_wchar_p()
                if get_id(dev_ptr, ctypes.byref(id_ptr)) == 0 and id_ptr.value:
                    val = str(id_ptr.value)
                    ole32.CoTaskMemFree(ctypes.cast(id_ptr, ctypes.c_void_p))
                    return val
                return ""
            finally:
                release_dev(dev_ptr)
        finally:
            release_enum(enum_ptr)
    except Exception:
        return ""


class _DSPAnalyzerMixin:
    """Shared HPSS + Mid/Side + Chromagram DSP for both Live WASAPI and Direct File playback."""

    def _init_dsp(self):
        self.fft_size = 2048
        self.ring_l = np.zeros(self.fft_size, dtype=np.float32)
        self.ring_r = np.zeros(self.fft_size, dtype=np.float32)
        self.window = np.hanning(self.fft_size).astype(np.float32)
        self.sample_rate = 44100

        self.hpss_len = 13
        self.spec_hist_mid = []
        self.spec_hist_side = []
        self.prev_spec_l = None
        self.prev_spec_r = None

        self.global_peak = 0.08
        self.peak_bass = 0.08
        self.peak_voice = 0.03
        self.peak_strings = 0.02
        self.peak_perc = 0.02

        self.bass_history = []
        self.hist_snare = []
        self.hist_hat = []
        self.last_beat_time = 0.0
        self.last_snare_t = 0.0
        self.last_hat_t = 0.0
        self.last_bass_onset_t = 0.0

        self.voice_hold_t = 0.0
        self.strings_hold_t = 0.0
        self.chroma_long = np.zeros(12, dtype=np.float32)
        self.silence_elapsed = 0.0

    def _reset_dsp_buffers(self):
        self.ring_l.fill(0.0)
        self.ring_r.fill(0.0)
        self.spec_hist_mid.clear()
        self.spec_hist_side.clear()
        self.prev_spec_l = None
        self.prev_spec_r = None
        self.bass_history.clear()
        self.hist_snare.clear()
        self.hist_hat.clear()
        self.chroma_long.fill(0.0)

    def _push_stereo_samples(self, left, right):
        n = len(left)
        if n == 0:
            return
        if n >= self.fft_size:
            self.ring_l[:] = left[-self.fft_size:]
            self.ring_r[:] = right[-self.fft_size:]
        else:
            self.ring_l = np.roll(self.ring_l, -n)
            self.ring_l[-n:] = left
            self.ring_r = np.roll(self.ring_r, -n)
            self.ring_r[-n:] = right

    def _run_dsp_frame(self, dt, now, stem_hint=""):
        rms_l = float(np.sqrt(np.mean(self.ring_l[-512:] ** 2)))
        rms_r = float(np.sqrt(np.mean(self.ring_r[-512:] ** 2)))
        total_rms = max(rms_l, rms_r)

        if total_rms < 0.00022:
            self.is_silent = True
            self.silence_elapsed += dt
            if self.silence_elapsed > 4.0:
                self.chroma_long.fill(0.0)
                self.key_label = ""
            self.activity = max(0.0, self.activity - dt * 3.2)
            decay = math.exp(-8.0 * dt)
            self.bass_pulse *= decay
            self.bass_sustain *= decay
            self.perc_energy *= decay
            self.voice_energy *= decay
            self.strings_energy *= decay
            self.guitar_energy *= decay
            self.piano_energy *= decay
            self.kick_hit = 0.0
            self.snare_hit = 0.0
            self.hihat_hit = 0.0
            self.bass_onset = 0.0
            return

        self.is_silent = False
        self.silence_elapsed = 0.0
        self.activity = min(1.0, self.activity + dt * 9.0)

        freqs = np.fft.rfftfreq(self.fft_size, d=1.0 / max(8000, self.sample_rate))
        spec_l = np.abs(np.fft.rfft(self.ring_l * self.window)) / (self.fft_size * 0.25)
        spec_r = np.abs(np.fft.rfft(self.ring_r * self.window)) / (self.fft_size * 0.25)

        mid_ring = (self.ring_l + self.ring_r) * 0.5
        side_ring = (self.ring_l - self.ring_r) * 0.5
        spec_mid = np.abs(np.fft.rfft(mid_ring * self.window)) / (self.fft_size * 0.25)
        spec_side = np.abs(np.fft.rfft(side_ring * self.window)) / (self.fft_size * 0.25)

        self.spec_hist_mid.append(spec_mid)
        self.spec_hist_side.append(spec_side)
        if len(self.spec_hist_mid) > self.hpss_len:
            self.spec_hist_mid.pop(0)
            self.spec_hist_side.pop(0)

        harm_mid = np.median(self.spec_hist_mid, axis=0) if len(self.spec_hist_mid) >= 3 else spec_mid
        harm_side = np.median(self.spec_hist_side, axis=0) if len(self.spec_hist_side) >= 3 else spec_side

        perc_l = np.maximum(0.0, spec_l - self.prev_spec_l) if self.prev_spec_l is not None else np.zeros_like(spec_l)
        perc_r = np.maximum(0.0, spec_r - self.prev_spec_r) if self.prev_spec_r is not None else np.zeros_like(spec_r)
        self.prev_spec_l = spec_l
        self.prev_spec_r = spec_r

        mask_sub = (freqs >= 20) & (freqs <= 115)
        mask_voc = (freqs >= 260) & (freqs <= 2600)
        mask_str = (freqs >= 450) & (freqs <= 6500)
        mask_perc = (freqs >= 140) & (freqs <= 9000)

        sub_l = float(np.mean(spec_l[mask_sub]))
        sub_r = float(np.mean(spec_r[mask_sub]))
        raw_bass = (sub_l + sub_r) * 0.5

        raw_voice_mid = float(np.mean(harm_mid[mask_voc]))
        voc_l = float(np.mean(spec_l[mask_voc]))
        voc_r = float(np.mean(spec_r[mask_voc]))
        voc_band = harm_mid[mask_voc]
        voc_crest = float(np.max(voc_band) / (np.mean(voc_band) + 1e-6))

        raw_str_side = float(np.mean(harm_side[mask_str]))
        raw_str_mid = float(np.mean(harm_mid[mask_str]))
        raw_strings = raw_str_side * 1.45 + raw_str_mid * 0.35
        str_l = float(np.mean(spec_l[mask_str]))
        str_r = float(np.mean(spec_r[mask_str]))

        flux_l = float(np.mean(perc_l[mask_perc]))
        flux_r = float(np.mean(perc_r[mask_perc]))
        raw_perc = (flux_l + flux_r) * 0.5

        self.global_peak = max(0.02, self.global_peak * 0.996 + max(raw_bass, raw_voice_mid, raw_strings) * 0.004)
        self.peak_bass = max(self.global_peak * 0.5, self.peak_bass * 0.994 + raw_bass * 0.006, raw_bass * 0.85)
        self.peak_voice = max(self.global_peak * 0.25, self.peak_voice * 0.994 + raw_voice_mid * 0.006, raw_voice_mid * 0.85)
        self.peak_strings = max(self.global_peak * 0.22, self.peak_strings * 0.994 + raw_strings * 0.006, raw_strings * 0.85)
        self.peak_perc = max(self.global_peak * 0.15, self.peak_perc * 0.994 + raw_perc * 0.006, raw_perc * 0.85)

        g = self.gain_multiplier

        def calc_pan(vl, vr, eps=0.002):
            return max(-1.0, min(1.0, (vr - vl) / (vr + vl + eps)))

        def stereo_width(mask):
            s_e = float(np.mean(spec_side[mask]))
            m_e = float(np.mean(spec_mid[mask]))
            return min(1.0, s_e / (m_e + s_e + 1e-6) * 1.6)

        # 1. Bass & Kick
        prev_bass_sus = self.bass_sustain
        self.bass_sustain = self.bass_sustain * 0.80 + min(1.0, (raw_bass / self.peak_bass) * 0.78 * g) * 0.20
        self.bass_pan = self.bass_pan * 0.8 + calc_pan(sub_l, sub_r, 0.005) * 0.2

        avg_bass = sum(self.bass_history) / len(self.bass_history) if self.bass_history else raw_bass
        self.kick_hit = 0.0
        self.bass_onset = 0.0
        if raw_bass > avg_bass * 1.24 and raw_bass > 0.010 and (now - self.last_beat_time) > 0.14:
            self.bass_pulse = 1.0
            self.kick_hit = 1.0
            self.beat_count += 1
            self.last_beat_time = now
        else:
            self.bass_pulse = max(0.0, self.bass_pulse - dt * 5.5)
        self.bass_history.append(raw_bass)
        if len(self.bass_history) > 38:
            self.bass_history.pop(0)

        if (self.bass_sustain - prev_bass_sus > 0.09 or self.kick_hit > 0.5) and (now - self.last_bass_onset_t) > 0.15:
            self.bass_onset = min(1.0, max(self.bass_sustain, 0.5))
            self.last_bass_onset_t = now

        # 2. Speech-only check
        speech_ratio = raw_voice_mid / (raw_bass + 0.005)
        self.is_speech_only = bool(not stem_hint and speech_ratio > 2.6 and raw_bass < 0.025 and raw_voice_mid > 0.005)

        # 3. Percussions (Snare & Hi-hat peak-picking)
        self.snare_hit = 0.0
        self.hihat_hit = 0.0
        if self.is_speech_only:
            self.perc_energy *= math.exp(-10.0 * dt)
        else:
            p_target = min(1.1, (raw_perc / self.peak_perc) * 0.95 * g)
            self.perc_energy = max(p_target, self.perc_energy * math.exp(-11.0 * dt))
            self.perc_pan = self.perc_pan * 0.55 + calc_pan(flux_l, flux_r, 0.001) * 0.45
            self.perc_width = self.perc_width * 0.7 + stereo_width(mask_perc) * 0.3

            mask_snare = (freqs >= 150) & (freqs <= 2200)
            mask_hat = (freqs >= 4500) & (freqs <= 15000)
            flux_snare = float(np.mean((perc_l[mask_snare] + perc_r[mask_snare]) * 0.5))
            flux_hat = float(np.mean((perc_l[mask_hat] + perc_r[mask_hat]) * 0.5))

            avg_s = sum(self.hist_snare) / len(self.hist_snare) if self.hist_snare else flux_snare
            avg_h = sum(self.hist_hat) / len(self.hist_hat) if self.hist_hat else flux_hat
            if flux_snare > avg_s * 1.45 and flux_snare > 0.004 and (now - self.last_snare_t) > 0.11:
                self.snare_hit = min(1.0, (flux_snare / (avg_s + 1e-4)) * 0.45)
                self.last_snare_t = now
            if flux_hat > avg_h * 1.50 and flux_hat > 0.0018 and (now - self.last_hat_t) > 0.095:
                self.hihat_hit = min(1.0, (flux_hat / (avg_h + 1e-4)) * 0.45)
                self.last_hat_t = now

            self.hist_snare.append(flux_snare)
            self.hist_hat.append(flux_hat)
            if len(self.hist_snare) > 25:
                self.hist_snare.pop(0)
            if len(self.hist_hat) > 25:
                self.hist_hat.pop(0)

        # 4. Voice with 300ms hold
        tonal_factor = min(1.0, max(0.15, (voc_crest - 2.0) / 5.0))
        v_raw_norm = (raw_voice_mid / self.peak_voice) * 0.88 * g * (1.0 if self.is_speech_only else tonal_factor)
        v_target = 0.0 if v_raw_norm < 0.12 else min(1.1, v_raw_norm)
        if v_target >= self.voice_energy * 0.72 and v_target > 0.10:
            self.voice_energy = self.voice_energy * 0.45 + v_target * 0.55
            self.voice_hold_t = 0.30
        elif self.voice_hold_t > 0.0:
            self.voice_hold_t -= dt
            self.voice_energy = max(v_target, self.voice_energy * math.exp(-1.8 * dt))
        else:
            self.voice_energy = max(v_target, self.voice_energy * math.exp(-5.0 * dt))
        self.voice_pan = self.voice_pan * 0.7 + calc_pan(voc_l, voc_r, 0.002) * 0.3
        self.voice_width = self.voice_width * 0.8 + stereo_width(mask_voc) * 0.2

        # 5. Strings with 240ms hold
        if self.is_speech_only:
            self.strings_energy *= math.exp(-6.0 * dt)
        else:
            s_raw_norm = (raw_strings / self.peak_strings) * 0.88 * g
            s_target = 0.0 if s_raw_norm < 0.12 else min(1.1, s_raw_norm)
            if s_target >= self.strings_energy * 0.72 and s_target > 0.10:
                self.strings_energy = self.strings_energy * 0.65 + s_target * 0.35
                self.strings_hold_t = 0.24
            elif self.strings_hold_t > 0.0:
                self.strings_hold_t -= dt
                self.strings_energy = max(s_target, self.strings_energy * math.exp(-1.8 * dt))
            else:
                self.strings_energy = max(s_target, self.strings_energy * math.exp(-4.5 * dt))
            self.strings_pan = self.strings_pan * 0.75 + calc_pan(str_l, str_r, 0.002) * 0.25
            self.strings_width = self.strings_width * 0.8 + stereo_width(mask_str) * 0.2

        # Focus if Direct File is an isolated stem (e.g. bass.wav, vocals.wav)
        self.guitar_energy = 0.0
        self.piano_energy = 0.0
        if stem_hint == "bass":
            self.bass_sustain = max(self.bass_sustain, self.voice_energy * 0.6)
            self.voice_energy = self.strings_energy = self.perc_energy = self.kick_hit = self.snare_hit = self.hihat_hit = 0.0
        elif stem_hint == "vocals":
            self.voice_energy = max(self.voice_energy, self.strings_energy * 0.5)
            self.bass_sustain = self.bass_pulse = self.bass_onset = self.strings_energy = self.perc_energy = 0.0
        elif stem_hint == "guitar":
            self.guitar_energy = max(self.voice_energy, self.strings_energy)
            self.guitar_pan = self.voice_pan
            self.voice_energy = self.strings_energy = self.bass_sustain = self.perc_energy = 0.0
        elif stem_hint == "piano":
            self.piano_energy = max(self.voice_energy, self.strings_energy)
            self.piano_pan = self.voice_pan
            self.voice_energy = self.strings_energy = self.bass_sustain = self.perc_energy = 0.0
        elif stem_hint == "other":
            self.voice_energy = self.bass_sustain = self.perc_energy = 0.0
        elif stem_hint == "drums":
            self.voice_energy = self.strings_energy = self.bass_sustain = 0.0

        # 6. Harmonic Chromagram
        mono_spec = (spec_l + spec_r) * 0.5
        chroma_inst = np.zeros(12, dtype=np.float32)
        chroma_bass = np.zeros(12, dtype=np.float32)
        harmonic_mask = (freqs >= 55.0) & (freqs <= 2000.0)
        h_freqs = freqs[harmonic_mask]
        h_mags = mono_spec[harmonic_mask]
        if len(h_freqs) > 0:
            midi = 69.0 + 12.0 * np.log2(h_freqs / 440.0)
            pcs = np.mod(np.round(midi).astype(np.int32), 12)
            weights = h_mags * h_mags
            np.add.at(chroma_inst, pcs, weights)
            bass_mask = h_freqs <= 220.0
            if np.any(bass_mask):
                np.add.at(chroma_bass, pcs[bass_mask], weights[bass_mask])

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

        self.note_hue = chroma_to_hue(chroma_inst, self.note_hue, 0.24)
        self.bass_note_hue = chroma_to_hue(chroma_bass, self.bass_note_hue, 0.18)

        inst_sum = float(np.sum(chroma_inst))
        if inst_sum > 1e-8:
            chroma_norm = chroma_inst / inst_sum
            self.chroma_long = self.chroma_long * (1.0 - dt * 0.14) + chroma_norm * (dt * 0.14)
            if float(np.sum(self.chroma_long)) > 0.05:
                c_std = self.chroma_long.std()
                if c_std > 1e-6:
                    c_z = (self.chroma_long - self.chroma_long.mean()) / c_std
                    best_corr, best_pc, best_maj = -999.0, 0, True
                    for pc in range(12):
                        shifted = np.roll(c_z, -pc)
                        cm = float(np.dot(shifted, PROF_MAJ))
                        cn = float(np.dot(shifted, PROF_MIN))
                        if cm > best_corr:
                            best_corr, best_pc, best_maj = cm, pc, True
                        if cn > best_corr:
                            best_corr, best_pc, best_maj = cn, pc, False
                    tgt_kh = float(COF_HUES[best_pc])
                    dk = (tgt_kh - self.key_hue + 0.5) % 1.0 - 0.5
                    self.key_hue = (self.key_hue + dk * 0.08) % 1.0
                    self.key_valence = self.key_valence * 0.92 + (1.0 if best_maj else 0.0) * 0.08
                    self.key_label = f"{NOTE_NAMES[best_pc]} {'MAJ' if best_maj else 'MIN'}"


class UnifiedAudioEngine(_DSPAnalyzerMixin):
    def __init__(self):
        self._init_dsp()
        self.pa = pa.PyAudio() if HAS_PYAUDIO else None
        self.pa_lock = threading.RLock()
        self.devices = []
        self.active_device_index = None
        self.follow_system_default = True
        self.output_switch_gen = 0
        self.last_default_endpoint_id = _get_windows_default_render_endpoint_id()
        self.loopback_stream = None
        self.lock = threading.Lock()

        # Mode: "live" | "stem" | "direct"
        self.mode = "live"
        self.gain_multiplier = 1.2

        # Shared Visual Output State
        self.is_silent = True
        self.activity = 0.0
        self.is_speech_only = False
        self.beat_count = 0

        self.bass_pulse = 0.0
        self.bass_sustain = 0.0
        self.bass_pan = 0.0
        self.bass_onset = 0.0

        self.perc_energy = 0.0
        self.perc_pan = 0.0
        self.perc_width = 0.0
        self.kick_hit = 0.0
        self.snare_hit = 0.0
        self.hihat_hit = 0.0

        self.voice_energy = 0.0
        self.voice_pan = 0.0
        self.voice_width = 0.0

        self.strings_energy = 0.0
        self.strings_pan = 0.0
        self.strings_width = 0.0

        self.guitar_energy = 0.0
        self.guitar_pan = 0.0
        self.guitar_width = 0.0

        self.piano_energy = 0.0
        self.piano_pan = 0.0
        self.piano_width = 0.0

        self.note_hue = 0.55
        self.bass_note_hue = 0.62
        self.key_hue = 0.58
        self.key_valence = 0.5
        self.key_label = ""
        self.media_info = ""
        self.last_media_info = ""

        # Playback state (shared by "stem" and "direct" modes)
        self.playback_lock = threading.Lock()
        self.playback_stop_flag = False
        self.playback_thread = None
        self.is_paused = True
        self.playback_time = 0.0
        self.playback_duration = 0.0
        self.track_name = ""

        # 6-Stem streaming state
        self.active_stem_id = ""
        self.stem_timeline = None
        self.stem_files = {}
        self.available_stems = list(STEM_KEYS)
        self.other_label = "other"
        self.stem_enabled = {k: True for k in STEM_KEYS}
        self.stem_sr = 44100
        self.stem_total_samples = 0
        self.stem_sample_pos = 0
        self.stem_seek_dirty = False

        # Direct File state
        self.direct_sf = None
        self.direct_temp_path = None
        self.direct_sr = 44100
        self.direct_total_samples = 0
        self.direct_sample_pos = 0
        self.direct_seek_dirty = False
        self.direct_stem_hint = ""

        self.last_update = time.perf_counter()

        if self.pa:
            self.refresh_devices()
        if sys.platform == "win32":
            threading.Thread(target=self._poll_windows_media_loop, daemon=True).start()
            if HAS_PYAUDIO:
                threading.Thread(target=self._watch_default_audio_loop, daemon=True).start()

    def _watch_default_audio_loop(self):
        """Automatically detects Windows default audio output changes (e.g. Speakers <-> Headphones)."""
        while True:
            time.sleep(1.0)
            try:
                cur_id = _get_windows_default_render_endpoint_id()
                if cur_id and cur_id != self.last_default_endpoint_id:
                    self.last_default_endpoint_id = cur_id
                    logger.info("Cambio dispositivo audio predefinito Windows rilevato: aggiornamento automatico...")
                    self._handle_system_audio_change()
            except Exception as e:
                logger.warning(f"Errore watcher audio predefinito: {e}")

    def _handle_system_audio_change(self):
        # Signal any active playback loop (6-stem / direct) to reopen output stream on new default
        self.output_switch_gen += 1
        with self.lock:
            self._close_loopback()
        time.sleep(0.18)

        with self.pa_lock:
            try:
                if self.pa is not None:
                    self.pa.terminate()
            except Exception:
                pass
            try:
                self.pa = pa.PyAudio() if HAS_PYAUDIO else None
            except Exception as e:
                logger.warning(f"Errore re-init PyAudio: {e}")
                self.pa = None
                return

            self.refresh_devices(force_default=self.follow_system_default)

    # === WASAPI LOOPBACK (LIVE 0ms) ===
    def refresh_devices(self, force_default=False):
        with self.pa_lock:
            if not self.pa:
                return
            self.devices = []
            try:
                wasapi_info = self.pa.get_host_api_info_by_type(pa.paWASAPI)
                default_out = self.pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
                default_name = default_out["name"]
            except Exception:
                default_name = ""

            try:
                for dev in self.pa.get_loopback_device_info_generator():
                    self.devices.append({
                        "index": dev["index"],
                        "name": dev["name"],
                        "sampleRate": int(dev["defaultSampleRate"]),
                        "channels": int(dev["maxInputChannels"]),
                        "isDefault": dev["name"].startswith(default_name) if default_name else False,
                    })
            except Exception as e:
                logger.warning(f"Loopback devices non disponibili: {e}")

            if self.devices and (self.active_device_index is None or force_default):
                default_dev = next((d for d in self.devices if d["isDefault"]), self.devices[0])
                self._open_loopback(default_dev["index"])

    def _close_loopback(self):
        if self.loopback_stream is not None:
            try:
                self.loopback_stream.stop_stream()
                self.loopback_stream.close()
            except Exception:
                pass
            self.loopback_stream = None

    def _open_loopback(self, index):
        if not self.pa:
            return False
        dev_info = next((d for d in self.devices if d["index"] == index), None)
        if not dev_info:
            return False
        with self.lock:
            self._close_loopback()
            self.active_device_index = index
            self.sample_rate = dev_info["sampleRate"]
            self.loopback_channels = max(1, dev_info["channels"])
            self._reset_dsp_buffers()
            try:
                self.loopback_stream = self.pa.open(
                    format=pa.paFloat32,
                    channels=self.loopback_channels,
                    rate=self.sample_rate,
                    input=True,
                    input_device_index=index,
                    frames_per_buffer=512,
                    stream_callback=self._loopback_callback,
                )
                self.loopback_stream.start_stream()
                return True
            except Exception as e:
                logger.warning(f"Errore apertura loopback {index}: {e}")
                return False

    def _loopback_callback(self, in_data, frame_count, time_info, status):
        if self.mode != "live":
            return (None, pa.paContinue)
        samples = np.frombuffer(in_data, dtype=np.float32)
        if self.loopback_channels >= 2:
            reshaped = samples.reshape(-1, self.loopback_channels)
            self._push_stereo_samples(reshaped[:, 0], reshaped[:, 1])
        else:
            self._push_stereo_samples(samples, samples)
        return (None, pa.paContinue)

    def select_live_device(self, index):
        idx = int(index)
        self.set_mode_live()
        if idx < 0:
            self.follow_system_default = True
            self.refresh_devices(force_default=True)
            return True
        self.follow_system_default = False
        return self._open_loopback(idx)

    def set_mode_live(self):
        self.stop_file_playback()
        self.mode = "live"
        self.track_name = ""
        self.playback_time = 0.0
        self.playback_duration = 0.0
        self.is_paused = True
        self._reset_dsp_buffers()
        if self.active_device_index is not None and self.loopback_stream is None:
            self._open_loopback(self.active_device_index)

    # === OUTPUT STREAM HELPER FOR PYTHON PLAYBACK ===
    def _open_output_stream(self, source_sr):
        if not self.pa:
            raise RuntimeError("PyAudio non disponibile su questo sistema.")
        try:
            wasapi = self.pa.get_host_api_info_by_type(pa.paWASAPI)
            out_idx = wasapi["defaultOutputDevice"]
            dev_info = self.pa.get_device_info_by_index(out_idx)
            dev_sr = int(dev_info["defaultSampleRate"])
        except Exception:
            out_idx = None
            dev_sr = source_sr

        for try_sr in (source_sr, dev_sr, 48000, 44100):
            try:
                stream = self.pa.open(
                    format=pa.paFloat32,
                    channels=2,
                    rate=int(try_sr),
                    output=True,
                    output_device_index=out_idx,
                    frames_per_buffer=1024,
                )
                return stream, int(try_sr)
            except Exception:
                continue
        raise RuntimeError("Impossibile aprire il dispositivo di uscita audio.")

    @staticmethod
    def _resample_stereo(block, src_sr, dst_sr):
        if src_sr == dst_sr or len(block) == 0:
            return block
        out_len = max(1, int(round(len(block) * dst_sr / src_sr)))
        x_old = np.linspace(0.0, 1.0, len(block), endpoint=False)
        x_new = np.linspace(0.0, 1.0, out_len, endpoint=False)
        l = np.interp(x_new, x_old, block[:, 0]).astype(np.float32)
        r = np.interp(x_new, x_old, block[:, 1]).astype(np.float32)
        return np.column_stack((l, r))

    def stop_file_playback(self):
        self.playback_stop_flag = True
        t = self.playback_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.5)
        self.playback_thread = None
        with self.playback_lock:
            for f in self.stem_files.values():
                try:
                    f.close()
                except Exception:
                    pass
            self.stem_files.clear()
            self.stem_seek_dirty = False
            if self.direct_sf is not None:
                try:
                    self.direct_sf.close()
                except Exception:
                    pass
                self.direct_sf = None
            if self.direct_temp_path:
                try:
                    if os.path.isfile(self.direct_temp_path):
                        os.remove(self.direct_temp_path)
                except Exception:
                    pass
                self.direct_temp_path = None
            self.direct_total_samples = 0
            self.direct_sample_pos = 0
            self.direct_seek_dirty = False

    # === MODE: 6-STEM STREAMING PLAYBACK ===
    def load_and_play_stem(self, track_id, track_dir, track_name):
        self.stop_file_playback()
        tl_path = os.path.join(track_dir, "timeline.json")
        with open(tl_path, "r", encoding="utf-8") as f:
            timeline = json.load(f)

        files = {}
        available = []
        other_label = ""
        try:
            for k in ("drums", "bass", "vocals", "guitar", "piano"):
                wav_path = os.path.join(track_dir, f"{k}.wav")
                if os.path.isfile(wav_path):
                    files[k] = sf.SoundFile(wav_path, mode="r")
                    available.append(k)
            for extra in ("strings", "brass", "synth", "other"):
                wav_path = os.path.join(track_dir, f"{extra}.wav")
                if os.path.isfile(wav_path):
                    files["other"] = sf.SoundFile(wav_path, mode="r")
                    available.append("other")
                    other_label = extra
                    break
            if not files:
                raise RuntimeError("Nessun file WAV trovato nella cartella.")
        except Exception as e:
            for f in files.values():
                try:
                    f.close()
                except Exception:
                    pass
            raise RuntimeError(f"Errore apertura WAV: {e}")

        first_sf = next(iter(files.values()))
        sr = first_sf.samplerate
        total_samples = min(len(f) for f in files.values())

        with self.playback_lock:
            self.mode = "stem"
            self.active_stem_id = track_id
            self.track_name = track_name
            self.stem_timeline = timeline
            self.stem_files = files
            self.available_stems = available
            self.other_label = other_label
            self.stem_sr = sr
            self.stem_total_samples = total_samples
            self.stem_sample_pos = 0
            self.stem_seek_dirty = False
            self.playback_time = 0.0
            self.playback_duration = round(total_samples / sr, 3)
            self.stem_enabled = {k: (k in available) for k in STEM_KEYS}
            self.key_hue = timeline.get("keyHue", 0.58)
            self.key_valence = timeline.get("keyValence", 0.5)
            self.key_label = timeline.get("keyLabel", "")
            self.is_paused = False
            self.playback_stop_flag = False

        self.playback_thread = threading.Thread(target=self._stem_playback_loop, daemon=True)
        self.playback_thread.start()

    def _stem_playback_loop(self):
        out_stream = None
        try:
            cur_gen = self.output_switch_gen
            with self.pa_lock:
                out_stream, out_sr = self._open_output_stream(self.stem_sr)
            block_size = 1024
            while not self.playback_stop_flag:
                if self.output_switch_gen != cur_gen:
                    if out_stream is not None:
                        try:
                            out_stream.stop_stream()
                            out_stream.close()
                        except Exception:
                            pass
                        out_stream = None
                    time.sleep(0.25)
                    cur_gen = self.output_switch_gen
                    with self.pa_lock:
                        out_stream, out_sr = self._open_output_stream(self.stem_sr)
                    continue
                with self.playback_lock:
                    if self.mode != "stem" or not self.stem_files:
                        break
                    if self.is_paused:
                        paused = True
                        mix = None
                    else:
                        paused = False
                        pos = self.stem_sample_pos
                        total = self.stem_total_samples
                        if pos >= total:
                            self.is_paused = True
                            self.stem_sample_pos = total
                            self.playback_time = self.playback_duration
                            paused = True
                            mix = None
                        else:
                            enabled = dict(self.stem_enabled)
                            need_seek = self.stem_seek_dirty
                            if need_seek:
                                self.stem_seek_dirty = False
                            mix = None
                            read_n = 0
                            for k, sf_obj in self.stem_files.items():
                                if need_seek:
                                    sf_obj.seek(pos)
                                chunk = sf_obj.read(block_size, dtype="float32", always_2d=True)
                                if len(chunk) > read_n:
                                    read_n = len(chunk)
                                if not enabled.get(k, True):
                                    continue
                                if mix is None:
                                    mix = chunk.copy()
                                else:
                                    n = min(len(mix), len(chunk))
                                    mix[:n] += chunk[:n]
                            if read_n == 0:
                                self.is_paused = True
                                self.stem_sample_pos = total
                                self.playback_time = self.playback_duration
                                paused = True
                                mix = None
                            else:
                                if mix is None:
                                    mix = np.zeros((min(block_size, total - pos), 2), dtype=np.float32)
                                if mix.shape[1] == 1:
                                    mix = np.column_stack((mix[:, 0], mix[:, 0]))
                                else:
                                    mix = mix[:, :2]
                                mix = np.clip(mix, -1.0, 1.0)
                                self.stem_sample_pos = pos + len(mix)
                                self.playback_time = self.stem_sample_pos / max(1, self.stem_sr)

                if paused or mix is None:
                    time.sleep(0.025)
                    continue

                out_block = self._resample_stereo(mix, self.stem_sr, out_sr)
                out_stream.write(np.ascontiguousarray(out_block, dtype=np.float32).tobytes())
        except Exception as e:
            logger.exception(f"Errore playback 6-stem: {e}")
        finally:
            if out_stream is not None:
                try:
                    out_stream.stop_stream()
                    out_stream.close()
                except Exception:
                    pass

    # === MODE: DIRECT FILE PLAYBACK ===
    def load_and_play_direct(self, file_path, display_name, cleanup_source=False):
        self.stop_file_playback()
        ext = os.path.splitext(file_path)[1].lower()
        sf_obj = None
        temp_wav = None

        if ext in (".wav", ".flac", ".ogg"):
            try:
                sf_obj = sf.SoundFile(file_path, mode="r")
                if cleanup_source:
                    temp_wav = file_path
            except Exception:
                sf_obj = None

        if sf_obj is None:
            ffmpeg_bin = find_ffmpeg_tool("ffmpeg") or "ffmpeg"
            temp_wav = os.path.join(tempfile.gettempdir(), f"aether_direct_{uuid.uuid4().hex}.wav")
            cmd = [
                ffmpeg_bin,
                "-v", "error",
                "-y",
                "-i", file_path,
                "-acodec", "pcm_s16le",
                "-ac", "2",
                "-ar", "44100",
                temp_wav,
            ]
            try:
                subprocess.run(
                    cmd,
                    capture_output=True,
                    check=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
                )
                sf_obj = sf.SoundFile(temp_wav, mode="r")
            except Exception as e:
                if os.path.isfile(temp_wav):
                    try:
                        os.remove(temp_wav)
                    except Exception:
                        pass
                raise RuntimeError(f"Errore decodifica audio diretto: {e}")
            finally:
                if cleanup_source and os.path.isfile(file_path):
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass

        sr = sf_obj.samplerate
        total_samples = len(sf_obj)

        lower = display_name.lower()
        hint = ""
        for k in STEM_KEYS:
            if lower.startswith(k) or f"_{k}" in lower or f"-{k}" in lower:
                hint = k
                break

        with self.playback_lock:
            self._reset_dsp_buffers()
            self.sample_rate = sr
            self.mode = "direct"
            self.track_name = display_name
            self.direct_sf = sf_obj
            self.direct_temp_path = temp_wav
            self.direct_sr = sr
            self.direct_total_samples = total_samples
            self.direct_sample_pos = 0
            self.direct_seek_dirty = False
            self.direct_stem_hint = hint
            self.playback_time = 0.0
            self.playback_duration = round(total_samples / max(1, sr), 3)
            self.is_paused = False
            self.playback_stop_flag = False

        self.playback_thread = threading.Thread(target=self._direct_playback_loop, daemon=True)
        self.playback_thread.start()

    def _direct_playback_loop(self):
        out_stream = None
        try:
            cur_gen = self.output_switch_gen
            with self.pa_lock:
                out_stream, out_sr = self._open_output_stream(self.direct_sr)
            block_size = 1024
            while not self.playback_stop_flag:
                if self.output_switch_gen != cur_gen:
                    if out_stream is not None:
                        try:
                            out_stream.stop_stream()
                            out_stream.close()
                        except Exception:
                            pass
                        out_stream = None
                    time.sleep(0.25)
                    cur_gen = self.output_switch_gen
                    with self.pa_lock:
                        out_stream, out_sr = self._open_output_stream(self.direct_sr)
                    continue
                with self.playback_lock:
                    if self.mode != "direct" or self.direct_sf is None:
                        break
                    if self.is_paused:
                        paused = True
                        chunk = None
                    else:
                        paused = False
                        pos = self.direct_sample_pos
                        total = self.direct_total_samples
                        if pos >= total:
                            self.is_paused = True
                            self.direct_sample_pos = total
                            self.playback_time = self.playback_duration
                            paused = True
                            chunk = None
                        else:
                            if self.direct_seek_dirty:
                                self.direct_sf.seek(pos)
                                self.direct_seek_dirty = False
                            chunk = self.direct_sf.read(block_size, dtype="float32", always_2d=True)
                            if len(chunk) == 0:
                                self.is_paused = True
                                self.direct_sample_pos = total
                                self.playback_time = self.playback_duration
                                paused = True
                                chunk = None
                            else:
                                if chunk.shape[1] == 1:
                                    chunk = np.column_stack((chunk[:, 0], chunk[:, 0]))
                                else:
                                    chunk = chunk[:, :2]
                                read_n = len(chunk)
                                self.direct_sample_pos = pos + read_n
                                self.playback_time = self.direct_sample_pos / max(1, self.direct_sr)
                                self._push_stereo_samples(chunk[:, 0], chunk[:, 1])

                if paused or chunk is None:
                    time.sleep(0.025)
                    continue

                out_block = self._resample_stereo(chunk, self.direct_sr, out_sr)
                out_stream.write(np.ascontiguousarray(out_block, dtype=np.float32).tobytes())
        except Exception as e:
            logger.exception(f"Errore playback file diretto: {e}")
        finally:
            if out_stream is not None:
                try:
                    out_stream.stop_stream()
                    out_stream.close()
                except Exception:
                    pass

    # === PLAYBACK TRANSPORT COMMANDS ===
    def play(self):
        with self.playback_lock:
            if self.mode == "stem" and self.stem_sample_pos >= self.stem_total_samples:
                self.stem_sample_pos = 0
                self.stem_seek_dirty = True
                self.playback_time = 0.0
            elif self.mode == "direct" and self.direct_sf is not None and self.direct_sample_pos >= self.direct_total_samples:
                self.direct_sample_pos = 0
                self.direct_seek_dirty = True
                self.playback_time = 0.0
            self.is_paused = False

    def pause(self):
        with self.playback_lock:
            self.is_paused = True

    def toggle_play(self):
        with self.playback_lock:
            paused = self.is_paused
        if paused:
            self.play()
        else:
            self.pause()

    def seek(self, sec):
        with self.playback_lock:
            sec = max(0.0, min(self.playback_duration, float(sec)))
            if self.mode == "stem":
                self.stem_sample_pos = min(self.stem_total_samples, int(sec * self.stem_sr))
                self.stem_seek_dirty = True
                self.playback_time = self.stem_sample_pos / max(1, self.stem_sr)
            elif self.mode == "direct" and self.direct_sf is not None:
                self.direct_sample_pos = min(self.direct_total_samples, int(sec * self.direct_sr))
                self.direct_seek_dirty = True
                self.playback_time = self.direct_sample_pos / max(1, self.direct_sr)

    def toggle_stem(self, key):
        if key not in self.stem_enabled:
            return
        with self.playback_lock:
            if self.mode == "stem" and key not in self.available_stems:
                return
            self.stem_enabled[key] = not self.stem_enabled[key]

    def solo_stem(self, key):
        if key not in self.stem_enabled:
            return
        with self.playback_lock:
            if self.mode == "stem" and key not in self.available_stems:
                return
            avail = set(self.available_stems) if self.mode == "stem" else set(STEM_KEYS)
            enabled_count = sum(1 for k, v in self.stem_enabled.items() if v and k in avail)
            if enabled_count == 1 and self.stem_enabled[key]:
                for k in STEM_KEYS:
                    self.stem_enabled[k] = (k in avail)
            else:
                for k in STEM_KEYS:
                    self.stem_enabled[k] = (k == key)

    def reset_stems(self):
        with self.playback_lock:
            avail = set(self.available_stems) if self.mode == "stem" else set(STEM_KEYS)
            for k in STEM_KEYS:
                self.stem_enabled[k] = (k in avail)

    # === 60 HZ VISUAL FRAME COMPUTATION ===
    def compute_frame(self):
        now = time.perf_counter()
        dt = min(0.05, max(0.001, now - self.last_update))
        self.last_update = now

        if self.mode == "stem" and self.stem_timeline is not None:
            with self.playback_lock:
                paused = self.is_paused
                cur_t = self.playback_time
                en = dict(self.stem_enabled)
                tl = self.stem_timeline

            if paused:
                self.is_silent = True
                self.activity = max(0.0, self.activity - dt * 4.5)
                self.kick_hit = self.snare_hit = self.hihat_hit = self.bass_onset = 0.0
                return self.to_payload()

            fps = tl.get("fps", 60)
            length = max(1, tl.get("length", 1))
            idx = min(length - 1, max(0, int(cur_t * fps)))
            g = self.gain_multiplier

            voc = min(1.2, (tl["vocals"]["e"][idx] or 0.0) * g) if en["vocals"] else 0.0
            drm = min(1.2, (tl["drums"]["e"][idx] or 0.0) * g) if en["drums"] else 0.0
            bas = min(1.2, (tl["bass"]["e"][idx] or 0.0) * g) if en["bass"] else 0.0
            gtr = min(1.2, (tl["guitar"]["e"][idx] or 0.0) * g) if en["guitar"] else 0.0
            pno = min(1.2, (tl["piano"]["e"][idx] or 0.0) * g) if en["piano"] else 0.0
            oth = min(1.2, (tl["other"]["e"][idx] or 0.0) * g) if en["other"] else 0.0

            k_hit = min(1.0, (tl["drums"].get("kick", [0])[idx] or 0.0) * g) if en["drums"] else 0.0
            s_hit = min(1.0, (tl["drums"].get("snare", [0])[idx] or 0.0) * g) if en["drums"] else 0.0
            h_hit = min(1.0, (tl["drums"].get("hihat", [0])[idx] or 0.0) * g) if en["drums"] else 0.0
            b_on = min(1.0, (tl["bass"]["p"][idx] or 0.0) * g) if en["bass"] else 0.0

            if (voc + drm + bas + gtr + pno + oth) < 0.004:
                self.is_silent = True
                self.activity = max(0.0, self.activity - dt * 4.0)
            else:
                self.is_silent = False
                self.activity = min(1.0, self.activity + dt * 10.0)

            self.is_speech_only = False
            self.bass_sustain = bas
            self.bass_pulse = k_hit
            self.bass_onset = b_on
            self.bass_pan = tl["bass"]["pan"][idx] or 0.0

            self.perc_energy = drm
            self.kick_hit = k_hit
            self.snare_hit = s_hit
            self.hihat_hit = h_hit
            self.perc_pan = tl["drums"]["pan"][idx] or 0.0
            self.perc_width = tl["drums"]["w"][idx] or 0.0

            self.voice_energy = voc
            self.voice_pan = tl["vocals"]["pan"][idx] or 0.0
            self.voice_width = tl["vocals"]["w"][idx] or 0.0

            self.guitar_energy = gtr
            self.guitar_pan = tl["guitar"]["pan"][idx] or 0.0
            self.guitar_width = tl["guitar"]["w"][idx] or 0.0

            self.piano_energy = pno
            self.piano_pan = tl["piano"]["pan"][idx] or 0.0
            self.piano_width = tl["piano"]["w"][idx] or 0.0

            self.strings_energy = oth
            self.strings_pan = tl["other"]["pan"][idx] or 0.0
            self.strings_width = tl["other"]["w"][idx] or 0.0

            nh = tl.get("noteHue", [])
            bh = tl.get("bassNoteHue", [])
            if idx < len(nh):
                self.note_hue = nh[idx]
            if idx < len(bh):
                self.bass_note_hue = bh[idx]
            return self.to_payload()

        if self.mode == "direct":
            if self.is_paused:
                self.is_silent = True
                self.activity = max(0.0, self.activity - dt * 4.5)
                self.kick_hit = self.snare_hit = self.hihat_hit = self.bass_onset = 0.0
                return self.to_payload()
            self._run_dsp_frame(dt, now, stem_hint=self.direct_stem_hint)
            return self.to_payload()

        # Live Mode
        if self.loopback_stream is None or not self.loopback_stream.is_active():
            self.is_silent = True
            self.activity = max(0.0, self.activity - dt * 3.5)
            return self.to_payload()

        if self.media_info != self.last_media_info:
            self.last_media_info = self.media_info
            self.chroma_long *= 0.25

        self._run_dsp_frame(dt, now, stem_hint="")
        return self.to_payload()

    def to_payload(self):
        active_dev = next((d for d in self.devices if d["index"] == self.active_device_index), None)
        return {
            "type": "frame",
            "mode": self.mode,
            "isStemMode": self.mode == "stem",
            "isSilent": self.is_silent,
            "activity": round(self.activity, 3),
            "isSpeechOnly": self.is_speech_only,
            "beatCount": self.beat_count,
            "trackName": self.track_name,
            "activeStemId": self.active_stem_id if self.mode == "stem" else "",
            "directStemHint": self.direct_stem_hint if self.mode == "direct" else "",
            "isPaused": False if self.mode == "live" else self.is_paused,
            "playbackTime": round(self.playback_time, 3),
            "playbackDuration": round(self.playback_duration, 3),
            "availableStems": self.available_stems if self.mode == "stem" else list(STEM_KEYS),
            "otherLabel": self.other_label if self.mode == "stem" else "",
            "stemEnabled": dict(self.stem_enabled),
            "bassPulse": round(self.bass_pulse, 3),
            "bassSustain": round(self.bass_sustain, 3),
            "bassPan": round(self.bass_pan, 3),
            "bassOnset": round(self.bass_onset, 3),
            "percEnergy": round(self.perc_energy, 3),
            "percPan": round(self.perc_pan, 3),
            "percWidth": round(self.perc_width, 3),
            "kickHit": round(self.kick_hit, 3),
            "snareHit": round(self.snare_hit, 3),
            "hihatHit": round(self.hihat_hit, 3),
            "voiceEnergy": round(self.voice_energy, 3),
            "voicePan": round(self.voice_pan, 3),
            "voiceWidth": round(self.voice_width, 3),
            "stringsEnergy": round(self.strings_energy, 3),
            "stringsPan": round(self.strings_pan, 3),
            "stringsWidth": round(self.strings_width, 3),
            "guitarEnergy": round(self.guitar_energy, 3),
            "guitarPan": round(self.guitar_pan, 3),
            "guitarWidth": round(self.guitar_width, 3),
            "pianoEnergy": round(self.piano_energy, 3),
            "pianoPan": round(self.piano_pan, 3),
            "pianoWidth": round(self.piano_width, 3),
            "noteHue": round(self.note_hue, 4),
            "bassNoteHue": round(self.bass_note_hue, 4),
            "keyHue": round(self.key_hue, 4),
            "keyValence": round(self.key_valence, 3),
            "keyLabel": self.key_label,
            "activeDevice": active_dev,
            "followDefault": self.follow_system_default,
            "devices": self.devices,
            "mediaInfo": self.media_info,
        }

    def _poll_windows_media_loop(self):
        ps_script = (
            "$ErrorActionPreference='SilentlyContinue';"
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
            "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0];"
            "function Await($WinRtTask, $ResultType) { $netTask = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask)); $netTask.Wait(-1) | Out-Null; $netTask.Result };"
            "[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null;"
            "$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]);"
            "$cur = $mgr.GetCurrentSession();"
            "if ($cur) { $info = Await ($cur.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]);"
            "Write-Output ($cur.SourceAppUserModelId + '|' + $info.Artist + ' - ' + $info.Title) }"
        )
        while True:
            if self.mode != "live" or (self.is_silent and self.silence_elapsed > 3.0):
                time.sleep(1.5)
                continue
            try:
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
                )
                line = res.stdout.strip()
                if "|" in line:
                    app_id, title = line.split("|", 1)
                    app_clean = app_id.split("!")[0].split(".")[-1].replace("exe", "").strip(" .")
                    self.media_info = f"{app_clean}: {title}".strip(" :-")
                else:
                    self.media_info = ""
            except Exception:
                pass
            time.sleep(4.0)
