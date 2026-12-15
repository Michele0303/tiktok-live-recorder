import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import utils.flv_stitcher as flv_stitcher  # noqa: E402
from utils.flv_stitcher import (  # noqa: E402
    StitchReport,
    plan_flv_stitch,
    write_flv_stitch,
)

AUDIO, VIDEO, SCRIPT = 8, 9, 18
HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00"


def tag(tag_type, ts, body):
    size = len(body)
    return (
        bytes([tag_type])
        + size.to_bytes(3, "big")
        + (ts & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(ts >> 24) & 0xFF])
        + b"\x00\x00\x00"
        + body
        + (11 + size).to_bytes(4, "big")
    )


def meta(text=b"onMetaData", ts=0):
    return tag(SCRIPT, ts, b"\x02" + len(text).to_bytes(2, "big") + text)


def audio_config(config=b"\x12\x10", ts=0):
    return tag(AUDIO, ts, b"\xaf\x00" + config)


def video_config(config=b"avcC", ts=0):
    return tag(VIDEO, ts, b"\x17\x00\x00\x00\x00" + config)


def end_of_sequence(ts):
    return tag(VIDEO, ts, b"\x17\x02\x00\x00\x00")


def audio(ts, payload=None):
    return tag(AUDIO, ts, b"\xaf\x01" + (payload or f"a{ts}".encode()))


def video(ts, key=False, payload=None):
    frame_type = b"\x17" if key else b"\x27"
    return tag(
        VIDEO, ts, frame_type + b"\x01\x00\x00\x00" + (payload or f"v{ts}".encode())
    )


def preamble(config=b"avcC"):
    return HEADER + meta() + audio_config() + video_config(config)


def frames(start, end, step=40, key_every=1000, payload=b""):
    """Interleaved video/audio tags for [start, end) ms, a keyframe every second."""
    out = b""
    for ts in range(start, end, step):
        key = (ts - start) % key_every == 0
        out += video(ts, key, f"v{ts}".encode() + payload) + audio(ts + 5)
    return out


def parse(data):
    """Returns [(type, ts, body)], checking the header and every PreviousTagSize."""
    assert data[:13] == HEADER
    pos, tags = 13, []
    while pos < len(data):
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        ts = int.from_bytes(data[pos + 4 : pos + 7], "big") | (data[pos + 7] << 24)
        body = data[pos + 11 : pos + 11 + size]
        prev = int.from_bytes(data[pos + 11 + size : pos + 15 + size], "big")
        assert len(body) == size and prev == 11 + size
        tags.append((data[pos], ts, body))
        pos += 15 + size
    return tags


def media(tags, tag_type):
    return [ts for t, ts, body in tags if t == tag_type and body[1] == 1]


def stitch(tmp_path, *connections):
    """Returns the report and the stitched bytes, or None for one connection."""
    src = tmp_path / "TK_user_flv.mp4"
    src.write_bytes(b"".join(connections))
    plan = plan_flv_stitch(src)
    if plan is None or plan.report.connections < 2:
        return plan and plan.report, None
    out = io.BytesIO()
    write_flv_stitch(src, plan, out)
    return plan.report, out.getvalue()


def test_single_connection_is_left_as_recorded(tmp_path):
    report, out = stitch(tmp_path, preamble() + frames(1_531_000, 1_533_000))

    assert out is None
    assert report == StitchReport(connections=1, duration=1.965)


def test_connection_without_frames_before_the_first_one_counts_as_a_part(tmp_path):
    src = tmp_path / "TK_user_flv.mp4"
    src.write_bytes(preamble() + preamble() + frames(1_000, 2_000))

    plan = plan_flv_stitch(src)

    assert plan.parts == 2 and plan.report.connections == 1


def test_recording_without_frames_is_reported_as_a_problem(tmp_path):
    report, _ = stitch(tmp_path, preamble(), preamble())

    assert report.problems == ["the recording holds no audio or video frames"]


def test_file_that_is_not_flv_is_left_alone(tmp_path):
    report, out = stitch(tmp_path, b"\x47" + b"\x00" * 500)

    assert report is None and out is None


