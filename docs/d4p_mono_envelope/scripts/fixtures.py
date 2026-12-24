"""Generate the bounded test corpus in a new temporary folder, compare every file and check what must hold."""
import json, math, subprocess, tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import numpy as np
from compare import GAIN, RATE, WINDOW, at, compare, envelope, pcm

SR = 48000


def tone(seconds, db=0.0, sr=SR, freq=440):
    return 10 ** (db / 20) * math.sqrt(2) * np.sin(2 * np.pi * freq * np.arange(int(sr * seconds)) / sr)   # RMS = db


def ramp(seconds, start, stop, sr=SR):
    return tone(seconds, 0, sr) * 10 ** (np.linspace(start, stop, int(sr * seconds)) / 20)


def quiet(seconds, sr=SR):
    return np.zeros(int(sr * seconds))


def speech(sr=SR):
    noise, parts = np.random.default_rng(7), [quiet(0.7, sr)]
    for index in range(12):
        parts += [10 ** (-18 / 20) * noise.standard_normal(int(sr * 0.45)) / 1.2, quiet(0.15 + 0.1 * (index % 4), sr)]
    return np.concatenate([*parts, quiet(1.5, sr)])


def corpus():
    fade = np.concatenate([ramp(6, -60, -14), tone(14, -14), ramp(12, -14, -70), quiet(2)])
    out = {f"constant_{-db}db.flac": (tone(8, db), SR) for db in (-6, -20, -25, -27, -31, -33, -34, -60, -88)}
    out |= {
        "silence.flac": (quiet(8), SR), "near_silence_1lsb.flac": (tone(8, -98), SR),
        "near_full_scale_sine.flac": (tone(8, -3.02), SR),
        "near_full_scale_square.flac": (0.9999 * np.sign(tone(8, 0, freq=100)), SR),
        "over_full_scale.wav": (1.3 * np.sign(tone(8, 0, freq=100)), SR),       # 32-bit float, as a hot lossy decode can be
        "fades_34s.flac": (fade, SR), "speech.flac": (speech(), SR),
        "fades_12s.flac": (np.concatenate([ramp(3, -60, -14), tone(4, -14), ramp(5, -14, -70)]), SR),
        "slow_fade_150s.flac": (np.concatenate([ramp(20, -60, -16), tone(90, -16), ramp(40, -16, -66)]), SR),
        "quiet_passages_60s.flac": (np.concatenate([tone(10, -15), quiet(3), tone(20, -28), quiet(5), tone(18, -15), quiet(4)]), SR),
        "low_end_27db.flac": (np.concatenate([tone(4, -34), tone(20, -15), tone(6, -24.5), quiet(1)]), SR),
        "long_form_40min.flac": (np.tile(np.concatenate([ramp(10, -50, -16, 32000), tone(100, -18, 32000), ramp(10, -16, -60, 32000)]), 20), 32000)}
    out |= {f"fades_{rate}.flac": (np.concatenate([ramp(3, -60, -14, rate), tone(4, -14, rate), ramp(5, -14, -70, rate)]), rate)
            for rate in (22050, 32000, 44100, 96000)}
    out |= {f"fades.{ext}": (fade, SR) for ext in ("wav", "mp3", "m4a", "ogg", "aiff")}
    out |= {"fades_44100.mp3": (np.concatenate([ramp(3, -60, -14, 44100), tone(4, -14, 44100), ramp(5, -14, -70, 44100)]), 44100)}
    return out


def write(path, samples, rate, channels=1, extra=()):
    codec = {".flac": ["-sample_fmt", "s16"], ".mp3": ["-b:a", "128k"], ".m4a": ["-c:a", "aac", "-b:a", "128k"]}.get(path.suffix, [])
    codec = ["-c:a", "pcm_f32le"] if path.name == "over_full_scale.wav" else codec
    subprocess.run(["ffmpeg", "-v", "error", "-f", "f64le", "-ar", str(rate), "-ac", str(channels), "-i", "-", *codec, *extra, str(path)],
                   input=np.asarray(samples, "<f8").tobytes(), check=True)


def main():
    with tempfile.TemporaryDirectory(prefix="mono-fixtures-") as folder:
        folder = Path(folder)
        files = []
        for name, (samples, rate) in corpus().items():
            write(folder / name, samples, rate); files.append(folder / name)
        fade, rate = corpus()["fades_34s.flac"]
        write(folder / "control_dual_mono.flac", np.repeat(fade, 2), rate, 2)
        write(folder / "control_stereo.flac", np.column_stack([fade, 0.5 * tone(len(fade) / rate, -16, freq=700)]).ravel(), rate, 2)
        write(folder / "control_left_only.flac", np.column_stack([fade, 0 * fade]).ravel(), rate, 2)
        files += [folder / f"control_{n}.flac" for n in ("dual_mono", "stereo", "left_only")]
        # Two audio streams: ffmpeg's automatic choice is the stereo one, although the first is mono.
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(folder / "fades_34s.flac"), "-i", str(folder / "control_left_only.flac"),
                        "-map", "0:a", "-map", "1:a", "-c:a", "aac", str(folder / "control_mono_then_stereo.m4a")], check=True)
        files.append(folder / "control_mono_then_stereo.m4a")
        raw = at.decode_audio_to_pcm(folder / "fades_12s.flac", RATE)
        slow, fast = at.compute_envelope(raw, RATE, WINDOW), envelope(pcm(folder / "fades_12s.flac"), WINDOW)
        assert slow[0] == fast[0] and max(abs(a - b) for a, b in zip(slow[1], fast[1])) < 1e-9, "envelope() is not the legacy one"
        with ProcessPoolExecutor(3) as pool:
            for path, row in zip(files, pool.map(compare, files)):
                assert row["same_identity"] and row["same_tail"], path.name
                if "control" in path.name:
                    assert row["same_result"], path.name
                else:
                    assert row["channels"] == 1 and row["fixed_is_native"], path.name
                print(json.dumps({"file": path.name, **row}))


if __name__ == "__main__":
    main()
