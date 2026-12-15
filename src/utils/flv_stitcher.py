import copy
import os
from dataclasses import dataclass, field

_AUDIO, _VIDEO, _SCRIPT = 8, 9, 18
_TAG_HEADER_SIZE = 11
_PREV_TAG_SIZE = 4
_FLV_HEADER_SIZE = 13  # 9-byte header and the first PreviousTagSize
_VIDEO_SETUPS = (b"\x17\x00", b"\x1c\x00")  # H.264 and H.265
_ON_METADATA = b"\x02\x00\x0aonMetaData"  # AMF0 string "onMetaData"
# A connection that starts further back than this behind what the stream
# already holds restarted its timestamps. A reconnect resends a few seconds.
_RESEND_LIMIT_MS = 10_000
# A resend longer than this may be a restart instead, so the recording is kept.
_LONG_RESEND_MS = 5_000
# Frames stamped 0 start the timeline only when the next frames follow closely.
_ZERO_START_MS = 1_000
# Timestamps of one track further apart than this leave a hole in a connection;
# timestamps that go further back than this make its cuts unreliable.
_GAP_MS = 1_000
# A partial tag left by a broken connection is assumed shorter than this; a
# longer span counts as skipped data.
_MAX_PARTIAL_TAG = 1 << 20
_SEARCH_BLOCK = 1 << 20
_BUFFER_SIZE = 1 << 20


@dataclass
class StitchReport:
    """What the stitch found in a recording and changes in it."""

    connections: int
    resent_ms: int = 0  # media sent again by a reconnect, kept once
    missing_ms: int = 0  # media not recorded between two connections
    restarts: int = 0  # connections whose timestamps started over
    duration: float | None = None  # seconds from the first to the last media frame
    # Why the stitched stream may miss media the recording holds.
    problems: list = field(default_factory=list)


@dataclass
class _Connection:
    start: int  # offset of the first tag
    end: int = 0  # offset after the last whole tag
    first: dict = field(default_factory=dict)  # track -> first frame (video: keyframe)
    last: dict = field(default_factory=dict)  # track -> last frame
    earliest: dict = field(default_factory=dict)  # track -> first frame of any kind
    zero_start: bool = False  # frames stamped 0 belong to the timeline
    zero_tracks: set = field(default_factory=set)  # frames stamped 0 before any other
    offset: int = 0  # ms added to the connection's timestamps
    cut: dict = field(default_factory=dict)  # track -> first timestamp dropped
    skip: set = field(default_factory=set)  # tracks earlier connections cover
    spans: dict = field(default_factory=dict)  # track -> [start, end) without holes
    rewound: bool = False  # timestamps went back inside the connection
    video_setups: set = field(default_factory=set)  # bodies of video setup tags


@dataclass
class FlvStitch:
    """How to join the connections of one FLV recording."""

    header: bytes
    connections: list  # the connections that hold frames
    parts: int  # FLV streams in the file, with or without frames
    report: StitchReport
    video_setups: int = 0  # different video setup tags in the recording
    video_codecs: frozenset = frozenset()  # FLV codec ids of those tags


def plan_flv_stitch(src) -> FlvStitch | None:
    """Decides how to join the FLV streams that connections appended to `src`."""
    # Returns None when `src` is not FLV. Each connection starts with its own FLV
    # header and setup tags, and resends the last seconds before the previous
    # connection ended. A stream that starts again inside a connection, up to ten
    # seconds back, counts as a connection too. Where a later connection continues
    # a track past the earlier ones, the earlier copy is cut back to where it
    # starts the track: video at its first keyframe, audio at its first frame. A
    # connection that adds nothing to a track is left out of it. A connection that
    # restarted its timestamps continues after the earlier ones.
    with open(src, "rb", buffering=_BUFFER_SIZE) as file:
        header = file.read(_FLV_HEADER_SIZE)
        if not _is_flv_header(header):
            return None
        connections, skipped = _index(file, os.fstat(file.fileno()).st_size)
    report = _plan(connections)
    if skipped:
        report.problems.append(f"{skipped} bytes of unreadable data were skipped")
    if not report.connections:
        report.problems.append("the recording holds no audio or video frames")
    elif any(c.zero_tracks and not c.earliest for c in connections):
        # Frames stamped 0 are placed by the frames after them; without any,
        # their place on the timeline is unknown.
        report.problems.append(
            "a stream connection was left out although it holds frames stamped 0"
        )
    setups = frozenset().union(*(c.video_setups for c in connections))
    codecs = frozenset(setup[0] & 0x0F for setup in setups)
    if len(codecs) > 1:
        report.problems.append(
            "its video changes codec mid-stream and the MP4 holds only the first one"
        )
    if report.connections > 1 and any(c.rewound for c in connections):
        # A cut drops everything from its timestamp on, so after timestamps
        # went back it also drops frames that nothing else holds.
        report.problems.append("timestamps went back inside a stream connection")
    return FlvStitch(
        header,
        [c for c in connections if c.first],
        len(connections),
        report,
        len(setups),
        codecs,
    )