def test_reconnect_cuts_the_earlier_copy_of_resent_frames(tmp_path):
    first = preamble() + frames(1_000, 3_000)
    second = preamble() + frames(2_000, 5_000)

    report, out = stitch(tmp_path, first, second)

    assert out == preamble() + frames(1_000, 2_000) + frames(2_000, 5_000)
    assert report == StitchReport(connections=2, resent_ms=965, duration=3.965)


@pytest.mark.parametrize(
    "sent_again",
    [b"", meta(), meta() + audio_config() + video_config()],
    ids=["nothing", "metadata", "metadata and setup"],
)
def test_resend_inside_a_connection_is_joined_like_a_reconnect(tmp_path, sent_again):
    # The server starts the stream again from a keyframe without closing the
    # connection, so no FLV header marks the place.
    recording = preamble() + frames(1_000, 3_000) + sent_again + frames(2_000, 5_000)

    report, out = stitch(tmp_path, recording)

    assert out == preamble() + frames(1_000, 2_000) + frames(2_000, 5_000)
    assert report == StitchReport(connections=2, resent_ms=965, duration=3.965)


def test_new_encode_sent_inside_a_connection_keeps_its_setup_and_frames(tmp_path):
    recording = (
        preamble(b"old")
        + frames(1_000, 3_000)
        + video_config(b"new")
        + frames(2_000, 5_000, payload=b"-new")
    )

    _, out = stitch(tmp_path, recording)

    tags = parse(out)
    new_config = tags.index((VIDEO, 1_965, b"\x17\x00\x00\x00\x00new"))
    assert tags[new_config + 1] == (VIDEO, 2_000, b"\x17\x01\x00\x00\x00v2000-new")
    assert media(tags, VIDEO) == list(range(1_000, 5_000, 40))


def test_setup_sent_again_is_kept_when_audio_comes_before_the_keyframe(tmp_path):
    recording = (
        preamble(b"old")
        + frames(1_000, 5_000)
        + video_config(b"new")
        + audio(2_965)
        + audio(2_985)
        + frames(3_000, 7_000, payload=b"-new")
    )

    report, out = stitch(tmp_path, recording)

    tags = parse(out)
    new_config = tags.index((VIDEO, 2_960, b"\x17\x00\x00\x00\x00new"))
    first_new = tags.index((VIDEO, 3_000, b"\x17\x01\x00\x00\x00v3000-new"))
    assert new_config < first_new
    assert media(tags, VIDEO) == list(range(1_000, 7_000, 40))
    assert media(tags, AUDIO) == sorted(set(media(tags, AUDIO)))
    assert report.problems == []


def test_frame_that_is_no_keyframe_does_not_start_a_resend(tmp_path):
    # Nothing can be decoded from it, so the earlier copy must stay.
    recording = (
        preamble()
        + frames(1_000, 3_000)
        + video(2_000)
        + audio(2_005)
        + frames(2_040, 5_000)
    )

    report, _ = stitch(tmp_path, recording)

    assert report.connections == 1


def test_resent_frames_come_from_the_new_connection(tmp_path):
    first = preamble() + frames(1_000, 3_000)
    second = preamble() + frames(2_000, 5_000, payload=b"-resent")

    _, out = stitch(tmp_path, first, second)

    bodies = [body for t, ts, body in parse(out) if t == VIDEO and ts == 2_000]
    assert bodies == [b"\x17\x01\x00\x00\x00v2000-resent"]


def test_each_track_is_cut_where_the_new_connection_starts_it(tmp_path):
    first = preamble() + frames(1_000, 3_000)
    # The new connection's audio starts 600 ms after its first keyframe.
    second = preamble() + b"".join(
        video(ts, ts % 1000 == 0) + (audio(ts + 5) if ts >= 2_600 else b"")
        for ts in range(2_000, 5_000, 40)
    )

    _, out = stitch(tmp_path, first, second)

    tags = parse(out)
    assert media(tags, VIDEO) == list(range(1_000, 5_000, 40))
    assert media(tags, AUDIO) == [ts + 5 for ts in range(1_000, 5_000, 40)]


def test_everything_after_the_cut_is_dropped_from_the_earlier_connection(tmp_path):
    # A frame stamped before the cut point but sent after it still belongs to
    # the part the new connection replaces.
    first = preamble() + frames(1_000, 2_040) + video(1_990) + frames(2_040, 3_000)
    second = preamble() + frames(2_000, 5_000)

    _, out = stitch(tmp_path, first, second)

    assert out == preamble() + frames(1_000, 2_000) + frames(2_000, 5_000)


