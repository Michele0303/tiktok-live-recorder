import io
import shutil
import subprocess
import sys
from pathlib import Path

import ffmpeg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils.video_management import VideoManagement  # noqa: E402


class FakeProcess:
    def __init__(self, content):
        self.stdout = io.BytesIO(content)
        self.return_code = None
        self.terminated = False

    def wait(self, timeout=None):
        if self.return_code is None:
            self.return_code = 0
        return self.return_code

    def poll(self):
        return self.return_code

    def terminate(self):
        self.terminated = True
        self.return_code = -15

    def kill(self):
        self.return_code = -9


class FakeFFmpegGraph:
    def __init__(self, process, calls):
        self.process = process
        self.calls = calls

    def output(self, target, **kwargs):
        self.calls["output"] = (target, kwargs)
        return self

    def global_args(self, *args):
        self.calls["global_args"] = args
        return self

    def run_async(self, **kwargs):
        self.calls["run_async"] = kwargs
        return self.process


def install_fake_ffmpeg(monkeypatch, content):
    calls = {}
    process = FakeProcess(content)
    graph = FakeFFmpegGraph(process, calls)

    def fake_input(live_url, **kwargs):
        calls["input"] = (live_url, kwargs)
        return graph

    monkeypatch.setattr("utils.video_management.ffmpeg.input", fake_input)
    return process, calls


def test_download_hls_stream_uses_ffmpeg_mpegts_pipe(monkeypatch):
    process, calls = install_fake_ffmpeg(monkeypatch, b"A" * 8192)

    chunks = list(
        VideoManagement.download_hls_stream(
            "https://cdn.example/live/index.m3u8",
            duration=30,
            ffmpeg_path="custom-ffmpeg",
            headers={
                "User-Agent": "test-agent",
                "Referer": "https://www.tiktok.com/",
            },
        )
    )

    assert chunks == [b"A" * 4096, b"A" * 4096]
    assert calls["input"] == (
        "https://cdn.example/live/index.m3u8",
        {
            "rw_timeout": 15_000_000,
            "user_agent": "test-agent",
            "headers": "Referer: https://www.tiktok.com/\r\n",
        },
    )
    assert calls["output"] == (
        "pipe:1",
        {"c": "copy", "f": "mpegts", "t": 30},
    )
    assert calls["run_async"] == {
        "cmd": "custom-ffmpeg",
        "pipe_stdout": True,
    }
    assert process.return_code == 0


def test_download_hls_stream_stops_ffmpeg_when_consumer_closes(monkeypatch):
    process, _ = install_fake_ffmpeg(monkeypatch, b"A" * 8192)
    stream = VideoManagement.download_hls_stream("https://cdn.example/live/index.m3u8")

    assert next(stream) == b"A" * 4096
    stream.close()

    assert process.terminated is True


def test_convert_hls_temp_file_to_mp4(monkeypatch, tmp_path):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_hls.ts"
    source.write_bytes(b"mpeg-ts")
    calls = {}

    class FakeConversionGraph:
        def output(self, output_file, **kwargs):
            calls["output"] = (output_file, kwargs)
            Path(output_file).write_bytes(b"mp4")
            return self

        def run(self, **kwargs):
            calls["run"] = kwargs
            return b"", b""

    monkeypatch.setattr(
        "utils.video_management.ffmpeg.input",
        lambda file: FakeConversionGraph(),
    )

    result = VideoManagement.convert_to_mp4(str(source), ffmpeg_path="custom-ffmpeg")

    output = tmp_path / "TK_creator_2026.08.12_12-00-00.mp4"
    assert result == str(output)
    assert calls["output"] == (str(output), {"c": "copy", "y": "-y"})
    assert calls["run"] == {
        "quiet": True,
        "cmd": "custom-ffmpeg",
    }
    assert output.read_bytes() == b"mp4"
    assert not source.exists()


def install_spy_ffmpeg(monkeypatch):
    calls = []

    class FailingConversionGraph:
        def output(self, output_file, **kwargs):
            return self

        def run(self, **kwargs):
            raise ffmpeg.Error("ffmpeg", b"", b"")

    def fake_input(file):
        calls.append(file)
        return FailingConversionGraph()

    monkeypatch.setattr("utils.video_management.ffmpeg.input", fake_input)
    return calls