def write_flv_stitch(src, stitch, out):
    """Writes the joined stream to the binary stream `out`."""
    with open(src, "rb", buffering=_BUFFER_SIZE) as file:
        out.write(stitch.header)
        _copy(file, out, stitch.connections)


def _is_flv_header(data):
    return (
        len(data) >= _FLV_HEADER_SIZE
        and data[:4] == b"FLV\x01"
        and int.from_bytes(data[5:9], "big") == 9
        and data[9:13] == b"\0\0\0\0"
    )


def _index(file, file_size):
    """Finds each connection's tags and the timestamps the stitch needs."""
    # Also returns how many bytes that no partial tag explains had to be skipped.
    connections = []
    connection = None
    skipped = 0
    before_resend = None
    pos = _FLV_HEADER_SIZE
    while True:
        if connection is None:
            connection = _Connection(pos)
            connections.append(connection)
            has_media = False
            zero_tracks = connection.zero_tracks
            setup_start = None  # where the setup tags before the next frame start
            newest = {}  # track -> highest timestamp seen
            before_resend = None  # the connection as it was at `setup_start`
        file.seek(pos)
        head = file.read(_FLV_HEADER_SIZE)
        if len(head) < _TAG_HEADER_SIZE:
            break
        if _is_flv_header(head):
            connection.end = pos
            connection = None
            pos += _FLV_HEADER_SIZE
            continue

        tag_type = head[0] & 0x1F
        size = int.from_bytes(head[1:4], "big")
        end = pos + _TAG_HEADER_SIZE + size + _PREV_TAG_SIZE
        valid = (
            tag_type in (_AUDIO, _VIDEO, _SCRIPT)
            and head[8:11] == b"\0\0\0"
            and end <= file_size
        )
        if valid:
            file.seek(end - _PREV_TAG_SIZE)
            valid = int.from_bytes(file.read(_PREV_TAG_SIZE), "big") == (
                _TAG_HEADER_SIZE + size
            )
        if not valid:
            # A connection that broke mid-tag leaves a partial tag, then the
            # next connection's header inside the length that tag claimed.
            connection.end = pos
            connection = None
            found = _find_flv_header(file, pos + 1)
            resume = file_size if found is None else found
            # A header right at the tag's end means the whole tag is there.
            if resume >= end or resume - pos > _MAX_PARTIAL_TAG:
                skipped += resume - pos
            if found is None:
                break
            pos = found + _FLV_HEADER_SIZE
            continue

        file.seek(pos + _TAG_HEADER_SIZE)
        start = file.read(min(size, 2))
        if tag_type == _VIDEO and start in _VIDEO_SETUPS:
            connection.video_setups.add(start + file.read(size - 2))
        ts = _timestamp(head)
        if not _is_media(tag_type, start):
            if setup_start is None:
                setup_start = pos
        else:
            keyframe = _is_keyframe(tag_type, start)
            if (
                tag_type == _VIDEO
                and keyframe
                and 0 < connection.last.get(_VIDEO, ts) - ts <= _RESEND_LIMIT_MS
            ):
                # The server started the stream again without closing the
                # connection: it sends the last seconds again from a keyframe,
                # after any setup tags. That is a reconnect without an FLV header.
                if before_resend:
                    connection = connections[-1] = before_resend
                pos = connection.end = pos if setup_start is None else setup_start
                connection = None
                continue
            # Audio sent again may come between the setup tags and the keyframe.
            # It belongs to the next connection if that keyframe follows.
            if not 0 < newest.get(tag_type, ts) - ts <= _RESEND_LIMIT_MS:
                setup_start = before_resend = None
            elif setup_start is not None and not before_resend:
                before_resend = copy.deepcopy(connection)
            newest[tag_type] = max(ts, newest.get(tag_type, ts))
            if not has_media and ts == 0 and not keyframe:
                zero_tracks.add(tag_type)
            else:
                if not has_media:
                    has_media = True
                    connection.zero_start = bool(zero_tracks) and ts < _ZERO_START_MS
                    if connection.zero_start and _AUDIO in zero_tracks:
                        connection.first[_AUDIO] = connection.last[_AUDIO] = 0
                        connection.earliest[_AUDIO] = 0
                        connection.spans[_AUDIO] = [[0, 1]]
                if tag_type == _AUDIO or keyframe:
                    connection.first.setdefault(tag_type, ts)
                connection.earliest.setdefault(tag_type, ts)
                spans = connection.spans.setdefault(tag_type, [])
                ahead = ts - connection.last.get(tag_type, ts)
                if spans and 0 <= ahead <= _GAP_MS:
                    spans[-1][1] = ts + 1
                else:
                    spans.append([ts, ts + 1])
                    connection.rewound |= ahead < -_GAP_MS
                connection.last[tag_type] = ts
        pos = end
        connection.end = pos
    return connections, skipped


