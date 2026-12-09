import json
import logging
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError  # noqa: E402
from curl_cffi.requests.exceptions import Timeout as CurlTimeout  # noqa: E402

import core.tiktok_recorder as tiktok_recorder  # noqa: E402
import upload.telegram  # noqa: E402
from core.tiktok_recorder import TikTokRecorder  # noqa: E402
from utils.video_management import VideoManagement  # noqa: E402
from utils.custom_exceptions import (  # noqa: E402
    LiveNotFound,
    TikRecUnavailableError,
    TikTokRecorderError,
)
from utils.enums import Mode, TimeOut  # noqa: E402
from utils.logger_manager import logger  # noqa: E402
from utils.recorder_config import RecorderConfig  # noqa: E402


class FakeTikTokAPI:
    def __init__(self, blacklisted=True):
        self.blacklisted = blacklisted
        self.calls = []

    def is_country_blacklisted(self):
        self.calls.append("is_country_blacklisted")
        return self.blacklisted

    def get_room_id_from_user(self, user):
        self.calls.append(f"get_room_id_from_user:{user}")
        return "1234567890"

    def get_user_from_room_id(self, room_id):
        self.calls.append(f"get_user_from_room_id:{room_id}")
        return "creator"

    def get_sec_uid(self):
        self.calls.append("get_sec_uid")
        return "sec_uid"

    def is_room_alive(self, room_id):
        self.calls.append(f"is_room_alive:{room_id}")
        return True


class FakeRecordingTikTokAPI:
    def __init__(self, live_urls, alive_results):
        self.live_urls = live_urls
        self.alive_results = iter(alive_results)
        self.flv_downloads = []

    def get_live_url_candidates(self, room_id, user=None):
        return self.live_urls

    def is_room_alive(self, room_id):
        return next(self.alive_results)

    @staticmethod
    def is_hls_url(live_url):
        return ".m3u8" in live_url

    def get_stream_headers(self):
        return {"User-Agent": "test-agent", "Referer": "https://www.tiktok.com/"}

    def download_flv_stream(self, live_url):
        self.flv_downloads.append(live_url)
        yield b"F" * 4096


def test_setup_resolves_room_id_before_country_check_for_manual_user():
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.MANUAL, user="creator", cookies={})
    )
    fake_api = FakeTikTokAPI(blacklisted=True)
    recorder.tiktok = fake_api

    recorder._setup()

    assert recorder.room_id == "1234567890"
    assert fake_api.calls == [
        "get_room_id_from_user:creator",
        "is_country_blacklisted",
        "is_room_alive:1234567890",
    ]


def test_setup_keeps_followers_country_check_before_sec_uid():
    recorder = TikTokRecorder(RecorderConfig(mode=Mode.FOLLOWERS, cookies={}))
    fake_api = FakeTikTokAPI(blacklisted=True)
    recorder.tiktok = fake_api

    with pytest.raises(TikTokRecorderError, match="Captcha required"):
        recorder._setup()

    assert fake_api.calls == ["is_country_blacklisted"]


def test_setup_keeps_automatic_mode_blocked_after_room_resolution():
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.AUTOMATIC, user="creator", cookies={})
    )
    fake_api = FakeTikTokAPI(blacklisted=True)
    recorder.tiktok = fake_api

    with pytest.raises(TikTokRecorderError, match="Automatic mode is available"):
        recorder._setup()

    assert recorder.room_id == "1234567890"
    assert fake_api.calls == [
        "get_room_id_from_user:creator",
        "is_country_blacklisted",
    ]


def test_setup_keeps_manual_room_id_allowed_when_country_check_is_blocked():
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.MANUAL, room_id="1234567890", cookies={})
    )
    fake_api = FakeTikTokAPI(blacklisted=True)
    recorder.tiktok = fake_api

    recorder._setup()

    assert recorder.room_id == "1234567890"
    assert fake_api.calls == [
        "get_user_from_room_id:1234567890",
        "is_country_blacklisted",
        "is_room_alive:1234567890",
    ]


