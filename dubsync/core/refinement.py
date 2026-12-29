"""Bounded fine audio-visual refinement for already-validated coarse alignments.

Coarse perceptual-hash matching operates on a 0.5-2.5 s frame grid and can
miss sub-interval offsets or subtle fps drift (such as 23.976 vs 24.000 fps).
This module refines only *safe* coarse alignments using, in order:

1. Cross-correlated audio windows (GCC-PHAT on shared M&E/SFX/music, with an
   in-memory Pass 2 that compensates for estimated drift slope).
2. In-memory 100 Hz RMS log-energy envelope correlation as a fallback when
   raw waveform phase is smeared (e.g. heavy drift or re-encoding); if it
   finds a slope estimate, GCC-PHAT Pass 2 is retried with that slope.
3. Dense 12 fps visual cut-profile + pHash refinement when audio cannot
   produce a trustworthy fit (silent, replaced soundtrack, or missing audio).

Every refined candidate must pass a visual cross-check against the coarse
frame samples and remain ``safe_for_automatic_export``; otherwise the
original alignment result is returned unchanged.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
import math
import os
import shutil
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

import numpy as np

from .models import AlignmentResult, Anchor, MediaInfo, TimelineSegment, validate_timeline_layout
from .network import is_network_path
from .performance import _cpu_count
from .probe import MediaToolError, choose_default_audio

if TYPE_CHECKING:
    from .alignment import FrameSample
    from .alignment_diagnostics import AlignmentDiagnostic

_AUDIO_SR = 8000
_ENV_HZ = 100
_VISUAL_FPS = 12
_VISUAL_FRAME_BYTES = 32 * 32


def _check_cancelled(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        from .alignment import AlignmentError
        raise AlignmentError("Videoanalyse abgebrochen.")


def _run_ffmpeg_bytes(cmd: list[str], *, cancel_event=None, timeout: float = 15.0) -> bytes | None:
    """Run FFmpeg and capture stdout while honoring cancellation and timeout."""
    _check_cancelled(cancel_event)
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        return None
    deadline = time.monotonic() + timeout
    stdout_chunks: list[bytes] = []
    # Use Popen.communicate with short poll intervals so cancellation stops
    # decoding promptly without risking pipe buffer deadlocks.
    try:
        while True:
            _check_cancelled(cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.communicate()
                return None
            try:
                out, _err = proc.communicate(timeout=min(0.25, remaining))
                stdout_chunks.append(out)
                break
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
        raise
    if proc.returncode != 0:
        return None
    return b"".join(stdout_chunks)


def _extract_audio_window(
    ffmpeg: str, path: str, audio_ordinal: int,
    win_start: float, win_end: float, *,
    sr: int = _AUDIO_SR, cancel_event=None, timeout: float = 15.0,
) -> np.ndarray:
    """Extract mono float32 PCM aligned accurately to container PTS."""
    start = max(0.0, float(win_start))
    end = float(win_end)
    if end <= start + 0.05:
        return np.empty(0, dtype=np.float32)
    seek_start = 0.0 if start <= 2.5 else max(0.0, start - 2.0)
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    if seek_start == 0.0:
        # Preserve any positive container audio start_time relative to PTS 0.
        af = (
            f"aresample={sr}:first_pts=0,"
            f"atrim=start={start:.6f}:end={end:.6f},asetpts=PTS-STARTPTS"
        )
    else:
        # Never apply first_pts=0 after a non-zero -ss -copyts seek, or FFmpeg
        # will prepend seek_start seconds of silence.
        cmd += ["-ss", f"{seek_start:.3f}", "-copyts"]
        af = (
            f"atrim=start={start:.6f}:end={end:.6f},"
            f"asetpts=PTS-STARTPTS,aresample={sr}"
        )
    cmd += [
        "-i", path, "-vn", "-sn", "-dn", "-map", f"0:a:{audio_ordinal}",
        "-af", af, "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1",
    ]
    raw = _run_ffmpeg_bytes(cmd, cancel_event=cancel_event, timeout=timeout)
    if not raw or len(raw) < 4:
        return np.empty(0, dtype=np.float32)
    usable = (len(raw) // 4) * 4
    return np.frombuffer(raw[:usable], dtype=np.float32).copy()


def _extract_visual_window(
    ffmpeg: str, path: str, win_start: float, win_end: float, *,
    fps: int = _VISUAL_FPS, cancel_event=None, timeout: float = 15.0,
) -> tuple[list[int], np.ndarray]:
    """Extract 32x32 grayscale pHashes and luminance cut differences."""
    from .alignment import perceptual_hash

    start = max(0.0, float(win_start))
    end = float(win_end)
    if end <= start + 0.5:
        return [], np.empty(0, dtype=np.float32)
    seek_start = 0.0 if start <= 3.0 else max(0.0, start - 3.0)
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    if seek_start > 0.0:
        cmd += ["-ss", f"{seek_start:.3f}", "-copyts"]
    vf = (
        f"trim=start={start:.6f}:end={end:.6f},"
        f"fps={fps}:start_time={start:.6f}:round=near,"
        "scale=32:32:flags=area,format=gray"
    )
    cmd += [
        "-i", path, "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", vf, "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
    ]
    raw = _run_ffmpeg_bytes(cmd, cancel_event=cancel_event, timeout=timeout)
    if not raw or len(raw) < _VISUAL_FRAME_BYTES * 4:
        return [], np.empty(0, dtype=np.float32)
    frame_count = len(raw) // _VISUAL_FRAME_BYTES
    frames = np.frombuffer(raw[:frame_count * _VISUAL_FRAME_BYTES], dtype=np.uint8).reshape(
        (frame_count, 32, 32)
    )
    hashes = [perceptual_hash(frames[i]) for i in range(frame_count)]
    diffs = np.mean(
        np.abs(frames[1:].astype(np.float32) - frames[:-1].astype(np.float32)),
        axis=(1, 2),
    )
    return hashes, diffs


def _resample_signal(signal: np.ndarray, slope: float) -> np.ndarray:
    if abs(slope - 1.0) <= 0.0002:
        return signal
    n_src = len(signal)
    n_dst = max(1, int(round(n_src * slope)))
    idx_new = np.arange(n_dst, dtype=np.float64) / slope
    idx_new = np.clip(idx_new, 0.0, max(0, n_src - 1))
    return np.interp(idx_new, np.arange(n_src, dtype=np.float64), signal).astype(np.float32)


def _parabolic_offset(values: np.ndarray, peak_idx: int, lo: int, hi: int) -> float:
    if peak_idx <= lo or peak_idx >= hi:
        return 0.0
    y_m1 = float(values[peak_idx - 1])
    y_0 = float(values[peak_idx])
    y_p1 = float(values[peak_idx + 1])
    denom = y_m1 - 2.0 * y_0 + y_p1
    if abs(denom) <= 1e-15:
        return 0.0
    return float(max(-0.5, min(0.5, 0.5 * (y_m1 - y_p1) / denom)))


def _measure_audio_lag_gcc(
    src_pcm: np.ndarray, tgt_pcm: np.ndarray,
    t_src: float, t_tgt_win_start: float, t_tgt_pred: float,
    search_margin: float, *, slope_est: float = 1.0, sr: int = _AUDIO_SR,
) -> tuple[float, float, float, float] | None:
    """Measure midpoint (x_k, y_k, snr, psr) via bandpass-weighted GCC-PHAT."""
    if len(src_pcm) < sr or len(tgt_pcm) < sr:
        return None
    if float(np.sqrt(np.mean(src_pcm * src_pcm))) < 1e-4:
        return None
    if float(np.sqrt(np.mean(tgt_pcm * tgt_pcm))) < 1e-4:
        return None
    src_scaled = _resample_signal(src_pcm, slope_est)
    if len(tgt_pcm) <= len(src_scaled) + 8:
        return None
    k_lo = max(0, int(math.floor((t_tgt_pred - search_margin - t_tgt_win_start) * sr)))
    k_hi = min(
        len(tgt_pcm) - len(src_scaled),
        int(math.ceil((t_tgt_pred + search_margin - t_tgt_win_start) * sr)),
    )
    if k_hi <= k_lo + 4:
        return None

    fft_len = 1 << (len(tgt_pcm) + len(src_scaled) - 1).bit_length()
    f_tgt = np.fft.rfft(tgt_pcm, fft_len)
    f_src = np.fft.rfft(src_scaled, fft_len)
    cross = f_tgt * np.conj(f_src)
    freqs = np.fft.rfftfreq(fft_len, d=1.0 / sr)
    band = (freqs >= 100.0) & (freqs <= 3800.0)
    if not np.any(band):
        return None
    mag = np.abs(cross)
    med_mag = float(np.median(mag[band]))
    eps = 1e-3 * med_mag + 1e-12
    weighted = np.zeros_like(cross)
    weighted[band] = cross[band] / (mag[band] + eps)
    gcc = np.fft.irfft(weighted, fft_len)

    window = gcc[k_lo:k_hi + 1]
    if len(window) < 16:
        return None
    rel_idx = int(np.argmax(window))
    peak = float(window[rel_idx])
    guard = max(1, int(round(0.050 * sr)))
    left_end = max(0, rel_idx - guard)
    right_start = min(len(window), rel_idx + guard + 1)
    if left_end == 0 and right_start >= len(window):
        return None
    outside = np.concatenate([window[:left_end], window[right_start:]])
    if len(outside) < 16:
        return None
    med = float(np.median(outside))
    mad_std = 1.4826 * float(np.median(np.abs(outside - med)))
    snr = (peak - med) / max(mad_std, 1e-12)
    second_peak = float(np.max(outside))
    psr = peak / max(second_peak, 1e-12)
    if not (math.isfinite(snr) and math.isfinite(psr)) or snr < 10.0 or psr < 1.8:
        return None

    delta_sub = _parabolic_offset(window, rel_idx, 0, len(window) - 1)
    lag_s = (k_lo + rel_idx + delta_sub) / float(sr)
    half_src_s = (len(src_pcm) / 2.0) / float(sr)
    x_k = t_src + half_src_s
    y_k = t_tgt_win_start + lag_s + half_src_s * slope_est
    return x_k, y_k, snr, psr


def _rms_log_envelope(pcm: np.ndarray, hop: int) -> np.ndarray:
    count = len(pcm) // hop
    if count < 8:
        return np.empty(0, dtype=np.float32)
    blocks = pcm[:count * hop].reshape((count, hop))
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    env = np.log1p(100.0 * rms)
    std = float(np.std(env))
    if std < 1e-6:
        return np.empty(0, dtype=np.float32)
    return ((env - float(np.mean(env))) / std).astype(np.float32)


def _measure_audio_lag_envelope(
    src_pcm: np.ndarray, tgt_pcm: np.ndarray,
    t_src: float, t_tgt_win_start: float, t_tgt_pred: float,
    search_margin: float, *, slope_est: float = 1.0,
    sr: int = _AUDIO_SR, env_hz: int = _ENV_HZ,
) -> tuple[float, float, float, float] | None:
    """Fallback 100 Hz RMS log-energy envelope correlation on extracted PCM."""
    if len(src_pcm) < sr or len(tgt_pcm) < sr:
        return None
    src_scaled = _resample_signal(src_pcm, slope_est)
    hop = max(1, sr // env_hz)
    ea = _rms_log_envelope(src_scaled, hop)
    eb = _rms_log_envelope(tgt_pcm, hop)
    if len(ea) < 40 or len(eb) <= len(ea) + 4:
        return None
    k_lo = max(0, int(math.floor((t_tgt_pred - search_margin - t_tgt_win_start) * env_hz)))
    k_hi = min(
        len(eb) - len(ea),
        int(math.ceil((t_tgt_pred + search_margin - t_tgt_win_start) * env_hz)),
    )
    if k_hi <= k_lo + 4:
        return None

    fft_len = 1 << (len(eb) + len(ea) - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(eb, fft_len) * np.conj(np.fft.rfft(ea, fft_len)), fft_len)
    window = corr[k_lo:k_hi + 1] / float(len(ea))
    if len(window) < 8:
        return None
    rel_idx = int(np.argmax(window))
    peak = float(window[rel_idx])
    if peak < 0.45:
        return None
    guard = max(1, int(round(0.250 * env_hz)))
    left_end = max(0, rel_idx - guard)
    right_start = min(len(window), rel_idx + guard + 1)
    if left_end == 0 and right_start >= len(window):
        return None
    outside = np.concatenate([window[:left_end], window[right_start:]])
    if len(outside) < 8:
        return None
    med = float(np.median(outside))
    mad_std = 1.4826 * float(np.median(np.abs(outside - med)))
    snr = (peak - med) / max(mad_std, 1e-12)
    second_peak = float(np.max(outside))
    psr = peak / max(second_peak, 1e-12) if second_peak > 0 else float("inf")
    if not math.isfinite(snr) or snr < 6.0 or psr < 1.5:
        return None

    delta_sub = _parabolic_offset(window, rel_idx, 0, len(window) - 1)
    lag_s = (k_lo + rel_idx + delta_sub) / float(env_hz)
    half_src_s = (len(src_pcm) / 2.0) / float(sr)
    x_k = t_src + half_src_s
    y_k = t_tgt_win_start + lag_s + half_src_s * slope_est
    return x_k, y_k, snr, psr


def _weighted_linear_fit(xs: np.ndarray, ys: np.ndarray, weights: np.ndarray) -> tuple[float, float]:
    w = np.maximum(weights, 1e-6)
    w_sum = float(np.sum(w))
    x_mean = float(np.sum(w * xs) / w_sum)
    y_mean = float(np.sum(w * ys) / w_sum)
    dx = xs - x_mean
    denom = float(np.sum(w * dx * dx))
    if denom <= 1e-12:
        return 1.0, float(np.median(ys - xs))
    slope = float(np.sum(w * dx * (ys - y_mean)) / denom)
    offset = y_mean - slope * x_mean
    return slope, offset


def _fit_affine_points(
    points: list[tuple[float, float, float, float]],
    coarse_slope: float, shared_span: float,
    *, inlier_tol: float, max_residual: float,
    allow_short_offset_only: bool = True,
) -> tuple[float, float, list[int], float] | None:
    """Robustly fit (slope, offset) from measured (x, y, snr, psr) window pairs."""
    if not points:
        return None
    xs = np.asarray([p[0] for p in points], dtype=np.float64)
    ys = np.asarray([p[1] for p in points], dtype=np.float64)
    ws = np.asarray([p[2] for p in points], dtype=np.float64)

    x_span = float(np.max(xs) - np.min(xs)) if len(xs) >= 2 else 0.0
    min_fit_span = max(12.0, min(30.0, shared_span * 0.35)) if shared_span < 90.0 else max(30.0, shared_span * 0.35)
    min_inlier_span = max(10.0, min(30.0, shared_span * 0.30)) if shared_span < 90.0 else max(30.0, shared_span * 0.30)
    if len(points) >= 3 and x_span >= min_fit_span:
        slopes = []
        min_dx = x_span * 0.25
        for i in range(len(points)):
            for j in range(i + 1, len(points)):
                dx = abs(xs[j] - xs[i])
                if dx >= min_dx:
                    slopes.append(float((ys[j] - ys[i]) / (xs[j] - xs[i])))
        if not slopes:
            return None
        s_init = float(np.median(slopes))
        if not (0.90 <= s_init <= 1.10) or abs(s_init - coarse_slope) > 0.015:
            return None
        b_init = float(np.median(ys - s_init * xs))
        residuals = np.abs(ys - (s_init * xs + b_init))
        inlier_idx = [int(i) for i in np.flatnonzero(residuals <= inlier_tol)]
        if len(inlier_idx) < 3 or len(inlier_idx) / len(points) < 0.6:
            return None
        in_x = xs[inlier_idx]
        if float(np.max(in_x) - np.min(in_x)) < min_inlier_span:
            return None
        slope, offset = _weighted_linear_fit(in_x, ys[inlier_idx], ws[inlier_idx])
        if not (0.90 <= slope <= 1.10) or abs(slope - coarse_slope) > 0.015:
            return None
        final_res = np.abs(ys[inlier_idx] - (slope * in_x + offset))
        max_err = float(np.max(final_res))
        if max_err > max_residual:
            return None
        rms = float(np.sqrt(np.mean(final_res * final_res)))
        return slope, offset, inlier_idx, rms

    if allow_short_offset_only and len(points) >= 2 and (x_span < min_fit_span or len(points) == 2):
        offsets = ys - coarse_slope * xs
        med_off = float(np.median(offsets))
        residuals = np.abs(offsets - med_off)
        inlier_idx = [int(i) for i in np.flatnonzero(residuals <= max_residual)]
        if len(inlier_idx) < 2 or len(inlier_idx) / len(points) < 0.6:
            return None
        off = float(np.median(offsets[inlier_idx]))
        final_res = np.abs(offsets[inlier_idx] - off)
        rms = float(np.sqrt(np.mean(final_res * final_res)))
        return coarse_slope, off, inlier_idx, rms
    return None


def _snap_unity_slope(
    slope: float, offset: float, points: list[tuple[float, float, float, float]],
    inlier_idx: list[int], source_duration: float,
) -> tuple[float, float]:
    """Snap negligible drift (<10 ms over full file) to exact 1.0 to skip atempo."""
    if abs(slope - 1.0) * max(source_duration, 1.0) < 0.010:
        xs = np.asarray([points[i][0] for i in inlier_idx], dtype=np.float64)
        ys = np.asarray([points[i][1] for i in inlier_idx], dtype=np.float64)
        return 1.0, float(np.median(ys - xs))
    return slope, offset


def _plan_audio_windows(
    shared_start: float, shared_end: float,
) -> tuple[list[float], float] | None:
    span = shared_end - shared_start
    if span < 10.0:
        return None
    if span >= 120.0:
        count, width = 9, 16.0
    elif span >= 40.0:
        count, width = 5, min(12.0, span / 5.0)
    else:
        count, width = 3, min(6.0, span / 3.0)
    pad = max(2.0, width * 0.5)
    lo = shared_start + pad
    hi = shared_end - pad - width
    if hi <= lo:
        lo = shared_start
        hi = max(shared_start, shared_end - width)
    if count == 1 or hi <= lo:
        return [lo], width
    starts = [lo + (hi - lo) * i / (count - 1) for i in range(count)]
    return starts, width


class _SharedCancelEvent:
    def __init__(self, external, local: threading.Event):
        self._external = external
        self._local = local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._external is not None and self._external.is_set())


def _measure_audio_windows(
    ffmpeg: str, source_path: str, target_path: str,
    src_ord: int, tgt_ord: int,
    coarse_slope: float, coarse_offset: float,
    target_duration: float, shared_start: float, shared_end: float,
    search_margin: float, *, cancel_event=None,
) -> tuple[list[dict[str, Any]], float]:
    plan = _plan_audio_windows(shared_start, shared_end)
    if plan is None:
        return [], 0.0
    starts, width = plan
    specs: list[tuple[int, float, float, float, float]] = []
    for idx, t_src in enumerate(starts):
        t_tgt_pred = coarse_slope * t_src + coarse_offset
        t_tgt_win_start = max(0.0, t_tgt_pred - search_margin)
        t_tgt_win_end = min(target_duration, t_tgt_pred + width * coarse_slope + search_margin)
        if t_tgt_win_end - t_tgt_win_start < width * 0.5:
            continue
        specs.append((idx, t_src, t_tgt_win_start, t_tgt_win_end, t_tgt_pred))
    if not specs:
        return [], width

    def fetch_pair(spec: tuple[int, float, float, float, float], stop_ev) -> tuple[int, dict[str, Any] | None]:
        idx, t_src, t_tgt_win_start, t_tgt_win_end, t_tgt_pred = spec
        _check_cancelled(stop_ev)
        src_pcm = _extract_audio_window(
            ffmpeg, source_path, src_ord, t_src, t_src + width,
            cancel_event=stop_ev,
        )
        if len(src_pcm) < _AUDIO_SR:
            return idx, None
        tgt_pcm = _extract_audio_window(
            ffmpeg, target_path, tgt_ord, t_tgt_win_start, t_tgt_win_end,
            cancel_event=stop_ev,
        )
        if len(tgt_pcm) <= len(src_pcm) // 2:
            return idx, None
        return idx, {
            "t_src": t_src,
            "t_tgt_win_start": t_tgt_win_start,
            "t_tgt_pred": t_tgt_pred,
            "src_pcm": src_pcm,
            "tgt_pcm": tgt_pcm,
        }

    workers = (1 if (is_network_path(source_path) or is_network_path(target_path))
               else min(6, len(specs), max(1, _cpu_count() - 1)))
    if workers <= 1:
        buffers: list[dict[str, Any]] = []
        for spec in specs:
            _idx, item = fetch_pair(spec, cancel_event)
            if item is not None:
                buffers.append(item)
        return buffers, width

    local_stop = threading.Event()
    stop_ev = _SharedCancelEvent(cancel_event, local_stop)
    collected: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dubsync-refine-aud") as ex:
        futures = [ex.submit(fetch_pair, spec, stop_ev) for spec in specs]
        try:
            for fut in as_completed(futures):
                idx, item = fut.result()
                if item is not None:
                    collected[idx] = item
        except BaseException:
            local_stop.set()
            raise
    return [collected[i] for i in sorted(collected)], width


def _fit_from_audio_buffers(
    buffers: list[dict[str, Any]],
    coarse_slope: float, shared_span: float, search_margin: float,
    source_duration: float,
) -> tuple[str, float, float, int, int, float] | None:
    """Return (method, slope, offset, accepted, inliers, rms_s) from extracted PCM buffers."""
    if not buffers:
        return None
    gcc_pts = []
    for buf in buffers:
        hit = _measure_audio_lag_gcc(
            buf["src_pcm"], buf["tgt_pcm"], buf["t_src"],
            buf["t_tgt_win_start"], buf["t_tgt_pred"], search_margin,
            slope_est=coarse_slope,
        )
        if hit is not None:
            gcc_pts.append(hit)

    gcc_fit = _fit_affine_points(
        gcc_pts, coarse_slope, shared_span,
        inlier_tol=0.045, max_residual=0.035,
    )
    if gcc_fit is not None:
        slope_1, offset_1, inliers_1, rms_1 = gcc_fit
        med_snr_1 = float(np.median([gcc_pts[i][2] for i in inliers_1]))
        if abs(slope_1 - coarse_slope) > 0.0002:
            # Zero-I/O Pass 2 compensates window smear on resampled drift, but
            # keep Pass 1 if resampling degrades locally-unshifted audio (e.g.
            # pitch-preserved or frame-stepped dub drift).
            gcc_pts2 = []
            for buf in buffers:
                hit = _measure_audio_lag_gcc(
                    buf["src_pcm"], buf["tgt_pcm"], buf["t_src"],
                    buf["t_tgt_win_start"], buf["t_tgt_pred"], search_margin,
                    slope_est=slope_1,
                )
                if hit is not None:
                    gcc_pts2.append(hit)
            gcc_fit2 = _fit_affine_points(
                gcc_pts2, slope_1, shared_span,
                inlier_tol=0.045, max_residual=0.035,
            )
            if gcc_fit2 is not None:
                s2, b2, in2, rms2 = gcc_fit2
                med_snr_2 = float(np.median([gcc_pts2[i][2] for i in in2]))
                if len(in2) >= len(inliers_1) and (med_snr_2 > med_snr_1 or rms2 < rms_1):
                    s2, b2 = _snap_unity_slope(s2, b2, gcc_pts2, in2, source_duration)
                    return "audio_gcc_phat_pass2", s2, b2, len(gcc_pts2), len(in2), rms2
        slope_1, offset_1 = _snap_unity_slope(slope_1, offset_1, gcc_pts, inliers_1, source_duration)
        return "audio_gcc_phat", slope_1, offset_1, len(gcc_pts), len(inliers_1), rms_1

    # Tier 1B: 100 Hz RMS log-energy envelope fallback on the same buffers.
    env_pts = []
    for buf in buffers:
        hit = _measure_audio_lag_envelope(
            buf["src_pcm"], buf["tgt_pcm"], buf["t_src"],
            buf["t_tgt_win_start"], buf["t_tgt_pred"], search_margin,
            slope_est=coarse_slope,
        )
        if hit is not None:
            env_pts.append(hit)
    env_fit = _fit_affine_points(
        env_pts, coarse_slope, shared_span,
        inlier_tol=0.090, max_residual=0.080,
    )
    if env_fit is None:
        return None
    env_slope, env_offset, env_inliers, env_rms = env_fit
    # Retry GCC-PHAT in memory with the envelope-discovered slope (handles
    # 23.976/24.0 or PAL drift that smeared Pass 1 raw phase coherence).
    if abs(env_slope - coarse_slope) > 0.0002:
        gcc_retry = []
        for buf in buffers:
            hit = _measure_audio_lag_gcc(
                buf["src_pcm"], buf["tgt_pcm"], buf["t_src"],
                buf["t_tgt_win_start"], buf["t_tgt_pred"], search_margin,
                slope_est=env_slope,
            )
            if hit is not None:
                gcc_retry.append(hit)
        gcc_retry_fit = _fit_affine_points(
            gcc_retry, env_slope, shared_span,
            inlier_tol=0.045, max_residual=0.035,
        )
        if gcc_retry_fit is not None:
            s2, b2, in2, rms2 = gcc_retry_fit
            s2, b2 = _snap_unity_slope(s2, b2, gcc_retry, in2, source_duration)
            return "audio_env_then_gcc_phat", s2, b2, len(gcc_retry), len(in2), rms2

    env_slope, env_offset = _snap_unity_slope(
        env_slope, env_offset, env_pts, env_inliers, source_duration
    )
    return "audio_rms_envelope", env_slope, env_offset, len(env_pts), len(env_inliers), env_rms


def _select_active_visual_windows(
    source_samples: list[FrameSample],
    shared_start: float, shared_end: float,
    *, max_windows: int = 6, width: float = 8.0,
) -> list[float]:
    eligible = [s for s in source_samples if shared_start <= s.time <= shared_end]
    if len(eligible) < 4:
        return []
    span = shared_end - shared_start
    bucket_count = min(max_windows, max(3, int(span // 20)))
    edges = np.linspace(shared_start, max(shared_start + 0.1, shared_end - width), bucket_count + 1)
    starts: list[float] = []
    for i in range(bucket_count):
        lo, hi = float(edges[i]), float(edges[i + 1])
        best_score = -1
        best_time = (lo + hi) * 0.5
        for j in range(1, len(eligible) - 1):
            t = eligible[j].time
            if not (lo <= t <= hi):
                continue
            score = (
                (eligible[j].phash ^ eligible[j - 1].phash).bit_count()
                + (eligible[j + 1].phash ^ eligible[j].phash).bit_count()
            )
            if score > best_score:
                best_score = score
                best_time = max(shared_start, min(shared_end - width, t - width * 0.5))
        starts.append(best_time)
    return starts


def _refine_visual_dense(
    ffmpeg: str, result: AlignmentResult, source_samples: list[FrameSample],
    shared_start: float, shared_end: float, search_margin: float,
    *, cancel_event=None,
) -> tuple[str, float, float, int, int, float] | None:
    span = shared_end - shared_start
    if span < 12.0 or result.sample_interval <= 0.4:
        return None
    width = 8.0 if span >= 30.0 else min(8.0, span * 0.5)
    starts = _select_active_visual_windows(source_samples, shared_start, shared_end, width=width)
    if len(starts) < 3:
        return None

    specs: list[tuple[int, float, float, float, float]] = []
    for idx, t_src in enumerate(starts):
        t_tgt_pred = result.slope * t_src + result.offset
        t_tgt_win_start = max(0.0, t_tgt_pred - search_margin)
        t_tgt_win_end = min(result.target_duration, t_tgt_pred + width * result.slope + search_margin)
        if t_tgt_win_end - t_tgt_win_start < width + 0.5:
            continue
        specs.append((idx, t_src, t_tgt_win_start, t_tgt_win_end, t_tgt_pred))
    if not specs:
        return None

    def fetch_visual(spec: tuple[int, float, float, float, float], stop_ev):
        idx, t_src, t_tgt_win_start, t_tgt_win_end, t_tgt_pred = spec
        _check_cancelled(stop_ev)
        src_hashes, src_diffs = _extract_visual_window(
            ffmpeg, result.source_path, t_src, t_src + width, cancel_event=stop_ev,
        )
        tgt_hashes, tgt_diffs = _extract_visual_window(
            ffmpeg, result.target_path, t_tgt_win_start, t_tgt_win_end, cancel_event=stop_ev,
        )
        return idx, t_src, t_tgt_win_start, t_tgt_pred, src_hashes, src_diffs, tgt_hashes, tgt_diffs

    workers = (1 if (is_network_path(result.source_path) or is_network_path(result.target_path))
               else min(4, len(specs), max(1, _cpu_count() - 1)))
    if workers <= 1:
        extracted = [fetch_visual(spec, cancel_event) for spec in specs]
    else:
        local_stop = threading.Event()
        stop_ev = _SharedCancelEvent(cancel_event, local_stop)
        collected: dict[int, tuple] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dubsync-refine-vis") as ex:
            futures = [ex.submit(fetch_visual, spec, stop_ev) for spec in specs]
            try:
                for fut in as_completed(futures):
                    row = fut.result()
                    collected[row[0]] = row
            except BaseException:
                local_stop.set()
                raise
        extracted = [collected[i] for i in sorted(collected)]

    points: list[tuple[float, float, float, float]] = []
    for _idx, t_src, t_tgt_win_start, t_tgt_pred, src_hashes, src_diffs, tgt_hashes, tgt_diffs in extracted:
        n_s, n_t = len(src_hashes), len(tgt_hashes)
        if n_s < 16 or n_t <= n_s + 4:
            continue
        k_lo = max(0, int(math.floor((t_tgt_pred - search_margin - t_tgt_win_start) * _VISUAL_FPS)))
        k_hi = min(
            n_t - n_s,
            int(math.ceil((t_tgt_pred + search_margin - t_tgt_win_start) * _VISUAL_FPS)),
        )
        if k_hi <= k_lo + 4:
            continue

        # Normalized cut-profile correlation across valid lags.
        sd = src_diffs - float(np.mean(src_diffs))
        td = tgt_diffs - float(np.mean(tgt_diffs))
        sd_std = float(np.std(sd))
        td_std = float(np.std(td))
        mean_hammings = np.empty(k_hi - k_lo + 1, dtype=np.float64)
        cut_corrs = np.zeros(k_hi - k_lo + 1, dtype=np.float64)
        for idx_k, k in enumerate(range(k_lo, k_hi + 1)):
            dists = [(src_hashes[i] ^ tgt_hashes[i + k]).bit_count() for i in range(n_s)]
            mean_hammings[idx_k] = sum(dists) / float(n_s)
            if sd_std > 1e-4 and td_std > 1e-4:
                seg_td = td[k:k + len(sd)]
                denom = float(np.linalg.norm(sd) * np.linalg.norm(seg_td))
                if denom > 1e-9:
                    cut_corrs[idx_k] = float(np.dot(sd, seg_td) / denom)

        ham_scores = 1.0 - (mean_hammings / 64.0)
        combined = 0.65 * ham_scores + 0.35 * np.maximum(0.0, cut_corrs)
        rel_idx = int(np.argmax(combined))
        best_hamming = float(mean_hammings[rel_idx])
        guard = max(2, int(round(0.5 * _VISUAL_FPS)))
        outside_idx = [i for i in range(len(mean_hammings)) if abs(i - rel_idx) > guard]
        if len(outside_idx) < 4:
            continue
        hamming_margin = float(np.min(mean_hammings[outside_idx])) - best_hamming
        cut_out = cut_corrs[outside_idx]
        cut_med = float(np.median(cut_out))
        cut_mad = 1.4826 * float(np.median(np.abs(cut_out - cut_med)))
        cut_snr = (float(cut_corrs[rel_idx]) - cut_med) / max(cut_mad, 1e-6)
        if best_hamming > 14.0 or hamming_margin < 2.0 or cut_snr < 4.5:
            continue
        lag_s = (k_lo + rel_idx) / float(_VISUAL_FPS)
        half_src_s = (n_s / 2.0) / float(_VISUAL_FPS)
        points.append((t_src + half_src_s, t_tgt_win_start + lag_s + half_src_s * result.slope, cut_snr, hamming_margin))

    fit = _fit_affine_points(
        points, result.slope, span,
        inlier_tol=0.15, max_residual=0.15, allow_short_offset_only=False,
    )
    if fit is None:
        return None
    slope, offset, inliers, rms = fit
    slope, offset = _snap_unity_slope(slope, offset, points, inliers, result.source_duration)
    return "visual_dense_cuts", slope, offset, len(points), len(inliers), rms


def _pair_anchors(
    source_samples: list[FrameSample], target_samples: list[FrameSample],
    slope: float, offset: float, tolerance: float,
) -> list[Anchor]:
    anchors: list[Anchor] = []
    j = 0
    m = len(target_samples)
    if m == 0:
        return anchors
    for src in source_samples:
        predicted = slope * src.time + offset
        while j + 1 < m and abs(target_samples[j + 1].time - predicted) < abs(target_samples[j].time - predicted):
            j += 1
        tgt = target_samples[j]
        if abs(tgt.time - predicted) > tolerance:
            continue
        dist = (src.phash ^ tgt.phash).bit_count()
        anchors.append(Anchor(src.time, tgt.time, dist))
    return anchors


def _reverify_and_build_result(
    original: AlignmentResult,
    source_samples: list[FrameSample], target_samples: list[FrameSample],
    refined_slope: float, refined_offset: float,
    shared_start: float, shared_end: float, search_margin: float,
) -> AlignmentResult | None:
    if not (math.isfinite(refined_slope) and math.isfinite(refined_offset)):
        return None
    if not (0.90 <= refined_slope <= 1.10):
        return None
    t_mid = 0.5 * (shared_start + shared_end)
    pred_old = original.slope * t_mid + original.offset
    pred_new = refined_slope * t_mid + refined_offset
    if abs(pred_new - pred_old) > search_margin + 0.25:
        return None

    tolerance = max(0.75, original.sample_interval * 0.85)
    anchors = _pair_anchors(source_samples, target_samples, refined_slope, refined_offset, tolerance)
    if len(anchors) < 8:
        return None
    distances = [a.hamming_distance for a in anchors]
    median_hamming = float(np.median(distances))
    good_ratio = sum(d <= 15 for d in distances) / float(len(anchors))
    if median_hamming > 15.0 or good_ratio < 0.65:
        return None

    residuals = np.asarray(
        [a.target_time - (refined_slope * a.source_time + refined_offset) for a in anchors],
        dtype=np.float64,
    )
    inliers = np.abs(residuals) <= max(0.75, original.sample_interval * 1.20)
    if not np.any(inliers):
        return None
    inlier_ratio = float(np.mean(inliers))
    rms = float(np.sqrt(np.mean(residuals[inliers] ** 2)))
    sample_count = max(1, min(len(source_samples), len(target_samples)))
    coverage = min(1.0, len(anchors) / float(sample_count))
    hash_quality = max(0.0, 1.0 - median_hamming / 64.0)
    confidence = min(1.0, max(0.0, 0.42 * coverage + 0.38 * inlier_ratio + 0.20 * hash_quality))

    updated = replace(
        original,
        slope=float(refined_slope),
        offset=float(refined_offset),
        anchors=anchors,
        confidence=confidence,
        inlier_ratio=inlier_ratio,
        coverage=coverage,
        median_hamming=median_hamming,
        rms_error=rms,
    )
    if not updated.safe_for_automatic_export:
        return None
    return updated


def _resolve_audio_ordinal(info: MediaInfo, override: int | None) -> int | None:
    if not info.audio:
        return None
    if override is not None:
        return override if 0 <= override < len(info.audio) else None
    try:
        return choose_default_audio(info)
    except MediaToolError:
        return None


def _refine_piecewise_segments(
    ffmpeg: str, result: AlignmentResult,
    source_samples: list[FrameSample], target_samples: list[FrameSample],
    src_ord: int, tgt_ord: int, *, cancel_event=None,
) -> tuple[AlignmentResult | None, dict[str, Any]]:
    search_margin = min(6.0, max(2.0, result.sample_interval * 2.0))
    new_segments: list[TimelineSegment] = []
    refined_count = 0
    details: list[dict[str, Any]] = []
    for seg in result.segments:
        if not seg.enabled or (seg.source_end - seg.source_start) < 10.0:
            new_segments.append(seg)
            continue
        seg_start = seg.source_start + 1.0
        seg_end = seg.source_end - 1.0
        seg_span = seg_end - seg_start
        seg_slope = seg.slope
        seg_offset = seg.target_start - seg_slope * seg.source_start
        buffers, _width = _measure_audio_windows(
            ffmpeg, result.source_path, result.target_path, src_ord, tgt_ord,
            seg_slope, seg_offset, result.target_duration, seg_start, seg_end,
            search_margin, cancel_event=cancel_event,
        )
        fit = _fit_from_audio_buffers(
            buffers, seg_slope, seg_span, search_margin, result.source_duration,
        )
        if fit is None:
            new_segments.append(seg)
            details.append({"status": "unchanged"})
            continue
        method, new_s, new_b, accepted, inliers, rms = fit
        if seg_span < 60.0 and accepted < 3:
            new_s = seg_slope
        s_start = seg.source_start
        s_end = seg.source_end
        t_start = new_s * s_start + new_b
        t_end = new_s * s_end + new_b
        if t_start < 0.0:
            s_start += -t_start / new_s
            t_start = 0.0
        if t_end > result.target_duration:
            s_end -= (t_end - result.target_duration) / new_s
            t_end = result.target_duration
        if not all(math.isfinite(v) for v in (s_start, s_end, t_start, t_end)) or s_end <= s_start + 0.1:
            new_segments.append(seg)
            details.append({"status": "rejected_bounds"})
            continue
        new_segments.append(replace(
            seg,
            source_start=s_start, source_end=s_end,
            target_start=t_start, target_end=t_end,
        ))
        refined_count += 1
        details.append({
            "status": "applied", "method": method, "slope": round(new_s, 7),
            "offset_s": round(new_b, 4), "accepted_windows": accepted,
            "inliers": inliers, "rms_ms": round(rms * 1000.0, 2),
        })

    if refined_count == 0:
        return None, {"status": "skipped", "reason": "no_segment_refined", "segments": details}
    if validate_timeline_layout(new_segments, result.source_duration, result.target_duration) is not None:
        return None, {"status": "rejected", "reason": "invalid_segment_layout", "segments": details}

    # Rebuild piecewise anchors strictly under each refined segment mapping.
    tolerance = max(0.75, result.sample_interval * 1.20)
    refreshed_anchors: list[Anchor] = []
    for seg in new_segments:
        if not seg.enabled:
            continue
        seg_offset = seg.target_start - seg.slope * seg.source_start
        seg_src = [s for s in source_samples if seg.source_start <= s.time <= seg.source_end]
        refreshed_anchors.extend(_pair_anchors(seg_src, target_samples, seg.slope, seg_offset, tolerance))
    first = new_segments[0]
    candidate = replace(
        result,
        slope=first.slope,
        offset=first.target_start - first.slope * first.source_start,
        segments=new_segments,
        anchors=refreshed_anchors if len(refreshed_anchors) >= len(new_segments) * 8 else result.anchors,
    )
    if not candidate.safe_for_automatic_export:
        return None, {"status": "rejected", "reason": "failed_safety_gate", "segments": details}
    return candidate, {"status": "applied", "method": "piecewise_audio", "segments": details}


def refine_alignment(
    result: AlignmentResult,
    source_samples: list[FrameSample],
    target_samples: list[FrameSample],
    source_info: MediaInfo,
    target_info: MediaInfo,
    *,
    source_audio_ordinal: int | None = None,
    target_audio_ordinal: int | None = None,
    is_same_timeline: bool = False,
    cancel_event=None,
    progress=None,
    diagnostic: AlignmentDiagnostic | None = None,
) -> AlignmentResult:
    """Refine a safe coarse AlignmentResult using audio correlation or dense cuts."""
    _check_cancelled(cancel_event)
    if not result.safe_for_automatic_export:
        if diagnostic is not None:
            diagnostic.stage("fine_refinement", status="skipped", reason="coarse_not_safe")
        return result
    if not (os.path.isfile(result.source_path) and os.path.isfile(result.target_path)):
        if diagnostic is not None:
            diagnostic.stage("fine_refinement", status="skipped", reason="files_not_present")
        return result
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        if diagnostic is not None:
            diagnostic.stage("fine_refinement", status="skipped", reason="ffmpeg_missing")
        return result

    started = time.monotonic()
    if progress:
        progress("Feinabgleich (Audio/Bild)", 0, 1)
    try:
        src_ord = _resolve_audio_ordinal(source_info, source_audio_ordinal)
        tgt_ord = _resolve_audio_ordinal(target_info, target_audio_ordinal)
        if result.segments:
            if src_ord is None or tgt_ord is None:
                if diagnostic is not None:
                    diagnostic.stage("fine_refinement", status="skipped", reason="missing_audio_streams")
                return result
            updated, info = _refine_piecewise_segments(
                ffmpeg, result, source_samples, target_samples, src_ord, tgt_ord,
                cancel_event=cancel_event,
            )
            info["elapsed_s"] = round(time.monotonic() - started, 3)
            if diagnostic is not None:
                diagnostic.stage("fine_refinement", **info)
            return updated if updated is not None else result

        shared_start = max(0.0, -result.offset / result.slope)
        shared_end = min(result.source_duration, (result.target_duration - result.offset) / result.slope)
        shared_span = shared_end - shared_start
        if shared_span < 10.0:
            if diagnostic is not None:
                diagnostic.stage("fine_refinement", status="skipped", reason="short_shared_span")
            return result

        extra_same = (abs(result.source_duration - result.target_duration) + 1.5) if is_same_timeline else 0.0
        search_margin = min(12.0, max(3.5, result.sample_interval * 2.2, extra_same))

        fit = None
        if src_ord is not None and tgt_ord is not None:
            buffers, _width = _measure_audio_windows(
                ffmpeg, result.source_path, result.target_path, src_ord, tgt_ord,
                result.slope, result.offset, result.target_duration,
                shared_start, shared_end, search_margin, cancel_event=cancel_event,
            )
            fit = _fit_from_audio_buffers(
                buffers, result.slope, shared_span, search_margin, result.source_duration,
            )

        if fit is None:
            fit = _refine_visual_dense(
                ffmpeg, result, source_samples, shared_start, shared_end, search_margin,
                cancel_event=cancel_event,
            )

        if fit is None:
            if diagnostic is not None:
                diagnostic.stage(
                    "fine_refinement", status="skipped", reason="insufficient_evidence",
                    elapsed_s=round(time.monotonic() - started, 3),
                )
            return result

        method, refined_slope, refined_offset, accepted, inliers, rms = fit
        updated = _reverify_and_build_result(
            result, source_samples, target_samples, refined_slope, refined_offset,
            shared_start, shared_end, search_margin,
        )
        if updated is None:
            if diagnostic is not None:
                diagnostic.stage(
                    "fine_refinement", status="rejected", reason="visual_crosscheck_failed",
                    method=method, candidate_slope=round(refined_slope, 7),
                    candidate_offset_s=round(refined_offset, 4),
                    accepted_windows=accepted, inliers=inliers,
                    rms_ms=round(rms * 1000.0, 2),
                    elapsed_s=round(time.monotonic() - started, 3),
                )
            return result

        if diagnostic is not None:
            diagnostic.stage(
                "fine_refinement", status="applied", method=method,
                coarse_slope=round(result.slope, 7), coarse_offset_s=round(result.offset, 4),
                refined_slope=round(updated.slope, 7), refined_offset_s=round(updated.offset, 4),
                accepted_windows=accepted, inliers=inliers,
                rms_ms=round(rms * 1000.0, 2),
                elapsed_s=round(time.monotonic() - started, 3),
            )
        return updated
    except OSError as exc:
        _check_cancelled(cancel_event)
        if diagnostic is not None:
            diagnostic.stage("fine_refinement", status="skipped", reason=f"io_error: {str(exc)[:160]}")
        return result
    finally:
        if progress:
            progress("Feinabgleich (Audio/Bild)", 1, 1)