def test_convert_skips_missing_recording_without_creating_it(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    ffmpeg_calls = install_spy_ffmpeg(monkeypatch)

    assert VideoManagement.convert_to_mp4(str(source)) is None

    assert ffmpeg_calls == []
    assert not source.exists()
    assert "moved or deleted" in caplog.text


def test_convert_deletes_empty_recording(monkeypatch, tmp_path, caplog):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(b"")
    ffmpeg_calls = install_spy_ffmpeg(monkeypatch)

    VideoManagement.convert_to_mp4(str(source))

    assert ffmpeg_calls == []
    assert not source.exists()
    assert "is empty" in caplog.text


def test_wait_for_file_release_does_not_create_missing_file(tmp_path):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"

    assert VideoManagement.wait_for_file_release(str(source)) is False
    assert not source.exists()


def test_convert_logs_when_empty_recording_cannot_be_removed(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(b"")
    install_spy_ffmpeg(monkeypatch)

    def locked_remove(path):
        raise PermissionError(32, "The file is in use", path)

    monkeypatch.setattr("utils.video_management.os.remove", locked_remove)

    VideoManagement.convert_to_mp4(str(source))

    assert "could not be removed" in caplog.text


FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00"


def _tag(tag_type, ts, body):
    return (
        bytes([tag_type])
        + len(body).to_bytes(3, "big")
        + (ts & 0xFFFFFF).to_bytes(3, "big")
        + bytes([ts >> 24])
        + b"\x00\x00\x00"
        + body
        + (11 + len(body)).to_bytes(4, "big")
    )


def _flv_connection(start_ms, end_ms):
    """One connection's bytes: header, setup tags, then a frame every 40 ms."""
    return (
        FLV_HEADER
        + _tag(18, 0, b"\x02\x00\x0aonMetaData")
        + _tag(8, 0, b"\xaf\x00\x12\x10")
        + _tag(9, 0, b"\x17\x00\x00\x00\x00avcC")
        + b"".join(
            _tag(9, ts, (b"\x17" if ts == start_ms else b"\x27") + b"\x01\x00\x00\x00v")
            + _tag(8, ts, b"\xaf\x01a")
            for ts in range(start_ms, end_ms, 40)
        )
    )


class FakePipe(io.BytesIO):
    """FFmpeg's stdin: keeps what was written after it is closed."""

    write_error = None

    def write(self, data):
        if self.write_error:
            raise self.write_error
        return super().write(data)

    def close(self):
        self.written = self.getvalue()
        super().close()


# FFmpeg's last progress line, long enough for every recording in these tests.
LONG_OUTPUT = b"frame= 9 time=10:00:00.00 bitrate=1kbits/s\n"


class FakeConversionProcess:
    def __init__(self, stderr, returncode, inputs):
        self.stdin = FakePipe()
        self.stderr = io.BytesIO(stderr)
        self.returncode = None
        self.killed = False
        self._final_returncode = returncode
        self._inputs = inputs

    def wait(self):
        self._inputs.append(("pipe:", self.stdin.written))
        self.returncode = self._final_returncode

    def kill(self):
        self.killed = True


def _fake_conversion(monkeypatch, stderr=LONG_OUTPUT, returncode=0):
    """
    Fakes FFmpeg reading a file or a pipe. Returns the inputs it was given, each
    with the bytes it read, and the processes started for piped inputs.
    """
    inputs, processes = [], []

    class FakeConversionGraph:
        def __init__(self, file, **kwargs):
            self.file = file

        def output(self, output_file, **kwargs):
            Path(output_file).write_bytes(b"mp4")
            return self

        def run(self, **kwargs):
            inputs.append((self.file, Path(self.file).read_bytes()))
            if returncode:
                raise ffmpeg.Error("ffmpeg", b"", stderr)
            return b"", stderr

        def run_async(self, **kwargs):
            processes.append(FakeConversionProcess(stderr, returncode, inputs))
            return processes[-1]

    monkeypatch.setattr("utils.video_management.ffmpeg.input", FakeConversionGraph)
    return inputs, processes


@pytest.mark.parametrize(
    "stderr, problem",
    [
        (
            b"[vost#0:0/copy] Non-monotonic DTS; previous: 3, current: 2\n" * 2
            + b"[flv] Packet mismatch 1 2 3\n",
            "FFmpeg reported a damaged stream "
            "(2x 'Non-monotonic DTS', 1x 'Packet mismatch')",
        ),
        (
            b"[flv] Concatenated FLV detected, might fail to demux, decode and seek",
            "FFmpeg reported a damaged stream (1x 'Concatenated FLV')",
        ),
        (
            b"[mp4] Non-monotonous DTS in output stream 0:1; previous: 3, current: 2",
            "FFmpeg reported a damaged stream (1x 'Non-monotonic DTS')",
        ),
        (
            b"frame=  250 time=00:00:14.00 bitrate= 117.5kbits/s",
            "the MP4 is 14s long while 20s were recorded",
        ),
    ],
)
@pytest.mark.parametrize("connections", [1, 2])
def test_damaged_conversion_keeps_the_recording(
    monkeypatch, tmp_path, caplog, stderr, problem, connections
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    if connections == 1:
        source.write_bytes(_flv_connection(1_000, 21_000))
    else:
        source.write_bytes(
            _flv_connection(1_000, 12_000) + _flv_connection(11_000, 21_000)
        )
    _fake_conversion(monkeypatch, stderr)

    result = VideoManagement.convert_to_mp4(str(source))

    assert result == str(tmp_path / "TK_creator_2026.08.12_12-00-00.mp4")
    assert source.exists()
    assert problem in caplog.text and "Kept the recording" in caplog.text


def test_conversion_as_long_as_the_recording_removes_it(monkeypatch, tmp_path, caplog):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 21_000))
    _fake_conversion(
        monkeypatch,
        b"frame=  50 time=00:00:02.00 bitrate=1kbits/s\r"
        b"frame= 499 time=00:00:15.00 bitrate=1kbits/s\r"
        b"frame= 499 time=00:00:19.96 bitrate=1kbits/s\n",
    )

    VideoManagement.convert_to_mp4(str(source))

    assert not source.exists()
    assert "Kept the recording" not in caplog.text


def test_recording_with_reconnects_is_stitched_on_its_way_to_ffmpeg(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 3_000) + _flv_connection(2_000, 5_000))
    inputs, _ = _fake_conversion(monkeypatch)

    with caplog.at_level("INFO"):
        VideoManagement.convert_to_mp4(str(source))

    [(file, data)] = inputs
    assert file == "pipe:"
    assert data.count(b"FLV\x01") == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "TK_creator_2026.08.12_12-00-00.mp4"
    ]
    assert "Joining 2 stream connections (1.0s sent twice removed)" in caplog.text


