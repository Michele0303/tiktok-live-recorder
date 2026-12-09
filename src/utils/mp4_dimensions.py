"""Corrects the picture size stored with each H.264 codec configuration of an MP4."""

# A live stream can change resolution mid-stream, which gives its MP4 one sample
# entry per codec configuration. FFmpeg labels every entry with a single size, and
# Apple's decoder stops at an entry whose label disagrees with its SPS. FFmpeg's
# demuxer derives the aspect ratio from the track's display size and its last
# entry's size, so the display size is scaled along with that entry. Apple players
# then report that size as the track's natural size, and still play every frame in
# a box sized to the first entry.

import os
import struct

_AVC_ENTRIES = (b"avc1", b"avc3")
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
    """Rewrites the size of every H.264 sample entry that disagrees with its SPS."""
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
            if entry_type not in _AVC_ENTRIES or end - start < _ENTRY_CHILDREN_OFFSET:
                continue
            field = start + _ENTRY_SIZE_OFFSET
            old = struct.unpack(">HH", moov[field : field + 4])
            new = _avc_entry_size(moov, start, end)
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


def _avc_entry_size(moov, start, end):
    """The picture size given by the first SPS of a sample entry's avcC, or None."""
    for content, box_end in _children(
        moov, start + _ENTRY_CHILDREN_OFFSET, end, (b"avcC",)
    ):
        record = moov[content:box_end]
        # avcC: version, profile, compatibility, level, NAL length size, SPS count.
        if len(record) < 8 or record[5] & 0x1F == 0:
            return None
        sps_length = struct.unpack(">H", record[6:8])[0]
        sps = record[8 : 8 + sps_length]
        if len(sps) < sps_length:
            return None
        try:
            width, height = sps_picture_size(sps)
        except IndexError:
            return None
        if 0 < width <= _MAX_DIMENSION and 0 < height <= _MAX_DIMENSION:
            return width, height
        return None
    return None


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


def _skip_scaling_list(reader, size):
    last = next_scale = 8
    for _ in range(size):
        if next_scale:
            next_scale = (last + reader.se() + 256) % 256
        last = next_scale or last
