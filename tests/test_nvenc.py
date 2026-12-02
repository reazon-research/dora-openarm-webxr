# Copyright 2026 Enactic, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# The parts of the NVENC encoder that need no GPU or GStreamer. Encoding
# itself is checked on a Jetson.

from dora_openarm_webxr import nvenc

START = b"\x00\x00\x00\x01"
SPS = bytes([0x67, 0x42, 0xC0, 0x1F])
PPS = bytes([0x68, 0xCE, 0x3C, 0x80])
IDR = bytes([0x65, 0x88, 0x84, 0x00])
P = bytes([0x41, 0x9A, 0x02, 0x00])


def _encoder():
    # Skip __init__, which starts GStreamer.
    encoder = object.__new__(nvenc.NvencH264Encoder)
    encoder._parameter_sets = {}
    return encoder


def _stream(*units):
    return b"".join(START + unit for unit in units)


def test_parameter_sets_added_before_a_requested_idr():
    encoder = _encoder()
    assert encoder._with_parameter_sets(_stream(SPS, PPS, IDR)) == [SPS, PPS, IDR]
    assert encoder._with_parameter_sets(_stream(P)) == [P]
    # nvh264enc's IDR for a requested full frame comes without SPS and PPS.
    assert encoder._with_parameter_sets(_stream(IDR)) == [SPS, PPS, IDR]


def test_idr_before_any_parameter_sets_is_left_alone():
    assert _encoder()._with_parameter_sets(_stream(IDR)) == [IDR]


def test_target_bitrate_is_clamped(monkeypatch):
    monkeypatch.setattr(nvenc, "MIN_BITRATE", 2_000_000)
    monkeypatch.setattr(nvenc, "MAX_BITRATE", 6_000_000)
    encoder = _encoder()
    encoder.target_bitrate = 4_000_000
    assert encoder.target_bitrate == 4_000_000
    encoder.target_bitrate = 20_000_000
    assert encoder.target_bitrate == 6_000_000
    encoder.target_bitrate = 1
    assert encoder.target_bitrate == 2_000_000


def test_gstreamer_import_leaves_sys_path_alone(monkeypatch):
    # The system's packages must not stay on the path: they would shadow
    # modules the environment lacks (pandas, found by pyarrow).
    import sys

    monkeypatch.setattr(nvenc, "_gst", None)
    before = list(sys.path)
    try:
        nvenc._gstreamer()
    except (ImportError, ValueError):
        pass  # no GStreamer here; the path must still be restored
    assert sys.path == before
