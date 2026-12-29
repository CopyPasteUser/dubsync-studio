"""Tests for hybrid GPU VAAPI driver selection, on-GPU scaling, and parallel chunk decode."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dubsync.core.alignment import _GPU_HINTS, perceptual_hash, sample_video
from dubsync.core.ffmpeg_sampling import (
    DecoderCandidate,
    _capture_command,
    _vaapi_subprocess_env,
    ffmpeg_sample,
    ffmpeg_sample_multi_engine,
    parity_verified_decoders,
)


class VaapiEnvironmentTests(unittest.TestCase):
    def test_vaapi_env_sets_intel_driver_overriding_radeonsi(self):
        with (mock.patch("dubsync.core.ffmpeg_sampling.sys.platform", "linux"),
              mock.patch.dict("os.environ", {"LIBVA_DRIVER_NAME": "radeonsi"}),
              mock.patch.object(Path, "read_text", return_value="0x8086\n"),
              mock.patch("dubsync.core.ffmpeg_sampling._dri_driver_exists",
                         side_effect=lambda name: name == "iHD")):
            env = _vaapi_subprocess_env("vaapi", "/dev/dri/renderD128")
        self.assertIsNotNone(env)
        self.assertEqual(env["LIBVA_DRIVER_NAME"], "iHD")

    def test_vaapi_env_sets_radeonsi_for_amd_node(self):
        with (mock.patch("dubsync.core.ffmpeg_sampling.sys.platform", "linux"),
              mock.patch.dict("os.environ", {"LIBVA_DRIVER_NAME": "iHD"}),
              mock.patch.object(Path, "read_text", return_value="0x1002\n"),
              mock.patch("dubsync.core.ffmpeg_sampling._dri_driver_exists",
                         side_effect=lambda name: name == "radeonsi")):
            env = _vaapi_subprocess_env("vaapi", "/dev/dri/renderD129")
        self.assertIsNotNone(env)
        self.assertEqual(env["LIBVA_DRIVER_NAME"], "radeonsi")

    def test_vaapi_capture_command_uses_scale_vaapi_when_supported(self):
        with (mock.patch("dubsync.core.ffmpeg_sampling.sys.platform", "linux"),
              mock.patch("dubsync.core.ffmpeg_sampling.shutil.which", return_value="/usr/bin/ffmpeg"),
              mock.patch("dubsync.core.ffmpeg_sampling.ffmpeg_hardware_accels",
                         return_value=frozenset({"vaapi"})),
              mock.patch("dubsync.core.ffmpeg_sampling.ffmpeg_has_filter", return_value=True),
              mock.patch.object(Path, "glob", return_value=[Path("/dev/dri/renderD128")]),
              mock.patch("dubsync.core.ffmpeg_sampling.os.access", return_value=True)):
            cmd = _capture_command("movie.mkv", 2.0, 20, "vaapi", None, "/dev/dri/renderD128")
        self.assertIn("-hwaccel_output_format", cmd)
        self.assertEqual(cmd[cmd.index("-hwaccel_output_format") + 1], "vaapi")
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("scale_vaapi=32:32:format=nv12,hwdownload,format=nv12,format=gray", vf)


class LongEpisodeProbeAndParityTests(unittest.TestCase):
    def test_long_episode_probe_seconds_guarantees_enough_samples(self):
        _GPU_HINTS.clear()
        self.addCleanup(_GPU_HINTS.clear)
        cand = DecoderCandidate("intel-vaapi@renderD128", "vaapi", "/dev/dri/renderD128")
        speeds = {
            "cpu": {"frames": 5, "samples_per_second": 10.0},
            cand.key: {"frames": 5, "samples_per_second": 9.2,
                       "frame_match_ratio": 1.0, "median_hamming_to_cpu": 0,
                       "worst_window_speed_ratio": 0.92},
        }
        with (mock.patch("dubsync.core.alignment.gpu_decode_candidates", return_value=[cand]),
              mock.patch("dubsync.core.alignment.is_network_path", return_value=False),
              mock.patch("dubsync.core.alignment.benchmark_decoder_candidates", return_value=speeds) as bench,
              mock.patch("dubsync.core.alignment.ffmpeg_sample",
                         return_value=[(i * 2.516, i) for i in range(12)])):
            sample_video("ep.mkv", 3019.0, 2.516, hardware_accel="auto", video_codec="h264")
        self.assertGreaterEqual(bench.call_args.kwargs["seconds"], 60.0)
        verified = parity_verified_decoders(speeds, [cand])
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0][1], cand)


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg erforderlich")
class MultiEngineChunkDecodeTests(unittest.TestCase):
    def test_multi_engine_chunked_decode_matches_single_stream_timestamps_and_hashes(self):
        with tempfile.TemporaryDirectory(prefix="dubsync-multi-") as td:
            clip = Path(td) / "clip.mkv"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=30",
                "-c:v", "mpeg4", "-q:v", "4", str(clip),
            ], check=True, timeout=30)
            baseline = ffmpeg_sample(str(clip), 30.0, 1.0, perceptual_hash, decode_threads=1)
            multi = ffmpeg_sample_multi_engine(
                str(clip), 30.0, 1.0, perceptual_hash,
                engines=[(10.0, None, None), (10.0, None, None)],
                decode_threads=2,
            )
            self.assertEqual(len(multi), len(baseline))
            self.assertEqual([t for t, _ in multi], [t for t, _ in baseline])
            self.assertEqual([h for _, h in multi], [h for _, h in baseline])


if __name__ == "__main__":
    unittest.main()