@pytest.mark.parametrize(
    "middle",
    [
        pytest.param(preamble() + video(2_000, key=True), id="video only"),
        pytest.param(preamble() + audio(2_005) + audio(2_045), id="audio only"),
        pytest.param(preamble() + frames(2_500, 2_700), id="starts later"),
    ],
)
def test_short_connection_in_between_cannot_leave_an_overlap(tmp_path, middle):
    first = preamble() + frames(1_000, 3_000)
    third = preamble() + frames(2_000, 5_000)

    _, out = stitch(tmp_path, first, middle, third)

    tags = parse(out)
    assert media(tags, VIDEO) == list(range(1_000, 5_000, 40))
    assert media(tags, AUDIO) == [ts + 5 for ts in range(1_000, 5_000, 40)]


def test_reconnect_that_ends_inside_its_resend_cuts_nothing(tmp_path):
    first = preamble() + frames(1_000, 3_000)
    second = preamble() + frames(2_000, 2_300)

    report, out = stitch(tmp_path, first, second)

    assert out == preamble() + frames(1_000, 3_000)
    assert report.problems == [] and report.resent_ms == 285


def test_short_reconnect_before_a_later_one_cuts_nothing_itself(tmp_path):
    first = preamble() + frames(1_000, 3_000)
    second = preamble() + frames(2_000, 2_300)
    third = preamble() + frames(2_800, 5_000)

    report, out = stitch(tmp_path, first, second, third)

    assert out == preamble() + frames(1_000, 2_800) + frames(2_800, 5_000)
    assert report.missing_ms == 0


def test_track_a_reconnect_does_not_continue_keeps_the_earlier_copy(tmp_path):
    first = preamble() + frames(1_000, 3_000)
    # Video stops before the first connection's end; audio goes on past it.
    second = preamble() + b"".join(
        (video(ts, ts == 2_000) if ts < 2_500 else b"") + audio(ts + 5)
        for ts in range(2_000, 4_000, 40)
    )

    _, out = stitch(tmp_path, first, second)

    tags = parse(out)
    assert media(tags, VIDEO) == list(range(1_000, 3_000, 40))
    assert media(tags, AUDIO) == [ts + 5 for ts in range(1_000, 4_000, 40)]


def test_resend_reaching_further_back_after_a_restart_stays_after_it(tmp_path):
    first = preamble() + frames(600_000, 602_000)
    restart = preamble() + frames(2_000, 3_000)
    deeper = preamble() + frames(1_000, 5_000)

    report, out = stitch(tmp_path, first, restart, deeper)

    tags = parse(out)
    shift = 601_965 + 1 - 1_000
    assert report.restarts == 1
    assert media(tags, VIDEO) == list(range(600_000, 602_000, 40)) + [
        ts + shift for ts in range(1_000, 5_000, 40)
    ]


def test_connection_is_cut_where_any_later_one_starts(tmp_path):
    first = preamble() + frames(1_000, 5_000)
    second = preamble() + frames(4_000, 6_000)
    third = preamble() + frames(3_000, 7_000)

    _, out = stitch(tmp_path, first, second, third)

    assert out == preamble() + frames(1_000, 3_000) + frames(3_000, 7_000)


def test_each_restart_continues_after_everything_before_it(tmp_path):
    first = preamble() + frames(600_000, 602_000)
    second = preamble() + frames(1_000, 3_000)
    third = preamble() + frames(2_000, 15_000)
    fourth = preamble() + frames(500, 1_500)

    report, out = stitch(tmp_path, first, second, third, fourth)

    shift = 601_965 + 1 - 1_000
    shift_again = 14_965 + shift + 1 - 500
    assert report.restarts == 2
    assert media(parse(out), VIDEO) == (
        list(range(600_000, 602_000, 40))
        + [ts + shift for ts in range(1_000, 15_000, 40)]
        + [ts + shift_again for ts in range(500, 1_500, 40)]
    )


def test_resend_of_a_timeline_that_starts_at_zero_keeps_one_copy(tmp_path):
    def run(end):
        return preamble() + audio(0) + video(0, key=True) + audio(20) + frames(40, end)

    _, out = stitch(tmp_path, run(3_000), run(5_000))

    assert out == run(5_000)


