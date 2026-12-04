"""2.1-B Release B: automated program recording.

The playback engine plays, this package decides, and the recorder
(aircheck.manual) captures and publishes. Nothing here calls the engine or
touches playout: program boundaries are read from the evidence the engine
already writes (LogItem.played_at, PlayEvent and PlayEventSegment), and every
recording is driven through the recorder's existing scheduler commands.
"""
