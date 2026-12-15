"""Gives each video configuration of an MP4 its sample entry and picture size."""

# A live stream can change resolution mid-stream, which gives its MP4 one sample
# entry per codec configuration. FFmpeg labels every entry with a single size, and
# Apple's decoder stops at an H.264 entry whose label disagrees with its SPS, and
# crops or pads the picture of an H.265 one. FFmpeg's
# demuxer derives the aspect ratio from the track's display size and its last
# entry's size, so the display size is scaled along with that entry. Apple players
# then report that size as the track's natural size, and still play every frame in
# a box sized to the first entry.

# FFmpeg before 8.0 writes a single sample entry and drops the configurations that
# follow the first, so the frames after a change decode as garbage in every player.
# The frames themselves are copied whole. The FLV still holds the configurations, so
# the entries are added from it: the track's chunks are split where the
# configuration changes and each chunk is pointed at its entry.
#
# Browsers and several other players read only a track's first sample entry, but
# follow an SPS and PPS that arrive inside the frames. So when a recording changes
# configuration, each keyframe is also given the SPS and PPS of its configuration.

import os
import struct
from array import array

# The box that holds the codec configuration of each kind of sample entry.
_CONFIG_BOXES = {b"avc1": b"avcC", b"avc3": b"avcC", b"hvc1": b"hvcC", b"hev1": b"hvcC"}
_HEVC_SPS = 33  # NAL unit type
_CONTAINERS = (b"moov", b"trak", b"mdia", b"minf", b"stbl")
_FLV_TAG_HEADER_SIZE = 11
_FLV_VIDEO = 9
_FLV_AVC = 7
FLV_HEVC = 12  # TikTok's H.265; FFmpeg reads this codec id since 8.0
# Bytes of an FLV video tag's body before the H.264 or H.265 payload.
_FLV_PREFIX = 5
# Profiles whose SPS carries chroma format, bit depths and scaling matrices.
_HIGH_PROFILES = {44, 83, 86, 100, 110, 118, 122, 128, 134, 135, 138, 139, 244}
_BOX_HEADER = 8
# Offset of the width field inside a visual sample entry, past its box header.
_ENTRY_SIZE_OFFSET = 24
# Offset of the first child box inside a visual sample entry, past its box header.
_ENTRY_CHILDREN_OFFSET = 78
# tkhd content lengths; both end with the 16.16 fixed-point width and height.
_TKHD_V0_SIZE = 84
_TKHD_V1_SIZE = 96
_MAX_DIMENSION = 0xFFFF
_MAX_FIXED_POINT = 0xFFFFFFFF


def fix_mp4_dimensions(path):
    """Rewrites the size of every video sample entry that disagrees with its SPS."""
    # Also scales the track's display size with its last entry. Returns the number
    # of entries changed.
    moov_offset, moov = _read_moov(path)
    if moov is None:
        return 0
    writes = []
    entries_fixed = 0
    for track_start, track_end in _tracks(moov):
        last_change = None  # (old size, new size) of the track's last entry
        for entry_type, start, end in _sample_entries(moov, track_start, track_end):
            last_change = None
            if end - start < _ENTRY_CHILDREN_OFFSET:
                continue
            config_type = _CONFIG_BOXES.get(entry_type)
            if config_type is None:
                continue
            field = start + _ENTRY_SIZE_OFFSET
            old = struct.unpack(">HH", moov[field : field + 4])
            new = _entry_size(moov, start, end, config_type)
            if new and new != old:
                writes.append((field, struct.pack(">HH", *new)))
                entries_fixed += 1
                last_change = old, new
        if last_change:
            writes.extend(
                _scaled_display_size(moov, track_start, track_end, *last_change)
            )
    if writes:
        with open(path, "r+b") as file:
            for offset, data in writes:
                file.seek(moov_offset + offset)
                file.write(data)
    return entries_fixed


