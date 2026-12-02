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

"""H.264 from NVIDIA's hardware video encoder (NVENC), as an aiortc encoder.

aiortc encodes VP8 and H.264 in software. On a Jetson Thor, two 1920x1536
VP8 tracks take about 6.5 CPU cores, add about 33 ms, and send about twice
the bitrate they are given. NVENC encodes the same frames in about 17 ms for
almost no CPU, at the bitrate it is given, and H.264 needs about half the bits
of VP8 for the same picture.

The encoder runs through GStreamer's ``nvh264enc`` (one pipeline per track:
appsrc, nvh264enc, appsink) and hands its output to aiortc's own H.264
packetizer, so everything after encoding is unchanged.
"""

import sys
import time

import av
from aiortc.codecs.base import Encoder
from aiortc.codecs.h264 import H264Encoder
from aiortc.mediastreams import VIDEO_TIME_BASE, convert_timebase

from . import trace

# Set by webrtc.configure_video_bitrate before any encoder exists, like the
# VP8 module's constants.
DEFAULT_BITRATE = 4_000_000
MIN_BITRATE = 1_000_000
MAX_BITRATE = 12_000_000
# Frames per second the camera sends. NVENC's rate control gives each frame
# bitrate / FRAME_RATE bits, so a camera running faster than this sends
# more than the bitrate (set by webrtc.configure_video_frame_rate).
FRAME_RATE = 30

# Where Ubuntu's python3-gi lives. PyGObject cannot be installed from PyPI
# without the GObject Introspection headers, and a virtual environment hides
# the distribution's copy.
_SYSTEM_DIST_PACKAGES = "/usr/lib/python3/dist-packages"

# How long encode() waits for the encoder's output. The first frame also
# initialises CUDA, which takes a few hundred milliseconds.
_PULL_TIMEOUT_S = 2

# H.264 NAL unit types.
_IDR, _SPS, _PPS = 5, 7, 8

_gst = None


def _gstreamer():
    """Import and initialise GStreamer once, returning ``(Gst, GstVideo)``."""
    global _gst
    if _gst is None:
        # The system's packages are on the path only while gi loads. Left
        # there, they shadow what the environment lacks: pyarrow's first
        # pa.array() then tries the system's pandas, built for another
        # numpy, which takes seconds and fails ("numpy.dtype size
        # changed") on the event loop. gi keeps working afterwards; its own
        # modules resolve through the package's absolute path.
        added = False
        try:
            try:
                import gi
            except ImportError:
                if _SYSTEM_DIST_PACKAGES not in sys.path:
                    sys.path.append(_SYSTEM_DIST_PACKAGES)
                    added = True
                import gi
            gi.require_version("Gst", "1.0")
            gi.require_version("GstVideo", "1.0")
            from gi.repository import Gst, GstVideo
        finally:
            if added:
                sys.path.remove(_SYSTEM_DIST_PACKAGES)

        Gst.init(None)
        _gst = (Gst, GstVideo)
    return _gst


def check_available() -> None:
    """Raise RuntimeError unless NVENC encodes, and warm it up.

    The process's first NVENC frame also initialises CUDA, which takes a few
    seconds; doing it here keeps that out of the first video frame a browser
    waits for.
    """
    try:
        gst, _ = _gstreamer()
    except (ImportError, ValueError) as error:
        raise RuntimeError(
            f"GStreamer for Python (python3-gi) is not available: {error}"
        ) from error
    if gst.ElementFactory.find("nvh264enc") is None:
        raise RuntimeError(
            "GStreamer has no nvh264enc element (NVIDIA's gst-plugins-bad nvcodec)"
        )
    frame = av.VideoFrame(320, 240, "yuv420p")
    for plane in frame.planes:
        plane.update(bytes(plane.buffer_size))
    frame.pts, frame.time_base = 0, VIDEO_TIME_BASE
    payloads, _ = NvencH264Encoder().encode(frame)
    if not payloads:
        raise RuntimeError("nvh264enc produced no output for a test frame")