def test_start_recording_uses_flv_downloader(monkeypatch, tmp_path):
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.MANUAL, cookies={}, output=str(tmp_path))
    )
    fake_api = FakeRecordingTikTokAPI(
        ["https://cdn.example/live.flv"],
        [True, False],
    )
    recorder.tiktok = fake_api
    converted = []
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate, ffmpeg_path: converted.append(file),
    )
    monkeypatch.setattr(
        VideoManagement,
        "download_hls_stream",
        lambda *args, **kwargs: pytest.fail("HLS downloader was used for FLV"),
    )

    recorder.start_recording("creator", "123")

    assert fake_api.flv_downloads == ["https://cdn.example/live.flv"]
    assert len(converted) == 1
    assert converted[0].endswith("_flv.mp4")
    assert Path(converted[0]).stat().st_size == 4096


def test_start_recording_uses_ffmpeg_hls_downloader(monkeypatch, tmp_path):
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.MANUAL, cookies={}, output=str(tmp_path))
    )
    fake_api = FakeRecordingTikTokAPI(
        ["https://cdn.example/live/index.m3u8"],
        [True, False],
    )
    recorder.tiktok = fake_api
    hls_calls = []
    converted = []

    def fake_hls_download(live_url, **kwargs):
        hls_calls.append((live_url, kwargs))
        yield b"H" * 4096

    monkeypatch.setattr(VideoManagement, "download_hls_stream", fake_hls_download)
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate, ffmpeg_path: converted.append(file),
    )

    recorder.start_recording("creator", "123")

    assert fake_api.flv_downloads == []
    assert hls_calls == [
        (
            "https://cdn.example/live/index.m3u8",
            {
                "duration": None,
                "ffmpeg_path": None,
                "headers": {
                    "User-Agent": "test-agent",
                    "Referer": "https://www.tiktok.com/",
                },
            },
        )
    ]
    assert len(converted) == 1
    assert converted[0].endswith("_hls.ts")
    assert Path(converted[0]).stat().st_size == 4096


def test_start_recording_removes_failed_hls_before_flv_fallback(
    monkeypatch,
    tmp_path,
):
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.MANUAL, cookies={}, output=str(tmp_path))
    )
    fake_api = FakeRecordingTikTokAPI(
        [
            "https://cdn.example/live/index.m3u8",
            "https://cdn.example/live.flv",
        ],
        [True, True, False],
    )
    recorder.tiktok = fake_api
    converted = []
    monkeypatch.setattr(
        VideoManagement,
        "download_hls_stream",
        lambda *args, **kwargs: iter([b"short"]),
    )
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate, ffmpeg_path: converted.append(file),
    )

    recorder.start_recording("creator", "123")

    assert len(converted) == 1
    assert converted[0].endswith("_flv.mp4")
    assert not list(tmp_path.glob("*_hls.ts"))


class StopLoop(BaseException):
    pass


class FlakyPollingAPI:
    """The first poll raises `error`; later polls find nobody live."""

    def __init__(self, error):
        self.error = error
        self.polls = 0

    def _poll(self):
        self.polls += 1
        if self.polls == 1:
            raise self.error

    def get_room_id_from_user(self, user):
        self._poll()
        return "1234567890"

    def get_followers_list(self, sec_uid):
        self._poll()
        return []

    def is_room_alive(self, room_id):
        return False


def _tikrec_down():
    try:
        raise TikRecUnavailableError("TikRec down") from CurlConnectionError("tikrec")
    except TikRecUnavailableError as error:
        return error


def _run_loop(monkeypatch, mode, api):
    recorder = TikTokRecorder(RecorderConfig(mode=mode, user="creator", cookies={}))
    recorder.tiktok = api
    recorder.sec_uid = "sec_uid"
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise StopLoop

    monkeypatch.setattr(tiktok_recorder.time, "sleep", fake_sleep)
    loop = (
        recorder.automatic_mode if mode == Mode.AUTOMATIC else recorder.followers_mode
    )
    with pytest.raises(StopLoop):
        loop()
    return sleeps