class FlvVideoConfigs:
    """Which H.264 or H.265 configuration each video frame of an FLV stream uses."""

    def __init__(self):
        """Starts with no frames and no configurations."""
        self.records = []  # distinct avcC or hvcC records, by first appearance
        self.codecs = []  # FLV codec id of each record
        self.sizes = array("I")  # payload size of each frame
        self.changes = []  # (frame number, record number) where a record starts

    def add(self, head, body):
        """Takes a tag's header and its body, which only a setup tag needs whole."""
        if head[0] & 0x1F != _FLV_VIDEO or len(body) < _FLV_PREFIX:
            return
        codec = body[0] & 0x0F
        if body[0] & 0x80 or codec not in (_FLV_AVC, FLV_HEVC):
            return
        if body[1] == 0:
            record = bytes(body[_FLV_PREFIX:])
            if record not in self.records:
                self.records.append(record)
                self.codecs.append(codec)
            number = self.records.index(record)
            if self.changes and self.changes[-1][0] == len(self.sizes):
                self.changes.pop()
            if not self.changes or self.changes[-1][1] != number:
                self.changes.append((len(self.sizes), number))
        elif body[1] == 1:
            size = int.from_bytes(head[1:4], "big") - _FLV_PREFIX
            if size:
                self.sizes.append(size)

    def with_parameter_sets(self, tag):
        """A keyframe's tag with its parameter sets before its NAL units."""
        # Any other tag is returned as it is.
        if not self.changes or tag[0] & 0x1F != _FLV_VIDEO:
            return tag
        number = self.changes[-1][1]
        codec = self.codecs[number]
        if tag[_FLV_TAG_HEADER_SIZE : _FLV_TAG_HEADER_SIZE + 2] != bytes(
            [0x10 | codec, 1]
        ):
            return tag
        payload = _FLV_TAG_HEADER_SIZE + _FLV_PREFIX
        return _with_body(
            tag,
            tag[_FLV_TAG_HEADER_SIZE:payload]
            + _parameter_sets(self.records[number], codec)
            + tag[payload:-4],
        )

    def of_samples(self, sizes):
        """The record number of each sample, given the samples' sizes, or None."""
        # FFmpeg copies each frame into one sample and may drop the first frames.
        count = len(sizes)
        for skipped in range(len(self.sizes) - count + 1):
            if self.sizes[skipped : skipped + count] == sizes:
                break
        else:
            return None
        records = []
        changes = [*self.changes, (len(self.sizes), None)]
        for (start, number), (end, _) in zip(changes, changes[1:]):
            start, end = max(start, skipped), min(end, skipped + count)
            records.extend([number] * (end - start))
        return records if len(records) == count else None


def _with_body(tag, body):
    """An FLV tag with another body."""
    size = len(body)
    return (
        tag[:1]
        + size.to_bytes(3, "big")
        + tag[4:_FLV_TAG_HEADER_SIZE]
        + body
        + (_FLV_TAG_HEADER_SIZE + size).to_bytes(4, "big")
    )


def enhanced_hevc_tag(tag):
    """An H.265 tag of codec id 12 as the enhanced FLV that FFmpeg reads since 6.1."""
    # Any other tag is returned as it is.
    if tag[0] & 0x1F != _FLV_VIDEO or len(tag) < _FLV_TAG_HEADER_SIZE + _FLV_PREFIX + 4:
        return tag
    if tag[_FLV_TAG_HEADER_SIZE] & 0x8F != FLV_HEVC:
        return tag
    body = tag[_FLV_TAG_HEADER_SIZE:-4]
    packet_type = body[1]
    # Only a frame keeps its composition time.
    payload = body[2 if packet_type == 1 else _FLV_PREFIX :]
    return _with_body(
        tag, bytes([0x80 | body[0] & 0x70 | packet_type]) + b"hvc1" + payload
    )


def _same_config(record, other, codec):
    """Whether two records describe the same video."""
    # FFmpeg 7.1 rewrites the array flags of an hvcC record.
    sets = _parameter_sets(record, codec)
    return record == other or bool(sets) and sets == _parameter_sets(other, codec)


def _parameter_sets(record, codec):
    """The parameter sets of an avcC or hvcC record as NAL units behind their length."""
    # Empty when the record cannot be read.
    try:
        if codec == FLV_HEVC:
            length_size = (record[21] & 3) + 1
            pos = 23
            # A NAL type, then a 16-bit count.
            groups = [(1, ">H", 0xFFFF)] * record[22]
        else:
            length_size = (record[4] & 3) + 1
            pos = 5
            # The SPS count, then the PPS count.
            groups = [(0, ">B", 0x1F), (0, ">B", 0xFF)]
        units = []
        for skip, count_format, mask in groups:
            (count,) = struct.unpack_from(count_format, record, pos + skip)
            count &= mask
            pos += skip + struct.calcsize(count_format)
            for _ in range(count):
                size = struct.unpack(">H", record[pos : pos + 2])[0]
                unit = record[pos + 2 : pos + 2 + size]
                if len(unit) < size:
                    return b""
                units.append(size.to_bytes(length_size, "big") + unit)
                pos += 2 + size
    except (IndexError, struct.error, OverflowError):
        return b""
    return b"".join(units)