def test_cuts_do_not_reach_back_across_a_timestamp_restart(tmp_path):
    first = preamble() + frames(600_000, 602_000)
    second = preamble() + frames(1_000, 3_000)
    third = preamble() + frames(2_000, 4_000)

    _, out = stitch(tmp_path, first, second, third)

    shift = 601_965 + 1 - 1_000
    assert media(parse(out), VIDEO) == list(range(600_000, 602_000, 40)) + [
        ts + shift for ts in range(1_000, 4_000, 40)
    ]


def test_long_resend_is_reported_as_a_problem(tmp_path):
    # Timestamps that restart less than 10 s into a live look like a resend.
    first = preamble() + frames(0, 9_000)
    second = preamble() + frames(0, 9_000)

    report, _ = stitch(tmp_path, first, second)

    assert report.restarts == 0
    assert report.problems == [
        "a reconnect went 9.0s back, which may have been a timestamp restart"
    ]


def test_restart_early_in_a_live_is_reported_as_a_problem(tmp_path):
    first = preamble() + frames(1_000, 9_000)
    second = preamble() + frames(0, 4_900)

    report, _ = stitch(tmp_path, first, second)

    assert report.problems == [
        "a reconnect went 9.0s back, which may have been a timestamp restart",
        "a reconnect was left out although it holds media the others lack",
    ]


def test_left_out_reconnect_with_media_of_its_own_is_reported_as_a_problem(
    tmp_path,
):
    first = preamble() + frames(1_000, 5_000)
    second = preamble() + frames(12_000, 13_000)
    third = preamble() + frames(10_000, 12_900)

    report, _ = stitch(tmp_path, first, second, third)

    assert report.problems == [
        "a reconnect was left out although it holds media the others lack"
    ]


@pytest.mark.parametrize(
    "third",
    [
        pytest.param(preamble() + frames(7_000, 10_000), id="frames"),
        pytest.param(preamble() + audio(7_965) + frames(8_000, 10_000), id="audio"),
        pytest.param(preamble() + frames(7_000, 10_900), id="across two"),
    ],
)
def test_left_out_reconnect_whose_media_is_written_is_not_a_problem(tmp_path, third):
    first = preamble() + frames(1_000, 10_000)
    second = preamble() + frames(8_000, 11_000)

    report, out = stitch(tmp_path, first, second, third)

    assert report.problems == []
    assert out == preamble() + frames(1_000, 8_000) + frames(8_000, 11_000)


def test_left_out_reconnect_inside_back_to_back_copies_is_not_a_problem(tmp_path):
    first = preamble() + frames(1_000, 2_000)  # video up to 1960
    second = preamble() + b"".join(
        video(ts, key=ts == 1_961) + audio(ts + 4) for ts in range(1_961, 4_000, 40)
    )
    third = preamble() + frames(1_500, 3_000, key_every=500)

    report, _ = stitch(tmp_path, first, second, third)

    assert report.problems == []


def test_left_out_frames_before_a_keyframe_are_not_a_problem(tmp_path):
    first = preamble() + frames(1_000, 5_000)
    # Video from before the run's first keyframe cannot be decoded anyway.
    second = preamble() + video(500) + video(540) + frames(1_000, 3_000)

    report, out = stitch(tmp_path, first, second)

    assert report.problems == []
    assert out == preamble() + frames(1_000, 5_000)


def test_keyless_reconnect_starting_inside_a_hole_is_reported_as_a_problem(tmp_path):
    first = preamble() + frames(100_000, 101_000)
    second = preamble() + frames(105_000, 110_000)
    keyless = preamble() + b"".join(video(ts) for ts in range(102_000, 106_000, 40))

    report, _ = stitch(tmp_path, first, second, keyless)

    assert report.problems == [
        "a reconnect was left out although it holds media the others lack"
    ]


@pytest.mark.parametrize("restart_first", [False, True])
def test_left_out_video_without_a_keyframe_is_reported_as_a_problem(
    tmp_path, restart_first
):
    earlier = [preamble() + frames(600_000, 602_000)] if restart_first else []
    first = preamble() + frames(100_000, 120_000)
    keyless = preamble() + b"".join(video(ts) for ts in range(119_960, 120_900, 40))

    report, _ = stitch(tmp_path, *earlier, first, keyless)

    restart = [
        "a reconnect went 502.0s back and was joined as a timestamp restart, "
        "which may have been a long resend"
    ]
    assert report.problems == restart * restart_first + [
        "a reconnect was left out although it holds media the others lack"
    ]


