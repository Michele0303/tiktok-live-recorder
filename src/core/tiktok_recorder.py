import json
import math
import time
from http.client import HTTPException
from pathlib import Path
from threading import Event, Thread
from utils.discord_notifications import send_discord_notification

from requests import RequestException

from core.tiktok_api import TikTokAPI
from utils.logger_manager import logger
from utils.recorder_config import RecorderConfig
from utils.video_management import VideoManagement
from utils.custom_exceptions import (
    LiveNotFound,
    UserLiveError,
    TikTokRecorderError,
    TikRecUnavailableError,
)
from utils.enums import Mode, Error, TimeOut, TikTokError

_NETWORK_ERRORS = (ConnectionError, RequestException, HTTPException)
try:
    # TikTok calls go through curl_cffi; its errors do not subclass requests'.
    from curl_cffi.requests.exceptions import RequestException as CurlError

    _NETWORK_ERRORS += (CurlError,)
except ImportError:  # Termux uses plain requests
    pass

# TikTok answers some blocked or rate-limited requests with an HTML or empty
# body. curl_cffi then raises a plain JSONDecodeError, which is just as transient.
_TRANSIENT_ERRORS = _NETWORK_ERRORS + (json.JSONDecodeError,)

# Transient failures the automatic and followers loops wait out and retry.
_RETRYABLE_ERRORS = _TRANSIENT_ERRORS + (TikRecUnavailableError,)

_BLOCKED_ERRORS = tuple(
    str(e)
    for e in (
        TikTokError.COUNTRY_BLACKLISTED,
        TikTokError.COUNTRY_BLACKLISTED_AUTO_MODE,
        TikTokError.COUNTRY_BLACKLISTED_FOLLOWERS_MODE,
        TikTokError.WAF_BLOCKED,
    )
)
_proxy_hint_shown = False


def _is_tiktok_network_error(error) -> bool:
    """True if a network error (or its cause) hit TikTok, not the TikRec service."""
    while error is not None:
        if isinstance(error, TikRecUnavailableError):
            return False
        if isinstance(error, _NETWORK_ERRORS):
            return True
        error = error.__cause__ or error.__context__
    return False


def proxy_hint(proxy, error) -> None:
    """Suggest a proxy once per process when the error is one a new IP can fix."""
    global _proxy_hint_shown
    if proxy or _proxy_hint_shown:
        return

    if any(msg in str(error) for msg in _BLOCKED_ERRORS):
        reason = "TikTok is blocking your IP or country."
    elif _is_tiktok_network_error(error):
        reason = "If this keeps happening, TikTok may be rate-limiting your IP."
    else:
        return

    _proxy_hint_shown = True
    logger.info(
        f"Tip: {reason} A proxy in a country where TikTok LIVE works gives you "
        "a clean IP: -proxy http://user:pass@host:port"
    )
    logger.info(
        "Sponsored: Proxy-Seller residential & ISP proxies, 15% off with code "
        "TIKTOKREC -> https://proxy-seller.com/?partner=OK4SIKMUFTY215\n"
    )