def test_failed_conversion_of_a_stitched_recording_keeps_the_recording(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 3_000) + _flv_connection(2_000, 5_000))
    _fake_conversion(monkeypatch, b"boom", returncode=1)

    assert VideoManagement.convert_to_mp4(str(source)) is None

    assert source.exists()
    assert "ffmpeg conversion failed: boom" in caplog.text


@pytest.mark.parametrize(
    "write_error",
    [BrokenPipeError(32, "Broken pipe"), OSError(22, "Invalid argument")],
)
@pytest.mark.parametrize("returncode", [0, 1])
def test_ffmpeg_that_stops_reading_keeps_the_recording(
    monkeypatch, tmp_path, caplog, write_error, returncode
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 3_000) + _flv_connection(2_000, 5_000))
    _fake_conversion(monkeypatch, b"Error opening output", returncode)
    monkeypatch.setattr(FakePipe, "write_error", write_error)

    assert VideoManagement.convert_to_mp4(str(source)) is None

    assert source.exists()
    assert "Error opening output" in caplog.text
    assert "Cannot read" not in caplog.text


def test_failed_last_flush_to_ffmpeg_keeps_the_recording(monkeypatch, tmp_path, caplog):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 3_000) + _flv_connection(2_000, 5_000))
    _fake_conversion(monkeypatch)

    def fail():
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(FakePipe, "flush", lambda self: fail())

    assert VideoManagement.convert_to_mp4(str(source)) is None

    assert source.exists()
    assert "FFmpeg stopped reading before the end" in caplog.text


def test_recording_named_like_its_mp4_is_left_alone(monkeypatch, tmp_path, caplog):
    source = tmp_path / "recording.mp4"
    data = _flv_connection(1_000, 3_000) + _flv_connection(2_000, 5_000)
    source.write_bytes(data)
    inputs, processes = _fake_conversion(monkeypatch)

    assert VideoManagement.convert_to_mp4(str(source)) is None

    assert source.read_bytes() == data
    assert not inputs and not processes
    assert "already has the name of its MP4" in caplog.text


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
def test_error_while_reading_the_recording_for_ffmpeg_stops_it(
    monkeypatch, tmp_path, caplog, error
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 3_000) + _flv_connection(2_000, 5_000))
    _, processes = _fake_conversion(monkeypatch)

    def fail(src, stitch, out):
        out.write(b"FLV")
        raise error

    monkeypatch.setattr("utils.video_management.write_flv_stitch", fail)

    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            VideoManagement.convert_to_mp4(str(source))
    else:
        assert VideoManagement.convert_to_mp4(str(source)) is None
        assert f"Cannot read {source}" in caplog.text

    assert source.exists()
    assert processes[0].killed and processes[0].stdin.closed


def test_reconnect_after_a_connection_without_frames_is_stitched(monkeypatch, tmp_path):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 1_000) + _flv_connection(1_000, 5_000))
    inputs, _ = _fake_conversion(monkeypatch)

    VideoManagement.convert_to_mp4(str(source))

    [(file, data)] = inputs
    assert file == "pipe:" and data.count(b"FLV\x01") == 1
    assert not source.exists()


def test_conversion_without_a_reported_length_keeps_the_recording(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 21_000))
    _fake_conversion(monkeypatch, b"Output file is empty, nothing was encoded")

    VideoManagement.convert_to_mp4(str(source))

    assert source.exists()
    assert "FFmpeg did not report how long the MP4 is" in caplog.text