@pytest.mark.parametrize("mode", [Mode.AUTOMATIC, Mode.FOLLOWERS])
@pytest.mark.parametrize(
    "make_error",
    [
        lambda: CurlConnectionError("curl: (7) refused"),
        lambda: CurlTimeout("curl: (28) timed out"),
        _tikrec_down,
        # TikTok answered with an HTML/captcha page or an empty body.
        lambda: json.JSONDecodeError("Expecting value", "<html>", 0),
    ],
)
def test_loops_retry_after_transient_errors(monkeypatch, mode, make_error):
    api = FlakyPollingAPI(make_error())

    sleeps = _run_loop(monkeypatch, mode, api)

    assert api.polls == 2
    assert sleeps[0] == TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE


@pytest.mark.parametrize("mode", [Mode.AUTOMATIC, Mode.FOLLOWERS])
def test_loops_stop_on_unexpected_errors(monkeypatch, mode):
    with pytest.raises(ValueError, match="boom"):
        _run_loop(monkeypatch, mode, FlakyPollingAPI(ValueError("boom")))


class FlakyAliveRecordingAPI(FakeRecordingTikTokAPI):
    def is_room_alive(self, room_id):
        result = next(self.alive_results)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.mark.parametrize(
    "error",
    [
        json.JSONDecodeError("Expecting value", "<html>", 0),
        CurlTimeout("curl: (28) timed out"),
    ],
)
def test_recording_continues_after_a_failed_room_check(monkeypatch, tmp_path, error):
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.MANUAL, cookies={}, output=str(tmp_path))
    )
    fake_api = FlakyAliveRecordingAPI(
        ["https://cdn.example/live.flv"],
        [True, error, True, False],
    )
    recorder.tiktok = fake_api
    monkeypatch.setattr(tiktok_recorder.time, "sleep", lambda seconds: None)
    converted = []
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate, ffmpeg_path: converted.append(file),
    )

    recorder.start_recording("creator", "123")

    assert len(fake_api.flv_downloads) == 2
    assert Path(converted[0]).stat().st_size == 2 * 4096


def _manual_recorder(monkeypatch, tmp_path, fake_api):
    recorder = TikTokRecorder(
        RecorderConfig(mode=Mode.MANUAL, cookies={}, output=str(tmp_path))
    )
    recorder.tiktok = fake_api
    converted = []
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate, ffmpeg_path: converted.append(file),
    )
    return recorder, converted


def test_ctrl_c_during_a_retry_wait_still_converts(monkeypatch, tmp_path):
    fake_api = FlakyAliveRecordingAPI(
        ["https://cdn.example/live.flv"],
        [True, CurlTimeout("curl: (28) timed out")],
    )
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)

    def ctrl_c(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(tiktok_recorder.time, "sleep", ctrl_c)

    recorder.start_recording("creator", "123")

    assert len(converted) == 1
    assert Path(converted[0]).stat().st_size == 4096


class ShortThenErrorAPI(FakeRecordingTikTokAPI):
    """Every connection sends 100 bytes, then fails with the given error."""

    def __init__(self, live_urls, alive_results, error):
        super().__init__(live_urls, alive_results)
        self.error = error

    def download_flv_stream(self, live_url):
        self.flv_downloads.append(live_url)
        yield b"F" * 100
        raise self.error


TWO_URLS = ["https://cdn.example/a.flv", "https://cdn.example/b.flv"]


# Ctrl+C in the stream, or in the retry wait after a timeout.
@pytest.mark.parametrize(
    "error", [KeyboardInterrupt(), CurlTimeout("curl: (28) timed out")]
)
def test_ctrl_c_before_any_video_stops_without_trying_another_url(
    monkeypatch, tmp_path, error
):
    fake_api = ShortThenErrorAPI(TWO_URLS, [True, True], error)
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)

    def ctrl_c(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(tiktok_recorder.time, "sleep", ctrl_c)

    recorder.start_recording("creator", "123")

    assert fake_api.flv_downloads == TWO_URLS[:1]
    assert converted == []
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


def test_duration_running_out_before_any_video_stops(monkeypatch, tmp_path):
    # A timeout, then the retry wait uses up -duration.
    fake_api = ShortThenErrorAPI(
        TWO_URLS, [True, True], CurlTimeout("curl: (28) timed out")
    )
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)
    recorder.duration = 1
    clock = [0.0]
    monkeypatch.setattr(tiktok_recorder.time, "time", lambda: clock[0])

    def fake_sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(tiktok_recorder.time, "sleep", fake_sleep)

    recorder.start_recording("creator", "123")

    assert fake_api.flv_downloads == TWO_URLS[:1]
    assert converted == []


