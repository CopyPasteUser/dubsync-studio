"""Tests for hybrid GPU VAAPI driver selection, on-GPU scaling, and parallel chunk decode."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dubsync.core.alignment import (_GPU_HINTS, _MULTI_ENGINE_PROFILES,
                                     perceptual_hash, sample_video)
from dubsync.core.ffmpeg_sampling import (
    DecoderCandidate,
    SamplingBackendError,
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
        self.assertGreaterEqual(bench.call_args.kwargs["seconds"], 20.0)
        self.assertTrue(bench.call_args.kwargs["skip_nonref"])
        verified = parity_verified_decoders(speeds, [cand])
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0][1], cand)


class SkipNonRefAndNasGpuTests(unittest.TestCase):
    def setUp(self):
        _GPU_HINTS.clear()
        _MULTI_ENGINE_PROFILES.clear()
        self.addCleanup(_GPU_HINTS.clear)
        self.addCleanup(_MULTI_ENGINE_PROFILES.clear)

    def test_capture_command_adds_skip_frame_noref_before_input(self):
        with (mock.patch("dubsync.core.ffmpeg_sampling.shutil.which", return_value="/usr/bin/ffmpeg"),
              mock.patch("dubsync.core.ffmpeg_sampling.ffmpeg_hardware_accels",
                         return_value=frozenset())):
            exact_cmd = _capture_command("movie.mkv", 1.0, 20, None, None)
            fast_cmd = _capture_command("movie.mkv", 1.0, 20, None, None, skip_nonref=True)
        self.assertNotIn("-skip_frame", exact_cmd)
        self.assertIn("-skip_frame", fast_cmd)
        skip_idx = fast_cmd.index("-skip_frame")
        self.assertEqual(fast_cmd[skip_idx + 1], "noref")
        self.assertLess(skip_idx, fast_cmd.index("-i"))

    def test_sample_video_enables_skip_nonref_only_for_long_videos(self):
        with (mock.patch("dubsync.core.alignment.gpu_decode_candidates", return_value=[]),
              mock.patch("dubsync.core.alignment.ffmpeg_sample",
                         return_value=[(i * 1.0, i) for i in range(12)]) as ff):
            sample_video("short.mkv", 60.0, 1.0, hardware_accel="auto", video_codec="h264")
            self.assertFalse(ff.call_args.kwargs["skip_nonref"])
            sample_video("long.mkv", 600.0, 1.0, hardware_accel="auto", video_codec="h264")
            self.assertTrue(ff.call_args.kwargs["skip_nonref"])

    def test_nas_long_h264_uses_intel_gpu_without_benchmark_and_falls_back_to_cpu(self):
        amd = DecoderCandidate("amd-vaapi@renderD129", "vaapi", "/dev/dri/renderD129")
        intel = DecoderCandidate("intel-vaapi@renderD128", "vaapi", "/dev/dri/renderD128")
        with (mock.patch("dubsync.core.alignment.gpu_decode_candidates", return_value=[amd, intel]),
              mock.patch("dubsync.core.alignment.is_network_path", return_value=True),
              mock.patch("dubsync.core.alignment.benchmark_decoder_candidates") as bench,
              mock.patch("dubsync.core.alignment.ffmpeg_sample", side_effect=[
                  SamplingBackendError("VAAPI unsupported"),
                  [(i * 1.0, i) for i in range(12)],
              ]) as ff):
            result = sample_video("/mnt/nas/ep.mkv", 1200.0, 1.0,
                                  hardware_accel="auto", video_codec="h264")
        self.assertEqual(len(result), 12)
        bench.assert_not_called()
        self.assertEqual([c.kwargs["device"] for c in ff.call_args_list],
                         ["/dev/dri/renderD128", None])
        self.assertEqual([c.kwargs["skip_nonref"] for c in ff.call_args_list],
                         [True, True])

    def test_multi_engine_profile_keeps_secondary_gpu_when_hinted(self):
        amd = DecoderCandidate("amd-vaapi@renderD129", "vaapi", "/dev/dri/renderD129")
        intel = DecoderCandidate("intel-vaapi@renderD128", "vaapi", "/dev/dri/renderD128")
        full_bench = {
            "cpu": {"frames": 12, "samples_per_second": 40.0},
            intel.key: {"frames": 12, "samples_per_second": 90.0,
                        "frame_match_ratio": 1.0, "median_hamming_to_cpu": 0,
                        "worst_window_speed_ratio": 2.25},
            amd.key: {"frames": 12, "samples_per_second": 35.0,
                      "frame_match_ratio": 1.0, "median_hamming_to_cpu": 0,
                      "worst_window_speed_ratio": 0.88},
        }
        hinted_bench = {
            "cpu": {"frames": 12, "samples_per_second": 40.0},
            intel.key: {"frames": 12, "samples_per_second": 92.0,
                        "frame_match_ratio": 1.0, "median_hamming_to_cpu": 0,
                        "worst_window_speed_ratio": 2.30},
        }
        with tempfile.TemporaryDirectory() as td:
            big = Path(td) / "ep.mkv"
            big.write_bytes(b"\0" * 1_000_001)
            with (mock.patch("dubsync.core.alignment.gpu_decode_candidates", return_value=[amd, intel]),
                  mock.patch("dubsync.core.alignment.is_network_path", return_value=False),
                  mock.patch("dubsync.core.alignment.available_memory_gib", return_value=8.0),
                  mock.patch("dubsync.core.alignment.benchmark_decoder_candidates",
                             side_effect=[full_bench, hinted_bench]) as bench,
                  mock.patch("dubsync.core.alignment.ffmpeg_sample_multi_engine",
                             return_value=[(i * 1.0, i) for i in range(12)]) as multi):
                sample_video(str(big), 600.0, 1.0, hardware_accel="auto", video_codec="h264")
                sample_video(str(big), 600.0, 1.0, hardware_accel="auto", video_codec="h264")
        self.assertEqual(bench.call_args_list[0].kwargs["candidates"], [amd, intel])
        self.assertEqual(bench.call_args_list[1].kwargs["candidates"], [intel])
        self.assertEqual(multi.call_count, 2)
        second_engines = multi.call_args_list[1].args[4]
        self.assertEqual({dev for _, _, dev in second_engines},
                         {"/dev/dri/renderD128", "/dev/dri/renderD129", None})
        self.assertTrue(multi.call_args_list[1].kwargs["skip_nonref"])

    def test_hinted_long_h264_uses_single_fast_parity_window(self):
        amd = DecoderCandidate("amd-vaapi@renderD129", "vaapi", "/dev/dri/renderD129")
        intel = DecoderCandidate("intel-vaapi@renderD128", "vaapi", "/dev/dri/renderD128")
        full_bench = {
            "cpu": {"frames": 12, "samples_per_second": 40.0},
            intel.key: {"frames": 12, "samples_per_second": 90.0,
                        "frame_match_ratio": 1.0, "median_hamming_to_cpu": 0,
                        "worst_window_speed_ratio": 2.25},
        }
        with (mock.patch("dubsync.core.alignment.gpu_decode_candidates", return_value=[amd, intel]),
              mock.patch("dubsync.core.alignment.is_network_path", return_value=False),
              mock.patch("dubsync.core.alignment.benchmark_decoder_candidates",
                         return_value=full_bench) as bench,
              mock.patch("dubsync.core.alignment.ffmpeg_sample",
                         return_value=[(i * 1.5, i) for i in range(12)])):
            sample_video("ep1.mkv", 3000.0, 1.5, hardware_accel="auto", video_codec="h264")
            sample_video("ep2.mkv", 3000.0, 1.5, hardware_accel="auto", video_codec="h264")
        self.assertEqual(len(bench.call_args_list[0].kwargs["probe_starts"]), 3)
        self.assertEqual(bench.call_args_list[0].kwargs["seconds"], 20.0)
        self.assertEqual(len(bench.call_args_list[1].kwargs["probe_starts"]), 1)
        self.assertEqual(bench.call_args_list[1].kwargs["seconds"], 15.0)

    def test_refinement_measure_audio_windows_orders_parallel_and_serializes_nas(self):
        import numpy as np
        from dubsync.core.refinement import _measure_audio_windows

        def fake_extract(_ff, _path, _ord, ws, we, **_kw):
            n = int(round((we - ws) * 8000))
            return np.full(n, float(round(ws)), dtype=np.float32)

        with (mock.patch("dubsync.core.refinement.is_network_path", return_value=False),
              mock.patch("dubsync.core.refinement._cpu_count", return_value=8),
              mock.patch("dubsync.core.refinement._extract_audio_window", side_effect=fake_extract)):
            par_bufs, _w = _measure_audio_windows(
                "ffmpeg", "a.mkv", "b.mkv", 0, 0, 1.0, 0.0, 600.0, 0.0, 600.0, 3.0,
            )
        with (mock.patch("dubsync.core.refinement.is_network_path", return_value=True),
              mock.patch("dubsync.core.refinement._extract_audio_window", side_effect=fake_extract)):
            seq_bufs, _w2 = _measure_audio_windows(
                "ffmpeg", "a.mkv", "b.mkv", 0, 0, 1.0, 0.0, 600.0, 0.0, 600.0, 3.0,
            )
        self.assertEqual(len(par_bufs), 9)
        self.assertEqual([b["t_src"] for b in par_bufs], [b["t_src"] for b in seq_bufs])
        self.assertTrue(all(a < b for a, b in zip([x["t_src"] for x in par_bufs],
                                                  [x["t_src"] for x in par_bufs[1:]])))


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
