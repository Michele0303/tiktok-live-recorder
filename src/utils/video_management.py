import os
import re
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from threading import Thread

import ffmpeg

from utils.flv_stitcher import plan_flv_stitch, write_flv_stitch
from utils.logger_manager import logger
from utils.mp4_dimensions import (
    FLV_HEVC,
    FlvVideoConfigs,
    add_sample_entries,
    enhanced_hevc_tag,
    fix_mp4_dimensions,
)

# FFmpeg messages printed when an FLV recording has broken timestamps or tags. The
# MP4 then stutters or jumps. A conversion that silently loses content is caught by
# the duration check.
_DAMAGE_WARNINGS = re.compile(
    r"Non-monoton(?:ic|ous) DTS|Packet mismatch|Concatenated FLV"
)
_OUTPUT_TIME = re.compile(rb"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
# How much shorter than the recorded media an output may be before it is suspect.
_MAX_MISSING_SECONDS = 5


class _PipeClosed(Exception):
    """FFmpeg stopped reading its input."""


class _PipeWriter:
    """FFmpeg's stdin. A failed write means FFmpeg stopped reading."""

    def __init__(self, pipe, configs, in_band):
        self._pipe = pipe
        self._configs = configs
        self._in_band = in_band

    def write(self, data):
        # The stitcher writes one whole tag at a time.
        if self._in_band:
            data = self._configs.with_parameter_sets(data)
        tag = memoryview(data)
        self._configs.add(tag[:11], tag[11:-4])
        try:
            self._pipe.write(enhanced_hevc_tag(data))
        except OSError as e:
            raise _PipeClosed from e

    def flush(self):
        try:
            self._pipe.flush()
        except OSError as e:
            raise _PipeClosed from e


class VideoManagement:
    @staticmethod
    def download_hls_stream(
        live_url,
        duration=None,
        ffmpeg_path=None,
        headers=None,
    ):
        """Yield MPEG-TS bytes while FFmpeg follows an HLS playlist."""
        input_args = {"rw_timeout": 15_000_000}
        request_headers = dict(headers or {})
        user_agent = request_headers.pop("User-Agent", None)

        if user_agent:
            input_args["user_agent"] = user_agent
        if request_headers:
            input_args["headers"] = "".join(
                f"{name}: {value}\r\n" for name, value in request_headers.items()
            )

        output_args = {"c": "copy", "f": "mpegts"}
        if duration:
            output_args["t"] = duration

        process = (
            ffmpeg.input(live_url, **input_args)
            .output("pipe:1", **output_args)
            .global_args("-loglevel", "error", "-nostats")
            .run_async(
                cmd=ffmpeg_path or "ffmpeg",
                pipe_stdout=True,
            )
        )

        try:
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                yield chunk

            return_code = process.wait()
            if return_code:
                raise RuntimeError(f"FFmpeg HLS reader exited with code {return_code}")
        finally:
            if process.stdout:
                process.stdout.close()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    @staticmethod
    def wait_for_file_release(file, timeout=10):
        """
        Wait until the file is released (not locked anymore) or timeout is reached.
        Returns False immediately if the file does not exist.
        """
        start_time = time.time()
        while time.time() - start_time < timeout:
            try:
                # "r+b" opens an existing file for writing: a locked file raises
                # PermissionError and a missing file raises FileNotFoundError.
                with open(file, "r+b"):
                    return True
            except FileNotFoundError:
                return False
            except PermissionError:
                time.sleep(0.5)
        return False

    @staticmethod
    def convert_to_mp4(file, bitrate=None, ffmpeg_path=None):
        """
        Convert a temporary stream file to MP4.
        Returns the MP4 path, or None when nothing was converted.

        An FLV recording made over several connections is stitched on its way
        to FFmpeg. The FLV file is deleted only when the stitch cannot have lost
        media, FFmpeg reports no damage and the MP4 is as long as the recorded
        media; otherwise it is kept for repair.
        """
        # The recorder writes at least 4 KB before converting, so a missing or
        # empty file means something outside the recorder changed it.
        try:
            size = os.path.getsize(file)
        except FileNotFoundError:
            logger.error(
                f"Recording file {file} is missing. It was moved or deleted "
                "during recording, so there is nothing to convert."
            )
            return
        except OSError as e:
            logger.error(f"Cannot read recording file {file}: {e}")
            return

        if size == 0:
            try:
                os.remove(file)
            except OSError as e:
                logger.error(
                    f"Recording file {file} is empty and could not be removed: {e}"
                )
                return
            logger.error(
                f"Recording file {file} is empty, so there is nothing to convert. "
                "Removed it."
            )
            return

        logger.info("Converting {} to MP4 format...".format(file))

        if not VideoManagement.wait_for_file_release(file):
            logger.error(
                f"File {file} is still locked or no longer exists after waiting. "
                "Skipping conversion."
            )
            return

        if file.endswith("_flv.mp4"):
            output_file = file.removesuffix("_flv.mp4") + ".mp4"
        elif file.endswith("_hls.ts"):
            output_file = file.removesuffix("_hls.ts") + ".mp4"
        else:
            output_file = str(Path(file).with_suffix(".mp4"))

        if Path(output_file) == Path(file):
            # FFmpeg would write the MP4 over the recording while reading it.
            logger.error(
                f"Recording file {file} already has the name of its MP4, so it "
                "was left as it is."
            )
            return

        stitch, problem = VideoManagement._plan_stitch(file)

        try:
            output_args = {
                "c": "copy",
                "y": "-y",
            }

            if bitrate:
                output_args["b:v"] = bitrate
                del output_args["c"]
                output_args["c:v"] = "libx264"
                output_args["c:a"] = "copy"

            cmd = ffmpeg_path or "ffmpeg"
            configs = FlvVideoConfigs()
            # Players that read only the first sample entry of an MP4 take a
            # later configuration from the frames.
            in_band = bool(stitch) and not bitrate and stitch.video_setups > 1
            has_hevc = bool(stitch) and FLV_HEVC in stitch.video_codecs
            if has_hevc and not bitrate and len(stitch.video_codecs) == 1:
                # Apple players open H.265 only under this tag.
                output_args["tag:v"] = "hvc1"
            if stitch and (stitch.parts > 1 or in_band or has_hevc):
                stderr = VideoManagement._convert_stitched(
                    file, stitch, output_file, output_args, cmd, configs, in_band
                )
            else:
                _, stderr = (
                    ffmpeg.input(file)
                    .output(output_file, **output_args)
                    .run(quiet=True, cmd=cmd)
                )

        except ffmpeg.Error as e:
            logger.error(
                f"ffmpeg conversion failed: {e.stderr.decode() if hasattr(e, 'stderr') else str(e)}"
            )
            return

        # FFmpeg before 8.0 keeps only the first video configuration, and Apple
        # players decode past a resolution change only when each sample entry
        # carries its own size.
        has_all_entries = bool(bitrate)
        try:
            if not bitrate:
                has_all_entries = add_sample_entries(output_file, configs)
            fix_mp4_dimensions(output_file)
        except OSError as e:
            logger.error(
                f"Cannot correct the picture sizes in {output_file}: {e}. "
                "Apple players may stop where the resolution changes."
            )
        if not has_all_entries and not problem:
            problem = (
                "its video changes format mid-stream and the MP4 holds only the "
                "first format (FFmpeg 8.0 or newer keeps them all)"
            )

        if stitch and not problem:
            problem = VideoManagement._find_conversion_problem(
                stderr, stitch.report.duration
            )
        if problem:
            logger.error(
                f"Converted {Path(output_file).resolve()}, but {problem}. "
                f"Kept the recording {Path(file).resolve()} for repair.\n"
            )
            return output_file

        os.remove(file)
        logger.info(f"Finished converting {Path(output_file).resolve()}\n")
        return output_file

    @staticmethod
    def _plan_stitch(file):
        """Plans how to join the connections of an FLV recording."""
        # Returns the plan (None when the file is not FLV or cannot be read) and
        # why the recording must be kept, if it must.
        try:
            stitch = plan_flv_stitch(file)
        except OSError as e:
            logger.error(
                f"Cannot read the stream connections of {file}: {e}. "
                "Converting it as recorded."
            )
            return None, f"its stream connections could not be read ({e})"
        if stitch is None:
            return None, None
        report = stitch.report
        if report.connections > 1:
            details = []
            if report.resent_ms:
                details.append(f"{report.resent_ms / 1000:.1f}s sent twice removed")
            if report.missing_ms:
                details.append(
                    f"{report.missing_ms / 1000:.1f}s not recorded between connections"
                )
            if report.restarts:
                details.append(f"{report.restarts} timestamp restart(s) joined")
            summary = f" ({', '.join(details)})" if details else ""
            logger.info(f"Joining {report.connections} stream connections{summary}.")
        return stitch, "; ".join(report.problems)

    @staticmethod
    def _convert_stitched(
        file, stitch, output_file, output_args, cmd, configs, in_band
    ):
        """Pipes the stitched recording into FFmpeg. Returns FFmpeg's stderr."""
        # `configs` collects the video configurations of the frames it pipes. With
        # `in_band`, each keyframe gets the parameter sets of its configuration.
        process = (
            ffmpeg.input("pipe:", format="flv")
            .output(output_file, **output_args)
            .run_async(cmd=cmd, pipe_stdin=True, pipe_stderr=True)
        )
        # FFmpeg blocks once its stderr pipe is full, so it is drained meanwhile.
        stderr = []
        reader = Thread(target=lambda: stderr.append(process.stderr.read()))
        reader.start()
        stopped_reading = False
        try:
            writer = _PipeWriter(process.stdin, configs, in_band)
            write_flv_stitch(file, stitch, writer)
            writer.flush()
        except _PipeClosed:
            stopped_reading = True
        except OSError as e:
            process.kill()
            VideoManagement._close_pipe(process)
            reader.join()
            raise ffmpeg.Error(cmd, b"", f"Cannot read {file}: {e}".encode())
        except BaseException:
            process.kill()
            VideoManagement._close_pipe(process)
            raise
        VideoManagement._close_pipe(process)
        process.wait()
        reader.join()
        if process.returncode:
            raise ffmpeg.Error(cmd, b"", stderr[0])
        if stopped_reading:
            raise ffmpeg.Error(
                cmd, b"", stderr[0] + b"\nFFmpeg stopped reading before the end."
            )
        return stderr[0]

    @staticmethod
    def _close_pipe(process):
        # Once FFmpeg has exited, flushing its stdin fails: EPIPE on POSIX,
        # EINVAL on Windows.
        with suppress(OSError):
            process.stdin.close()

    @staticmethod
    def _output_duration(stderr):
        """The length of FFmpeg's output in seconds, from its last progress line."""
        times = _OUTPUT_TIME.findall(stderr)
        if not times:
            return None
        hours, minutes, seconds = times[-1]
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    @staticmethod
    def _find_conversion_problem(stderr, expected_duration):
        """Describes why a finished conversion looks damaged, or returns None."""
        text = stderr.decode(errors="replace")
        # FFmpeg 6.0 and older spell it "Non-monotonous".
        warnings = [
            "Non-monotonic DTS" if name.startswith("Non-monoton") else name
            for name in _DAMAGE_WARNINGS.findall(text)
        ]
        if warnings:
            counts = {name: warnings.count(name) for name in dict.fromkeys(warnings)}
            details = ", ".join(f"{count}x '{name}'" for name, count in counts.items())
            return f"FFmpeg reported a damaged stream ({details})"

        output_duration = VideoManagement._output_duration(stderr)
        if expected_duration is not None:
            if output_duration is None:
                return "FFmpeg did not report how long the MP4 is"
            if output_duration < expected_duration - _MAX_MISSING_SECONDS:
                return (
                    f"the MP4 is {output_duration:.0f}s long while "
                    f"{expected_duration:.0f}s were recorded"
                )
        return None

    @staticmethod
    def convert_flv_to_mp4(file, bitrate=None, ffmpeg_path=None):
        """Backward-compatible wrapper for temporary FLV recordings."""
        return VideoManagement.convert_to_mp4(file, bitrate, ffmpeg_path)
