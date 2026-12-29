"""Tests for lossless stream-copy export and frame-exact parallel multi-core AAC."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

from dubsync.core.export import (
    ExportError,
    _can_stream_copy_track,
    _encode_parallel_aac,
    _strip_adts_frames,
    _verify_mux_output,
    export_multilingual,
)
from dubsync.core.export_process import MuxCancelled
from dubsync.core.models import AlignmentResult, Anchor, MediaInfo, StreamInfo, TrackChoice
from dubsync.core.probe import probe_media
from dubsync.core.refinement import _extract_audio_window, _measure_audio_lag_gcc

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _write_noise_wav(path: Path, samples: np.ndarray, sr: int = 48000) -> None:
    raw = np.clip(samples * 32767.0, -32768, 32767).astype("<i2").tobytes()
    subprocess.run(
        [
            FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
            str(path),
        ],
        input=raw, check=True, timeout=60,
    )


def _broadband(dur_s: float, sr: int = 48000, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(round(dur_s * sr))
    raw = rng.standard_normal(n).astype(np.float32)
    kernel = np.hanning(15).astype(np.float32)
    kernel /= kernel.sum()
    return (0.35 * np.convolve(raw, kernel, mode="same")).astype(np.float32)


def _make_alignment(src: str, tgt: str, duration: float, slope: float, offset: float) -> AlignmentResult:
    anchors = [
        Anchor(float(t), slope * float(t) + offset, 0)
        for t in np.linspace(1.0, max(2.0, duration - 1.0), 20)
    ]
    return AlignmentResult(
        source_path=src, target_path=tgt, slope=slope, offset=offset,
        anchors=anchors, confidence=0.99, inlier_ratio=1.0, coverage=1.0,
        median_hamming=0.0, rms_error=0.005,
        source_duration=duration, target_duration=duration,
        sample_interval=1.0, visual_distinct_hashes=20,
    )


class ExportCodecVerificationTests(unittest.TestCase):
    def _pair(self, added_codec: str) -> tuple[MediaInfo, MediaInfo]:
        video = StreamInfo(0, "video", codec_name="h264", width=1280, height=720, fps=24.0)
        audio = StreamInfo(1, "audio", codec_name="aac", channels=2)
        master = MediaInfo("m.mkv", 120.0, "matroska", 1000, [video, audio], 1, 1, 0)
        checked = MediaInfo(
            "out.mkv", 120.0, "matroska", 2000,
            [video, audio, StreamInfo(2, "audio", codec_name=added_codec, channels=2)],
            1, 2, 0,
        )
        return master, checked

    def test_expected_added_codecs_allows_stream_copied_ac3(self):
        master, checked = self._pair("ac3")
        _verify_mux_output(master, checked, 1, expected_added_codecs=["ac3"])
        with self.assertRaises(ExportError):
            _verify_mux_output(master, checked, 1)  # default still requires AAC
        with self.assertRaises(ExportError):
            _verify_mux_output(master, checked, 1, expected_added_codecs=["aac"])

    def test_can_stream_copy_track_rejects_pcm_and_drift(self):
        align_ok = _make_alignment("s.mkv", "m.mkv", 600.0, 1.0, 0.5)
        align_drift = _make_alignment("s.mkv", "m.mkv", 600.0, 1.001, 0.0)
        ac3_info = MediaInfo("s.mkv", 600.0, "matroska", 1000, [
            StreamInfo(0, "audio", codec_name="ac3", channels=6),
        ], 1, 0, 0)
        pcm_info = MediaInfo("s.wav", 600.0, "wav", 1000, [
            StreamInfo(0, "audio", codec_name="pcm_s16le", channels=2),
        ], 1, 0, 0)
        self.assertTrue(_can_stream_copy_track(align_ok, ac3_info, 0, 600.0))
        self.assertFalse(_can_stream_copy_track(align_ok, pcm_info, 0, 600.0))
        self.assertFalse(_can_stream_copy_track(align_drift, ac3_info, 0, 600.0))

    def test_strip_adts_frames_rejects_bad_sync(self):
        with self.assertRaises(RuntimeError):
            _strip_adts_frames(b"not-adts-data", 0, 1)


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg/FFprobe erforderlich")
class RealFastExportTests(unittest.TestCase):
    def test_stream_copy_fast_path_preserves_ac3_and_sync_for_pos_and_neg_offsets(self):
        sr = 48000
        dur = 20.0
        shared = _broadband(dur + 4.0, sr, seed=42)
        with tempfile.TemporaryDirectory(prefix="dubsync-copy-") as td:
            root = Path(td)
            m_wav = root / "m.wav"
            _write_noise_wav(m_wav, shared[:int(dur * sr)], sr)
            master = root / "master.mkv"
            subprocess.run([
                FFMPEG, "-hide_banner", "-v", "error", "-y",
                "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={dur}",
                "-i", str(m_wav),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(master),
            ], check=True, timeout=60)

            for offset in (0.750, -0.750):
                with self.subTest(offset=offset):
                    # Target time = src_time + offset  =>  src(t) = master(t + offset)
                    if offset >= 0:
                        s_pcm = np.concatenate([shared[int(round(offset * sr)):int(round((dur + offset) * sr))]])
                    else:
                        pad = np.zeros(int(round(-offset * sr)), dtype=np.float32)
                        s_pcm = np.concatenate([pad, shared[:int(round((dur + offset) * sr))]])
                    s_wav = root / f"s_{offset}.wav"
                    _write_noise_wav(s_wav, s_pcm, sr)
                    src_mkv = root / f"src_{offset}.mkv"
                    subprocess.run([
                        FFMPEG, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={dur}",
                        "-i", str(s_wav),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "libx264", "-g", "120", "-c:a", "ac3", "-b:a", "192k",
                        "-shortest", str(src_mkv),
                    ], check=True, timeout=60)
                    out_mkv = root / f"out_{offset}.mkv"
                    align = _make_alignment(str(src_mkv), str(master), dur, 1.0, offset)
                    export_multilingual(str(master), [TrackChoice(
                        path=str(src_mkv), audio_ordinal=0, language="deu", alignment=align,
                    )], str(out_mkv), overwrite=True)
                    checked = probe_media(str(out_mkv))
                    self.assertEqual([a.codec_name for a in checked.audio], ["aac", "ac3"])
                    a0 = _extract_audio_window(FFMPEG, str(out_mkv), 0, 5.0, 15.0)
                    a1 = _extract_audio_window(FFMPEG, str(out_mkv), 1, 3.0, 17.0)
                    hit = _measure_audio_lag_gcc(a0, a1, 5.0, 3.0, 5.0, 2.0)
                    self.assertIsNotNone(hit)
                    err_ms = abs((hit[1] - hit[0]) * 1000.0)
                    self.assertLess(err_ms, 5.0, f"Stream-copy sync error too large: {err_ms:.2f} ms")

    def test_parallel_aac_aligns_drift_across_chunk_boundaries_and_honors_cancel(self):
        sr = 48000
        dur = 70.0
        slope = 1.001
        offset = 0.150
        shared = _broadband(dur + 4.0, sr, seed=99)
        with tempfile.TemporaryDirectory(prefix="dubsync-paraac-") as td:
            root = Path(td)
            m_wav = root / "m.wav"
            _write_noise_wav(m_wav, shared[:int(dur * sr)], sr)
            master = root / "master.mkv"
            subprocess.run([
                FFMPEG, "-hide_banner", "-v", "error", "-y",
                "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={dur}",
                "-i", str(m_wav),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(master),
            ], check=True, timeout=60)

            # Build source PCM such that target_time = slope * source_time + offset
            src_dur = (dur - offset) / slope + 1.0
            n_src = int(round(src_dur * sr))
            idx_t = slope * np.arange(n_src, dtype=np.float64) + offset * sr
            idx_t = np.clip(idx_t, 0.0, len(shared) - 1)
            src_pcm = np.interp(idx_t, np.arange(len(shared), dtype=np.float64), shared).astype(np.float32)
            s_wav = root / "s.wav"
            _write_noise_wav(s_wav, src_pcm, sr)
            src_mkv = root / "src.mkv"
            subprocess.run([
                FFMPEG, "-hide_banner", "-v", "error", "-y",
                "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={dur}",
                "-i", str(s_wav),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "mpeg4", "-c:a", "aac", "-b:a", "128k", str(src_mkv),
            ], check=True, timeout=60)

            align = _make_alignment(str(src_mkv), str(master), dur, slope, offset)
            out_mkv = root / "out.mkv"
            export_multilingual(str(master), [TrackChoice(
                path=str(src_mkv), audio_ordinal=0, language="deu", alignment=align,
            )], str(out_mkv), overwrite=True, audio_bitrate_kbps=128)
            checked = probe_media(str(out_mkv))
            self.assertEqual([a.codec_name for a in checked.audio], ["aac", "aac"])
            for tc in (5.0, 25.0, 45.0, 58.0):
                a0 = _extract_audio_window(FFMPEG, str(out_mkv), 0, tc, tc + 8.0)
                a1 = _extract_audio_window(FFMPEG, str(out_mkv), 1, tc - 2.0, tc + 10.0)
                # WSOLA atempo shifts fine high-frequency phase slightly vs linear interp;
                # measure waveform envelope/cross-correlation peak lag directly.
                fft_len = 1 << (len(a0) + len(a1) - 1).bit_length()
                corr = np.fft.irfft(np.fft.rfft(a1, fft_len) * np.conj(np.fft.rfft(a0, fft_len)), fft_len)
                max_k = 4 * 8000
                peak_k = int(np.argmax(corr[:max_k]))
                peak_val = float(corr[peak_k])
                med = float(np.median(corr[:max_k]))
                self.assertGreater(peak_val, med + 5.0 * float(np.std(corr[:max_k])),
                                   f"No clear correlation peak at t={tc}s")
                err_ms = abs((peak_k - 2 * 8000) / 8.0)
                self.assertLess(err_ms, 20.0, f"Parallel AAC error at t={tc}s: {err_ms:.2f} ms")

            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(MuxCancelled):
                _encode_parallel_aac(
                    FFMPEG, str(src_mkv), 0, align, dur, 128, root / "cancel.aac",
                    cancel_event=cancel,
                )


if __name__ == "__main__":
    unittest.main()