def test_unexpected_error_before_any_video_tries_the_next_url(monkeypatch, tmp_path):
    fake_api = ShortThenErrorAPI(TWO_URLS, [True, True], ValueError("boom"))
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)

    with pytest.raises(LiveNotFound):
        recorder.start_recording("creator", "123")

    assert fake_api.flv_downloads == TWO_URLS
    assert converted == []


class EndlessRecordingAPI(FakeRecordingTikTokAPI):
    def download_flv_stream(self, live_url):
        self.flv_downloads.append(live_url)
        while True:
            yield b"F" * 4096


def test_stop_event_ends_the_recording_and_converts(monkeypatch, tmp_path):
    fake_api = EndlessRecordingAPI(["https://cdn.example/live.flv"], [True])
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)
    endless = fake_api.download_flv_stream

    def stopped_while_streaming(live_url):
        recorder._stop_event.set()
        yield from endless(live_url)

    fake_api.download_flv_stream = stopped_while_streaming

    recorder.start_recording("creator", "123")

    assert len(converted) == 1
    assert Path(converted[0]).stat().st_size == 4096


class TimingOutAPI(FakeRecordingTikTokAPI):
    def download_flv_stream(self, live_url):
        self.flv_downloads.append(live_url)
        raise CurlTimeout("curl: (28) timed out")


def test_stop_event_ends_a_recording_stuck_in_retries(monkeypatch, tmp_path):
    # Ctrl+C in followers mode sets the stop event during a retry wait. A
    # recording that never gets a chunk must still stop, or the join hangs.
    fake_api = TimingOutAPI(["https://cdn.example/live.flv"], [True] * 5)
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)
    monkeypatch.setattr(
        tiktok_recorder.time, "sleep", lambda seconds: recorder._stop_event.set()
    )

    recorder.start_recording("creator", "123")

    assert fake_api.flv_downloads == ["https://cdn.example/live.flv"]


def test_server_close_during_a_live_is_shown_on_the_console(
    monkeypatch, tmp_path, caplog
):
    # Each download ends on its own, like a CDN closing the connection.
    fake_api = FakeRecordingTikTokAPI(
        ["https://cdn.example/live.flv"], [True, True, False]
    )
    recorder, _ = _manual_recorder(monkeypatch, tmp_path, fake_api)

    recorder.start_recording("creator", "123")

    assert len(fake_api.flv_downloads) == 2
    # Only the close followed by a reconnect is reported, not the end of the live.
    closes = [r for r in caplog.records if "server closed the stream" in r.getMessage()]
    assert len(closes) == 1
    console = [h for h in logger.handlers if type(h) is logging.StreamHandler]
    assert any(h.level <= closes[0].levelno and h.filter(closes[0]) for h in console)


class SlowChunkAPI(FakeRecordingTikTokAPI):
    """Each connection sends one chunk chunk_seconds in, then the server
    closes it. Each room check takes room_check_seconds."""

    def __init__(
        self, live_urls, alive_results, clock, room_check_seconds, chunk_seconds=6
    ):
        super().__init__(live_urls, alive_results)
        self.clock = clock
        self.room_check_seconds = room_check_seconds
        self.chunk_seconds = chunk_seconds

    def is_room_alive(self, room_id):
        self.clock[0] += self.room_check_seconds
        return super().is_room_alive(room_id)

    def download_flv_stream(self, live_url):
        self.flv_downloads.append(live_url)
        self.clock[0] += self.chunk_seconds
        yield b"F" * 4096