class TikTokRecorder:
    def __init__(self, config: RecorderConfig):
        self.tiktok = TikTokAPI(proxy=config.proxy, cookies=config.cookies)

        self.url = config.url
        self.user = config.user
        self.room_id = config.room_id
        self.mode = config.mode
        self.automatic_interval = config.automatic_interval
        self.duration = config.duration
        self.output = config.output
        self.bitrate = config.bitrate
        self.ffmpeg_path = config.ffmpeg_path
        self.use_telegram = config.use_telegram
        self.discord_webhook = config.discord_webhook
        self._proxy = config.proxy
        self._cookies = config.cookies
        # Set on Ctrl+C in followers mode to stop the recording threads.
        self._stop_event = Event()

    def _setup(self):
        """Resolve user/room data and validate prerequisites via network calls."""
        if self.mode == Mode.FOLLOWERS:
            self.check_country_blacklisted()

            self.sec_uid = self.tiktok.get_sec_uid()
            if self.sec_uid is None:
                raise TikTokRecorderError("Failed to retrieve sec_uid.")

            logger.info("Followers mode activated\n")
        else:
            if self.url:
                self.user, self.room_id = self.tiktok.get_room_and_user_from_url(
                    self.url
                )

            if not self.user:
                self.user = self.tiktok.get_user_from_room_id(self.room_id)

            if not self.room_id:
                self.room_id = self.tiktok.get_room_id_from_user(self.user)

            self.check_country_blacklisted()

            logger.info(f"USERNAME: {self.user}" + ("\n" if not self.room_id else ""))
            if self.room_id:
                logger.info(
                    f"ROOM_ID:  {self.room_id}"
                    + ("\n" if not self.tiktok.is_room_alive(self.room_id) else "")
                )

        # If proxy was used for the initial checks, switch to a direct connection
        # for the actual stream download to avoid proxy bottlenecks
        if self._proxy:
            self.tiktok = TikTokAPI(proxy=None, cookies=self._cookies)

    def run(self):
        """
        Resolves prerequisites and runs the recorder in the selected mode.

        If the mode is MANUAL, it checks if the user is currently live and
        if so, starts recording.

        If the mode is AUTOMATIC, it continuously checks if the user is live
        and if not, waits for the specified timeout before rechecking.
        If the user is live, it starts recording.

        if the mode is FOLLOWERS, it continuously checks the followers of
        the authenticated user. If any follower is live, it starts recording
        their live stream in a separate process.
        """
        self._setup()

        if self.mode == Mode.MANUAL:
            self.manual_mode()

        elif self.mode == Mode.AUTOMATIC:
            self.automatic_mode()

        elif self.mode == Mode.FOLLOWERS:
            self.followers_mode()

    def manual_mode(self):
        if not self.tiktok.is_room_alive(self.room_id):
            raise UserLiveError(f"@{self.user}: {TikTokError.USER_NOT_CURRENTLY_LIVE}")

        self.start_recording(self.user, self.room_id)

    def automatic_mode(self):
        while True:
            try:
                self.room_id = self.tiktok.get_room_id_from_user(self.user)
                self.manual_mode()

            except (UserLiveError, LiveNotFound) as ex:
                logger.info(ex)
                logger.info(
                    f"Waiting {self.automatic_interval} minutes before recheck\n"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except _RETRYABLE_ERRORS as ex:
                logger.error(
                    f"{str(ex).rstrip('.')}. Retrying in {TimeOut.CONNECTION_CLOSED} minutes"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE)

    def followers_mode(self):
        active_recordings = {}  # follower -> Thread
        try:
            self._watch_followers(active_recordings)
        except KeyboardInterrupt:
            # Recording threads never see Ctrl+C, and as daemons they would die
            # with the process and leave raw files: stop them and let them convert.
            running = [t for t in active_recordings.values() if t.is_alive()]
            logger.info(f"Stopping {len(running)} recording(s)...")
            self._stop_event.set()
            for thread in running:
                thread.join()

    def _watch_followers(self, active_recordings):
        while True:
            try:
                followers = self.tiktok.get_followers_list(self.sec_uid)

                for follower in followers:
                    if follower in active_recordings:
                        if not active_recordings[follower].is_alive():
                            logger.info(f"Recording of @{follower} finished.")
                            del active_recordings[follower]
                        else:
                            continue

                    try:
                        room_id = self.tiktok.get_room_id_from_user(follower)

                        if not room_id or not self.tiktok.is_room_alive(room_id):
                            continue

                        logger.info(f"@{follower} is live. Starting recording...")

                        thread = Thread(
                            target=self.start_recording,
                            args=(follower, room_id),
                            daemon=True,
                        )
                        thread.start()
                        active_recordings[follower] = thread

                        time.sleep(2.5)

                    except TikTokRecorderError as e:
                        logger.error(f"Error while processing @{follower}: {e}")
                        continue

                    except Exception as e:
                        logger.error(
                            f"Unexpected error processing @{follower}: {e}",
                            exc_info=True,
                        )
                        continue

                print()
                logger.info(
                    f"Waiting {self.automatic_interval} minutes for the next check..."
                )
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except (UserLiveError, LiveNotFound) as ex:
                logger.info(ex)
                logger.info(
                    f"Waiting {self.automatic_interval} minutes before recheck\n"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except _RETRYABLE_ERRORS as ex:
                logger.error(
                    f"{str(ex).rstrip('.')}. Retrying in {TimeOut.CONNECTION_CLOSED} minutes"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE)

    def _build_output_path(
        self,
        user: str,
        protocol: str = "flv",
        timestamp: str | None = None,
    ) -> str:
        timestamp = timestamp or time.strftime("%Y.%m.%d_%H-%M-%S", time.localtime())
        suffix = "_hls.ts" if protocol == "hls" else "_flv.mp4"
        filename = f"TK_{user}_{timestamp}{suffix}"
        if self.output:
            return str(Path(self.output) / filename)
        return filename

    def _download_stream(self, live_url: str, protocol: str):
        if protocol == "hls":
            return VideoManagement.download_hls_stream(
                live_url,
                duration=self.duration,
                ffmpeg_path=self.ffmpeg_path,
                headers=self.tiktok.get_stream_headers(),
            )
        return self.tiktok.download_flv_stream(live_url)

    @staticmethod
    def _stopped_while_waiting(seconds) -> bool:
        """Wait before a retry. Ctrl+C here must still convert the recording."""
        try:
            time.sleep(seconds)
        except KeyboardInterrupt:
            logger.info("Recording stopped by user.")
            return True
        return False

    def start_recording(self, user, room_id):
        """
        Start recording live
        """
        live_urls = self.tiktok.get_live_url_candidates(room_id, user=user)
        if not live_urls:
            raise LiveNotFound(TikTokError.RETRIEVE_LIVE_URL)

        min_stream_bytes = 4096
        recording_timestamp = time.strftime("%Y.%m.%d_%H-%M-%S", time.localtime())
        output = None
        discord_notified = False

        for index, live_url in enumerate(live_urls, start=1):
            protocol = "hls" if self.tiktok.is_hls_url(live_url) else "flv"
            output = self._build_output_path(
                user,
                protocol=protocol,
                timestamp=recording_timestamp,
            )
            Path(output).unlink(missing_ok=True)

            if self.duration:
                logger.info(
                    f"Started recording for {self.duration} seconds "
                    f"(stream {index}/{len(live_urls)}, {protocol.upper()})"
                )
            else:
                logger.info(
                    f"Started recording (stream {index}/{len(live_urls)}, "
                    f"{protocol.upper()})..."
                )

            buffer_size = 512 * 1024  # 512 KB buffer
            buffer = bytearray()
            bytes_written = 0

            logger.info("[PRESS CTRL + C ONCE TO STOP]")
            with open(output, "wb") as out_file:
                stop_recording = False
                start_time = None
                # How long the last connection lasted, when the server ended it.
                closed_after = None
                # Server closes in a row that came within 5 s of connecting.
                quick_closes = 0
                while not stop_recording:
                    try:
                        # Followers mode sets this on Ctrl+C and joins the
                        # thread: check it here too, not only when a chunk
                        # arrives, or a stream that sends nothing never stops.
                        if self._stop_event.is_set():
                            stop_recording = True
                            break

                        # A wait before a reconnect can use up -duration.
                        if (
                            self.duration
                            and start_time is not None
                            and time.time() - start_time >= self.duration
                        ):
                            stop_recording = True
                            break

                        if not self.tiktok.is_room_alive(room_id):
                            logger.info("User is no longer live. Stopping recording.")
                            break

                        if closed_after is not None:
                            # Reconnect at once after one quick close, then back
                            # off (4, 8, 10 s) so a server that keeps closing
                            # can't spin the loop and the TikTok API.
                            delay = min(2**quick_closes, 10) if quick_closes > 1 else 0
                            if delay and self.duration:
                                remaining = self.duration - (time.time() - start_time)
                                delay = math.ceil(min(delay, remaining))
                            logger.warning(
                                f"The server closed the stream after {closed_after:.0f}s "
                                "while the user is still live. "
                                + (
                                    f"Reconnecting in {delay}s..."
                                    if delay
                                    else "Reconnecting..."
                                )
                            )
                            closed_after = None
                            if delay:
                                stop_recording = self._stopped_while_waiting(delay)
                                # Recheck -duration and the room after the wait.
                                continue

                        connected_at = time.time()
                        last_chunk_at = None
                        if start_time is None:
                            # -duration counts from the first connection,
                            # not from the last reconnect.
                            start_time = connected_at
                        stream = self._download_stream(live_url, protocol)
                        stream_ended = False
                        try:
                            for chunk in stream:
                                buffer.extend(chunk)
                                bytes_written += len(chunk)
                                if chunk and not discord_notified and self.discord_webhook:
                                    try:
                                        send_discord_notification(
                                            self.discord_webhook,
                                            user,
                                            room_id,
                                        )
                                        discord_notified = True
                                        logger.info("Discord notification sent successfully.")

                                    except RequestException as ex:
                                        logger.warning(f"Discord notification failed: {ex}")
                                        discord_notified = True

                                if len(buffer) >= buffer_size:
                                    out_file.write(buffer)
                                    buffer.clear()

                                now = time.time()
                                # Log FLV stalls that recover on their own: they show
                                # whether a shorter read timeout would help (#491).
                                # HLS arrives one segment at a time, so it's skipped.
                                if (
                                    protocol == "flv"
                                    and last_chunk_at is not None
                                    and now - last_chunk_at >= 5
                                ):
                                    logger.warning(
                                        f"No data for {now - last_chunk_at:.0f}s, "
                                        "then the stream resumed."
                                    )
                                last_chunk_at = now
                                # A connection that lasts resets the backoff,
                                # however it ends.
                                if now - connected_at >= 5:
                                    quick_closes = 0

                                elapsed_time = now - start_time
                                if self.duration and elapsed_time >= self.duration:
                                    stop_recording = True
                                    break

                                if self._stop_event.is_set():
                                    stop_recording = True
                                    break
                            else:
                                stream_ended = True
                        finally:
                            close_stream = getattr(stream, "close", None)
                            if close_stream:
                                close_stream()

                        if stream_ended:
                            if bytes_written < min_stream_bytes:
                                break
                            closed_after = time.time() - connected_at
                            quick_closes = quick_closes + 1 if closed_after < 5 else 0

                    except ConnectionError:
                        if self.mode == Mode.AUTOMATIC:
                            logger.error(Error.CONNECTION_CLOSED_AUTOMATIC)
                            stop_recording = self._stopped_while_waiting(
                                TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE
                            )

                    except _TRANSIENT_ERRORS as ex:
                        logger.warning(f"Network hiccup, retrying: {ex}")
                        stop_recording = self._stopped_while_waiting(2)

                    except KeyboardInterrupt:
                        logger.info("Recording stopped by user.")
                        stop_recording = True

                    except Exception as ex:
                        logger.error(
                            f"Unexpected error during recording: {ex}",
                            exc_info=True,
                        )
                        # stop_recording marks a deliberate stop (Ctrl+C,
                        # -duration); a failure may still try another URL.
                        break

                    finally:
                        if buffer:
                            out_file.write(buffer)
                            buffer.clear()
                        out_file.flush()

            if bytes_written >= min_stream_bytes or self._stop_event.is_set():
                break

            Path(output).unlink(missing_ok=True)
            # Ctrl+C or -duration before 4 KB arrived: no video to keep, and
            # another URL would ignore the stop.
            if stop_recording:
                logger.info(
                    "Recording stopped before any video arrived. Nothing saved."
                )
                return

            logger.warning(
                f"Stream {index}/{len(live_urls)} returned only {bytes_written} bytes. "
                "Trying another CDN/quality..."
            )
        else:
            raise LiveNotFound(TikTokError.RETRIEVE_LIVE_URL)

        logger.info(f"Recording finished: {Path(output).resolve()}\n")
        mp4_file = VideoManagement.convert_to_mp4(
            output, self.bitrate, self.ffmpeg_path
        )

        if self.use_telegram and mp4_file:
            # Imported here: telethon is only needed for -telegram (#502).
            # Without it, keep the MP4 and keep monitoring.
            try:
                from upload.telegram import Telegram
            except ImportError as ex:
                logger.error(
                    f"Telegram upload skipped: {ex}. "
                    "Install it with: python -m pip install telethon"
                )
                return

            Telegram().upload(mp4_file)

    def check_country_blacklisted(self):
        is_blacklisted = self.tiktok.is_country_blacklisted()
        if not is_blacklisted:
            return False

        if self.room_id is None:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED)

        if self.mode == Mode.AUTOMATIC:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED_AUTO_MODE)

        elif self.mode == Mode.FOLLOWERS:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED_FOLLOWERS_MODE)

        return is_blacklisted