def test_duration_runs_from_the_earliest_frame_written(tmp_path):
    first = preamble() + frames(2_000, 3_000)
    second = preamble() + frames(1_500, 2_500, key_every=500)
    third = preamble() + frames(1_000, 4_000)

    report, out = stitch(tmp_path, first, second, third)

    tags = parse(out)
    written = media(tags, AUDIO) + media(tags, VIDEO)
    assert report.duration == (max(written) - min(written)) / 1000 == 2.965


def test_data_skipped_past_a_broken_tag_is_reported_as_a_problem(tmp_path):
    broken = bytearray(frames(2_000, 3_000))
    broken[-1] ^= 0xFF  # the last PreviousTagSize no longer matches its tag
    first = preamble() + frames(1_000, 2_000) + bytes(broken) + frames(3_000, 4_000)
    second = preamble() + frames(3_960, 5_000)

    report, _ = stitch(tmp_path, first, second)

    skipped = len(audio(2_965) + frames(3_000, 4_000))
    assert report.problems == [f"{skipped} bytes of unreadable data were skipped"]


def test_long_span_inside_a_broken_tag_is_reported_as_a_problem(tmp_path, monkeypatch):
    monkeypatch.setattr(flv_stitcher, "_MAX_PARTIAL_TAG", 1_000)
    first = preamble() + frames(1_000, 2_000)
    # A corrupt length claims more than everything up to the next header.
    broken = b"\x09\x00\xff\xff" + b"\x00" * 7 + frames(2_000, 3_000)
    second = preamble() + frames(2_960, 4_000)

    report, _ = stitch(tmp_path, first + broken, second)

    assert report.problems == [f"{len(broken)} bytes of unreadable data were skipped"]


def test_corrupt_data_at_the_end_is_reported_as_a_problem(tmp_path):
    data = bytearray(preamble() + frames(1_000, 2_000) + frames(2_000, 3_000))
    end_of_first = len(preamble() + frames(1_000, 2_000))
    data[end_of_first - 1] ^= 0xFF

    report, _ = stitch(tmp_path, bytes(data))

    assert report.connections == 1
    skipped = len(audio(1_965) + frames(2_000, 3_000))
    assert report.problems == [f"{skipped} bytes of unreadable data were skipped"]


def test_reconnect_after_a_hole_keeps_the_hole(tmp_path):
    first = preamble() + frames(1_000, 3_000)
    second = preamble() + frames(14_000, 16_000)

    report, out = stitch(tmp_path, first, second)

    assert out == preamble() + frames(1_000, 3_000) + frames(14_000, 16_000)
    assert report.missing_ms == 14_000 - 2_965
    assert report.duration == 14.965


def test_new_encode_on_reconnect_keeps_its_setup_and_frames(tmp_path):
    first = preamble(b"old") + frames(1_000, 3_000)
    second = preamble(b"new") + frames(2_000, 5_000, payload=b"-new")

    _, out = stitch(tmp_path, first, second)

    tags = parse(out)
    configs = [(ts, body[5:]) for t, ts, body in tags if t == VIDEO and body[1] == 0]
    assert configs == [(0, b"old"), (1_965, b"new")]
    new_config = tags.index((VIDEO, 1_965, b"\x17\x00\x00\x00\x00new"))
    assert tags[new_config + 1] == (VIDEO, 2_000, b"\x17\x01\x00\x00\x00v2000-new")
    assert media(tags, VIDEO) == list(range(1_000, 5_000, 40))


def test_plan_counts_the_different_video_setups(tmp_path):
    src = tmp_path / "TK_user_flv.mp4"
    src.write_bytes(
        HEADER
        + preamble()
        + frames(0, 2000)
        + video_config(b"new")
        + frames(2000, 4000)
        # The reconnect repeats a setup the recording already holds.
        + HEADER
        + preamble(b"new")
        + frames(3000, 6000)
    )

    assert plan_flv_stitch(src).video_setups == 2