# A slow room check must not eat into -duration before the first byte.
@pytest.mark.parametrize("room_check_seconds", [0, 12])
def test_duration_counts_from_the_first_connection(
    monkeypatch, tmp_path, room_check_seconds
):
    clock = [0]
    monkeypatch.setattr(tiktok_recorder.time, "time", lambda: clock[0])
    fake_api = SlowChunkAPI(
        ["https://cdn.example/live.flv"],
        [True, True, True, False],
        clock,
        room_check_seconds,
    )
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)
    recorder.duration = 10

    recorder.start_recording("creator", "123")

    # The 10 s limit passes during the second connection.
    assert len(fake_api.flv_downloads) == 2
    assert len(converted) == 1


def test_quick_server_closes_back_off(monkeypatch, tmp_path):
    # Five connections, each closed by the server right after its first chunk.
    # The room is checked once per connection and again after each of 3 waits.
    fake_api = FakeRecordingTikTokAPI(
        ["https://cdn.example/live.flv"], [True] * 8 + [False]
    )
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)
    waits = []
    monkeypatch.setattr(tiktok_recorder.time, "sleep", waits.append)

    recorder.start_recording("creator", "123")

    assert len(fake_api.flv_downloads) == 5
    # The first quick close reconnects at once; the next ones wait longer, up to 10 s.
    assert waits == [4, 8, 10]
    assert len(converted) == 1


def test_backoff_stops_at_the_duration_limit(monkeypatch, tmp_path):
    clock = [0]
    monkeypatch.setattr(tiktok_recorder.time, "time", lambda: clock[0])
    waits = []

    def fake_sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(tiktok_recorder.time, "sleep", fake_sleep)
    # Each connection sends one chunk after 1 s, then the server closes it.
    fake_api = SlowChunkAPI(
        ["https://cdn.example/live.flv"], [True] * 5 + [False], clock, 0, 1
    )
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)
    recorder.duration = 3

    recorder.start_recording("creator", "123")

    # At 2 s the 4 s backoff is cut to the 1 s left, then the recording stops
    # without another connection.
    assert waits == [1]
    assert len(fake_api.flv_downloads) == 2
    assert len(converted) == 1


class ScriptedAPI(FakeRecordingTikTokAPI):
    """Each connection follows a script: seconds to wait before a chunk, or an
    exception to raise."""

    def __init__(self, live_urls, alive_results, clock, scripts):
        super().__init__(live_urls, alive_results)
        self.clock = clock
        self.scripts = iter(scripts)

    def download_flv_stream(self, live_url):
        self.flv_downloads.append(live_url)
        for step in next(self.scripts):
            if isinstance(step, Exception):
                raise step
            self.clock[0] += step
            yield b"F" * 4096


def test_a_long_connection_resets_the_backoff_even_when_it_fails(monkeypatch, tmp_path):
    clock = [0]
    monkeypatch.setattr(tiktok_recorder.time, "time", lambda: clock[0])
    waits = []

    def fake_sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(tiktok_recorder.time, "sleep", fake_sleep)
    fake_api = ScriptedAPI(
        ["https://cdn.example/live.flv"],
        [True] * 6 + [False],
        clock,
        # Two quick closes, a 6 s connection that times out, two quick closes.
        [[0], [0], [6, CurlTimeout("curl: (28) timed out")], [0], [0]],
    )
    recorder, _ = _manual_recorder(monkeypatch, tmp_path, fake_api)

    recorder.start_recording("creator", "123")

    # 4 s after the two quick closes, 2 s for the network retry, then no wait:
    # the 6 s connection reset the count.
    assert waits == [4, 2]
    assert len(fake_api.flv_downloads) == 5


def test_connections_that_last_reconnect_without_waiting(monkeypatch, tmp_path):
    clock = [0]
    monkeypatch.setattr(tiktok_recorder.time, "time", lambda: clock[0])
    waits = []
    monkeypatch.setattr(tiktok_recorder.time, "sleep", waits.append)
    # Each connection lasts 6 s, longer than a quick close.
    fake_api = SlowChunkAPI(
        ["https://cdn.example/live.flv"], [True] * 4 + [False], clock, 0
    )
    recorder, _ = _manual_recorder(monkeypatch, tmp_path, fake_api)

    recorder.start_recording("creator", "123")

    assert len(fake_api.flv_downloads) == 4
    assert waits == []