def add_sample_entries(path, configs):
    """Adds the sample entries an MP4 lacks for the configurations of its FLV."""
    # Returns False when frames of the MP4 are left without their configuration.
    if len(configs.changes) < 2:
        return True
    moov_offset, moov = _read_moov(path)
    edits = None if moov is None else _entry_edits(moov, configs)
    if not edits:
        return edits is not None
    if not _ends_with_a_closed_box(path):
        return False
    _, content, _ = next(_boxes(moov, 0, len(moov)))
    new_moov = _box(b"moov", _rebuilt(moov, content, len(moov), edits))
    with open(path, "r+b") as file:
        # The new moov goes after the last box and the old one is then retyped as
        # free space, so the file is whole at every step.
        end = file.seek(0, os.SEEK_END)
        try:
            file.write(new_moov)
            file.flush()
            os.fsync(file.fileno())
        except OSError:
            file.truncate(end)
            raise
        file.seek(moov_offset + 4)
        file.write(b"free")
    return True


def _entry_edits(moov, configs):
    """The boxes to replace, by offset: {} when none is needed, None when it failed."""
    tracks = [
        (track, entries)
        for track in _tracks(moov)
        if (entries := list(_sample_entries(moov, *track)))
        and entries[0][0] in _CONFIG_BOXES
    ]
    if len(tracks) != 1:
        return None
    track, entries = tracks[0]
    if len(entries) > 1:
        return {}
    tables = _sample_tables(moov, track)
    if tables is None:
        return None
    stsd, stsc, offsets_box, sizes, chunks = tables
    records = configs.of_samples(sizes)
    if records is None:
        return None
    used = list(dict.fromkeys(records))
    if len(used) < 2:
        return {}
    kind, entry, entry_end = entries[0]
    children = entry + _ENTRY_CHILDREN_OFFSET
    config_type = _CONFIG_BOXES[kind]
    config = next(_children(moov, children, entry_end, (config_type,)), None)
    if (
        config is None
        or not _has_plain_header(moov, *config)
        or len({configs.codecs[number] for number in used}) > 1
        or not _same_config(
            moov[config[0] : config[1]],
            configs.records[used[0]],
            configs.codecs[used[0]],
        )
    ):
        return None

    new_entries = [
        _box(
            kind,
            moov[entry:children]
            + _rebuilt(
                moov,
                children,
                entry_end,
                {config[0] - _BOX_HEADER: _box(config_type, configs.records[number])},
            ),
        )
        for number in used
    ]
    # A chunk has one sample entry, so it is split where the record changes.
    new_chunks = []  # (file offset, samples, entry number)
    sample = 0
    for offset, samples in chunks:
        while samples:
            run = 1
            while run < samples and records[sample + run] == records[sample]:
                run += 1
            new_chunks.append((offset, run, used.index(records[sample]) + 1))
            offset += sum(sizes[sample : sample + run])
            sample += run
            samples -= run
    wide = moov[offsets_box - 4 : offsets_box] == b"co64"
    if not wide and max(offset for offset, _, _ in new_chunks) > 0xFFFFFFFF:
        return None
    runs = []  # stsc rows: first chunk, samples per chunk, entry number
    for number, (_, samples, entry_number) in enumerate(new_chunks, 1):
        if not runs or runs[-1][1:] != (samples, entry_number):
            runs.append((number, samples, entry_number))
    return {
        stsd - _BOX_HEADER: _box(
            b"stsd", struct.pack(">II", 0, len(new_entries)), *new_entries
        ),
        stsc - _BOX_HEADER: _box(
            b"stsc",
            struct.pack(">II", 0, len(runs)),
            *(struct.pack(">III", *run) for run in runs),
        ),
        offsets_box - _BOX_HEADER: _box(
            b"co64" if wide else b"stco",
            struct.pack(">II", 0, len(new_chunks)),
            struct.pack(
                f">{len(new_chunks)}{'Q' if wide else 'I'}",
                *(offset for offset, _, _ in new_chunks),
            ),
        ),
    }