def test_setup_change_inside_the_resent_part_is_written_once(tmp_path):
    # The encoder switched to "new" at 2.5 s, inside the part both connections hold.
    def run(start, end):
        return (
            frames(start, 2_500)
            + video_config(b"new", ts=2_500)
            + frames(2_520, end, key_every=1_000)
        )

    first = preamble(b"old") + run(1_000, 3_000)
    second = preamble(b"old") + run(2_000, 5_000)

    _, out = stitch(tmp_path, first, second)

    assert out == preamble(b"old") + frames(1_000, 2_000) + run(2_000, 5_000)


def test_setup_tags_repeated_by_a_reconnect_are_dropped(tmp_path):
    first = preamble() + frames(1_000, 2_000)
    second = preamble() + frames(1_960, 3_000)

    _, out = stitch(tmp_path, first, second)

    tags = parse(out)
    assert [t for t, ts, body in tags if t == SCRIPT or body[1] == 0] == [
        SCRIPT,
        AUDIO,
        VIDEO,
    ]


def test_timestamps_that_restart_continue_after_the_previous_connection(tmp_path):
    first = preamble() + frames(600_000, 602_000)
    second = preamble() + frames(1_000, 3_000)

    report, out = stitch(tmp_path, first, second)

    tags = parse(out)
    shift = 601_965 + 1 - 1_000
    assert media(tags, VIDEO) == list(range(600_000, 602_000, 40)) + [
        ts + shift for ts in range(1_000, 3_000, 40)
    ]
    assert report.restarts == 1 and report.resent_ms == 0
    assert report.duration == (2_965 + shift - 600_000) / 1000


@pytest.mark.parametrize("behind_ms, restarts", [(10_000, 0), (10_001, 1)])
def test_reconnect_up_to_ten_seconds_back_is_a_resend(tmp_path, behind_ms, restarts):
    first = preamble() + frames(20_000, 40_000)
    start = 39_965 - behind_ms
    second = preamble() + video(start, key=True) + audio(start + 5)

    report, _ = stitch(tmp_path, first, second)

    assert report.restarts == restarts


def test_new_connection_waits_for_its_first_keyframe(tmp_path):
    first = preamble() + frames(1_000, 2_000)
    second = preamble() + video(1_960) + frames(2_000, 3_000)

    _, out = stitch(tmp_path, first, second)

    assert media(parse(out), VIDEO) == list(range(1_000, 3_000, 40))


def test_frames_stamped_zero_among_setup_tags_are_dropped(tmp_path):
    first = preamble() + frames(1_000, 2_000)
    second = preamble() + audio(0) + video(0) + frames(2_000, 3_000)

    report, out = stitch(tmp_path, first, second)

    assert out == preamble() + frames(1_000, 2_000) + frames(2_000, 3_000)
    assert report.restarts == 0


BROKEN_TAG = b"\x09\x00\x00\x05" + b"\xff" * 40


@pytest.mark.parametrize(
    "ending, problems",
    [
        ([], []),
        ([preamble() + frames(1_960, 3_000)], []),
        (
            [BROKEN_TAG, preamble() + frames(1_960, 3_000)],
            [f"{len(BROKEN_TAG)} bytes of unreadable data were skipped"],
        ),
    ],
    ids=["end of file", "next connection", "broken tag"],
)
def test_connection_with_only_frames_stamped_zero_is_reported_as_a_problem(
    tmp_path, ending, problems
):
    first = preamble() + frames(1_000, 2_000)
    second = preamble() + audio(0)

    report, _ = stitch(tmp_path, first, second, *ending)

    assert report.problems == problems + [
        "a stream connection was left out although it holds frames stamped 0"
    ]


def test_timeline_that_starts_at_zero_keeps_its_first_frames(tmp_path):
    first = preamble() + frames(600_000, 602_000)
    second = preamble() + audio(0) + video(0, key=True) + audio(20) + frames(40, 2_000)

    report, out = stitch(tmp_path, first, second)

    tags = parse(out)
    shift = 601_965 + 1
    assert report.restarts == 1
    assert [ts - shift for ts in media(tags, AUDIO) if ts >= shift][:3] == [0, 20, 45]
    assert [ts - shift for ts in media(tags, VIDEO) if ts >= shift][:2] == [0, 40]


