import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils import mp4_dimensions  # noqa: E402
from utils.mp4_dimensions import fix_mp4_dimensions, sps_picture_size  # noqa: E402
from utils.video_management import VideoManagement  # noqa: E402

# SPS NAL units from TikTok streams and from libx264 in various modes.
SPS_640x1280 = "2764001fac131a482802869a83038320000003002000000641e2c4b240"
SPS_720x1280 = "2764001fac131a482d02869a83038320000003002000000641e2c4b240"
SPS_360x654 = "2764001eac131a485c14f96a6a0c0e0c800000030080000019078b12c9"
SPS_544x988 = "2764001fac131a482207dfb9a8303832000003000200000300641e2c4b24"
PPS = bytes.fromhex("28ee3cb0")


@pytest.mark.parametrize(
    ("sps", "size"),
    [
        (SPS_640x1280, (640, 1280)),
        (SPS_720x1280, (720, 1280)),
        (SPS_360x654, (360, 654)),
        (SPS_544x988, (544, 988)),
        # interlaced 1080
        ("67640028acd94078044fde0220000003002000000643e2c5b2c0", (1920, 1080)),
        # baseline
        ("6742c00ad907279e23011000000300100000030320f1226480", (100, 50)),
        # 4:4:4
        ("67f4000a919b28e4f1f17808800000030080000019078912cb", (98, 54)),
        # custom quantization matrices
        ("6764000aacd9424be2223011000003000100000300320f122596", (130, 66)),
        # monochrome
        ("6764000af36515f8f8fc05b2000003000200000300641e244b2c", (66, 34)),
        # 4:2:2
        ("677a000abcd9457e589c0440000003004000000c83c4896580", (72, 40)),
        # 10-bit
        ("676e000aa6cd9457e493011000000300100000030320f1225960", (74, 42)),
    ],
)
def test_sps_picture_size(sps, size):
    assert sps_picture_size(bytes.fromhex(sps)) == size


def test_unescape_removes_emulation_prevention_bytes():
    assert mp4_dimensions._unescape(b"\x00\x00\x03\x01\x00\x00\x03\x00\x03") == (
        b"\x00\x00\x01\x00\x00\x00\x03"
    )


def baseline_sps(width_in_mbs, height_in_mbs, crop=None):
    """A baseline-profile SPS; crop is (left, right, top, bottom) in crop units."""
    bits = "01000010" + "00000000" + "00011110"  # profile 66, flags, level 30

    def ue(value):
        code = bin(value + 1)[2:]
        return "0" * (len(code) - 1) + code

    bits += ue(0) + ue(0) + ue(2) + ue(1) + "0"  # id, frame_num, POC type 2, refs
    bits += ue(width_in_mbs - 1) + ue(height_in_mbs - 1) + "1" + "1"
    bits += ("1" + "".join(ue(value) for value in crop)) if crop else "0"
    bits += "0" + "1"  # no VUI, stop bit
    bits += "0" * (-len(bits) % 8)
    sps = bytes([0x67]) + int(bits, 2).to_bytes(len(bits) // 8, "big")
    assert b"\x00\x00" not in sps
    return sps.hex()


def test_baseline_sps_helper_matches_the_parser():
    assert sps_picture_size(bytes.fromhex(baseline_sps(4, 3, (1, 2, 0, 3)))) == (
        58,
        42,
    )


def box(box_type, *payload):
    body = b"".join(payload)
    return struct.pack(">I4s", 8 + len(body), box_type) + body


def avc_entry(sps_hex, width, height, sps_count=1, entry_type=b"avc1"):
    sps = bytes.fromhex(sps_hex)
    avcc = (
        bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE0 | sps_count])
        + (struct.pack(">H", len(sps)) + sps) * sps_count
        + b"\x01"
        + struct.pack(">H", len(PPS))
        + PPS
    )
    visual = (
        bytes(6)
        + struct.pack(">H", 1)
        + bytes(16)
        + struct.pack(">HH", width, height)
        + struct.pack(">II", 0x480000, 0x480000)
        + bytes(4)
        + struct.pack(">H", 1)
        + bytes(32)
        + struct.pack(">Hh", 0x18, -1)
    )
    return box(entry_type, visual, box(b"avcC", avcc))


def audio_entry():
    return box(b"mp4a", bytes(28), box(b"esds", bytes(20)))


def tkhd(width, height, version=0):
    """A tkhd box whose display size is width x height in 16.16 fixed point."""
    fields = bytes([version]) + bytes(75 if version == 0 else 87)
    return box(b"tkhd", fields + struct.pack(">II", width << 16, height << 16))


def track(*entries, header=b""):
    stsd = box(b"stsd", bytes(4), struct.pack(">I", len(entries)), *entries)
    return box(b"trak", header, box(b"mdia", box(b"minf", box(b"stbl", stsd))))


def mp4(*tracks, moov_first=False):
    moov = box(b"moov", box(b"mvhd", bytes(100)), *tracks)
    # A 64-bit mdat size.
    mdat = struct.pack(">I4sQ", 1, b"mdat", 16 + 32) + bytes(32)
    ftyp = box(b"ftyp", b"isom", bytes(4), b"isomavc1")
    return ftyp + (moov + mdat if moov_first else mdat + moov)


def entry_sizes(path):
    _, moov = mp4_dimensions._read_moov(path)
    return [
        struct.unpack(">HH", moov[start + 24 : start + 28])
        for track_start, track_end in mp4_dimensions._tracks(moov)
        for entry_type, start, _ in mp4_dimensions._sample_entries(
            moov, track_start, track_end
        )
        if entry_type != b"mp4a"
    ]


def display_sizes(path):
    _, moov = mp4_dimensions._read_moov(path)
    sizes = []
    for track_start, track_end in mp4_dimensions._tracks(moov):
        for content, end in mp4_dimensions._children(
            moov, track_start, track_end, (b"tkhd",)
        ):
            width, height = struct.unpack(">II", moov[end - 8 : end])
            sizes.append((width / 65536, height / 65536))
    return sizes


@pytest.mark.parametrize("moov_first", [False, True])
def test_fixes_entries_whose_size_disagrees_with_their_sps(tmp_path, moov_first):
    path = tmp_path / "out.mp4"
    original = mp4(
        track(
            avc_entry(SPS_640x1280, 640, 1280),
            avc_entry(SPS_720x1280, 640, 1280),
            avc_entry(SPS_360x654, 640, 1280),
        ),
        track(audio_entry()),
        moov_first=moov_first,
    )
    path.write_bytes(original)

    assert fix_mp4_dimensions(path) == 2

    assert entry_sizes(path) == [(640, 1280), (720, 1280), (360, 654)]
    fixed = path.read_bytes()
    assert len(fixed) == len(original)
    changed = [i for i, (a, b) in enumerate(zip(original, fixed)) if a != b]
    assert len(changed) <= 8
    assert fix_mp4_dimensions(path) == 0
    assert path.read_bytes() == fixed


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize(
    ("display", "scaled"),
    [((720, 1280), (640, 1280)), ((1080, 1280), (960, 1280))],
    ids=["square-pixels", "wide-pixels"],
)
def test_scales_the_display_size_with_the_last_entry(
    tmp_path, version, display, scaled
):
    path = tmp_path / "out.mp4"
    path.write_bytes(
        mp4(
            track(
                avc_entry(SPS_720x1280, 720, 1280),
                avc_entry(SPS_640x1280, 720, 1280),
                header=tkhd(*display, version),
            ),
            track(audio_entry(), header=tkhd(0, 0)),
        )
    )

    assert fix_mp4_dimensions(path) == 1

    assert display_sizes(path) == [scaled, (0, 0)]
    assert fix_mp4_dimensions(path) == 0
    assert display_sizes(path) == [scaled, (0, 0)]


def test_keeps_the_display_size_when_the_last_entry_is_correct(tmp_path):
    path = tmp_path / "out.mp4"
    path.write_bytes(
        mp4(
            track(
                avc_entry(SPS_640x1280, 720, 1280),
                avc_entry(SPS_720x1280, 720, 1280),
                header=tkhd(720, 1280),
            )
        )
    )

    assert fix_mp4_dimensions(path) == 1

    assert entry_sizes(path) == [(640, 1280), (720, 1280)]
    assert display_sizes(path) == [(720, 1280)]


DISPLAY_720x1280 = struct.pack(">II", 720 << 16, 1280 << 16)


@pytest.mark.parametrize(
    "header",
    [
        box(b"tkhd", bytes(75) + DISPLAY_720x1280),
        box(b"tkhd", bytes([1]) + bytes(75) + DISPLAY_720x1280),
        box(b"tkhd", bytes(88) + DISPLAY_720x1280),
        box(b"tkhd", bytes(87) + DISPLAY_720x1280),
        box(b"tkhd"),
    ],
    ids=[
        "short",
        "version-1-with-version-0-length",
        "version-0-with-version-1-length",
        "long",
        "empty",
    ],
)
def test_keeps_a_malformed_display_size(tmp_path, header):
    path = tmp_path / "out.mp4"
    path.write_bytes(mp4(track(avc_entry(SPS_640x1280, 720, 1280), header=header)))

    assert fix_mp4_dimensions(path) == 1

    _, moov = mp4_dimensions._read_moov(path)
    assert header in moov
    assert entry_sizes(path) == [(640, 1280)]


def test_keeps_a_display_size_the_scale_would_overflow(tmp_path):
    path = tmp_path / "out.mp4"
    path.write_bytes(
        mp4(track(avc_entry(SPS_720x1280, 1, 1280), header=tkhd(0xFFFF, 1280)))
    )

    assert fix_mp4_dimensions(path) == 1

    assert display_sizes(path) == [(0xFFFF, 1280)]
    assert entry_sizes(path) == [(720, 1280)]


def test_keeps_the_display_size_when_the_old_label_is_zero(tmp_path):
    path = tmp_path / "out.mp4"
    path.write_bytes(
        mp4(track(avc_entry(SPS_720x1280, 0, 1280), header=tkhd(720, 1280)))
    )

    assert fix_mp4_dimensions(path) == 1

    assert display_sizes(path) == [(720, 1280)]


def test_fixes_avc3_and_leaves_other_codecs_alone(tmp_path):
    path = tmp_path / "out.mp4"
    path.write_bytes(
        mp4(
            track(
                avc_entry(SPS_720x1280, 640, 1280, entry_type=b"avc3"),
                avc_entry(SPS_720x1280, 640, 1280, entry_type=b"hvc1"),
            )
        )
    )

    assert fix_mp4_dimensions(path) == 1

    assert entry_sizes(path) == [(720, 1280), (640, 1280)]


def test_leaves_a_correct_file_untouched(tmp_path):
    path = tmp_path / "out.mp4"
    original = mp4(track(avc_entry(SPS_720x1280, 720, 1280)), track(audio_entry()))
    path.write_bytes(original)

    assert fix_mp4_dimensions(path) == 0
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "entry",
    [
        avc_entry(SPS_720x1280, 640, 1280, sps_count=0),
        avc_entry(SPS_720x1280[:8], 640, 1280),
        box(b"avc1", bytes(70)),
        avc_entry(baseline_sps(4, 1, (0, 100, 0, 0)), 640, 1280),
        avc_entry(baseline_sps(4, 1, (0, 32, 0, 0)), 640, 1280),
        avc_entry(baseline_sps(5000, 1), 640, 1280),
    ],
    ids=[
        "no-sps",
        "truncated-sps",
        "truncated-entry",
        "crop-wider-than-picture",
        "crop-as-wide-as-picture",
        "wider-than-mp4-allows",
    ],
)
def test_skips_entries_without_a_readable_sps(tmp_path, entry):
    path = tmp_path / "out.mp4"
    original = mp4(track(entry, avc_entry(SPS_720x1280, 640, 1280)))
    path.write_bytes(original)

    assert fix_mp4_dimensions(path) == 1
    assert entry_sizes(path)[-1] == (720, 1280)


def test_ignores_an_entry_that_ends_before_its_size_field(tmp_path):
    path = tmp_path / "out.mp4"
    original = mp4(track(box(b"avc1", bytes(10))))
    path.write_bytes(original)

    assert fix_mp4_dimensions(path) == 0
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"mp4",
        box(b"ftyp", b"isom") + box(b"mdat", bytes(64)),
        bytes(64),
        struct.pack(">I4s", 1, b"moov") + bytes(4),
        struct.pack(">I4sQ", 1, b"moov", 1 << 62) + bytes(16),
        box(b"moov", struct.pack(">I4s", 1, b"trak") + bytes(4)),
    ],
    ids=[
        "empty",
        "short",
        "no-moov",
        "zero-size-box",
        "truncated-64-bit-header",
        "moov-larger-than-file",
        "truncated-64-bit-header-inside-moov",
    ],
)
def test_ignores_files_without_a_readable_movie_box(tmp_path, content):
    path = tmp_path / "out.mp4"
    path.write_bytes(content)

    assert fix_mp4_dimensions(path) == 0
    assert path.read_bytes() == content


def test_fixes_a_moov_with_a_64_bit_size(tmp_path):
    path = tmp_path / "out.mp4"
    content = box(b"mvhd", bytes(100)) + track(avc_entry(SPS_720x1280, 640, 1280))
    moov = struct.pack(">I4sQ", 1, b"moov", 16 + len(content)) + content
    path.write_bytes(box(b"ftyp", b"isom") + moov)

    assert fix_mp4_dimensions(path) == 1
    assert entry_sizes(path) == [(720, 1280)]


def test_conversion_reports_a_failed_size_fix(monkeypatch, tmp_path, caplog):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(b"flv")

    class FakeConversionGraph:
        def output(self, output_file, **kwargs):
            Path(output_file).write_bytes(b"mp4")
            return self

        def run(self, **kwargs):
            return b"", b""

    def failing_fix(path):
        raise PermissionError("locked")

    monkeypatch.setattr(
        "utils.video_management.ffmpeg.input", lambda file: FakeConversionGraph()
    )
    monkeypatch.setattr("utils.video_management.fix_mp4_dimensions", failing_fix)

    result = VideoManagement.convert_to_mp4(str(source))

    assert result == str(tmp_path / "TK_creator_2026.08.12_12-00-00.mp4")
    assert "Cannot correct the picture sizes" in caplog.text
    assert not source.exists()


def _flv_tags(data):
    """Splits an FLV into (type, timestamp, header and body) tuples."""
    tags, pos = [], 13
    while pos + 11 <= len(data):
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        timestamp = int.from_bytes(data[pos + 4 : pos + 7], "big")
        tags.append((data[pos] & 0x1F, timestamp, data[pos : pos + 11 + size]))
        pos += 15 + size
    return tags


def _retime(tag, timestamp):
    return tag[:4] + timestamp.to_bytes(3, "big") + b"\x00" + tag[8:]


def _encode(size, seconds):
    return subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size={size}:rate=25",
            "-t",
            str(seconds),
            # No sample aspect ratio in the SPS, as in TikTok streams.
            "-vf",
            "setsar=0",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-g",
            "25",
            "-f",
            "flv",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
    ).stdout


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed")
def test_converted_resolution_change_labels_each_entry_with_its_size(
    monkeypatch, tmp_path
):
    # The first encode outlasts FFmpeg's probing, so its size labels every entry.
    first, second = _encode("96x64", 10), _encode("64x48", 1)
    tags = _flv_tags(first)
    end = max(timestamp for _, timestamp, _ in tags) + 40
    # The new encode continues the timeline with its own sequence header.
    tags += [
        (kind, timestamp + end, _retime(tag, timestamp + end))
        for kind, timestamp, tag in _flv_tags(second)
        if kind == 9
    ]
    recording = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    recording.write_bytes(
        first[:13] + b"".join(tag + struct.pack(">I", len(tag)) for _, _, tag in tags)
    )
    labelled_by_ffmpeg = []

    def spy(path):
        labelled_by_ffmpeg.extend(entry_sizes(path))
        return fix_mp4_dimensions(path)

    monkeypatch.setattr("utils.video_management.fix_mp4_dimensions", spy)

    output = VideoManagement.convert_to_mp4(str(recording))

    if len(labelled_by_ffmpeg) == 1:
        pytest.skip("this FFmpeg writes one sample entry per stream")
    if labelled_by_ffmpeg == [(96, 64), (64, 48)]:
        pytest.skip("this FFmpeg labels each entry with its own size")
    assert labelled_by_ffmpeg == [(96, 64), (96, 64)]
    assert entry_sizes(output) == [(96, 64), (64, 48)]
    # FFmpeg players show square pixels.
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=sample_aspect_ratio",
            "-of",
            "csv=p=0",
            output,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert probe.stdout.strip() == "N/A"
