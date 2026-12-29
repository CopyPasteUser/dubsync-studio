from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import math
import os
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Callable

from .models import AlignmentResult, MediaInfo, TrackChoice, validate_timeline_layout
from .languages import normalize_language_code
from .audio_filters import delay_filter, tempo_filter
from .export_process import MuxCancelled, check_cancelled, promote_output, run_mux
from .network import is_network_path
from .performance import _cpu_count
from .probe import probe_media, require_media_tools
from .subtitle_options import SubtitleError, SubtitleOptions

Progress = Callable[[int, str], None]

_STREAM_COPY_AUDIO_CODECS = frozenset({"aac", "ac3", "eac3", "opus", "dts", "mp3", "vorbis"})
_PARALLEL_AAC_SR = 48000
_PARALLEL_AAC_FRAME_SAMPLES = 1024
_PARALLEL_AAC_LEAD_FRAMES = 8
_PARALLEL_AAC_PRIMING_FRAMES = 1


class ExportError(RuntimeError):
    pass


def _verify_mux_output(master: MediaInfo, checked: MediaInfo, added_audio: int,
                       *, added_subtitles: int = 0,
                       expected_added_codecs: list[str] | None = None) -> None:
    """Reject missing or changed copied streams before promoting the output."""
    if checked.video_streams != 1:
        raise ExportError("Exportprüfung fehlgeschlagen: genau ein Master-Videostream erwartet.")
    original_video, output_video = master.video[0], checked.video[0]
    if (original_video.codec_name != "unknown" and
            output_video.codec_name != original_video.codec_name):
        raise ExportError("Exportprüfung fehlgeschlagen: Video-Codec wurde verändert.")
    if ((original_video.width and output_video.width != original_video.width) or
            (original_video.height and output_video.height != original_video.height)):
        raise ExportError("Exportprüfung fehlgeschlagen: Videoauflösung wurde verändert.")
    if (original_video.fps and output_video.fps and
            abs(output_video.fps / original_video.fps - 1.0) > 0.005):
        raise ExportError("Exportprüfung fehlgeschlagen: Videoframerate wurde verändert.")

    expected_audio = master.audio_streams + added_audio
    if checked.audio_streams != expected_audio:
        raise ExportError(f"Exportprüfung: erwartet {expected_audio} Audiospuren, gefunden {checked.audio_streams}.")
    for source, output in zip(master.audio, checked.audio):
        if source.codec_name != "unknown" and output.codec_name != source.codec_name:
            raise ExportError("Exportprüfung fehlgeschlagen: bestehender Audio-Codec wurde verändert.")
        if source.channels and output.channels != source.channels:
            raise ExportError("Exportprüfung fehlgeschlagen: bestehendes Audiokanal-Layout wurde verändert.")
    added_streams = checked.audio[master.audio_streams:]
    if expected_added_codecs is None:
        if any(stream.codec_name != "aac" for stream in added_streams):
            raise ExportError("Exportprüfung fehlgeschlagen: neue Audiospur hat einen unerwarteten Codec.")
    else:
        if len(expected_added_codecs) != added_audio or any(
            stream.codec_name != expected
            for stream, expected in zip(added_streams, expected_added_codecs)
        ):
            raise ExportError("Exportprüfung fehlgeschlagen: neue Audiospur hat einen unerwarteten Codec.")
    if checked.subtitle_streams != master.subtitle_streams + added_subtitles:
        raise ExportError("Exportprüfung fehlgeschlagen: Untertitelspuren fehlen.")
    output_subtitles = [s for s in checked.streams if s.codec_type == "subtitle"]
    if any(source.codec_name != output.codec_name
           for source, output in zip((s for s in master.streams if s.codec_type == "subtitle"),
                                     output_subtitles)):
        raise ExportError("Exportprüfung fehlgeschlagen: Untertitel-Codec wurde verändert.")
    if any(stream.codec_name != "subrip" for stream in output_subtitles[master.subtitle_streams:]):
        raise ExportError("Exportprüfung fehlgeschlagen: neue SRT-Untertitelspur fehlt.")
    if sum(s.codec_type == "attachment" for s in checked.streams) != sum(
            s.codec_type == "attachment" for s in master.streams):
        raise ExportError("Exportprüfung fehlgeschlagen: Dateianhänge fehlen.")
    if abs(checked.duration - master.duration) > max(2.0, master.duration * 0.005):
        raise ExportError(f"Exportprüfung: Laufzeit weicht vom Master ab ({checked.duration:.2f}s statt {master.duration:.2f}s).")