class StallingAPI(FakeRecordingTikTokAPI):
    """One connection: a chunk, 7 s of silence, a chunk, then the server closes."""

    def __init__(self, live_urls, alive_results, clock):
        super().__init__(live_urls, alive_results)
        self.clock = clock

    def download_flv_stream(self, live_url):
        self.flv_downloads.append(live_url)
        yield b"F" * 4096
        self.clock[0] += 7
        yield b"F" * 4096


def test_stall_that_recovers_is_logged(monkeypatch, tmp_path, caplog):
    clock = [0]
    monkeypatch.setattr(tiktok_recorder.time, "time", lambda: clock[0])
    fake_api = StallingAPI(["https://cdn.example/live.flv"], [True, False], clock)
    recorder, converted = _manual_recorder(monkeypatch, tmp_path, fake_api)

    recorder.start_recording("creator", "123")

    assert "No data for 7s, then the stream resumed." in caplog.text
    assert Path(converted[0]).stat().st_size == 2 * 4096


class LiveFollowersAPI:
    def get_followers_list(self, sec_uid):
        return ["alice", "bob"]

    def get_room_id_from_user(self, user):
        return f"room-{user}"

    def is_room_alive(self, room_id):
        return True


def test_ctrl_c_in_followers_mode_lets_recordings_finish(monkeypatch):
    recorder = TikTokRecorder(RecorderConfig(mode=Mode.FOLLOWERS, cookies={}))
    recorder.tiktok = LiveFollowersAPI()
    recorder.sec_uid = "sec_uid"
    finished = []

    def fake_start_recording(user, room_id):
        finished.append((user, recorder._stop_event.wait(timeout=5)))

    recorder.start_recording = fake_start_recording

    def fake_sleep(seconds):
        # 2.5 s pauses between followers pass; the wait for the next check
        # is where the user presses Ctrl+C.
        if seconds == recorder.automatic_interval * TimeOut.ONE_MINUTE:
            raise KeyboardInterrupt

    monkeypatch.setattr(tiktok_recorder.time, "sleep", fake_sleep)

    recorder.followers_mode()

    assert sorted(finished) == [("alice", True), ("bob", True)]


@pytest.mark.parametrize(
    "mp4_file, expected_uploads",
    [
        ("TK_creator.mp4", ["TK_creator.mp4"]),
        (None, []),  # conversion failed: nothing to upload
    ],
)
def test_telegram_uploads_the_converted_recording(
    monkeypatch, tmp_path, mp4_file, expected_uploads
):
    recorder = TikTokRecorder(
        RecorderConfig(
            mode=Mode.MANUAL, cookies={}, output=str(tmp_path), use_telegram=True
        )
    )
    recorder.tiktok = FakeRecordingTikTokAPI(
        ["https://cdn.example/live.flv"], [True, False]
    )
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate, ffmpeg_path: mp4_file,
    )
    uploads = []
    monkeypatch.setattr(
        upload.telegram, "Telegram", lambda: SimpleNamespace(upload=uploads.append)
    )

    recorder.start_recording("creator", "123")

    assert uploads == expected_uploads


def test_telegram_without_telethon_keeps_the_recording(monkeypatch, tmp_path):
    recorder = TikTokRecorder(
        RecorderConfig(
            mode=Mode.MANUAL, cookies={}, output=str(tmp_path), use_telegram=True
        )
    )
    recorder.tiktok = FakeRecordingTikTokAPI(
        ["https://cdn.example/live.flv"], [True, False]
    )
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate, ffmpeg_path: "TK_creator.mp4",
    )
    monkeypatch.setitem(sys.modules, "upload.telegram", None)

    recorder.start_recording("creator", "123")  # must not raise


def test_recorder_loads_without_telethon():
    # telethon is only needed for -telegram (#502).
    code = "import sys; sys.modules['telethon'] = None; import core.tiktok_recorder"
    subprocess.run([sys.executable, "-c", code], cwd=SRC, check=True)
