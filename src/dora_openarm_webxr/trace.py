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

"""Per-frame timing trace, for measuring where video latency goes.

Off unless ``WEBRTC_TRACE_FILE`` names a file. Then every video frame writes
JSON lines with wall-clock nanoseconds (``time.time_ns``, comparable across
processes on one machine) at each step: the camera node's own stamps (from
the dora metadata), arrival here, decoding, encoding and the first and last
RTP packet handed to the network. The RTP timestamp and SSRC in the packet
records let a receiver on another machine join its own arrival times.
"""

import json
import queue
import threading
import time

_queue: queue.SimpleQueue | None = None


def enabled() -> bool:
    """Whether a trace file is being written."""
    return _queue is not None


def configure(path: str | None) -> None:
    """Start writing the trace to ``path``; nothing happens for no path."""
    global _queue
    if not path or _queue is not None:
        return
    _queue = queue.SimpleQueue()
    out = open(path, "a", buffering=1, encoding="utf-8")  # noqa: SIM115

    def write():
        while True:
            out.write(json.dumps(_queue.get(), separators=(",", ":")) + "\n")

    threading.Thread(target=write, name="trace-writer", daemon=True).start()
    _patch_aiortc()
    print(f"WebRTC latency trace: writing {path}", flush=True)


def record(kind: str, **fields) -> None:
    """Add one record, stamped now unless it carries its own ``t``."""
    if _queue is not None:
        fields["k"] = kind
        fields.setdefault("t", time.time_ns())
        _queue.put(fields)


def _patch_aiortc() -> None:
    """Record each encoded frame's SSRC and its first and last RTP packet."""
    from aiortc import rtcdtlstransport, rtcrtpsender

    next_encoded_frame = rtcrtpsender.RTCRtpSender._next_encoded_frame

    # Its arguments differ between aiortc versions.
    async def traced_next_encoded_frame(self, *args, **kwargs):
        frame = await next_encoded_frame(self, *args, **kwargs)
        if frame is not None:
            record(
                "encoded",
                ssrc=self._ssrc,
                pts=frame.timestamp,
                n=len(frame.payloads),
                size=sum(map(len, frame.payloads)),
            )
        return frame

    rtcrtpsender.RTCRtpSender._next_encoded_frame = traced_next_encoded_frame

    send_rtp = rtcdtlstransport.RTCDtlsTransport._send_rtp
    last_timestamp: dict[int, int] = {}

    async def traced_send_rtp(self, data: bytes) -> None:
        await send_rtp(self, data)
        # RTP only: RTCP (packet types 192-223) shares the transport.
        if len(data) < 12 or data[0] >> 6 != 2 or 192 <= data[1] <= 223:
            return
        ssrc = int.from_bytes(data[8:12], "big")
        timestamp = int.from_bytes(data[4:8], "big")
        if last_timestamp.get(ssrc) != timestamp:
            last_timestamp[ssrc] = timestamp
            record("rtp_first", ssrc=ssrc, ts=timestamp)
        if data[1] & 0x80:
            record("rtp_last", ssrc=ssrc, ts=timestamp)

    rtcdtlstransport.RTCDtlsTransport._send_rtp = traced_send_rtp
