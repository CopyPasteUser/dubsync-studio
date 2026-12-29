"""Tests for fine audio-visual sync refinement and export timing accuracy."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from dubsync.core.alignment import FrameSample, align_videos
from dubsync.core.audio_filters import tempo_filter
from dubsync.core.export import export_multilingual
from dubsync.core.models import AlignmentResult, Anchor, MediaInfo, StreamInfo, TrackChoice
from dubsync.core.refinement import _measure_audio_lag_gcc, refine_alignment

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _make_shared_audio(duration_s: float, sr: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(round(duration_s * sr))
    # Broadband filtered noise mimics music/SFX shared across dubs without
    # periodic autocorrelation peaks.
    raw = rng.standard_normal(n).astype(np.float32)
    kernel = np.hanning(15).astype(np.float32)
    kernel /= kernel.sum()
    return (0.35 * np.convolve(raw, kernel, mode="same")).astype(np.float32)


def _measure_lag_s(path: Path, start_s: float, dur_s: float = 12.0, sr: int = 8000, max_lag_s: float = 2.0) -> float:
    def grab(stream: str) -> np.ndarray:
        raw = subprocess.check_output([
            FFMPEG, "-hide_banner", "-v", "error",
            "-ss", f"{start_s:.3f}", "-t", f"{dur_s:.3f}",
            "-i", str(path), "-map", f"0:{stream}",
            "-ac", "1", "-ar", str(sr), "-f", "f32le", "-",
        ], timeout=30)
        return np.frombuffer(raw, dtype=np.float32)

    a = grab("a:0")
    b = grab("a:1")
    n = min(len(a), len(b))
    a, b = a[:n], b[:n]
    fft_len = 1 << (2 * n - 1).bit_length()
    cross = np.fft.rfft(a, fft_len) * np.conj(np.fft.rfft(b, fft_len))
    cross /= np.abs(cross) + 1e-9
    gcc = np.fft.irfft(cross, fft_len)
    max_k = int(max_lag_s * sr)
    lags = np.concatenate([np.arange(0, max_k + 1), np.arange(-max_k, 0)])
    vals = np.concatenate([gcc[:max_k + 1], gcc[fft_len - max_k:]])
    return float(lags[int(np.argmax(vals))] / float(sr))


class TempoFilterTests(unittest.TestCase):
    def test_tempo_filter_skips_exact_unity_and_formats_stretch(self):
        self.assertEqual(tempo_filter(1.0), "")
        self.assertEqual(tempo_filter(1.0 + 1e-7), "")
        self.assertEqual(tempo_filter(1.0 - 1e-7), "")
        self.assertEqual(tempo_filter(1.001), "atempo=0.999000999,")
        self.assertEqual(tempo_filter(0.5), "atempo=2,")
        self.assertEqual(tempo_filter(2.0), "atempo=0.5,")
        for bad in (0.1, 2.5, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                tempo_filter(bad)


class RefinementGuardTests(unittest.TestCase):
    def test_mocked_nonexistent_files_skip_refinement_cleanly(self):
        anchors = [Anchor(float(i), float(i), 0) for i in range(20)]
        coarse = AlignmentResult(
            source_path="/nonexistent/source.mkv",
            target_path="/nonexistent/master.mkv",
            slope=1.0, offset=0.0, anchors=anchors,
            confidence=0.98, inlier_ratio=1.0, coverage=1.0,
            median_hamming=0.0, rms_error=0.0,
            source_duration=20.0, target_duration=20.0,
            sample_interval=1.0, visual_distinct_hashes=20,
        )
        info = MediaInfo("x.mkv", 20.0, "matroska", 1000, [
            StreamInfo(0, "video", codec_name="h264", width=160, height=90, fps=24.0),
            StreamInfo(1, "audio", codec_name="aac", channels=1, sample_rate=48000),
        ], 1, 1, 0)
        samples = [FrameSample(float(i), i * 1000003) for i in range(20)]
        out = refine_alignment(coarse, samples, samples, info, info, is_same_timeline=True)
        self.assertIs(out, coarse)

    def test_periodic_sine_audio_rejected_without_corrupting_alignment(self):
        sr = 8000
        t = np.arange(sr * 20, dtype=np.float32) / sr
        tgt = (0.5 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        sine = tgt[sr * 2:sr * 18].copy()
        self.assertIsNone(_measure_audio_lag_gcc(sine, tgt, 10.0, 8.0, 10.0, 2.0, sr=sr))


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg/FFprobe erforderlich")
class RealAudioSyncRefinementTests(unittest.TestCase):
    def _run(self, args: list[str]) -> None:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-v", "error", "-y", *args],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])

    def test_same_timeline_refines_ntsc_23976_vs_24000_drift(self):
        sr = 48000
        master_dur = 90.0
        slope = 1.001
        offset = 0.035
        with tempfile.TemporaryDirectory(prefix="dubsync-drift-") as td:
            root = Path(td)
            shared = _make_shared_audio(master_dur + 2.0, sr, seed=101)
            eng_bed = _make_shared_audio(master_dur, sr, seed=202) * 0.25
            deu_bed = _make_shared_audio(master_dur, sr, seed=303) * 0.25

            n_m = int(round(master_dur * sr))
            master_pcm = (shared[:n_m] + eng_bed[:n_m]).astype(np.float32)
            # target_time = slope * source_time + offset
            src_dur = (master_dur - offset) / slope
            n_s = int(round(src_dur * sr))
            t_src = np.arange(n_s, dtype=np.float64) / sr
            t_tgt = slope * t_src + offset
            src_shared = np.interp(t_tgt * sr, np.arange(len(shared), dtype=np.float64), shared).astype(np.float32)
            src_pcm = (src_shared + deu_bed[:n_s]).astype(np.float32)

            m_raw, s_raw = root / "m.f32", root / "s.f32"
            master_pcm.tofile(m_raw)
            src_pcm.tofile(s_raw)
            master, source, output = root / "master.mkv", root / "source.mkv", root / "out.mkv"
            self._run([
                "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={master_dur}",
                "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", str(m_raw),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "mpeg4", "-q:v", "6", "-c:a", "aac", "-b:a", "128k",
                "-shortest", str(master),
            ])
            self._run([
                "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={master_dur}",
                "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", str(s_raw),
                "-map", "0:v:0", "-map", "1:a:0",
                "-vf", f"setpts=PTS/{slope}", "-fps_mode", "vfr",
                "-c:v", "mpeg4", "-q:v", "6", "-c:a", "aac", "-b:a", "128k",
                "-t", f"{src_dur:.3f}", str(source),
            ])

            result = align_videos(str(source), str(master), interval=2.0, hardware_accel="ffmpeg")
            self.assertTrue(result.safe_for_automatic_export, result.warnings)
            self.assertAlmostEqual(result.slope, slope, delta=0.0003)
            self.assertAlmostEqual(result.offset, offset, delta=0.020)

            export_multilingual(str(master), [TrackChoice(
                path=str(source), audio_ordinal=0, language="deu", title="Deutsch", alignment=result,
            )], str(output))
            for check_t in (10.0, 72.0):
                lag = _measure_lag_s(output, check_t)
                self.assertLessEqual(abs(lag), 0.025, f"Lag at t={check_t}s was {lag*1000:.2f} ms")

    def test_sub_interval_constant_offset_refined_to_milliseconds(self):
        sr = 48000
        dur = 45.0
        offset = 0.650
        with tempfile.TemporaryDirectory(prefix="dubsync-suboff-") as td:
            root = Path(td)
            shared = _make_shared_audio(dur + 2.0, sr, seed=404)
            eng_bed = _make_shared_audio(dur, sr, seed=505) * 0.25
            deu_bed = _make_shared_audio(dur, sr, seed=606) * 0.25
            n = int(round(dur * sr))
            shift_samples = int(round(offset * sr))
            # target_time = source_time + offset -> master contains source shifted right by +offset
            master_pcm = np.zeros(n, dtype=np.float32)
            master_pcm[shift_samples:] = shared[:n - shift_samples]
            master_pcm += eng_bed[:n]
            src_pcm = shared[:n] + deu_bed[:n]

            m_raw, s_raw = root / "m.f32", root / "s.f32"
            master_pcm.tofile(m_raw)
            src_pcm.tofile(s_raw)
            master, source, output = root / "master.mkv", root / "source.mkv", root / "out.mkv"
            self._run([
                "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={dur}",
                "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", str(m_raw),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "mpeg4", "-q:v", "6", "-c:a", "aac", "-b:a", "128k",
                "-shortest", str(master),
            ])
            self._run([
                "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={dur}",
                "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", str(s_raw),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "mpeg4", "-q:v", "6", "-c:a", "aac", "-b:a", "128k",
                "-shortest", str(source),
            ])

            result = align_videos(str(source), str(master), interval=2.0, hardware_accel="ffmpeg")
            self.assertTrue(result.safe_for_automatic_export, result.warnings)
            self.assertAlmostEqual(result.offset, offset, delta=0.020)
            self.assertAlmostEqual(result.slope, 1.0, delta=1e-6)

            export_multilingual(str(master), [TrackChoice(
                path=str(source), audio_ordinal=0, language="deu", title="Deutsch", alignment=result,
            )], str(output))
            for check_t in (10.0, 28.0):
                lag = _measure_lag_s(output, check_t)
                self.assertLessEqual(abs(lag), 0.025, f"Lag at t={check_t}s was {lag*1000:.2f} ms")

    def test_export_preserves_positive_source_audio_start_time(self):
        sr = 48000
        dur = 8.0
        delay_s = 0.350
        t_burst = np.arange(480) / sr
        burst = (0.8 * np.sin(2.0 * np.pi * (400.0 + 2000.0 * t_burst / 0.01) * t_burst)).astype(np.float32)
        sig = np.zeros(int(sr * dur), dtype=np.float32)
        sig[sr * 2:sr * 2 + 480] = burst
        with tempfile.TemporaryDirectory(prefix="dubsync-startpts-") as td:
            root = Path(td)
            raw = root / "sig.f32"
            sig.tofile(raw)
            master, source, output = root / "master.mkv", root / "source.mkv", root / "out.mkv"
            self._run([
                "-f", "lavfi", "-i", f"color=c=black:s=64x64:r=24:duration={dur}",
                "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", str(raw),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "mpeg4", "-c:a", "aac", str(master),
            ])
            self._run([
                "-f", "lavfi", "-i", f"color=c=black:s=64x64:r=24:duration={dur}",
                "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", str(raw),
                "-filter_complex", f"[1:a:0]asetpts=PTS+{delay_s}/TB[a]",
                "-map", "0:v:0", "-map", "[a]",
                "-c:v", "mpeg4", "-c:a", "aac", str(source),
            ])
            alignment = AlignmentResult(
                source_path=str(source), target_path=str(master),
                slope=1.0, offset=0.0,
                anchors=[Anchor(i * 0.5, i * 0.5, 0) for i in range(16)],
                confidence=1.0, inlier_ratio=1.0, coverage=1.0,
                median_hamming=0.0, rms_error=0.0,
                source_duration=dur, target_duration=dur, sample_interval=0.5,
            )
            export_multilingual(str(master), [TrackChoice(
                path=str(source), audio_ordinal=0, language="deu", alignment=alignment,
            )], str(output))
            pcm = np.frombuffer(subprocess.check_output([
                FFMPEG, "-hide_banner", "-v", "error", "-i", str(output),
                "-map", "0:a:1", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-",
            ], timeout=30), dtype=np.float32)
            peak_s = int(np.argmax(np.correlate(pcm[:sr * 5], burst, mode="valid"))) / float(sr)
            self.assertAlmostEqual(peak_s, 2.0 + delay_s, delta=0.025)


if __name__ == "__main__":
    unittest.main()