def _find_flv_header(file, pos):
    """Returns the offset of the next valid FLV header from `pos`, or None."""
    while True:
        file.seek(pos)
        block = file.read(_SEARCH_BLOCK + _FLV_HEADER_SIZE)
        if len(block) < _FLV_HEADER_SIZE:
            return None
        i = block.find(b"FLV\x01")
        while 0 <= i <= len(block) - _FLV_HEADER_SIZE:
            if _is_flv_header(block[i : i + _FLV_HEADER_SIZE]):
                return pos + i
            i = block.find(b"FLV\x01", i + 1)
        if len(block) <= _SEARCH_BLOCK:
            return None
        pos += _SEARCH_BLOCK


def _plan(connections):
    """Sets each connection's skipped tracks, the cuts at its end and its offset."""
    report = StitchReport(sum(1 for c in connections if c.first))
    _place_runs(_group_runs(connections, report), report)
    return report


def _group_runs(connections, report):
    """Splits the connections into runs between timestamp restarts."""
    # Sets the tracks each connection skips, counts resent and missing time and
    # restarts in `report`, and returns the runs.
    runs = []
    covered = {}  # track -> last timestamp the current run holds
    for connection in connections:
        if not connection.first:
            # Frames before any keyframe cannot start the stream, but nothing
            # else may hold them either.
            if connection.last and runs:
                connection.skip = set(connection.last)
                runs[-1].append(connection)
            continue
        start = min(connection.first.values())
        reach = max(covered.values()) if covered else None
        if reach is None or reach - start > _RESEND_LIMIT_MS:
            if reach is not None:
                report.restarts += 1
                report.problems.append(
                    f"a reconnect went {(reach - start) / 1000:.1f}s back and was "
                    "joined as a timestamp restart, which may have been a long resend"
                )
            runs.append([])
            covered = {}
        elif start < reach:
            report.resent_ms += min(reach, max(connection.last.values())) - start
            if reach - start > _LONG_RESEND_MS:
                report.problems.append(
                    f"a reconnect went {(reach - start) / 1000:.1f}s back, "
                    "which may have been a timestamp restart"
                )
        else:
            report.missing_ms += start - reach

        connection.skip = {
            track
            for track, ts in connection.last.items()
            if track not in connection.first or ts <= covered.get(track, ts - 1)
        }
        for track, ts in connection.last.items():
            if track not in connection.skip:
                covered[track] = ts
        runs[-1].append(connection)
    return runs


def _place_runs(runs, report):
    """Sets each connection's cuts and offset."""
    # Records the stitched duration and any left-out media in `report`.
    offset = 0
    previous_end = first_written = None
    for run in runs:
        # Each track of a connection ends where a later connection of the same run
        # that continues the track starts it.
        later = {}
        for connection in reversed(run):
            connection.cut = dict(later)
            for track, ts in connection.first.items():
                if track not in connection.skip:
                    later[track] = min(ts, later.get(track, ts))
        report.problems.extend(dict.fromkeys(_left_out_media(run)))
        kept = [(c, t) for c in run for t in c.first if t not in c.skip]
        if previous_end is not None:
            offset = previous_end + 1 - min(c.first[t] for c, t in kept)
        for connection in run:
            connection.offset = offset
        if first_written is None:
            first_written = offset + min(c.first[t] for c, t in kept)
        previous_end = offset + max(c.last[t] for c, t in kept)

    if previous_end is not None:
        report.duration = (previous_end - first_written) / 1000


