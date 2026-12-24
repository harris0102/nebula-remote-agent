"""Tests for shared/protocol/messages.py's binary video frame format (Fix 3) and the
CursorPosition payload model (Fix 2) — the source-of-truth definitions both the agent
and the phone mirror.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from shared.protocol.messages import (
    BINARY_FRAME_HEADER_SIZE,
    BINARY_FRAME_MAGIC,
    BINARY_FRAME_VERSION,
    BinaryFrameFormat,
    CursorPosition,
    pack_binary_frame,
    unpack_binary_frame,
)


class TestBinaryFrameRoundTrip:
    def test_round_trips_all_fields_exactly(self):
        image = b"\xff\xd8\xff" + bytes(range(256)) * 4
        packed = pack_binary_frame(
            seq=42, ts_ms=1_734_200_000_123, width=1280, height=720,
            format=BinaryFrameFormat.JPEG, image_bytes=image,
        )
        unpacked = unpack_binary_frame(packed)

        assert unpacked.seq == 42
        assert unpacked.ts_ms == 1_734_200_000_123
        assert unpacked.width == 1280
        assert unpacked.height == 720
        assert unpacked.format == BinaryFrameFormat.JPEG
        assert unpacked.image_bytes == image

    def test_header_is_exactly_19_bytes(self):
        assert BINARY_FRAME_HEADER_SIZE == 19

    def test_webp_format_round_trips(self):
        packed = pack_binary_frame(
            seq=1, ts_ms=0, width=2, height=2, format=BinaryFrameFormat.WEBP, image_bytes=b"RIFF"
        )
        assert unpack_binary_frame(packed).format == BinaryFrameFormat.WEBP

    def test_empty_image_bytes_round_trips(self):
        packed = pack_binary_frame(
            seq=1, ts_ms=0, width=1, height=1, format=BinaryFrameFormat.JPEG, image_bytes=b""
        )
        assert unpack_binary_frame(packed).image_bytes == b""

    def test_wire_bytes_are_header_plus_raw_image_only(self):
        image = b"x" * 1000
        packed = pack_binary_frame(
            seq=1, ts_ms=0, width=1, height=1, format=BinaryFrameFormat.JPEG, image_bytes=image
        )
        # No base64 inflation, no JSON wrapping — exactly header + raw bytes.
        assert len(packed) == BINARY_FRAME_HEADER_SIZE + len(image)
        assert packed[BINARY_FRAME_HEADER_SIZE:] == image

    def test_magic_and_version_bytes_are_first(self):
        packed = pack_binary_frame(
            seq=1, ts_ms=0, width=1, height=1, format=BinaryFrameFormat.JPEG, image_bytes=b""
        )
        assert packed[0] == BINARY_FRAME_MAGIC
        assert packed[1] == BINARY_FRAME_VERSION


class TestBinaryFrameValidation:
    def test_rejects_too_short_buffer(self):
        with pytest.raises(ValueError, match="too short"):
            unpack_binary_frame(b"\x00" * 5)

    def test_rejects_bad_magic(self):
        packed = bytearray(
            pack_binary_frame(
                seq=1, ts_ms=0, width=1, height=1, format=BinaryFrameFormat.JPEG, image_bytes=b""
            )
        )
        packed[0] = 0x00
        with pytest.raises(ValueError, match="magic"):
            unpack_binary_frame(bytes(packed))

    def test_rejects_unsupported_version(self):
        packed = bytearray(
            pack_binary_frame(
                seq=1, ts_ms=0, width=1, height=1, format=BinaryFrameFormat.JPEG, image_bytes=b""
            )
        )
        packed[1] = 99
        with pytest.raises(ValueError, match="version"):
            unpack_binary_frame(bytes(packed))

    def test_rejects_unknown_format_code(self):
        packed = bytearray(
            pack_binary_frame(
                seq=1, ts_ms=0, width=1, height=1, format=BinaryFrameFormat.JPEG, image_bytes=b""
            )
        )
        packed[2] = 99
        with pytest.raises(ValueError, match="format"):
            unpack_binary_frame(bytes(packed))

    def test_exactly_header_sized_buffer_with_no_image_is_valid(self):
        packed = pack_binary_frame(
            seq=1, ts_ms=0, width=1, height=1, format=BinaryFrameFormat.JPEG, image_bytes=b""
        )
        assert len(packed) == BINARY_FRAME_HEADER_SIZE
        assert unpack_binary_frame(packed).image_bytes == b""


class TestCursorPosition:
    def test_valid_position_and_default_shape(self):
        c = CursorPosition(x=0.5, y=0.25)
        assert c.shape == "arrow"

    def test_accepts_boundary_values(self):
        CursorPosition(x=0.0, y=0.0)
        CursorPosition(x=1.0, y=1.0)

    def test_rejects_out_of_range_coordinates(self):
        with pytest.raises(ValidationError):
            CursorPosition(x=1.5, y=0.5)
        with pytest.raises(ValidationError):
            CursorPosition(x=0.5, y=-0.1)

    def test_carries_a_custom_shape(self):
        c = CursorPosition(x=0.1, y=0.1, shape="text")
        assert c.shape == "text"