def _sample_tables(moov, track):
    """A track's stsd, stsc and chunk offset boxes, sample sizes and chunks, or None."""
    # The boxes are given by their content offset, the chunks as (offset, samples).
    stbl = next(_children(moov, *track, (b"mdia", b"minf", b"stbl")), None)
    if stbl is None:
        return None
    found = {
        kind: content
        for kind, content, end in _boxes(moov, *stbl)
        if end - content >= _BOX_HEADER and _has_plain_header(moov, content, end)
    }
    offsets_box = found.get(b"stco", found.get(b"co64"))
    if (
        not all(kind in found for kind in (b"stsd", b"stsc", b"stsz"))
        or not offsets_box
    ):
        return None
    try:
        stsz = found[b"stsz"]
        uniform, count = struct.unpack(">II", moov[stsz + 4 : stsz + 12])
        sizes = array(
            "I", struct.unpack(f">{count}I", moov[stsz + 12 : stsz + 12 + 4 * count])
        )
        (chunk_count,) = struct.unpack(">I", moov[offsets_box + 4 : offsets_box + 8])
        code = "Q" if moov[offsets_box - 4 : offsets_box] == b"co64" else "I"
        offsets = struct.unpack_from(f">{chunk_count}{code}", moov, offsets_box + 8)
        stsc = found[b"stsc"]
        (rows,) = struct.unpack(">I", moov[stsc + 4 : stsc + 8])
        table = [
            struct.unpack_from(">III", moov, stsc + 8 + 12 * row) for row in range(rows)
        ]
    except struct.error:
        return None
    if uniform:
        return None
    chunks = []
    for row, (first, samples, _) in enumerate(table):
        last = table[row + 1][0] - 1 if row + 1 < rows else chunk_count
        if not 0 < first <= last <= chunk_count or not samples:
            return None
        chunks.extend((offsets[chunk], samples) for chunk in range(first - 1, last))
    if len(chunks) != chunk_count or sum(n for _, n in chunks) != count:
        return None
    return found[b"stsd"], stsc, offsets_box, sizes, chunks


def _box(box_type, *payload):
    body = b"".join(payload)
    return struct.pack(">I4s", _BOX_HEADER + len(body), box_type) + body


def _rebuilt(data, start, end, edits):
    """The bytes between start and end, the boxes at an offset in `edits` replaced."""
    out = []
    pos = start
    for box_type, content, box_end in _boxes(data, start, end):
        if pos in edits:
            out.append(edits[pos])
        elif box_type in _CONTAINERS and any(content <= at < box_end for at in edits):
            out.append(_box(box_type, _rebuilt(data, content, box_end, edits)))
        else:
            out.append(data[pos:box_end])
        pos = box_end
    out.append(data[pos:end])
    return b"".join(out)


def _has_plain_header(data, content, end):
    """Whether the box with this content has an 8-byte header that gives its size."""
    header = data[content - _BOX_HEADER : content - 4]
    return struct.unpack(">I", header)[0] == end - content + _BOX_HEADER


def _ends_with_a_closed_box(path):
    """Whether the file's boxes end at its end, none of them open-ended."""
    file_size = os.path.getsize(path)
    offset = 0
    with open(path, "rb") as file:
        while offset < file_size:
            file.seek(offset)
            header = file.read(16)
            if len(header) < _BOX_HEADER:
                return False
            size = struct.unpack(">I", header[:4])[0]
            if size == 1 and len(header) == 16:
                size = struct.unpack(">Q", header[8:])[0]
            if size < _BOX_HEADER:
                return False
            offset += size
    return offset == file_size


