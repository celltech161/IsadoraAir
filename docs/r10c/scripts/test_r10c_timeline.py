"""R10-C phase A: is the media timeline that GStreamer gives an audio-range file that of the intact file?

The engine ends a deck at the first buffer whose stream time plus duration reaches the Cue Out. For every generated file
that is range-verified this compares, with the intact file of the same format: the decoded samples, and the buffer in which
that rule fires for a Cue Out at several positions. Copy to library/tests/ and run it in the isolated runner. No engine, no
sound card, no database."""
import hashlib
import tempfile
from pathlib import Path

import gi
from django.test import SimpleTestCase

gi.require_version("Gst", "1.0")
from gi.repository import Gst                                               # noqa: E402

from library.tests import media_integrity_fixtures as fixtures              # noqa: E402


def play(path):
    pipeline = Gst.parse_launch("filesrc name=f ! decodebin ! audioconvert ! audio/x-raw,format=S32LE ! fakesink name=s sync=false")
    pipeline.get_by_name("f").set_property("location", str(path))
    buffers, digest, segment = [], hashlib.sha256(), [None]

    def seen(_pad, info):
        if info.type & Gst.PadProbeType.BUFFER:
            data = info.get_buffer()
            ok, view = data.map(Gst.MapFlags.READ)
            digest.update(view.data)
            data.unmap(view)
            buffers.append((segment[0].to_stream_time(Gst.Format.TIME, data.pts), data.duration))
        elif info.get_event().type == Gst.EventType.SEGMENT:
            segment[0] = info.get_event().parse_segment().copy()
        return Gst.PadProbeReturn.OK
    pipeline.get_by_name("s").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM, seen)
    pipeline.set_state(Gst.State.PLAYING)
    end = pipeline.get_bus().timed_pop_filtered(60 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipeline.set_state(Gst.State.NULL)
    return buffers, digest.hexdigest(), end.type == Gst.MessageType.EOS if end else False


def fires(buffers, seconds):
    at = int(seconds * Gst.SECOND)
    return next((start / Gst.SECOND for start, length in buffers if start + length >= at), None)


class Timeline(SimpleTestCase):
    def test_every_range_verified_fixture(self):
        Gst.init(None)
        verdicts, lines = [], []
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            cases, known = fixtures.build(folder), {}
            for name, (expected, _codes, _truth) in sorted(cases.items()):
                if expected.endswith("/file"):
                    buffers, digest, _ended = play(folder / name)
                    known.setdefault(digest, (name, buffers))
            for name, (expected, _codes, truth) in sorted(cases.items()):
                if not expected.endswith("/range"):
                    continue
                buffers, digest, ended = play(folder / name)
                reference, intact = known.get(digest, (None, None))
                length = (buffers[-1][0] + buffers[-1][1]) / Gst.SECOND
                points = [length * part for part in (0.1, 0.5, 0.9, 0.99)]
                same = intact is not None and all(abs(fires(buffers, p) - fires(intact, p)) < 1e-6 for p in points)
                verdicts.append(same)
                lines.append(f"TIMELINE {name:34} {expected:22} ended={ended} "
                             f"samples={'as ' + reference if reference else 'DIFFER'} timeline={'same' if same else 'DIFFERS'} {'' if same else truth}")
        print("\n" + "\n".join(lines) + f"\nTIMELINE {sum(verdicts)} of {len(verdicts)} the same")