def _left_out_media(run):
    """Yields why frames that a run leaves out are written by nothing else."""
    # A skipped track is left out whole, a cut track from its cut on. Frames
    # before a connection's first keyframe count only when it has none.
    written = {}  # track -> [start, end) spans the stitch writes
    for connection in run:
        for track, first in connection.first.items():
            if track not in connection.skip:
                end = connection.cut.get(track, float("inf"))
                written.setdefault(track, []).extend(
                    _spans(connection, track, first, end)
                )
    written = {track: _merge(spans) for track, spans in written.items()}
    for connection in run:
        for track in connection.last:
            if track in connection.skip:
                start = connection.first.get(track, connection.earliest[track])
                problem = (
                    "a reconnect was left out although it holds media the others lack"
                )
            elif track in connection.cut:
                start = connection.cut[track]
                problem = (
                    "a connection was cut back to a reconnect that lacks its media"
                )
            else:
                continue
            if not all(
                any(
                    lo <= span_lo and span_hi <= hi for lo, hi in written.get(track, [])
                )
                for span_lo, span_hi in _spans(connection, track, start)
            ):
                yield problem


def _spans(connection, track, start, end=float("inf")):
    """The stretches of a track that a connection holds in [start, end)."""
    spans = ((max(lo, start), min(hi, end)) for lo, hi in connection.spans[track])
    return [(lo, hi) for lo, hi in spans if lo < hi]


def _merge(spans):
    merged = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _copy(file, out, connections):
    """Writes the stitched tags."""
    setup = {}  # track -> body of the last setup tag written
    metadata_written = False
    newest = None
    for index, connection in enumerate(connections):
        has_media = False
        dropped_tracks = set(connection.skip)
        wait_for_keyframe = index > 0
        file.seek(connection.start)
        pos = connection.start
        while pos < connection.end:
            head, body = _read_tag(file)
            pos += _TAG_HEADER_SIZE + len(body) + _PREV_TAG_SIZE
            tag_type = head[0] & 0x1F
            raw_ts = _timestamp(head)
            ts = raw_ts + connection.offset

            if tag_type == _SCRIPT:
                if body.startswith(_ON_METADATA):
                    if metadata_written:
                        continue
                    metadata_written = True
                elif newest is not None:
                    ts = max(ts, newest)
            elif not _is_media(tag_type, body):
                if _is_end_of_sequence(tag_type, body) or tag_type in dropped_tracks:
                    continue
                if setup.get(tag_type) == body:
                    continue
                setup[tag_type] = body
                if newest is not None:
                    ts = max(ts, newest)
            else:
                if (
                    not has_media
                    and raw_ts == 0
                    and not connection.zero_start
                    and not _is_keyframe(tag_type, body)
                ):
                    # Frames stamped 0 among a connection's setup tags are
                    # outside the stream's timeline.
                    continue
                has_media = True
                cut = connection.cut.get(tag_type)
                if tag_type in dropped_tracks or (cut is not None and raw_ts >= cut):
                    dropped_tracks.add(tag_type)
                    continue
                if tag_type == _VIDEO and wait_for_keyframe:
                    if not _is_keyframe(tag_type, body):
                        continue
                    wait_for_keyframe = False
                newest = ts if newest is None else max(newest, ts)

            out.write(_encode(head, ts, body))


def _read_tag(file):
    """Reads the header and body of the tag at the file's position."""
    head = file.read(_TAG_HEADER_SIZE)
    size = int.from_bytes(head[1:4], "big")
    body = file.read(size)
    file.read(_PREV_TAG_SIZE)
    if len(head) < _TAG_HEADER_SIZE or len(body) < size:
        raise OSError("it got shorter while it was converted")
    return head, body


def _timestamp(head):
    return int.from_bytes(head[4:7], "big") | (head[7] << 24)


def _encode(head, ts, body):
    return (
        head[:4]
        + (ts & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(ts >> 24) & 0xFF])
        + head[8:11]
        + body
        + (_TAG_HEADER_SIZE + len(body)).to_bytes(_PREV_TAG_SIZE, "big")
    )


def _is_media(tag_type, body):
    """Audio or video frames, as opposed to codec setup and end-of-sequence tags."""
    if tag_type == _SCRIPT:
        return False
    if len(body) < 2:
        return True
    if tag_type == _AUDIO:
        return not (body[0] >> 4 == 10 and body[1] == 0)  # AAC sequence header
    if body[0] & 0x80:  # enhanced FLV: 0 SequenceStart, 2 SequenceEnd
        return body[0] & 0x0F not in (0, 2)
    return not (body[0] & 0x0F in (7, 12) and body[1] in (0, 2))  # AVC/HEVC


def _is_end_of_sequence(tag_type, body):
    if tag_type != _VIDEO or len(body) < 2:
        return False
    if body[0] & 0x80:
        return body[0] & 0x0F == 2
    return body[0] & 0x0F in (7, 12) and body[1] == 2


def _is_keyframe(tag_type, body):
    return tag_type == _VIDEO and bool(body) and (body[0] >> 4) & 0x07 == 1