def test_end_of_sequence_tags_are_dropped(tmp_path):
    first = preamble() + frames(1_000, 2_000) + end_of_sequence(1_960)
    second = preamble() + frames(2_000, 3_000) + end_of_sequence(2_960)

    _, out = stitch(tmp_path, first, second)

    assert not [body for t, ts, body in parse(out) if t == VIDEO and body[1] == 2]


def test_metadata_is_written_once_and_other_script_tags_are_kept(tmp_path):
    first = preamble() + frames(1_000, 2_000) + meta(ts=0) + meta(b"onCuePoint", 1_500)
    second = preamble() + frames(2_000, 3_000) + meta(b"onCuePoint", 0)

    _, out = stitch(tmp_path, first, second)

    scripts = [(ts, body[3:]) for t, ts, body in parse(out) if t == SCRIPT]
    assert scripts == [
        (0, b"onMetaData"),
        (1_965, b"onCuePoint"),
        (2_965, b"onCuePoint"),
    ]


def hevc(ts, packet_type, key=False, payload=b""):
    """An enhanced-FLV HEVC tag: 0 SequenceStart, 1 CodedFrames, 2 SequenceEnd."""
    frame_type = 1 if key else 2
    return tag(
        VIDEO, ts, bytes([0x80 | frame_type << 4 | packet_type]) + b"hvc1" + payload
    )


def test_enhanced_flv_setup_end_of_sequence_and_keyframes(tmp_path):
    def connection(start, end):
        return (
            HEADER
            + meta()
            + hevc(0, 0, key=True, payload=b"hvcC")
            + b"".join(hevc(ts, 1, key=ts % 1000 == 0) for ts in range(start, end, 40))
            + hevc(end, 2)
        )

    _, out = stitch(tmp_path, connection(1_000, 3_000), connection(2_000, 4_000))

    tags = parse(out)
    packet_types = [body[0] & 0x0F for t, ts, body in tags if t == VIDEO]
    assert packet_types.count(0) == 1 and 2 not in packet_types
    coded = [ts for t, ts, body in tags if t == VIDEO and body[0] & 0x0F == 1]
    assert coded == list(range(1_000, 4_000, 40))


def test_extended_timestamps_survive(tmp_path):
    start = 0x01_00_00_00 + 1_000  # needs the extended timestamp byte
    first = preamble() + frames(start, start + 2_000)
    second = preamble() + frames(start + 1_000, start + 3_000)

    _, out = stitch(tmp_path, first, second)

    assert media(parse(out), VIDEO) == list(range(start, start + 3_000, 40))


def test_connection_cut_mid_tag_drops_the_partial_tag(tmp_path):
    first = preamble() + frames(1_000, 2_000)
    partial = video(2_000, key=True, payload=b"x" * 500)[:300]
    second = preamble() + frames(2_000, 3_000)

    report, out = stitch(tmp_path, first + partial, second)

    assert report.connections == 2 and report.problems == []
    assert out == preamble() + frames(1_000, 2_000) + frames(2_000, 3_000)


def test_partial_tag_at_the_end_is_dropped(tmp_path):
    first = preamble() + frames(1_000, 2_000)
    second = preamble() + frames(2_000, 3_000)

    _, out = stitch(tmp_path, first, second, video(3_000, payload=b"x" * 100)[:50])

    assert out == preamble() + frames(1_000, 2_000) + frames(2_000, 3_000)


def test_garbage_after_a_tag_ends_the_connection(tmp_path):
    first = preamble() + frames(1_000, 2_000)
    garbage = b"\x09\x00\x00\x05" + b"\xff" * 40

    report, out = stitch(tmp_path, first, garbage, preamble() + frames(2_000, 3_000))

    assert report.connections == 2
    assert media(parse(out), VIDEO) == list(range(1_000, 3_000, 40))


def test_flv_header_inside_a_frame_is_not_a_new_connection(tmp_path):
    first = preamble() + frames(1_000, 2_000) + video(2_000, payload=HEADER * 2)
    second = preamble() + frames(1_960, 3_000)

    report, out = stitch(tmp_path, first, second)

    assert report.connections == 2
    assert media(parse(out), VIDEO) == list(range(1_000, 3_000, 40))


def test_connection_without_frames_is_skipped(tmp_path):
    first = preamble() + frames(1_000, 2_000)
    second = preamble(b"other")
    third = preamble() + frames(1_960, 3_000)

    report, out = stitch(tmp_path, first, second, third)

    assert report.connections == 2
    assert out == preamble() + frames(1_000, 1_960) + frames(1_960, 3_000)