def _language_code(value: str | None) -> str:
    code = normalize_language_code(value)
    return code if len(code) == 3 else "und"


def _filter_number(value: float) -> str:
    return f"{value:.9f}".rstrip("0").rstrip(".") or "0"


def _piecewise_audio_filters(input_index: int, audio_ordinal: int, label: str,
                             alignment: AlignmentResult, master_duration: float) -> list[str]:
    """Render enabled cuts without spreading source audio over unmatched scenes."""
    active = [segment for segment in alignment.segments if segment.enabled]
    count = len(active)
    if count == 1:
        part = active[0]
        duration = part.target_end - part.target_start
        fade = min(0.012, duration / 4)
        return [
            f"[{input_index}:a:{audio_ordinal}]aresample=48000:first_pts=0,"
            f"atrim=start={_filter_number(part.source_start)}:end={_filter_number(part.source_end)},"
            f"asetpts=PTS-STARTPTS,{tempo_filter(part.slope)}"
            f"atrim=duration={_filter_number(duration)},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d={_filter_number(fade)},"
            f"afade=t=out:st={_filter_number(duration - fade)}:d={_filter_number(fade)},"
            f"{delay_filter(max(0, round(part.target_start * 1000)))}"
            f"apad,atrim=duration={_filter_number(master_duration)}[{label}]"
        ]
    sources = [f"{label}source{index}" for index in range(count)]
    outputs = [f"{label}part{index}" for index in range(count)]
    steps = [f"[{input_index}:a:{audio_ordinal}]aresample=48000:first_pts=0,asplit={count}"
             + "".join(f"[{item}]" for item in sources)]
    for index, part in enumerate(active):
        duration = part.target_end - part.target_start
        fade = min(0.012, duration / 4)
        steps.append(
            f"[{sources[index]}]atrim=start={_filter_number(part.source_start)}:"
            f"end={_filter_number(part.source_end)},asetpts=PTS-STARTPTS,"
            f"atempo={_filter_number(1.0 / part.slope)},"
            f"atrim=duration={_filter_number(duration)},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d={_filter_number(fade)},"
            f"afade=t=out:st={_filter_number(duration - fade)}:d={_filter_number(fade)},"
            f"{delay_filter(max(0, round(part.target_start * 1000)))}anull[{outputs[index]}]"
        )
    steps.append("".join(f"[{item}]" for item in outputs)
                 + f"amix=inputs={count}:duration=longest:normalize=0,"
                   f"apad,atrim=duration={_filter_number(master_duration)}[{label}]")
    return steps


def _can_stream_copy_track(align: AlignmentResult, src_info: MediaInfo,
                           audio_ordinal: int, master_duration: float) -> bool:
    """Return True when a track can be muxed losslessly without re-encoding."""
    if align.segments:
        return False
    if abs(align.slope - 1.0) * master_duration > 0.015:
        return False
    if not (0 <= audio_ordinal < len(src_info.audio)):
        return False
    if src_info.audio[audio_ordinal].codec_name not in _STREAM_COPY_AUDIO_CODECS:
        return False
    raw_start = src_info.audio[audio_ordinal].raw.get("start_time")
    if raw_start is not None:
        try:
            if abs(float(raw_start)) > 0.010:
                return False
        except (TypeError, ValueError):
            return False
    if src_info.duration <= 0 or (src_info.duration + align.offset) < master_duration - 2.0:
        return False
    if abs(align.offset) >= master_duration * 0.5:
        return False
    return True