def _scaled_display_size(moov, start, end, old, new):
    """Yields the write that scales a track's tkhd width and height from old to new."""
    tkhd = next(_children(moov, start, end, (b"tkhd",)), None)
    if tkhd is None or not all(old):
        return
    content, tkhd_end = tkhd
    length = tkhd_end - content
    if length not in (_TKHD_V0_SIZE, _TKHD_V1_SIZE):
        return
    if moov[content] != (1 if length == _TKHD_V1_SIZE else 0):
        return
    width, height = struct.unpack(">II", moov[tkhd_end - 8 : tkhd_end])
    scaled = (width * new[0] // old[0], height * new[1] // old[1])
    if max(scaled) <= _MAX_FIXED_POINT:
        yield tkhd_end - 8, struct.pack(">II", *scaled)


def _read_moov(path):
    """The file offset and bytes of the top-level moov box, or (None, None)."""
    file_size = os.path.getsize(path)
    with open(path, "rb") as file:
        offset = 0
        while offset + _BOX_HEADER <= file_size:
            file.seek(offset)
            header = file.read(16)
            size, box_type = struct.unpack(">I4s", header[:8])
            if size == 1:
                if len(header) < 16:
                    return None, None
                size = struct.unpack(">Q", header[8:16])[0]
            elif size == 0:
                size = file_size - offset
            if size < _BOX_HEADER or size > file_size - offset:
                return None, None
            if box_type == b"moov":
                file.seek(offset)
                return offset, file.read(size)
            offset += size
    return None, None


def _boxes(data, start, end):
    """Yields (type, content start, end) for each box between start and end."""
    while start + _BOX_HEADER <= end:
        size, box_type = struct.unpack(">I4s", data[start : start + _BOX_HEADER])
        header = _BOX_HEADER
        if size == 1:
            if start + 16 > end:
                return
            size = struct.unpack(">Q", data[start + 8 : start + 16])[0]
            header = 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            return
        yield box_type, start + header, start + size
        start += size


def _children(data, start, end, path):
    """Yields (content start, end) of each box reached by the box-type path."""
    for box_type, content, box_end in _boxes(data, start, end):
        if box_type == path[0]:
            if len(path) == 1:
                yield content, box_end
            else:
                yield from _children(data, content, box_end, path[1:])


def _tracks(moov):
    """Yields (content start, end) of every trak box."""
    for _, content, end in _boxes(moov, 0, len(moov)):
        yield from _children(moov, content, end, (b"trak",))


def _sample_entries(moov, start, end):
    """Yields (type, content start, end) of every sample entry of a track."""
    path = (b"mdia", b"minf", b"stbl", b"stsd")
    for stsd_start, stsd_end in _children(moov, start, end, path):
        # stsd: version and flags, entry count, then the entries.
        yield from _boxes(moov, stsd_start + 8, stsd_end)


def _entry_size(moov, start, end, config_type):
    """The picture size given by the first SPS of a sample entry, or None."""
    for content, box_end in _children(
        moov, start + _ENTRY_CHILDREN_OFFSET, end, (config_type,)
    ):
        record = moov[content:box_end]
        try:
            if config_type == b"hvcC":
                width, height = hevc_sps_picture_size(_hevc_sps(record))
            else:
                width, height = sps_picture_size(_avc_sps(record))
        except (IndexError, struct.error):
            return None
        if 0 < width <= _MAX_DIMENSION and 0 < height <= _MAX_DIMENSION:
            return width, height
        return None
    return None


def _avc_sps(record):
    """The first SPS of an avcC record. Raises IndexError when there is none."""
    # avcC: version, profile, compatibility, level, NAL length size, SPS count.
    if record[5] & 0x1F == 0:
        raise IndexError
    return _sized_unit(record, 6)


def _hevc_sps(record):
    """The first SPS of an hvcC record. Raises IndexError when there is none."""
    # hvcC: 22 bytes, the array count, then arrays of one NAL type each.
    pos = 23
    for _ in range(record[22]):
        kind, count = struct.unpack_from(">BH", record, pos)
        pos += 3
        for _ in range(count):
            unit = _sized_unit(record, pos)
            if kind & 0x3F == _HEVC_SPS:
                return unit
            pos += 2 + len(unit)
    raise IndexError


def _sized_unit(record, pos):
    """The NAL unit behind a 16-bit length. Raises IndexError when it is cut off."""
    (size,) = struct.unpack_from(">H", record, pos)
    unit = record[pos + 2 : pos + 2 + size]
    if len(unit) < size:
        raise IndexError
    return unit


class _BitReader:
    def __init__(self, data):
        self._data = data
        self._bit = 0

    def bits(self, count):
        value = 0
        for _ in range(count):
            byte = self._data[self._bit >> 3]
            value = (value << 1) | ((byte >> (7 - (self._bit & 7))) & 1)
            self._bit += 1
        return value

    def ue(self):
        zeros = 0
        while self.bits(1) == 0:
            zeros += 1
        return (1 << zeros) - 1 + self.bits(zeros)

    def se(self):
        value = self.ue()
        return (value + 1) // 2 if value & 1 else -(value // 2)


def _unescape(nal):
    """Removes the emulation prevention byte from each 00 00 03 sequence."""
    out = bytearray()
    zeros = 0
    for byte in nal:
        if zeros >= 2 and byte == 3:
            zeros = 0
            continue
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def sps_picture_size(sps):
    """The cropped (width, height) of an H.264 SPS NAL unit, header byte included."""
    reader = _BitReader(_unescape(sps[1:]))
    profile = reader.bits(8)
    reader.bits(16)  # constraint flags and level
    reader.ue()  # seq_parameter_set_id
    chroma_format = 1
    separate_planes = 0
    if profile in _HIGH_PROFILES:
        chroma_format = reader.ue()
        if chroma_format == 3:
            separate_planes = reader.bits(1)
        reader.ue()  # bit_depth_luma_minus8
        reader.ue()  # bit_depth_chroma_minus8
        reader.bits(1)  # qpprime_y_zero_transform_bypass_flag
        if reader.bits(1):  # seq_scaling_matrix_present_flag
            for index in range(8 if chroma_format != 3 else 12):
                if reader.bits(1):
                    _skip_scaling_list(reader, 16 if index < 6 else 64)
    reader.ue()  # log2_max_frame_num_minus4
    poc_type = reader.ue()
    if poc_type == 0:
        reader.ue()  # log2_max_pic_order_cnt_lsb_minus4
    elif poc_type == 1:
        reader.bits(1)  # delta_pic_order_always_zero_flag
        reader.se()  # offset_for_non_ref_pic
        reader.se()  # offset_for_top_to_bottom_field
        for _ in range(reader.ue()):
            reader.se()  # offset_for_ref_frame
    reader.ue()  # max_num_ref_frames
    reader.bits(1)  # gaps_in_frame_num_value_allowed_flag
    width_in_mbs = reader.ue() + 1
    height_in_map_units = reader.ue() + 1
    frame_mbs_only = reader.bits(1)
    if not frame_mbs_only:
        reader.bits(1)  # mb_adaptive_frame_field_flag
    reader.bits(1)  # direct_8x8_inference_flag
    width = width_in_mbs * 16
    height = (2 - frame_mbs_only) * height_in_map_units * 16
    if reader.bits(1):  # frame_cropping_flag
        left, right, top, bottom = (reader.ue() for _ in range(4))
        if separate_planes or chroma_format == 0:
            crop_x, crop_y = 1, 2 - frame_mbs_only
        else:
            crop_x = 2 if chroma_format in (1, 2) else 1
            crop_y = (2 if chroma_format == 1 else 1) * (2 - frame_mbs_only)
        width -= crop_x * (left + right)
        height -= crop_y * (top + bottom)
    return width, height


def hevc_sps_picture_size(sps):
    """The cropped (width, height) of an H.265 SPS NAL unit, header bytes included."""
    reader = _BitReader(_unescape(sps[2:]))
    reader.bits(4)  # sps_video_parameter_set_id
    sub_layers = reader.bits(3)  # sps_max_sub_layers_minus1
    reader.bits(1)  # sps_temporal_id_nesting_flag
    reader.bits(96)  # general profile, tier and level
    if sub_layers:
        present = [(reader.bits(1), reader.bits(1)) for _ in range(sub_layers)]
        reader.bits(2 * (8 - sub_layers))  # reserved_zero_2bits
        for profile, level in present:
            reader.bits(88 * profile + 8 * level)
    reader.ue()  # sps_seq_parameter_set_id
    chroma_format = reader.ue()
    if chroma_format == 3:
        reader.bits(1)  # separate_colour_plane_flag
    width, height = reader.ue(), reader.ue()
    if reader.bits(1):  # conformance_window_flag
        left, right, top, bottom = (reader.ue() for _ in range(4))
        width -= (2 if chroma_format in (1, 2) else 1) * (left + right)
        height -= (2 if chroma_format == 1 else 1) * (top + bottom)
    return width, height


def _skip_scaling_list(reader, size):
    last = next_scale = 8
    for _ in range(size):
        if next_scale:
            next_scale = (last + reader.se() + 256) % 256
        last = next_scale or last