def test_header_split_by_the_search_block_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(flv_stitcher, "_SEARCH_BLOCK", 64)
    first = preamble() + frames(1_000, 2_000)
    garbage = b"\x09\x00\x00\x05" + b"\xff" * 300

    report, out = stitch(tmp_path, first, garbage, preamble() + frames(2_000, 3_000))

    assert report.connections == 2
    assert media(parse(out), VIDEO) == list(range(1_000, 3_000, 40))


def test_timestamp_restart_is_reported_as_a_problem(tmp_path):
    # A resend longer than 10 s looks the same and is joined as new media.
    first = preamble() + frames(60_000, 80_000)
    second = preamble() + frames(66_500, 90_000)

    report, _ = stitch(tmp_path, first, second)

    assert report.restarts == 1
    assert report.problems == [
        "a reconnect went 13.5s back and was joined as a timestamp restart, "
        "which may have been a long resend"
    ]


def test_timestamps_going_back_inside_a_connection_are_reported_as_a_problem(
    tmp_path,
):
    # The cut at 38 s would drop everything after it, the second stretch too.
    first = preamble() + frames(10_000, 40_000) + frames(15_000, 40_000)
    second = preamble() + frames(38_000, 45_000)

    report, _ = stitch(tmp_path, first, second)
    alone, _ = stitch(tmp_path, first)

    assert "timestamps went back inside a stream connection" in report.problems
    assert alone.problems == []


def test_left_out_reconnect_that_fills_a_hole_is_reported_as_a_problem(tmp_path):
    first = preamble() + frames(1_000, 2_000) + frames(4_000, 5_000)
    filler = preamble() + frames(2_000, 4_000)
    resend = preamble() + frames(1_000, 2_000) + frames(4_000, 4_520)

    filled, _ = stitch(tmp_path, first, filler)
    resent, _ = stitch(tmp_path, first, resend)

    assert filled.problems == [
        "a reconnect was left out although it holds media the others lack"
    ]
    assert resent.problems == []


def test_whole_tag_rejected_before_a_reconnect_is_reported_as_a_problem(tmp_path):
    bad = bytearray(video(3_000, key=True))
    bad[-1] ^= 1  # wrong PreviousTagSize
    first = preamble() + frames(1_000, 3_000) + bad
    second = preamble() + frames(2_000, 5_000)

    report, _ = stitch(tmp_path, first, second)

    assert report.problems == [f"{len(bad)} bytes of unreadable data were skipped"]


def test_recording_that_got_shorter_after_planning_is_an_error(tmp_path):
    src = tmp_path / "TK_user_flv.mp4"
    data = preamble() + frames(1_000, 3_000) + preamble() + frames(2_000, 5_000)
    src.write_bytes(data)
    plan = plan_flv_stitch(src)
    src.write_bytes(data[: len(data) // 2])

    with pytest.raises(OSError):
        write_flv_stitch(src, plan, io.BytesIO())


def test_cut_back_to_a_resend_with_a_hole_is_reported_as_a_problem(tmp_path):
    first = preamble() + frames(1_000, 5_000)
    # The first connection is cut at 2 s, and its 3 to 4.5 s go with the cut.
    holed = preamble() + frames(2_000, 3_000) + frames(4_500, 6_000)
    whole = preamble() + frames(2_000, 6_000)

    lost, _ = stitch(tmp_path, first, holed)
    kept, _ = stitch(tmp_path, first, whole)

    assert lost.problems == [
        "a connection was cut back to a reconnect that lacks its media"
    ]
    assert kept.problems == []


def test_codec_change_is_reported_as_a_problem(tmp_path):
    src = tmp_path / "TK_user_flv.mp4"
    hevc_config = tag(VIDEO, 2_000, b"\x1c\x00\x00\x00\x00hvcC")
    hevc_frame = tag(VIDEO, 2_000, b"\x1c\x01\x00\x00\x00v2000")
    src.write_bytes(preamble() + frames(1_000, 2_000) + hevc_config + hevc_frame)

    plan = plan_flv_stitch(src)

    assert plan.video_codecs == {7, 12}
    assert plan.report.problems == [
        "its video changes codec mid-stream and the MP4 holds only the first one"
    ]