def _strip_adts_frames(data: bytes, skip_n: int, keep_n: int) -> tuple[bytes, int]:
    """Extract an exact range of raw ADTS AAC frames."""
    pos = 0
    end = len(data)
    out = bytearray()
    idx = 0
    kept = 0
    while pos + 7 <= end and kept < keep_n:
        if data[pos] != 0xFF or (data[pos + 1] & 0xF0) != 0xF0:
            raise RuntimeError(f"Ungültiger ADTS-Sync bei Byte {pos}.")
        flen = ((data[pos + 3] & 0x03) << 11) | (data[pos + 4] << 3) | ((data[pos + 5] & 0xE0) >> 5)
        if flen < 7 or pos + flen > end:
            break
        if idx >= skip_n:
            out.extend(data[pos:pos + flen])
            kept += 1
        pos += flen
        idx += 1
    return bytes(out), kept


def _run_cancellable_bytes(cmd: list[str], stop_event) -> bytes:
    if stop_event.is_set():
        raise MuxCancelled("Export wurde abgebrochen.")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
    )
    try:
        while True:
            if stop_event.is_set():
                raise MuxCancelled("Export wurde abgebrochen.")
            try:
                out, err = proc.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue
        if proc.returncode != 0:
            detail = err.decode("utf-8", errors="replace").strip()[-300:]
            raise RuntimeError(f"Paralleles AAC-Encoding fehlgeschlagen: {detail or proc.returncode}")
        return out
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.communicate(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
        raise


def _encode_parallel_aac(
    ffmpeg: str, source: str, audio_ordinal: int,
    align: AlignmentResult, master_duration: float,
    bitrate_kbps: int, out_path: Path, *,
    cancel_event=None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> None:
    """Encode an affine-aligned AAC track across multiple cores with frame-exact stitching."""
    sr = _PARALLEL_AAC_SR
    frame_samples = _PARALLEL_AAC_FRAME_SAMPLES
    lead_frames = _PARALLEL_AAC_LEAD_FRAMES
    priming_frames = _PARALLEL_AAC_PRIMING_FRAMES
    total_frames = int(math.ceil(master_duration * sr / frame_samples))
    max_workers = 2 if is_network_path(source) else min(6, max(2, _cpu_count() - 2))
    n_chunks = min(max_workers, max(2, total_frames // 200))
    frames_per_chunk = total_frames // n_chunks
    slope, offset = float(align.slope), float(align.offset)

    class _Stop:
        def __init__(self, ext, loc: threading.Event):
            self.ext = ext
            self.loc = loc

        def is_set(self) -> bool:
            return self.loc.is_set() or (self.ext is not None and self.ext.is_set())

    local_stop = threading.Event()
    stop = _Stop(cancel_event, local_stop)
    prog_lock = threading.Lock()
    done_count = 0

    def render_chunk(ci: int) -> tuple[int, bytes]:
        nonlocal done_count
        f0 = ci * frames_per_chunk
        f1 = total_frames if ci == n_chunks - 1 else (ci + 1) * frames_per_chunk
        want_frames = f1 - f0
        lead = lead_frames if ci > 0 else 0
        t_pre = max(0.0, (f0 - lead) * frame_samples / sr)
        t_end = f1 * frame_samples / sr
        s_pre = (t_pre - offset) / slope
        s_end = (t_end - offset) / slope + 0.30
        delay_ms = max(0.0, -s_pre * slope * 1000.0)
        s_trim_start = max(0.0, s_pre)
        seek = 0.0 if s_trim_start <= 2.5 else max(0.0, s_trim_start - 2.0)
        # Provide tail padding so FFmpeg flushes every requested AAC frame.
        need_out_dur = (want_frames + lead + priming_frames + 3) * frame_samples / sr
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error"]
        if seek > 0.0:
            cmd += ["-ss", f"{seek:.3f}", "-copyts"]
            af_pre = (
                f"atrim=start={_filter_number(s_trim_start)}:"
                f"end={_filter_number(max(s_trim_start + 0.1, s_end))},"
                f"asetpts=PTS-STARTPTS,aresample={sr}"
            )
        else:
            af_pre = (
                f"aresample={sr}:first_pts=0,"
                f"atrim=start={_filter_number(s_trim_start)}:"
                f"end={_filter_number(max(s_trim_start + 0.1, s_end))},"
                "asetpts=PTS-STARTPTS"
            )
        af = (
            f"{af_pre},{tempo_filter(slope)}"
            f"{delay_filter(int(round(delay_ms)))}"
            f"apad,atrim=duration={_filter_number(need_out_dur)}"
        )
        cmd += [
            "-i", source, "-vn", "-sn", "-dn", "-map", f"0:a:{audio_ordinal}",
            "-af", af, "-c:a", "aac", "-aac_coder", "fast",
            "-b:a", f"{bitrate_kbps}k", "-f", "adts", "pipe:1",
        ]
        raw = _run_cancellable_bytes(cmd, stop)
        skip_n = priming_frames + lead
        stripped, kept = _strip_adts_frames(raw, skip_n, want_frames)
        if kept != want_frames or not stripped:
            raise RuntimeError(f"AAC-Segment {ci} unvollständig ({kept}/{want_frames} Frames).")
        if progress_cb is not None:
            with prog_lock:
                done_count += 1
                progress_cb(done_count, n_chunks)
        return ci, stripped

    parts: dict[int, bytes] = {}
    with ThreadPoolExecutor(max_workers=n_chunks, thread_name_prefix="dubsync-aac") as ex:
        futures = [ex.submit(render_chunk, ci) for ci in range(n_chunks)]
        try:
            for fut in as_completed(futures):
                ci, payload = fut.result()
                parts[ci] = payload
        except BaseException:
            local_stop.set()
            raise

    check_cancelled(cancel_event)
    with open(out_path, "wb") as stream:
        for ci in range(n_chunks):
            stream.write(parts[ci])


def export_multilingual(
    master_path: str,
    tracks: list[TrackChoice],
    output_path: str,
    *,
    allow_low_confidence: bool = False,
    overwrite: bool = False,
    master_audio_metadata: dict[int, tuple[str, str]] | None = None,
    progress: Progress | None = None,
    cancel_event=None,
    audio_bitrate_kbps: int = 128,
    subtitle_options: SubtitleOptions | None = None,
) -> str:
    """Mux extra audio tracks into the master video, aligning by an affine time map.

    The master video and its existing audio/subtitle/attachment streams are copied.
    Each selected alternate audio is time-stretched with atempo and offset/padded to
    the master timeline. Complex edit differences are surfaced by alignment warnings;
    they are not silently claimed to be corrected by this affine export stage.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise ExportError("Export wurde abgebrochen.")
    ffmpeg, _ = require_media_tools()
    audio_bitrate_kbps = max(64, min(320, int(audio_bitrate_kbps)))
    master = Path(master_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    if not master.is_file():
        raise ExportError(f"Masterdatei nicht gefunden: {master}")
    if output == master or any(output == Path(t.path).expanduser().resolve() for t in tracks):
        raise ExportError("Die Ausgabedatei darf keine Eingabedatei überschreiben.")
    if output.exists() and not overwrite:
        raise ExportError(f"Ausgabedatei existiert bereits: {output}")

    master_info = probe_media(str(master))
    if not master_info.video:
        raise ExportError("Die Masterdatei enthält keinen Videostream.")
    if master_info.duration <= 0:
        raise ExportError("Laufzeit des Mastervideos konnte nicht ermittelt werden.")
    selected = [t for t in tracks if t.include]
    used_paths = {str(master)}
    for track in selected:
        source = Path(track.path).expanduser().resolve()
        if str(source) in used_paths:
            raise ExportError(f"Dieselbe Quelldatei wurde mehrfach ausgewählt: {source.name}")
        used_paths.add(str(source))
        if not source.is_file():
            raise ExportError(f"Audiodatei nicht gefunden: {source}")
        if track.alignment is None:
            raise ExportError(f"Keine Synchronisationsanalyse für {source.name} vorhanden.")
        if Path(track.alignment.source_path).expanduser().resolve() != source:
            raise ExportError(f"Synchronisationsanalyse gehört nicht zur ausgewählten Quelle: {source.name}")
        if Path(track.alignment.target_path).expanduser().resolve() != master:
            raise ExportError(f"Synchronisationsanalyse gehört nicht zum ausgewählten Master: {source.name}")
        if not track.alignment.safe_for_automatic_export and not allow_low_confidence:
            raise ExportError(
                f"Synchronisation für {source.name} ist unsicher. Prüfe die Warnungen oder erlaube den Export ausdrücklich."
            )
        if track.alignment.segments:
            issue = validate_timeline_layout(track.alignment.segments,
                                             track.alignment.source_duration,
                                             master_info.duration)
            if issue:
                raise ExportError(f"Ungültige Abschnittszuordnung für {source.name}: {issue}")
        if not 0.5 <= track.alignment.slope <= 2.0:
            raise ExportError(f"Unplausibler Zeitmaßstab für {source.name}: {track.alignment.slope:.5f}")

    if not selected:
        raise ExportError("Keine zusätzlichen Audiospuren ausgewählt.")

    include_subtitles = subtitle_options is not None and subtitle_options.mode != "off"
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() and not overwrite:
        raise ExportError(f"Ausgabe wurde inzwischen angelegt: {output}")
    temporary = output.with_name(f".{output.stem}.dubsync-{uuid.uuid4().hex[:10]}.mkv")
    input_args = ["-i", str(master)]
    filters: list[str] = []
    metadata_args: list[str] = []
    track_maps: list[str] = []
    encode_indices: list[int] = []
    expected_added_codecs: list[str] = []
    master_audio_count = len(master_info.audio)
    next_input_index = 1
    parallel_audio_dir: tempfile.TemporaryDirectory | None = None
    subtitle_directory = None

    # Optional user-defined label for a master audio stream. The master file itself
    # remains untouched; metadata is only rewritten in the new MKV container.
    for ordinal, (language, title) in (master_audio_metadata or {}).items():
        if not isinstance(ordinal, int) or ordinal < 0 or ordinal >= master_audio_count:
            raise ExportError(f"Ungültige Master-Audiospur für Metadaten: {ordinal}")
        language_code = _language_code(language)
        safe_title = (title or "").replace("\n", " ").replace("\r", " ").strip()[:180]
        if language_code != "und":
            metadata_args.extend([f"-metadata:s:a:{ordinal}", f"language={language_code}"])
        if safe_title:
            metadata_args.extend([f"-metadata:s:a:{ordinal}", f"title={safe_title}"])

    try:
        for index, track in enumerate(selected):
            check_cancelled(cancel_event)
            source = str(Path(track.path).expanduser().resolve())
            input_index = next_input_index
            next_input_index += 1
            align = track.alignment
            audio_ordinal = max(0, int(track.audio_ordinal))
            out_audio_index = master_audio_count + index
            label = f"dub{index}"
            src_info = probe_media(source)

            if _can_stream_copy_track(align, src_info, audio_ordinal, master_info.duration):
                if align.offset >= -0.005:
                    if align.offset >= 0.001:
                        input_args.extend(["-itsoffset", f"{align.offset:.6f}"])
                    if (src_info.duration + max(0.0, align.offset)) > master_info.duration + 1.5:
                        trim_len = max(0.1, master_info.duration - max(0.0, align.offset))
                        input_args.extend(["-t", f"{trim_len:.6f}"])
                    input_args.extend(["-i", source])
                else:
                    input_args.extend(["-ss", f"{-align.offset:.6f}"])
                    if (src_info.duration + align.offset) > master_info.duration + 1.5:
                        input_args.extend(["-t", f"{master_info.duration:.6f}"])
                    input_args.extend(["-i", source])
                track_maps.append(f"{input_index}:a:{audio_ordinal}")
                expected_added_codecs.append(src_info.audio[audio_ordinal].codec_name)
                if progress:
                    progress(min(90, int(80 * (index + 1) / max(1, len(selected)))),
                             "Audiospur verlustfrei per Stream-Copy einbinden …")
            else:
                used_parallel = False
                if (not align.segments
                        and master_info.duration >= 60.0
                        and abs(align.offset) < master_info.duration * 0.25
                        and _cpu_count() >= 4):
                    if parallel_audio_dir is None:
                        parallel_audio_dir = tempfile.TemporaryDirectory(prefix="dubsync-aac-")
                    aac_file = Path(parallel_audio_dir.name) / f"dub{index}.aac"
                    try:
                        if progress:
                            progress(0, "Paralleles Multi-Core-AAC-Encoding …")
                        _encode_parallel_aac(
                            ffmpeg, source, audio_ordinal, align,
                            master_info.duration, audio_bitrate_kbps, aac_file,
                            cancel_event=cancel_event,
                            progress_cb=(
                                lambda done, tot: progress(
                                    min(85, int(85 * done / max(1, tot))),
                                    f"Paralleles AAC-Encoding ({done}/{tot}) …",
                                )
                            ) if progress else None,
                        )
                        input_args.extend(["-i", str(aac_file)])
                        track_maps.append(f"{input_index}:a:0")
                        expected_added_codecs.append("aac")
                        used_parallel = True
                    except MuxCancelled:
                        raise
                    except Exception as exc:
                        logging.getLogger("dubsync").warning(
                            "Paralleles AAC-Encoding fehlgeschlagen, nutze Standardpfad: %s", exc
                        )
                if not used_parallel:
                    input_args.extend(["-i", source])
                    if align.segments:
                        filters.extend(_piecewise_audio_filters(input_index, audio_ordinal, label,
                                                                 align, master_info.duration))
                    else:
                        slope, offset = align.slope, align.offset
                        # Negative offset trims early source audio; positive offset adds silence.
                        source_skip = max(0.0, -offset / slope)
                        delay_ms = max(0, int(round(offset * 1000.0)))
                        chain = (
                            f"[{input_index}:a:{audio_ordinal}]aresample=48000:first_pts=0,"
                            f"atrim=start={_filter_number(source_skip)},asetpts=PTS-STARTPTS,"
                            f"{tempo_filter(slope)}"
                            f"{delay_filter(delay_ms)}apad,"
                            f"atrim=duration={_filter_number(master_info.duration)}[{label}]"
                        )
                        filters.append(chain)
                    track_maps.append(f"[{label}]")
                    encode_indices.append(out_audio_index)
                    expected_added_codecs.append("aac")

            language = _language_code(track.language)
            title = (track.title or Path(source).stem).replace("\n", " ").replace("\r", " ")[:180]
            metadata_args.extend([
                f"-metadata:s:a:{out_audio_index}", f"language={language}",
                f"-metadata:s:a:{out_audio_index}", f"title={title}",
                f"-disposition:a:{out_audio_index}", "0",
            ])

        # Das Mastervideo bleibt kopiert. Vorhandene Master-Audios und Untertitel werden
        # ebenfalls kopiert; nur neu zu synchronisierende Spuren werden codiert.
        command = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "warning", "-progress", "pipe:1", "-nostats"]
        if include_subtitles:
            from .subtitles import prepare_subtitles

            subtitle_directory = tempfile.TemporaryDirectory(prefix="dubsync-sub-")
            if progress:
                progress(0, "Untertitel suchen / erzeugen …")
            captions = prepare_subtitles(master, master_info, subtitle_options,
                                         Path(subtitle_directory.name), ffmpeg, cancel_event,
                                         progress=(lambda message: progress(0, message)) if progress else None)
            input_args.extend(["-i", str(captions)])
    except MuxCancelled as exc:
        if subtitle_directory is not None:
            subtitle_directory.cleanup()
        if parallel_audio_dir is not None:
            parallel_audio_dir.cleanup()
        raise ExportError(str(exc)) from exc
    except (SubtitleError, OSError) as exc:
        if subtitle_directory is not None:
            subtitle_directory.cleanup()
        if parallel_audio_dir is not None:
            parallel_audio_dir.cleanup()
        raise ExportError(f"Untertitel konnten nicht vorbereitet werden: {exc}") from exc
    except BaseException:
        if subtitle_directory is not None:
            subtitle_directory.cleanup()
        if parallel_audio_dir is not None:
            parallel_audio_dir.cleanup()
        raise

    command += input_args
    command += ["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", "-map", "0:t?"]
    for spec in track_maps:
        command += ["-map", spec]
    if include_subtitles:
        command += ["-map", f"{next_input_index}:s:0"]
    command += ["-map_metadata", "0", "-map_chapters", "0", "-c:v", "copy",
                "-c:a", "copy", "-c:s", "copy", "-c:t", "copy"]
    if include_subtitles:
        command += [f"-metadata:s:s:{master_info.subtitle_streams}",
                    f"language={_language_code(subtitle_options.language)}",
                    f"-metadata:s:s:{master_info.subtitle_streams}", "title=Untertitel",
                    f"-disposition:s:{master_info.subtitle_streams}", "0"]
    for output_audio_index in encode_indices:
        command += [f"-c:a:{output_audio_index}", "aac",
                    f"-aac_coder:a:{output_audio_index}", "fast",
                    f"-b:a:{output_audio_index}", f"{audio_bitrate_kbps}k"]
    command += metadata_args
    command += ["-disposition:a:0", "default"]
    command += ["-max_interleave_delta", "0", "-f", "matroska", str(temporary)]
    if filters:
        # filter_complex must appear after inputs; it is inserted before map options.
        # Since the final command is assembled from options, safely insert directly
        # after all `-i` pairs and before maps.
        first_map = command.index("-map")
        command[first_map:first_map] = ["-filter_complex", ";".join(filters)]

    def progress_line(line: str) -> None:
        key, sep, value = line.strip().partition("=")
        if not sep or not progress or key not in {"out_time_us", "out_time_ms"}:
            return
        try:
            seconds = float(value) / 1_000_000.0
            percent = min(99, max(0, int(100 * seconds / master_info.duration)))
        except (ValueError, OverflowError, ZeroDivisionError):
            return
        progress(percent, "Untertitelspur und Audios muxen …"
                 if include_subtitles else "Muxing und Synchronisation …")

    try:
        if progress:
            progress(0, "Starte FFmpeg-Muxing …")
        with tempfile.TemporaryFile(mode="w+b") as log:
            return_code = run_mux(command, log, progress_line, cancel_event)
            if return_code != 0:
                log.seek(max(0, log.seek(0, os.SEEK_END) - 5000))
                log_text = log.read(5000).decode("utf-8", errors="replace")
                raise ExportError("FFmpeg-Export fehlgeschlagen:\n" + log_text)
        check_cancelled(cancel_event)
        if not temporary.is_file() or temporary.stat().st_size < 1024:
            raise ExportError("FFmpeg hat keine plausible Ausgabedatei erzeugt.")
        if progress:
            progress(98, "Prüfe exportierte Datei …")
        checked = probe_media(str(temporary))
        _verify_mux_output(master_info, checked, len(selected),
                           added_subtitles=int(include_subtitles),
                           expected_added_codecs=expected_added_codecs)

        check_cancelled(cancel_event)
        try:
            promote_output(temporary, output, overwrite=overwrite)
        except FileExistsError as exc:
            raise ExportError(f"Die Ausgabedatei existiert inzwischen: {output}") from exc
        if progress:
            try:
                progress(100, "Export geprüft und abgeschlossen.")
            except Exception:
                # Publication is the commit point: a late callback failure
                # must not report a successfully published export as failed.
                logging.getLogger("dubsync").exception("Fortschrittsmeldung nach Export fehlgeschlagen")
        return str(output)
    except MuxCancelled as exc:
        raise ExportError(str(exc)) from exc
    except OSError as exc:
        raise ExportError(f"Datei- oder Prozessfehler beim Export: {exc}") from exc
    finally:
        if subtitle_directory is not None:
            subtitle_directory.cleanup()
        if parallel_audio_dir is not None:
            parallel_audio_dir.cleanup()
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass
