import io
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils import mp4_dimensions  # noqa: E402
from utils.mp4_dimensions import (  # noqa: E402
    FlvVideoConfigs,
    add_sample_entries,
    enhanced_hevc_tag,
    fix_mp4_dimensions,
    hevc_sps_picture_size,
    sps_picture_size,
)
from utils.video_management import VideoManagement, _PipeWriter  # noqa: E402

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


def flv_tag(kind, body):
    head = bytes([kind]) + len(body).to_bytes(3, "big") + bytes(7)
    return head + body + (11 + len(body)).to_bytes(4, "big")


def flv_config(record):
    return flv_tag(9, b"\x17\x00\x00\x00\x00" + record)


def flv_frame(size, keyframe=False):
    return flv_tag(9, bytes([0x17 if keyframe else 0x27, 1, 0, 0, 0]) + bytes(size))


FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00"


def avcc_record(sps_hex):
    return avc_entry(sps_hex, 0, 0)[8 + 78 + 8 :]


def sampled_mp4(sizes, chunks, *entries, uniform=0):
    """An MP4 whose video track has these sample sizes and (samples per chunk)."""
    ftyp = box(b"ftyp", b"isom", bytes(4), b"isomavc1")
    mdat = box(b"mdat", bytes(sum(sizes)))
    offsets, offset, sample = [], len(ftyp) + 8, 0
    for samples in chunks:
        offsets.append(offset)
        offset += sum(sizes[sample : sample + samples])
        sample += samples
    stbl = box(
        b"stbl",
        box(b"stsd", bytes(4), struct.pack(">I", len(entries)), *entries),
        box(b"stts", bytes(8)),
        box(b"stsz", struct.pack(f">III{len(sizes)}I", 0, uniform, len(sizes), *sizes)),
        box(
            b"stsc",
            struct.pack(">II", 0, len(chunks)),
            *(struct.pack(">III", n + 1, c, 1) for n, c in enumerate(chunks)),
        ),
        box(b"stco", struct.pack(f">II{len(offsets)}I", 0, len(offsets), *offsets)),
    )
    video = box(b"trak", tkhd(640, 1280), box(b"mdia", box(b"minf", stbl)))
    moov = box(b"moov", box(b"mvhd", bytes(100)), video, track(audio_entry()))
    return ftyp + mdat + moov


def chunk_table(path):
    """(file offset, samples, entry number) of each chunk of the video track."""
    _, moov = mp4_dimensions._read_moov(path)
    video = next(iter(mp4_dimensions._tracks(moov)))
    _, stsc, _, _, chunks = mp4_dimensions._sample_tables(moov, video)
    (rows,) = struct.unpack(">I", moov[stsc + 4 : stsc + 8])
    table = [struct.unpack_from(">III", moov, stsc + 8 + 12 * r) for r in range(rows)]
    numbers = []
    for row, (first, _, number) in enumerate(table):
        last = table[row + 1][0] - 1 if row + 1 < rows else len(chunks)
        numbers += [number] * (last - first + 1)
    return [(offset, samples, n) for (offset, samples), n in zip(chunks, numbers)]


def two_configs(sizes, change_at):
    configs = FlvVideoConfigs()
    tags = [flv_config(avcc_record(SPS_640x1280))]
    for number, size in enumerate(sizes):
        if number == change_at:
            tags.append(flv_config(avcc_record(SPS_720x1280)))
        tags.append(flv_frame(size))
    for tag in tags:
        configs.add(tag[:11], tag[11:-4])
    return configs


def test_flv_video_configs_records_where_each_config_starts():
    first, second = avcc_record(SPS_640x1280), avcc_record(SPS_720x1280)
    configs = FlvVideoConfigs()
    for tag in (
        FLV_HEADER,
        flv_tag(18, b"\x02\x00\x0aonMetaData"),
        flv_config(first),
        flv_tag(8, b"\xaf\x01" + bytes(7)),
        flv_frame(10, keyframe=True),
        flv_frame(20),
        flv_config(first),  # repeated
        flv_frame(0),  # empty frames make no sample
        flv_frame(30),
        flv_config(second),
        flv_config(first),  # replaced before any frame used it
        flv_config(second),
        flv_frame(40, keyframe=True),
        flv_tag(9, b"\x17\x02\x00\x00\x00"),  # end of sequence
    ):
        configs.add(tag[:11], tag[11:-4])

    assert configs.records == [first, second]
    assert list(configs.sizes) == [10, 20, 30, 40]
    assert configs.changes == [(0, 0), (3, 1)]


def test_keyframes_get_the_parameter_sets_of_their_config():
    sps = bytes.fromhex(SPS_720x1280)
    sets = struct.pack(">I", len(sps)) + sps + struct.pack(">I", len(PPS)) + PPS
    configs = FlvVideoConfigs()
    keyframe, frame = flv_frame(10, keyframe=True), flv_frame(10)
    # Nothing to add before the stream's first configuration.
    assert configs.with_parameter_sets(keyframe) == keyframe
    for record in (avcc_record(SPS_640x1280), avcc_record(SPS_720x1280)):
        config = flv_config(record)
        configs.add(config[:11], config[11:-4])
        assert configs.with_parameter_sets(config) == config

    assert configs.with_parameter_sets(frame) == frame
    assert configs.with_parameter_sets(keyframe) == flv_tag(
        9, b"\x17\x01\x00\x00\x00" + sets + bytes(10)
    )


def test_keyframe_of_an_unreadable_config_is_left_as_it_is():
    configs = FlvVideoConfigs()
    config = flv_config(avcc_record(SPS_640x1280)[:20])
    configs.add(config[:11], config[11:-4])
    keyframe = flv_frame(10, keyframe=True)

    assert configs.with_parameter_sets(keyframe) == keyframe


def test_pipe_writer_puts_parameter_sets_in_band_and_counts_them():
    pipe = io.BytesIO()
    configs = FlvVideoConfigs()
    writer = _PipeWriter(pipe, configs, in_band=True)
    tags = [
        FLV_HEADER,
        flv_config(avcc_record(SPS_640x1280)),
        flv_frame(10, keyframe=True),
        flv_frame(20),
    ]
    for tag in tags:
        writer.write(tag)

    sps = bytes.fromhex(SPS_640x1280)
    added = 4 + len(sps) + 4 + len(PPS)
    assert len(pipe.getvalue()) == sum(map(len, tags)) + added
    # The sizes are those of the samples FFmpeg will write.
    assert list(configs.sizes) == [10 + added, 20]


def hvcc_record(*units):
    """An hvcC record that holds each (NAL type, NAL unit) in an array of its own."""
    arrays = b"".join(
        bytes([0x80 | kind]) + struct.pack(">HH", 1, len(unit)) + unit
        for kind, unit in units
    )
    return b"\x01" + bytes(20) + b"\x03" + bytes([len(units)]) + arrays


@pytest.mark.parametrize(
    ("sps", "size"),
    [
        # From libx265; 544x988 is cropped from a coded height of 992.
        (
            "42010101600000030090000003000003005da005a20050165959a4932bc05a02"
            "0000030002000003003210",
            (720, 1280),
        ),
        (
            "42010101600000030090000003000003005aa0044200f87de5959a4932bc05a0"
            "2000000300200000030321",
            (544, 988),
        ),
        # 4:2:2, whose height is cropped in single rows.
        (
            "4201010408000003009d0800000300003fb005020169365959a4932bc05a0200"
            "00030002000003003210",
            (640, 360),
        ),
        # 4:4:4.
        (
            "4201010408000003009e0800000300001e90069024e79f2cacd24995e02d0100"
            "00030001000003001908",
            (98, 66),
        ),
        # Three temporal sub-layers.
        (
            "42010401600000030090000003000003003f0000a005020169659594aca56592"
            "4caf016808000003000800000300c840",
            (640, 360),
        ),
    ],
)
def test_hevc_sps_picture_size(sps, size):
    assert hevc_sps_picture_size(bytes.fromhex(sps)) == size


@pytest.mark.parametrize(
    "record",
    [
        b"",
        hvcc_record((32, b"vps")),  # no SPS
        hvcc_record((33, b"\x42\x01\x01")),  # an SPS too short to read
        hvcc_record((32, b"vps"), (33, b"sps!"))[:-2],  # cut off
    ],
)
def test_hevc_entry_with_an_unreadable_config_is_left_as_it_is(tmp_path, record):
    path = tmp_path / "a.mp4"
    visual = bytes(24) + struct.pack(">HH", 640, 360) + bytes(50)
    content = mp4(track(box(b"hvc1", visual, box(b"hvcC", record))))
    path.write_bytes(content)

    assert fix_mp4_dimensions(path) == 0
    assert path.read_bytes() == content


def test_hevc_keyframes_get_the_parameter_sets_of_their_config():
    configs = FlvVideoConfigs()
    record = hvcc_record((32, b"vps"), (33, b"sps!"), (34, b"pp"))
    config = flv_tag(9, b"\x1c\x00\x00\x00\x00" + record)
    configs.add(config[:11], config[11:-4])
    keyframe = flv_tag(9, b"\x1c\x01\x00\x00\x07frame")

    assert configs.with_parameter_sets(keyframe) == flv_tag(
        9,
        b"\x1c\x01\x00\x00\x07"
        b"\x00\x00\x00\x03vps\x00\x00\x00\x04sps!\x00\x00\x00\x02ppframe",
    )
    # An H.264 keyframe has no use for H.265 parameter sets.
    other = flv_frame(10, keyframe=True)
    assert configs.with_parameter_sets(other) == other


def test_hvcc_records_match_when_only_their_array_flags_differ():
    record = hvcc_record((32, b"vps"), (33, b"sps!"), (34, b"pp"))
    rewritten = bytearray(record)
    rewritten[23] &= 0x7F  # array_completeness of the first array
    other = hvcc_record((32, b"vps"), (33, b"sps?"), (34, b"pp"))

    assert mp4_dimensions._same_config(bytes(rewritten), record, 12)
    assert not mp4_dimensions._same_config(other, record, 12)
    assert not mp4_dimensions._same_config(b"", record, 12)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"\x1c\x00\x00\x00\x00hvcC", b"\x90hvc1hvcC"),
        (b"\x1c\x01\x00\x00\x07frame", b"\x91hvc1\x00\x00\x07frame"),
        (b"\x2c\x01\x00\x00\x00frame", b"\xa1hvc1\x00\x00\x00frame"),
        (b"\x1c\x02\x00\x00\x00", b"\x92hvc1"),
        (b"\x17\x01\x00\x00\x00frame", b"\x17\x01\x00\x00\x00frame"),
        (b"\x91hvc1\x00\x00\x00frame", b"\x91hvc1\x00\x00\x00frame"),
    ],
)
def test_hevc_tags_are_rewritten_for_ffmpeg_before_8(body, expected):
    assert enhanced_hevc_tag(flv_tag(9, body)) == flv_tag(9, expected)


def test_only_video_tags_are_rewritten():
    for data in (FLV_HEADER, flv_tag(8, b"\x1c\x01\x00\x00\x00audio")):
        assert enhanced_hevc_tag(data) == data


def test_adds_the_sample_entry_ffmpeg_left_out(tmp_path):
    sizes = [10, 20, 30, 40, 50]
    path = tmp_path / "video.mp4"
    original = sampled_mp4(sizes, [3, 2], avc_entry(SPS_640x1280, 640, 1280))
    path.write_bytes(original)
    start = chunk_table(path)[0][0]

    # The first two frames skipped, as FFmpeg does with frames before a keyframe.
    configs = two_configs([7, 9, *sizes], change_at=4)
    assert add_sample_entries(path, configs) is True

    # The chunk that holds the change is split there.
    assert chunk_table(path) == [(start, 2, 1), (start + 30, 1, 2), (start + 60, 2, 2)]
    _, moov = mp4_dimensions._read_moov(path)
    video = next(iter(mp4_dimensions._tracks(moov)))
    records = [
        moov[entry + 78 + 8 : end]
        for _, entry, end in mp4_dimensions._sample_entries(moov, *video)
    ]
    assert records == [avcc_record(SPS_640x1280), avcc_record(SPS_720x1280)]
    # The media and every other box are as they were; the old moov is free space.
    data = path.read_bytes()
    old_moov = original.index(b"moov") - 4
    assert data[:old_moov] == original[:old_moov]
    assert data[old_moov + 4 : old_moov + 8] == b"free"
    assert data[old_moov + 8 : len(original)] == original[old_moov + 8 :]
    assert struct.unpack(">I", data[len(original) :][:4])[0] == len(data) - len(
        original
    )

    assert fix_mp4_dimensions(path) == 1
    assert entry_sizes(path) == [(640, 1280), (720, 1280)]
    assert display_sizes(path)[0] == (720, 1280)


def test_points_frames_back_at_an_entry_when_a_config_returns(tmp_path):
    path = tmp_path / "video.mp4"
    path.write_bytes(sampled_mp4([10, 20, 30], [3], avc_entry(SPS_640x1280, 640, 1280)))
    configs = two_configs([10, 20, 30], change_at=1)
    back = flv_config(avcc_record(SPS_640x1280))
    configs.sizes.pop()
    configs.add(back[:11], back[11:-4])
    last = flv_frame(30)
    configs.add(last[:11], last[11:-4])

    assert add_sample_entries(path, configs) is True

    assert [number for _, _, number in chunk_table(path)] == [1, 2, 1]
    assert len(entry_sizes(path)) == 2


@pytest.mark.parametrize(
    ("mp4_sizes", "kwargs"),
    [
        ([10, 20, 31], {}),  # not the frames of the recording
        ([10, 20, 30, 40], {}),  # more samples than the recording has frames
        ([10, 20, 30], {"uniform": 10}),
    ],
)
def test_leaves_a_file_whose_samples_it_cannot_match(tmp_path, mp4_sizes, kwargs):
    path = tmp_path / "video.mp4"
    entry = avc_entry(SPS_640x1280, 640, 1280)
    original = sampled_mp4(mp4_sizes, [len(mp4_sizes)], entry, **kwargs)
    path.write_bytes(original)

    assert add_sample_entries(path, two_configs([10, 20, 30], change_at=1)) is False
    assert path.read_bytes() == original


def test_leaves_a_file_whose_entry_is_not_the_first_config(tmp_path):
    path = tmp_path / "video.mp4"
    original = sampled_mp4([10, 20], [2], avc_entry(SPS_544x988, 544, 988))
    path.write_bytes(original)

    assert add_sample_entries(path, two_configs([10, 20], change_at=1)) is False
    assert path.read_bytes() == original


def test_leaves_a_file_that_ends_with_an_open_ended_box(tmp_path):
    path = tmp_path / "video.mp4"
    mp4_bytes = sampled_mp4([10, 20], [2], avc_entry(SPS_640x1280, 640, 1280))
    original = mp4_bytes + struct.pack(">I4s", 0, b"free") + bytes(8)
    path.write_bytes(original)

    assert add_sample_entries(path, two_configs([10, 20], change_at=1)) is False
    assert path.read_bytes() == original


def test_leaves_files_that_need_no_entry(tmp_path):
    path = tmp_path / "video.mp4"
    entries = avc_entry(SPS_640x1280, 640, 1280), avc_entry(SPS_720x1280, 640, 1280)
    for content, configs in [
        # FFmpeg wrote both entries itself.
        (sampled_mp4([10, 20], [2], *entries), two_configs([10, 20], change_at=1)),
        # The change is in frames FFmpeg dropped.
        (sampled_mp4([20], [1], entries[1]), two_configs([10, 20], change_at=1)),
        (sampled_mp4([10], [1], entries[0]), two_configs([10], change_at=5)),
    ]:
        path.write_bytes(content)

        assert add_sample_entries(path, configs) is True
        assert path.read_bytes() == content


def test_conversion_keeps_the_recording_when_an_entry_is_missing(
    monkeypatch, tmp_path, caplog
):
    source = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    source.write_bytes(b"flv")

    class FakeConversionGraph:
        def output(self, output_file, **kwargs):
            Path(output_file).write_bytes(b"mp4")
            return self

        def run(self, **kwargs):
            return b"", b""

    monkeypatch.setattr(
        "utils.video_management.ffmpeg.input", lambda file: FakeConversionGraph()
    )
    monkeypatch.setattr(
        "utils.video_management.add_sample_entries", lambda path, configs: False
    )

    VideoManagement.convert_to_mp4(str(source))

    assert source.exists()
    assert "holds only the first format" in caplog.text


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
    # The second encode's one keyframe carries its SPS for players that read only
    # the first sample entry.
    second_config = next(tag for kind, _, tag in _flv_tags(second) if kind == 9)[16:]
    sps_size = struct.unpack(">H", second_config[6:8])[0]
    sps = second_config[8 : 8 + sps_size]
    assert Path(output).read_bytes().count(struct.pack(">I", sps_size) + sps) == 1
    # FFmpeg before 8.0 loses the second configuration; its frames decode again.
    decode = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", output, "-map", "0:v", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    assert decode.stderr == ""


def _tiktok_hevc_tags(size, seconds):
    """An H.265 encode as TikTok sends it: FLV video tags with codec id 12."""
    annexb = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=25"]
        + ["-t", str(seconds), "-pix_fmt", "yuv420p", "-c:v", "libx265"]
        + ["-x265-params", "keyint=25:min-keyint=25:bframes=0:log-level=error"]
        + ["-f", "hevc", "pipe:1"],
        check=True,
        capture_output=True,
    ).stdout
    units = [
        unit.rstrip(b"\0") for unit in annexb.split(b"\0\0\1") if unit.strip(b"\0")
    ]
    sets = {u[0] >> 1 & 63: u for u in units if u[0] >> 1 & 63 in (32, 33, 34)}
    record = bytearray(hvcc_record(*sorted(sets.items())))
    record[1:13] = sets[33][3:15].replace(b"\0\0\3", b"\0\0")[:12].ljust(12, b"\0")
    tags = [(0, b"\x1c\x00\x00\x00\x00" + bytes(record))]
    frames = [u for u in units if u[0] >> 1 & 63 < 32]
    for number, unit in enumerate(frames):
        kind = b"\x1c" if unit[0] >> 1 & 63 >= 16 else b"\x2c"
        body = kind + b"\x01\x00\x00\x00" + struct.pack(">I", len(unit)) + unit
        tags.append((number * 40, body))
    return tags


def _hevc_recording(path, *encodes):
    data, start = FLV_HEADER, 0
    for tags in encodes:
        for timestamp, body in tags:
            tag = flv_tag(9, body)
            data += tag[:4] + (start + timestamp).to_bytes(3, "big") + tag[7:]
        start += tags[-1][0] + 40
    path.write_bytes(data)


def _ffmpeg_reads_enhanced_flv():
    if shutil.which("ffmpeg") is None:
        return False
    version = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True)
    encoders = subprocess.run(
        ["ffmpeg", "-v", "error", "-encoders"], capture_output=True, text=True
    )
    number = version.stdout.split()[2].lstrip("n").split("-")[0].split(".")[:2]
    old = all(part.isdigit() for part in number) and [int(n) for n in number] < [6, 1]
    return "libx265" in encoders.stdout and not old


@pytest.mark.skipif(
    not _ffmpeg_reads_enhanced_flv(), reason="needs FFmpeg 6.1 or newer with libx265"
)
@pytest.mark.parametrize("sizes", [["96x64"], ["96x64", "128x96", "96x64"]])
def test_converts_the_hevc_tiktok_sends(tmp_path, sizes):
    recording = tmp_path / "TK_creator_2026.08.12_12-00-00_flv.mp4"
    encodes = [_tiktok_hevc_tags(size, 2) for size in sizes]
    _hevc_recording(recording, *encodes)

    output = VideoManagement.convert_to_mp4(str(recording))

    assert not recording.exists()
    decode = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", output, "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    assert decode.returncode == 0 and decode.stderr == ""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_entries"]
        + ["stream=codec_tag_string,nb_read_frames", "-of", "csv=p=0", output],
        capture_output=True,
        text=True,
    )
    assert probe.stdout.strip() == f"hvc1,{50 * len(sizes)}"
    assert entry_sizes(output) == [
        tuple(map(int, size.split("x"))) for size in dict.fromkeys(sizes)
    ]
