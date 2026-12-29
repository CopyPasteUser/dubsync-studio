"""Bounded FFmpeg frame sampling with optional measured GPU decode.

FFmpeg samples/scales video in native code and streams only 32x32 grayscale
images into Python. A working GPU driver is not assumed from -hwaccels alone.
"""
from __future__ import annotations

import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .performance import _cpu_count
from .frame_transport import BATCH_FRAMES, FRAME_SIZE, frame_batches

if TYPE_CHECKING:
    import numpy as np




class SamplingBackendError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class DecoderCandidate:
    """An FFmpeg hardware *request*, not a proven working GPU decoder."""

    key: str
    accel: str
    device: str | None = None


@lru_cache(maxsize=1)
def ffmpeg_hardware_accels() -> frozenset[str]:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return frozenset()
    try:
        process = subprocess.run([ffmpeg, "-hide_banner", "-hwaccels"],
                                 capture_output=True, text=True, timeout=4,
                                 check=False)
        if process.returncode == 0:
            return frozenset(line.strip().lower() for line in process.stdout.splitlines()[1:]
                             if line.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return frozenset()


def vaapi_render_device(vendor: str | None = None) -> str | None:
    """Return an accessible Linux DRM render node, optionally restricted by vendor.

    DRM vendor IDs are read from sysfs; a node merely being visible does not
    prove a usable VAAPI driver. The actual FFmpeg decode remains the test.
    """
    if not sys.platform.startswith("linux"):
        return None
    vendor_ids = {"amd": "0x1002", "intel": "0x8086"}
    if vendor is not None and vendor not in vendor_ids:
        return None
    nodes = []
    for path in sorted(Path("/dev/dri").glob("renderD*")):
        if not os.access(path, os.R_OK | os.W_OK):
            continue
        try:
            vendor_id = (Path("/sys/class/drm") / path.name / "device/vendor").read_text(
                encoding="ascii").strip().lower()
        except OSError:
            vendor_id = ""
        if vendor is not None and vendor_id != vendor_ids[vendor]:
            continue
        # Preserve the existing default preference for AMD on hybrid systems.
        # Explicit Intel/AMD modes select the vendor even when both are present.
        nodes.append((vendor_id != "0x1002", str(path)))
    return sorted(nodes)[0][1] if nodes else None


def likely_gpu_accel() -> str | None:
    """Choose a plausible device; capability listing is not driver verification."""
    candidates = gpu_decode_candidates()
    return candidates[0].accel if candidates else None


def gpu_decode_candidates() -> list[DecoderCandidate]:
    """Discover plausible decoders, including the Intel iGPU on hybrid hosts.

    This is intentionally cheap: no media probes, drivers or device contexts
    are opened. Each proposed backend must pass the content-matching benchmark
    before automatic selection; a driver can fail even with a visible DRM node.
    """
    offered = ffmpeg_hardware_accels()
    found: list[DecoderCandidate] = []
    if "cuda" in offered and (sys.platform == "win32" or
                              (sys.platform.startswith("linux") and
                               any(Path("/dev").glob("nvidia[0-9]*")))):
        found.append(DecoderCandidate("cuda", "cuda"))
    if sys.platform.startswith("linux") and "vaapi" in offered:
        vendors = {"0x1002": "amd-vaapi", "0x8086": "intel-vaapi"}
        for node in sorted(Path("/dev/dri").glob("renderD*")):
            if not os.access(node, os.R_OK | os.W_OK):
                continue
            try:
                vendor = (Path("/sys/class/drm") / node.name / "device/vendor").read_text(
                    encoding="ascii").strip().lower()
            except OSError:
                vendor = ""
            name = vendors.get(vendor, "vaapi")
            found.append(DecoderCandidate(f"{name}@{node.name}", "vaapi", str(node)))
    if sys.platform == "win32" and "d3d11va" in offered:
        found.append(DecoderCandidate("d3d11va", "d3d11va"))
    # Bound the cost of per-video benchmarks even on multi-GPU workstations.
    return found[:4]


@lru_cache(maxsize=8)
def ffmpeg_has_filter(name: str) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or not name:
        return False
    try:
        process = subprocess.run([ffmpeg, "-hide_banner", "-filters"],
                                 capture_output=True, text=True, timeout=4,
                                 check=False)
        if process.returncode != 0:
            return False
        token = f" {name} "
        return any(token in line for line in process.stdout.splitlines())
    except (OSError, subprocess.TimeoutExpired):
        return False


def _dri_driver_exists(driver: str) -> bool:
    for base in ("/usr/lib/dri", "/usr/lib64/dri", "/usr/lib/x86_64-linux-gnu/dri"):
        if Path(base, f"{driver}_drv_video.so").is_file():
            return True
    return False


def _vaapi_subprocess_env(accel: str | None, device: str | None) -> dict[str, str] | None:
    """Override LIBVA_DRIVER_NAME per DRM node so hybrid Intel/AMD systems work."""
    if not sys.platform.startswith("linux") or accel != "vaapi" or not device:
        return None
    try:
        vendor = (Path("/sys/class/drm") / Path(device).name / "device/vendor").read_text(
            encoding="ascii").strip().lower()
    except OSError:
        return None
    if vendor == "0x8086":
        driver = "iHD" if _dri_driver_exists("iHD") else ("i965" if _dri_driver_exists("i965") else None)
    elif vendor == "0x1002":
        driver = "radeonsi" if _dri_driver_exists("radeonsi") else None
    else:
        return None
    env = dict(os.environ)
    if driver is not None:
        env["LIBVA_DRIVER_NAME"] = driver
    else:
        env.pop("LIBVA_DRIVER_NAME", None)
    return env


def _capture_command(path: str, interval: float, max_frames: int,
                     accel: str | None, limit_seconds: float | None,
                     device: str | None = None,
                     decode_threads: int | None = None,
                     start_seconds: float = 0.0,
                     skip_nonref: bool = False) -> list[str]:
    binary = shutil.which("ffmpeg")
    if binary is None:
        raise SamplingBackendError("FFmpeg ist nicht installiert.")
    if accel is not None and accel not in ffmpeg_hardware_accels():
        raise SamplingBackendError(f"FFmpeg unterstützt {accel.upper()} in diesem Build nicht.")
    command = [binary, "-hide_banner", "-nostdin", "-loglevel", "error"]
    use_vaapi_gpu_scale = False
    if accel:
        command += ["-hwaccel", accel]
        if device is not None:
            if accel != "vaapi" or not sys.platform.startswith("linux"):
                raise SamplingBackendError("Explizite DRM-Geräteauswahl ist nur für Linux-VAAPI zulässig.")
            valid_devices = {str(node) for node in Path("/dev/dri").glob("renderD*")}
            if device not in valid_devices or not os.access(device, os.R_OK | os.W_OK):
                raise SamplingBackendError("VAAPI-Rendergerät ist nicht erreichbar.")
            command += ["-hwaccel_device", device]
        if accel == "vaapi" and ffmpeg_has_filter("scale_vaapi"):
            command += ["-hwaccel_output_format", "vaapi"]
            use_vaapi_gpu_scale = True
    if decode_threads is not None:
        threads = max(1, int(decode_threads))
    else:
        try:
            import cv2
            threads = int(cv2.getNumThreads())
        except (ImportError, AttributeError, ValueError):
            threads = int(os.cpu_count() or 2)
    # Avoid decoding with the host's full CPU count inside a small cgroup or
    # affinity-restricted session, including explicit thread requests.
    command += ["-threads", str(max(1, min(_cpu_count(), threads)))]
    if skip_nonref:
        command += ["-skip_frame", "noref"]
    if start_seconds:
        command += ["-ss", f"{start_seconds:.3f}"]
    command += ["-i", path]
    command += ["-map", "0:v:0", "-an", "-sn", "-dn"]
    if limit_seconds is not None:
        command += ["-t", f"{limit_seconds:.3f}"]
    if use_vaapi_gpu_scale:
        vf = (f"fps=fps=1/{interval:.9f}:start_time=0:round=near,"
              "scale_vaapi=32:32:format=nv12,hwdownload,format=nv12,format=gray")
    else:
        vf = (f"fps=fps=1/{interval:.9f}:start_time=0:round=near,"
              # Scale in native YUV before grayscale conversion. Converting
              # each full-resolution frame to gray first wastes memory
              # bandwidth on pixels that will immediately be discarded.
              "scale=32:32:flags=area,format=gray")
    command += [
        "-vf", vf,
        "-filter_threads", "1", "-frames:v", str(max_frames),
        "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
    ]
    return command


def ffmpeg_sample(path: str, duration: float, interval: float,
                  fingerprint: Callable[[np.ndarray], int], *,
                  accel: str | None = None, device: str | None = None,
                  limit_seconds: float | None = None,
                  cancel_event=None, progress=None, side: str = "Video",
                  stall_timeout: float = 90.0,
                  decode_threads: int | None = None,
                  start_seconds: float = 0.0,
                  skip_nonref: bool = False) -> list[tuple[float, int]]:
    """Return complete samples or raise; seeked benchmark timestamps are window-relative."""
    import numpy as np
    if (interval <= 0 or duration <= 0 or not math.isfinite(interval) or not math.isfinite(duration)
            or not math.isfinite(start_seconds) or not 0 <= start_seconds < duration):
        raise ValueError("Ungültige Laufzeit oder Sample-Abstand.")
    if cancel_event is not None and cancel_event.is_set():
        raise SamplingBackendError("Videoanalyse abgebrochen.")
    remaining = duration - start_seconds
    effective_duration = min(remaining, limit_seconds) if limit_seconds is not None else remaining
    max_frames = min(12000, max(4, int(math.ceil(effective_duration / interval)) + 2))
    command = _capture_command(path, interval, max_frames, accel, limit_seconds,
                               device, decode_threads, start_seconds,
                               skip_nonref=skip_nonref)
    collected: list[tuple[float, int]] = []
    chunks: queue.Queue[tuple[str, bytes | BaseException | None]] = queue.Queue(maxsize=2)
    stop_reader = threading.Event()
    log = tempfile.TemporaryFile(mode="w+b")
    process: subprocess.Popen | None = None
    reader: threading.Thread | None = None

    def read_frames():
        try:
            assert process is not None and process.stdout is not None
            for payload in frame_batches(process.stdout):
                if stop_reader.is_set():
                    break
                while not stop_reader.is_set():
                    try:
                        chunks.put(("frame", payload), timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except BaseException as exc:
            while not stop_reader.is_set():
                try:
                    chunks.put(("error", exc), timeout=0.2)
                    break
                except queue.Full:
                    pass
        finally:
            while not stop_reader.is_set():
                try:
                    chunks.put(("end", None), timeout=0.2)
                    break
                except queue.Full:
                    pass

    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                   stderr=log, stdin=subprocess.DEVNULL,
                                   bufsize=FRAME_SIZE * BATCH_FRAMES,
                                   env=_vaapi_subprocess_env(accel, device))
        reader = threading.Thread(target=read_frames, name="dubsync-frame-reader", daemon=True)
        reader.start()
        last_activity = time.monotonic()
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise SamplingBackendError("Videoanalyse abgebrochen.")
            try:
                kind, data = chunks.get(timeout=0.2)
            except queue.Empty:
                if time.monotonic() - last_activity > stall_timeout:
                    raise SamplingBackendError("FFmpeg liefert keine Frames mehr (Timeout).")
                continue
            last_activity = time.monotonic()
            if kind == "end":
                break
            if kind == "error":
                raise SamplingBackendError(f"Frame-Reader fehlgeschlagen: {data}")
            assert isinstance(data, bytes)
            if len(data) % FRAME_SIZE:
                raise SamplingBackendError("FFmpeg lieferte einen unvollständigen Videoframe.")
            for frame in np.frombuffer(data, dtype=np.uint8).reshape((-1, 32, 32)):
                if cancel_event is not None and cancel_event.is_set():
                    raise SamplingBackendError("Videoanalyse abgebrochen.")
                collected.append((round(len(collected) * interval, 6), fingerprint(frame)))
                if progress and len(collected) % 20 == 0:
                    progress(side, len(collected), max_frames)
        try:
            exit_code = process.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise SamplingBackendError("FFmpeg beendet sich nach Frame-Ende nicht.") from exc
        if exit_code != 0:
            log.seek(0)
            detail = log.read(5000).decode("utf-8", errors="replace").strip()[-500:]
            raise SamplingBackendError(f"FFmpeg-Dekodierung fehlgeschlagen: {detail or exit_code}")
        if len(collected) < 4:
            raise SamplingBackendError("Zu wenige FFmpeg-Samples für einen belastbaren Abgleich.")
        if progress:
            progress(side, len(collected), len(collected))
        return collected
    except OSError as exc:
        raise SamplingBackendError(f"FFmpeg konnte nicht gestartet werden: {exc}") from exc
    finally:
        stop_reader.set()
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.stdout is not None:
                process.stdout.close()
        if reader is not None:
            reader.join(timeout=1.0)
        log.close()


def benchmark_decoders(path: str, duration: float, interval: float,
                       fingerprint: Callable[[np.ndarray], int], *,
                       gpu: str | None = None, cancel_event=None,
                       gpu_device: str | None = None,
                       seconds: float = 8.0) -> dict[str, dict[str, float | int | str]]:
    """Backwards-compatible single-GPU benchmark (the CPU is measured once)."""
    candidates = [DecoderCandidate(gpu, gpu, gpu_device)] if gpu is not None else []
    return benchmark_decoder_candidates(path, duration, interval, fingerprint,
                                        candidates=candidates, cancel_event=cancel_event,
                                        seconds=seconds)


def benchmark_decoder_candidates(path: str, duration: float, interval: float,
                                 fingerprint: Callable[[np.ndarray], int], *,
                                 candidates: list[DecoderCandidate], cancel_event=None,
                                 seconds: float = 8.0,
                                 probe_starts: tuple[float, ...] = (0.0,),
                                 decode_threads: int | None = None,
                                 min_speed_ratio: float = 0.90,
                                 skip_nonref: bool = False
                                 ) -> dict[str, dict[str, float | int | str]]:
    """Compare CPU and every GPU on identical frames, without repeating CPU work.

    Sequential measurements avoid two adapters fighting over memory bandwidth.
    A candidate that already fails a mandatory first-window gate cannot win a
    later three-window check, so it must not trigger extra CPU/GPU decoding.
    """
    if (not math.isfinite(duration) or duration <= 0 or not math.isfinite(seconds)
            or seconds <= 0 or not probe_starts or
            any(not math.isfinite(start) or start < 0 or
                start + min(seconds, duration) > duration + .001 for start in probe_starts)):
        raise ValueError("Ungültige Decoder-Prüfabschnitte.")
    results: dict[str, dict[str, float | int | str]] = {}
    reference_windows: list[list[tuple[float, int]]] = []
    reference_speeds: list[float] = []
    # Internal accumulators avoid rounded values in the early rejection gate.
    collected: dict[str, dict] = {}

    def take_window(candidate: DecoderCandidate | None, index: int) -> float:
        name = candidate.key if candidate is not None else "cpu"
        start = probe_starts[index]
        started = time.monotonic()
        frames = ffmpeg_sample(path, duration, interval, fingerprint,
                               accel=candidate.accel if candidate else None,
                               device=candidate.device if candidate else None,
                               start_seconds=start, limit_seconds=min(seconds, duration - start),
                               cancel_event=cancel_event, stall_timeout=15.0,
                               decode_threads=decode_threads,
                               skip_nonref=skip_nonref)
        elapsed = max(0.001, time.monotonic() - started)
        if len(frames) < 4:
            raise SamplingBackendError("Zu wenige Bilder für den Decodervergleich.")
        speed = len(frames) / elapsed
        state = collected.setdefault(name, {"count": 0, "elapsed": 0., "speeds": [],
                                            "distances": [], "matched": 0})
        if candidate is None:
            reference_windows.append(frames)
            reference_speeds.append(speed)
        else:
            reference = reference_windows[index]
            limit = min(len(reference), len(frames))
            distances = [(reference[i][1] ^ frames[i][1]).bit_count()
                         for i in range(limit)]
            near = sum(value <= 16 for value in distances)
            if (abs(len(reference) - len(frames)) > 1 or
                    near / max(len(reference), len(frames)) < .95 or
                    (sorted(distances)[limit // 2] if limit else 99) > 10):
                raise SamplingBackendError("GPU-Bildparität in einem Prüfabschnitt unzureichend.")
            state["matched"] += near
            state["distances"].extend(distances)
        state["count"] += len(frames)
        state["elapsed"] += elapsed
        state["speeds"].append(speed)
        return speed

    def report(name: str) -> dict[str, float | int | str]:
        state = collected[name]
        result: dict[str, float | int | str] = {
            "frames": state["count"], "seconds": round(state["elapsed"], 3),
            "samples_per_second": round(state["count"] / state["elapsed"], 2),
            "probe_windows": len(state["speeds"]),
        }
        if name != "cpu":
            result["frame_match_ratio"] = round(
                state["matched"] / max(state["count"], sum(map(len, reference_windows))), 3)
            distances = state["distances"]
            result["median_hamming_to_cpu"] = int(sorted(distances)[len(distances) // 2])
            result["worst_window_speed_ratio"] = round(
                min(speed / reference for speed, reference in
                    zip(state["speeds"], reference_speeds)), 3)
        return result

    def try_window(candidate: DecoderCandidate | None, index: int) -> bool:
        name = candidate.key if candidate is not None else "cpu"
        try:
            speed = take_window(candidate, index)
        except SamplingBackendError as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise
            results[name] = {"error": str(exc), "probe_windows": index + 1}
            return False
        if candidate is not None and round(speed / reference_speeds[index], 3) < min_speed_ratio:
            pct = int(round((1.0 - min_speed_ratio) * 100))
            results[name] = {"error": f"GPU in einem Prüfabschnitt mehr als {pct} % langsamer als CPU.",
                             "probe_windows": index + 1}
            return False
        return True

    if not try_window(None, 0):
        for candidate in candidates:
            results[candidate.key] = {"error": "CPU-Referenz unvollständig."}
        return results

    # One inexpensive prefix per GPU, then distributed checks only for viable
    # candidates. Rejected candidates cannot satisfy the final worst-window gate.
    active = [candidate for candidate in candidates if try_window(candidate, 0)]
    for index in range(1, len(probe_starts)):
        if not active and candidates:
            break
        if not try_window(None, index):
            for candidate in active:
                results[candidate.key] = {"error": "CPU-Referenz unvollständig."}
            return results
        active = [candidate for candidate in active if try_window(candidate, index)]

    results["cpu"] = report("cpu")
    for candidate in active:
        results[candidate.key] = report(candidate.key)
    return results


def parity_verified_decoders(measurements: dict, candidates: list[DecoderCandidate]
                            ) -> list[tuple[float, DecoderCandidate]]:
    """Return all parity-verified GPU candidates sorted fastest first."""
    cpu = measurements.get("cpu", {})
    cpu_speed = float(cpu.get("samples_per_second", 0))
    cpu_frames = int(cpu.get("frames", 0))
    if cpu_frames < 4 or cpu_speed <= 0:
        return []
    accepted: list[tuple[float, DecoderCandidate]] = []
    for candidate in candidates:
        result = measurements.get(candidate.key, {})
        speed = float(result.get("samples_per_second", 0))
        if (speed >= cpu_speed * 0.30 and
                float(result.get("frame_match_ratio", 0)) >= .95 and
                int(result.get("median_hamming_to_cpu", 99)) <= 10 and
                int(result.get("frames", 0)) >= 4 and
                float(result.get("worst_window_speed_ratio", 1.0)) >= .30 and
                abs(int(result["frames"]) - cpu_frames) <= 1):
            accepted.append((speed, candidate))
    accepted.sort(key=lambda item: item[0], reverse=True)
    return accepted


def ffmpeg_sample_multi_engine(
    path: str, duration: float, interval: float,
    fingerprint: Callable[[np.ndarray], int],
    engines: list[tuple[float, str | None, str | None]],
    *,
    cancel_event=None, progress=None, side: str = "Video",
    stall_timeout: float = 90.0, decode_threads: int | None = None,
    skip_nonref: bool = False,
) -> list[tuple[float, int]]:
    """Decode contiguous sample-grid slices across multiple CPU/GPU engines in parallel."""
    if len(engines) < 2:
        accel, device = (engines[0][1], engines[0][2]) if engines else (None, None)
        return ffmpeg_sample(path, duration, interval, fingerprint,
                             accel=accel, device=device, cancel_event=cancel_event,
                             progress=progress, side=side, stall_timeout=stall_timeout,
                             decode_threads=decode_threads, skip_nonref=skip_nonref)
    n_total = max(1, int(math.ceil(duration / interval)))
    active = list(engines)
    while len(active) >= 2 and n_total < 10 * len(active):
        active.sort(key=lambda item: item[0], reverse=True)
        active.pop()
    if len(active) < 2:
        return ffmpeg_sample(path, duration, interval, fingerprint,
                             accel=active[0][1], device=active[0][2],
                             cancel_event=cancel_event, progress=progress,
                             side=side, stall_timeout=stall_timeout,
                             decode_threads=decode_threads, skip_nonref=skip_nonref)

    weights = [max(0.1, float(speed)) for speed, _, _ in active]
    total_w = sum(weights)
    counts = [max(10, int(round(n_total * w / total_w))) for w in weights]
    counts[-1] = max(10, n_total - sum(counts[:-1]))
    while sum(counts) > n_total:
        largest = max(range(len(counts)), key=lambda idx: counts[idx])
        if counts[largest] <= 10:
            break
        counts[largest] -= 1
    if sum(counts) != n_total:
        counts[-1] += n_total - sum(counts)

    chunks: list[tuple[int, int, int, str | None, str | None, bool]] = []
    cursor = 0
    for chunk_idx, (count, (_speed, accel, device)) in enumerate(zip(counts, active)):
        end = cursor + count
        chunks.append((chunk_idx, cursor, end, accel, device, chunk_idx == len(active) - 1))
        cursor = end

    gpu_count = sum(1 for _, accel, _ in active if accel is not None)
    cpu_base = decode_threads if decode_threads is not None else _cpu_count()
    cpu_threads = max(1, cpu_base - gpu_count)

    class _SharedStop:
        def __init__(self, external, local: threading.Event):
            self.external = external
            self.local = local

        def is_set(self) -> bool:
            return self.local.is_set() or (self.external is not None and self.external.is_set())

    local_stop = threading.Event()
    stop = _SharedStop(cancel_event, local_stop)
    progress_lock = threading.Lock()
    done_frames = 0

    def run_chunk(spec):
        nonlocal done_frames
        chunk_idx, idx0, idx1, accel, device, is_last = spec
        start_s = round(idx0 * interval, 6)
        expected = idx1 - idx0
        limit_s = None if is_last else (expected + 0.5) * interval
        reported = 0

        def on_prog(_side: str, cur: int, _tot: int) -> None:
            nonlocal done_frames, reported
            if progress is None:
                return
            delta = cur - reported
            if delta <= 0:
                return
            reported = cur
            with progress_lock:
                done_frames += delta
                progress(side, min(done_frames, n_total), n_total)

        threads = cpu_threads if accel is None else None
        try:
            frames = ffmpeg_sample(
                path, duration, interval, fingerprint,
                accel=accel, device=device, start_seconds=start_s,
                limit_seconds=limit_s, cancel_event=stop,
                progress=on_prog if progress else None, side=side,
                stall_timeout=stall_timeout, decode_threads=threads,
                skip_nonref=skip_nonref,
            )
        except SamplingBackendError:
            if accel is None or stop.is_set():
                raise
            # Retry only the failed GPU slice on CPU instead of restarting the full video.
            frames = ffmpeg_sample(
                path, duration, interval, fingerprint,
                accel=None, device=None, start_seconds=start_s,
                limit_seconds=limit_s, cancel_event=stop,
                progress=None, side=side, stall_timeout=stall_timeout,
                decode_threads=cpu_threads, skip_nonref=skip_nonref,
            )
        if not is_last:
            frames = frames[:expected]
        return chunk_idx, [(round((idx0 + j) * interval, 6), val) for j, (_, val) in enumerate(frames)]

    pieces: dict[int, list[tuple[float, int]]] = {}
    with ThreadPoolExecutor(max_workers=len(chunks), thread_name_prefix="dubsync-multi") as executor:
        futures = [executor.submit(run_chunk, spec) for spec in chunks]
        try:
            for future in as_completed(futures):
                chunk_idx, items = future.result()
                pieces[chunk_idx] = items
        except BaseException:
            local_stop.set()
            raise

    combined: list[tuple[float, int]] = []
    last_t = -1.0
    for chunk_idx in range(len(chunks)):
        for ts, val in pieces[chunk_idx]:
            if ts > last_t:
                combined.append((ts, val))
                last_t = ts
    if len(combined) < 4:
        raise SamplingBackendError("Zu wenige FFmpeg-Samples für einen belastbaren Abgleich.")
    if progress:
        progress(side, len(combined), len(combined))
    return combined


def choose_verified_decoder(measurements: dict, candidates: list[DecoderCandidate]
                            ) -> DecoderCandidate | None:
    """Shared CPU/GPU parity and speed gate for auto-selection and diagnostics.

    Matching sampled hashes only verifies output parity. It does not prove that
    the driver physically performed decode on the GPU.
    """
    cpu = measurements.get("cpu", {})
    cpu_speed = float(cpu.get("samples_per_second", 0))
    if int(cpu.get("frames", 0)) < 4 or cpu_speed <= 0:
        return None
    accepted = []
    for candidate in candidates:
        result = measurements.get(candidate.key, {})
        speed = float(result.get("samples_per_second", 0))
        if (speed > cpu_speed * 1.15 and
                float(result.get("frame_match_ratio", 0)) >= .95 and
                int(result.get("median_hamming_to_cpu", 99)) <= 10 and
                int(result.get("frames", 0)) >= 4 and
                float(result.get("worst_window_speed_ratio", 1.0)) >= .90 and
                abs(int(result["frames"]) - int(cpu["frames"])) <= 1):
            accepted.append((speed, candidate))
    return max(accepted, key=lambda item: item[0])[1] if accepted else None
