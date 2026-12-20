"""The forecasts' optional music bed, mixed at render time in one ffmpeg pass.

    time     0      1 s                            end of voice          + 3 s
    bed      full gain ................................ full gain, then fades to silence
    voice    (silent) speech ........................... (silent)

The bed starts with the file.  The voice starts where it always has, after the 1 s lead-in, which is now the
musical introduction.  The bed plays on underneath at its configured gain, fades to silence over the 3 s after the
voice ends, and the recording ends there.  A bed shorter than that is repeated with a 2 s crossfade.

The voice keeps its calibrated per-voice gain (speech_audio); the bed has its own, relative to the file itself (0 dB
is unity).  There is no loudness normalization or dynamics processing to move that balance: only the usual peak
limiter, on the finished mix.  Without a bed the forecast is encoded by speech_audio exactly as before.
"""
import json
import math
import subprocess

import speech_audio

OUTRO_SECONDS = 3.0
CROSSFADE_SECONDS = 2.0
MIN_BED_SECONDS = 10.0
PROBE_TIMEOUT_SECONDS = 30
MIX_TIMEOUT_SECONDS = 180


class MusicBedError(RuntimeError):
    """The bed cannot be used for this render; the forecast goes out as voice only."""


def configured(config):
    """``{"path", "gain_db"}`` when the station wants a bed, else None."""
    bed = config.get("forecast_music_bed") or {}
    if not bed.get("enabled"):
        return None
    return {"path": str(bed.get("path") or ""), "gain_db": float(bed.get("gain_db", -13.0))}


def audio_seconds(path):
    """The duration of the audio in ``path``."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise MusicBedError(f"{path} cannot be read as audio.")
    data = json.loads(result.stdout)
    if not data.get("streams"):
        raise MusicBedError(f"{path} holds no audio.")
    seconds = float(data["format"]["duration"])
    if not 0 < seconds < math.inf:
        raise MusicBedError(f"{path} has no usable duration.")
    return seconds


def copies_needed(bed_seconds, total_seconds):
    """How many times the bed is chained to cover ``total_seconds``: one spare beyond the arithmetic, because a
    compressed file's stated duration is not exact."""
    if bed_seconds >= total_seconds:
        return 1
    return math.ceil((total_seconds - CROSSFADE_SECONDS) / (bed_seconds - CROSSFADE_SECONDS)) + 1


def ffmpeg_args(speech_path, bed_path, speech_seconds, bed_seconds, output_path, speech_gain_db, bed_gain_db,
                metadata):
    lead = speech_audio.LEAD_IN_MS / 1000
    total = lead + speech_seconds + OUTRO_SECONDS
    copies = copies_needed(bed_seconds, total)
    shape = f"aresample={speech_audio.SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo"
    graph = [f"[0:a]{shape},volume={float(speech_gain_db):.3f}dB,adelay={speech_audio.LEAD_IN_MS}:all=1[voice]"]
    graph += [f"[{i + 1}:a:0]{shape}[b{i}]" for i in range(copies)]
    looped = "b0"
    for i in range(1, copies):
        graph.append(f"[{looped}][b{i}]acrossfade=d={CROSSFADE_SECONDS}:c1=tri:c2=tri[x{i}]")
        looped = f"x{i}"
    graph.append(f"[{looped}]volume={float(bed_gain_db):.3f}dB,atrim=end={total:.6f},"
                 f"afade=t=out:st={lead + speech_seconds:.6f}:d={OUTRO_SECONDS}[bed]")
    graph.append(f"[voice][bed]amix=inputs=2:duration=longest:normalize=0,"
                 f"alimiter=limit={speech_audio.LIMITER_CEILING}:level=false:latency=1[out]")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(speech_path)]
    for _ in range(copies):
        cmd += ["-i", str(bed_path)]
    cmd += ["-filter_complex", ";".join(graph), "-map", "[out]", "-map_metadata", "-1", "-c:a", "flac",
            "-sample_fmt", "s16", "-compression_level", speech_audio.FLAC_COMPRESSION_LEVEL]
    for key, value in metadata.items():
        cmd += ["-metadata", f"{key}={value}"]
    cmd.append(str(output_path))
    return cmd


def mix_flac(speech_path, bed, output_path, speech_gain_db, metadata):
    """Write ``speech_path`` over the ``bed`` (see ``configured``).  Raises ``MusicBedError`` for any failure."""
    try:
        if not bed["path"]:
            raise MusicBedError("No music bed file is chosen.")
        bed_seconds = audio_seconds(bed["path"])
        if bed_seconds < MIN_BED_SECONDS:
            raise MusicBedError(f"The music bed is shorter than {MIN_BED_SECONDS:g} seconds ({bed_seconds:.1f} s).")
        subprocess.run(
            ffmpeg_args(speech_path, bed["path"], audio_seconds(speech_path), bed_seconds, output_path,
                        speech_gain_db, bed["gain_db"], metadata),
            check=True, timeout=MIX_TIMEOUT_SECONDS, capture_output=True, text=True)
    except MusicBedError:
        raise
    except subprocess.CalledProcessError as exc:
        last = (exc.stderr or "").strip().splitlines()
        raise MusicBedError(f"Mixing failed: {last[-1] if last else exc}") from exc
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise MusicBedError(f"Mixing failed: {exc}") from exc