class NvencH264Encoder(Encoder):
    """aiortc encoder producing constrained-baseline H.264 with NVENC.

    Low-latency settings: no B-frames, no lookahead, one output frame per
    input frame, and a full frame only when the receiver asks for one
    (aiortc's VP8 encoder also waits 3000 frames). A bitrate change from the
    receiver's estimate is applied in place; unlike aiortc's encoders this
    does not restart the encoder or send an unrequested full frame.
    """

    def __init__(self) -> None:
        """Create the encoder; its pipeline starts with the first frame."""
        self._gst, self._gst_video = _gstreamer()
        self._pipeline = None
        self._size: tuple[int, int] | None = None
        self._kbps = 0
        # nvh264enc writes SPS and PPS only before the first frame and after a
        # reconfiguration, not before a requested full frame; kept to add.
        self._parameter_sets: dict[int, bytes] = {}
        self.__target_bitrate = DEFAULT_BITRATE

    def __del__(self) -> None:
        """Release the GPU encoder when aiortc drops this object."""
        self._stop()

    def _start(self, width: int, height: int) -> None:
        gst = self._gst
        self._kbps = self.target_bitrate // 1000
        self._pipeline = gst.parse_launch(
            "appsrc name=src format=time "
            f"caps=video/x-raw,format=I420,width={width},height={height},"
            f"framerate={FRAME_RATE}/1 "
            "! nvh264enc name=enc rc-mode=cbr-ld-hq preset=low-latency-hq "
            "zerolatency=true bframes=0 rc-lookahead=0 gop-size=-1 aud=false "
            f"bitrate={self._kbps} "
            "! video/x-h264,profile=constrained-baseline,"
            "stream-format=byte-stream,alignment=au "
            "! appsink name=sink sync=false"
        )
        self._src = self._pipeline.get_by_name("src")
        self._enc = self._pipeline.get_by_name("enc")
        self._sink = self._pipeline.get_by_name("sink")
        if self._pipeline.set_state(gst.State.PLAYING) == gst.StateChangeReturn.FAILURE:
            self._pipeline = None
            raise RuntimeError("the NVENC pipeline did not start")
        self._size = (width, height)

    def _stop(self) -> None:
        if getattr(self, "_pipeline", None) is not None:
            self._pipeline.set_state(self._gst.State.NULL)
            self._pipeline = None

    def reset(self) -> None:
        """Start a fresh stream with the next frame (aiortc: track replaced)."""
        self._stop()
        self._size = None

    def encode(
        self, frame: av.VideoFrame, force_keyframe: bool = False
    ) -> tuple[list[bytes], int]:
        """Encode one frame into RTP payloads and its RTP timestamp."""
        assert isinstance(frame, av.VideoFrame)
        gst, gst_video = self._gst, self._gst_video
        started = time.monotonic()
        if self._size != (frame.width, frame.height):
            self._stop()
            self._start(frame.width, frame.height)
        # A new bitrate makes nvh264enc start again with a full frame, so like
        # aiortc's encoders follow the receiver's estimate only past 10 %.
        kbps = self.target_bitrate // 1000
        if abs(kbps - self._kbps) > 0.1 * self._kbps:
            self._enc.set_property("bitrate", kbps)
            self._kbps = kbps

        raw = frame.opaque
        if (
            not isinstance(raw, bytes)
            or len(raw) != frame.width * frame.height * 3 // 2
        ):
            if frame.format.name != "yuv420p":
                frame = frame.reformat(format="yuv420p")
            raw = frame.to_ndarray().tobytes()
        buffer = gst.Buffer.new_wrapped(raw)
        buffer.pts = int(frame.pts * frame.time_base * gst.SECOND)
        if force_keyframe:
            self._src.send_event(
                gst_video.video_event_new_downstream_force_key_unit(
                    gst.CLOCK_TIME_NONE,
                    gst.CLOCK_TIME_NONE,
                    gst.CLOCK_TIME_NONE,
                    True,
                    0,
                )
            )
        self._src.emit("push-buffer", buffer)

        timestamp = convert_timebase(frame.pts, frame.time_base, VIDEO_TIME_BASE)
        sample = self._sink.emit("try-pull-sample", _PULL_TIMEOUT_S * gst.SECOND)
        if sample is None:
            return [], timestamp
        out = sample.get_buffer()
        ok, info = out.map(gst.MapFlags.READ)
        if not ok:
            return [], timestamp
        try:
            data = bytes(info.data)
        finally:
            out.unmap(info)
        # A full frame is several times a normal one and goes out in one
        # burst; logged so a stall in the headset can be matched to one.
        elapsed_ms = (time.monotonic() - started) * 1000
        trace.record(
            "nvenc",
            pts=frame.pts,
            ms=round(elapsed_ms, 3),
            size=len(data),
            key=bool(force_keyframe),
        )
        if force_keyframe or elapsed_ms > 100:
            print(
                f"NVENC {frame.width}x{frame.height}: "
                + ("full frame requested by the receiver, " if force_keyframe else "")
                + f"{len(data) // 1000} kB in {elapsed_ms:.0f} ms",
                flush=True,
            )
        return H264Encoder._packetize(self._with_parameter_sets(data)), timestamp

    def _with_parameter_sets(self, data: bytes) -> list[bytes]:
        """Split into NAL units, putting SPS and PPS before every IDR frame."""
        units = list(H264Encoder._split_bitstream(data))
        types = [unit[0] & 0x1F for unit in units]
        for unit, kind in zip(units, types):
            if kind in (_SPS, _PPS):
                self._parameter_sets[kind] = unit
        if _IDR in types and _SPS not in types and len(self._parameter_sets) == 2:
            units = [self._parameter_sets[_SPS], self._parameter_sets[_PPS], *units]
        return units

    def pack(self, packet: av.Packet) -> tuple[list[bytes], int]:
        """Packetize an already-encoded H.264 packet."""
        packages = H264Encoder._split_bitstream(bytes(packet))
        timestamp = convert_timebase(packet.pts, packet.time_base, VIDEO_TIME_BASE)
        return H264Encoder._packetize(packages), timestamp

    @property
    def target_bitrate(self) -> int:
        """Target bitrate in bits per second."""
        return self.__target_bitrate

    @target_bitrate.setter
    def target_bitrate(self, bitrate: int) -> None:
        self.__target_bitrate = max(MIN_BITRATE, min(bitrate, MAX_BITRATE))