def test_recording_that_cannot_be_read_for_stitching_is_converted_as_recorded(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(1_000, 3_000) + _flv_connection(2_000, 5_000))
    inputs, _ = _fake_conversion(monkeypatch)

    def unreadable(src):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr("utils.video_management.plan_flv_stitch", unreadable)

    VideoManagement.convert_to_mp4(str(source))

    assert [file for file, _ in inputs] == [str(source)]
    assert source.exists()
    assert "its stream connections could not be read" in caplog.text
    assert "Kept the recording" in caplog.text


def test_recording_the_stitcher_may_lose_media_from_is_kept(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(_flv_connection(0, 9_000) + _flv_connection(0, 9_000))
    _fake_conversion(monkeypatch)

    VideoManagement.convert_to_mp4(str(source))

    assert source.exists()
    assert "which may have been a timestamp restart" in caplog.text


def test_hls_conversion_is_not_checked(monkeypatch, tmp_path, caplog):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_hls.ts"
    source.write_bytes(b"mpeg-ts")
    _fake_conversion(monkeypatch, b"Non-monotonic DTS; previous: 3")

    VideoManagement.convert_to_mp4(str(source))

    assert not source.exists()
    assert "Kept the recording" not in caplog.text


def _ffmpeg_flv_clip(seconds):
    """An H.264/AAC FLV with a keyframe every second, written to a pipe like a CDN."""
    result = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x64:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine",
            "-t",
            str(seconds),
            "-c:v",
            "libx264",
            "-g",
            "25",
            "-c:a",
            "aac",
            "-f",
            "flv",
            "pipe:1",
        ],
        capture_output=True,
    )
    if result.returncode:
        pytest.skip(f"FFmpeg cannot encode H.264/AAC: {result.stderr.decode()}")
    return result.stdout


def _split_tags(data):
    """Splits FLV bytes into its setup tags and [(type, ts, is_keyframe, bytes)]."""
    pos, tags = 13, []
    while pos < len(data):
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        ts = int.from_bytes(data[pos + 4 : pos + 7], "big") | (data[pos + 7] << 24)
        keyframe = data[pos] == 9 and data[pos + 11] >> 4 == 1
        tags.append((data[pos], ts, keyframe, data[pos : pos + 15 + size]))
        pos += 15 + size
    # Setup tags are onMetaData and the sequence headers (packet type 0); the
    # muxer's closing end-of-sequence tag (packet type 2) is not stream data.
    setup = [t for t in tags if t[0] == 18 or t[3][12] == 0]
    media = [t for t in tags if t[0] != 18 and t[3][12] == 1]
    return b"".join(t[3] for t in setup), media


def _spy_output_duration(monkeypatch):
    """Records the MP4 lengths the duration check read from FFmpeg."""
    durations = []
    original = VideoManagement._output_duration

    def spy(stderr):
        durations.append(original(stderr))
        return durations[-1]

    monkeypatch.setattr(VideoManagement, "_output_duration", staticmethod(spy))
    return durations


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs FFmpeg")
def test_reconnect_with_resent_frames_converts_cleanly(monkeypatch, tmp_path, caplog):
    setup, media = _split_tags(_ffmpeg_flv_clip(12))
    # Connection 2 resends from the last keyframe at least 2 s before the cut.
    cut = next(i for i, t in enumerate(media) if t[1] >= 8_000)
    resend = max(i for i, t in enumerate(media[:cut]) if t[2] and t[1] <= 6_000)
    recording = tmp_path / "TK_stitched_2026.08.12_12-00-00_flv.mp4"
    recording.write_bytes(
        FLV_HEADER
        + setup
        + b"".join(t[3] for t in media[:cut])
        + FLV_HEADER
        + setup
        + b"".join(t[3] for t in media[resend:])
    )

    durations = _spy_output_duration(monkeypatch)

    result = VideoManagement.convert_to_mp4(str(recording))

    assert not recording.exists(), caplog.text
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
        + [result],
        capture_output=True,
        text=True,
    )
    assert abs(float(probe.stdout) - 12) < 0.2
    assert abs(durations[0] - 12) < 0.2


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs FFmpeg")
def test_reconnect_whose_timestamps_restart_converts_both_parts(tmp_path, caplog):
    clip = _ffmpeg_flv_clip(15)
    recording = tmp_path / "TK_restart_2026.08.12_12-00-00_flv.mp4"
    recording.write_bytes(clip + clip)

    result = VideoManagement.convert_to_mp4(str(recording))

    # Kept: a resend longer than 10 s looks the same.
    assert recording.exists() and "timestamp restart" in caplog.text
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
        + [result],
        capture_output=True,
        text=True,
    )
    assert abs(float(probe.stdout) - 30) < 0.2
