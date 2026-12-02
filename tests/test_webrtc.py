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

import asyncio
import fractions
import json
import time

import av
import numpy as np
import pyarrow as pa
import pytest
from aiortc import (
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError

from dora_openarm_webxr import theta, video, webrtc


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # Keep the LAN-only default explicit so individual tests cannot leak a
    # custom STUN/TURN server into the next test.
    monkeypatch.setattr(webrtc, "ICE_SERVERS", [])
    video.reset()
    theta.reset()
    yield
    video.reset()
    theta.reset()


def _encode_jpeg() -> bytes:
    codec = av.CodecContext.create("mjpeg", "w")
    codec.width = 64
    codec.height = 48
    codec.pix_fmt = "yuvj420p"
    codec.time_base = fractions.Fraction(1, 30)
    image = np.full((48, 64, 3), 128, dtype=np.uint8)
    frame = av.VideoFrame.from_ndarray(image, format="rgb24")
    packets = codec.encode(frame.reformat(format="yuvj420p"))
    packets += codec.encode(None)
    return b"".join(bytes(packet) for packet in packets)


def _push_jpeg(jpeg: bytes) -> None:
    # The public path a camera frame takes into this node: a dora INPUT
    # event whose value is the JPEG bytes as a uint8 array.
    video.handle_event(
        {
            "type": "INPUT",
            "id": "camera_head_right",
            "value": pa.array(np.frombuffer(jpeg, dtype=np.uint8)),
        }
    )


def _push_wrist_jpeg(side: str, jpeg: bytes) -> None:
    video.handle_event(
        {
            "type": "INPUT",
            "id": f"camera_wrist_{side}",
            "value": pa.array(np.frombuffer(jpeg, dtype=np.uint8)),
        }
    )


async def _wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError
        await asyncio.sleep(0.05)


def _browser_peer(received: dict) -> tuple:
    # An in-process stand-in for connection.js: the "xr" channel, the
    # VIDEO_TRANSCEIVERS recvonly video slots, and handlers that collect
    # the "control" channel, its messages by type, and the first decoded
    # video frame.
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    xr = pc.createDataChannel("xr", ordered=False, maxRetransmits=0)

    @pc.on("datachannel")
    def on_datachannel(channel):
        if channel.label != "control":
            return
        received["control"] = channel

        @channel.on("message")
        def on_message(message):
            payload = json.loads(message)
            received[payload["type"]] = payload

    @pc.on("track")
    def on_track(track):
        index = len(received.setdefault("video-tracks", []))
        received["video-tracks"].append(track)

        async def read_one():
            try:
                frame = await track.recv()
                received["frame"] = frame
                received.setdefault("video-frames", {})[index] = frame
            except MediaStreamError:
                # Other negotiated camera roles may have no frame before the
                # test closes the peer; closing those receivers is expected.
                pass

        asyncio.ensure_future(read_one())

    for _ in range(webrtc.VIDEO_TRANSCEIVERS):
        pc.addTransceiver("video", direction="recvonly")
    return pc, xr


async def _connect(server, pc, received):
    # The offer/answer exchange and the configuration push: the preamble
    # every hosted-mode test shares.
    await pc.setLocalDescription(await pc.createOffer())
    answer = await server.answer(pc.localDescription.sdp)
    await pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
    await _wait_for(lambda: "configuration" in received)


def test_answer_session():
    # Hosted mode's transport, minus the HTTP wrapper around answer():
    # the configuration is pushed on "control", session-start and frame
    # messages reach the callbacks, and a pushed JPEG comes back as
    # decoded video.
    asyncio.run(_run_answer_session())


async def _run_answer_session():
    frames = []
    sessions = []
    ended = []
    server = webrtc.WebRTCServer(
        on_frame=frames.append,
        on_session_start=lambda: sessions.append(True),
        on_session_end=lambda: ended.append(True),
        calibration_enabled=True,
    )
    received: dict = {}
    pc, xr = _browser_peer(received)
    try:
        await pc.setLocalDescription(await pc.createOffer())
        answer = await server.answer(pc.localDescription.sdp)
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))

        # The node speaks first: the configuration rides "control" as
        # soon as it opens, so a page the node never served still knows
        # how to draw itself.
        await _wait_for(lambda: "configuration" in received)
        configuration = received["configuration"]
        assert configuration["tracks"] == [
            "head-right",
            "wrist-left",
            "wrist-right",
        ]
        assert configuration["calibration"] is True
        assert configuration["view_configuration"]["view"] == "mono"

        received["control"].send(json.dumps({"type": "session-start"}))
        await _wait_for(lambda: sessions)

        await _wait_for(lambda: xr.readyState == "open")
        xr.send(json.dumps({"type": "frame", "sequence": 1, "button_a": True}))
        xr.send("not json")
        xr.send(json.dumps(["not", "an", "object"]))
        await _wait_for(lambda: frames)
        assert frames[0]["button_a"] is True

        jpeg = _encode_jpeg()
        deadline = time.monotonic() + 10.0
        while "frame" not in received:
            if time.monotonic() > deadline:
                raise TimeoutError("no video frame arrived")
            _push_jpeg(jpeg)
            await asyncio.sleep(0.05)
        assert received["frame"].width == 64
        assert received["frame"].height == 48
        await pc.close()
        await _wait_for(lambda: ended)
        assert ended == [True]
    finally:
        await pc.close()
        await server.close()


def test_theta_and_wrist_peer_session(monkeypatch):
    monkeypatch.setattr(
        video,
        "_view_configuration",
        {"view": "theta360", "wrist_panels": {"enabled": True}},
    )
    jpeg = _encode_jpeg()
    asyncio.run(_run_theta_and_wrist_peer_session(jpeg))


async def _run_theta_and_wrist_peer_session(jpeg):
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
    )
    received: dict = {}
    pc, _xr = _browser_peer(received)
    theta._event_loop = asyncio.get_running_loop()
    try:
        await _connect(server, pc, received)
        assert received["configuration"]["tracks"] == [
            "theta",
            "wrist-left",
            "wrist-right",
        ]
        deadline = time.monotonic() + 10.0
        while len(received.get("video-frames", {})) < 3:
            if time.monotonic() > deadline:
                raise TimeoutError("not all THETA and wrist tracks arrived")
            theta._publish(jpeg)
            _push_wrist_jpeg("left", jpeg)
            _push_wrist_jpeg("right", jpeg)
            await asyncio.sleep(0.05)
        assert all(
            (frame.width, frame.height) == (64, 48)
            for frame in received["video-frames"].values()
        )
    finally:
        theta._event_loop = None
        await pc.close()
        await server.close()


def test_calibration_result_broadcast():
    # What came of a calibration run goes back over "control": the
    # operator cannot see the node's output while wearing a headset.
    asyncio.run(_run_calibration_result())


async def _run_calibration_result():
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
        calibration_enabled=True,
    )
    received: dict = {}
    pc, _xr = _browser_peer(received)
    try:
        await _connect(server, pc, received)

        server.send_control({"type": "calibration-result", "accepted": False})
        await _wait_for(lambda: "calibration-result" in received)
        assert received["calibration-result"]["accepted"] is False
    finally:
        await pc.close()
        await server.close()


def test_answer_peer_cleanup():
    # Hosted mode outlives any one browser: a peer that fails or closes
    # is discarded and closed, so reloads do not stack dead video
    # encoders, while the server keeps serving for the next browser.
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
    )
    asyncio.run(_run_answer_peer_cleanup(server))


async def _run_answer_peer_cleanup(server):
    received: dict = {}
    pc, _xr = _browser_peer(received)
    try:
        await _connect(server, pc, received)
        assert server._pcs

        await pc.close()
        await _wait_for(lambda: not server._pcs)
        # Unlike WebRTC-only mode, the browser leaving does not end the
        # node: another browser can still post a fresh offer.
        assert server.running
    finally:
        await pc.close()
        await server.close()


def test_close_reaches_browser():
    # The node shutting down must reach the browser promptly: the page
    # ends its session on the control channel's close, not on an ICE
    # timeout tens of seconds after the node went quiet.
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
    )
    asyncio.run(_run_close_reaches_browser(server))


async def _run_close_reaches_browser(server):
    received: dict = {}
    pc, _xr = _browser_peer(received)
    try:
        await _connect(server, pc, received)

        control_closed = []
        received["control"].on("close", lambda: control_closed.append(True))
        await server.close()
        await _wait_for(lambda: control_closed, timeout=5.0)
    finally:
        await pc.close()
        await server.close()


def test_oneshot_signaling():
    # WebRTC-only mode: no HTTP server. An offer is handed to
    # negotiate_oneshot, the answer comes back over a TCP socket the
    # caller listens on, and once the browser applies it the "xr"
    # channel carries frames to on_frame as usual.
    frames = []
    server = webrtc.WebRTCServer(
        on_frame=frames.append,
        on_session_start=lambda: None,
    )
    asyncio.run(_run_oneshot(server, frames))
    assert frames[0]["sequence"] == 1


async def _relay(pc, server, connect_timeout: float):
    # negotiate_oneshot blocks until the peer connects, so relaying the
    # answer to the browser has to happen concurrently, the way a real
    # signaling broker would.
    answer: dict = {}

    async def handle_answer(reader, writer):
        answer["sdp"] = (await reader.read()).decode("utf-8")
        writer.close()

    tcp = await asyncio.start_server(handle_answer, "127.0.0.1", 0)
    host, port = tcp.sockets[0].getsockname()[:2]
    async with tcp:
        negotiate = asyncio.ensure_future(
            server.negotiate_oneshot(
                pc.localDescription.sdp, host, port, connect_timeout
            )
        )
        await _wait_for(lambda: "sdp" in answer)
        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer["sdp"], type="answer")
        )
        await negotiate


async def _run_oneshot(server, frames):
    received: dict = {}
    pc, xr = _browser_peer(received)
    try:
        await pc.setLocalDescription(await pc.createOffer())
        await _relay(pc, server, 10.0)

        await _wait_for(lambda: "configuration" in received)
        received["control"].send(json.dumps({"type": "session-start"}))
        await _wait_for(lambda: server._active_peer is not None)
        await _wait_for(lambda: xr.readyState == "open")
        xr.send(json.dumps({"type": "frame", "sequence": 1}))
        await _wait_for(lambda: frames)
    finally:
        await pc.close()
        await server.close()


def test_oneshot_disconnect():
    # Once the one browser of WebRTC-only mode goes away, the server
    # stops running so the node can exit: with no HTTP server, no other
    # browser can ever take its place.
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
    )
    asyncio.run(_run_oneshot_disconnect(server))


def test_only_active_session_can_publish_or_end():
    frames, started, ended = [], [], []
    server = webrtc.WebRTCServer(
        on_frame=frames.append,
        on_session_start=lambda: started.append(True),
        on_session_end=lambda: ended.append(True),
    )
    old, current = object(), object()
    frame = json.dumps({"type": "frame", "sequence": 1})
    start = json.dumps({"type": "session-start"})
    server._handle_frame_message(frame, old)
    assert not frames
    server._handle_control_message(start, old)
    server._handle_frame_message(frame, old)
    server._handle_control_message(start, current)
    server._handle_frame_message(frame, old)
    server._end_session(old)
    assert not ended
    server._handle_frame_message(frame, current)
    assert len(frames) == len(started) == 2
    server._end_session(current)
    server._end_session(current)
    server._handle_frame_message(frame, current)
    assert ended == [True]
    assert len(frames) == 2


def test_hud_distance_is_printed(capsys):
    server = webrtc.WebRTCServer(
        on_frame=lambda _: None,
        on_session_start=lambda: None,
        on_session_end=lambda: None,
    )
    server._handle_control_message(
        json.dumps({"type": "hud-distance", "value": 0.8512}), object()
    )
    assert "HUD distance: 0.85 m" in capsys.readouterr().out
    # Anything but a number is ignored rather than printed or raised.
    for value in ("far", None, True):
        server._handle_control_message(
            json.dumps({"type": "hud-distance", "value": value}), object()
        )
    assert capsys.readouterr().out == ""


def test_clock_ping_is_answered_with_the_node_time():
    server = webrtc.WebRTCServer(
        on_frame=lambda _: None,
        on_session_start=lambda: None,
        on_session_end=lambda: None,
    )

    class Channel:
        readyState = "open"

        def __init__(self):
            self.sent = []

        def send(self, data):
            self.sent.append(json.loads(data))

    channel = Channel()
    before = time.time_ns() / 1e6
    server._handle_control_message(
        json.dumps({"type": "clock-ping", "t0": 12.5}), object(), channel
    )
    (pong,) = channel.sent
    assert pong["type"] == "clock-pong"
    assert pong["t0"] == 12.5
    assert before <= pong["t1"] <= time.time_ns() / 1e6


async def _run_oneshot_disconnect(server):
    received: dict = {}
    pc, _xr = _browser_peer(received)
    try:
        await pc.setLocalDescription(await pc.createOffer())
        await _relay(pc, server, 10.0)
        assert server.running

        await pc.close()
        await _wait_for(lambda: not server.running)
    finally:
        await pc.close()
        await server.close()


def test_oneshot_connect_timeout():
    # The answer is sent but the browser never applies it, so the peer
    # never connects: negotiate_oneshot gives up after the timeout and
    # raises, letting a supervisor restart the node for a fresh offer.
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
    )
    asyncio.run(_run_oneshot_timeout(server))


async def _run_oneshot_timeout(server):
    async def handle_answer(reader, writer):
        await reader.read()
        writer.close()

    tcp = await asyncio.start_server(handle_answer, "127.0.0.1", 0)
    host, port = tcp.sockets[0].getsockname()[:2]

    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    try:
        async with tcp:
            pc.createDataChannel("xr")
            for _ in range(webrtc.VIDEO_TRANSCEIVERS):
                pc.addTransceiver("video", direction="recvonly")
            await pc.setLocalDescription(await pc.createOffer())
            with pytest.raises(RuntimeError):
                await server.negotiate_oneshot(pc.localDescription.sdp, host, port, 0.5)
    finally:
        await pc.close()
        await server.close()


def test_parse_ice_servers():
    # The JSON is the iceServers list a browser RTCPeerConnection takes,
    # so the signaling service can hand this node the very list it sends
    # its browsers, TURN credentials included.
    servers = webrtc.parse_ice_servers(
        json.dumps(
            [
                {
                    "urls": ["turn:turn.example.com:3478"],
                    "username": "user",
                    "credential": "pass",
                },
                {"urls": "stun:stun.example.com:3478"},
            ]
        )
    )
    assert [
        (server.urls, server.username, server.credential) for server in servers
    ] == [
        (["turn:turn.example.com:3478"], "user", "pass"),
        ("stun:stun.example.com:3478", None, None),
    ]


def test_parse_ice_servers_malformed():
    # A malformed list must fail at parse time, so the caller can turn it
    # into a startup error instead of a peer that quietly cannot connect.
    with pytest.raises(ValueError, match="not JSON"):
        webrtc.parse_ice_servers("{")
    with pytest.raises(TypeError, match="not a list"):
        webrtc.parse_ice_servers('{"urls": "stun:stun.example.com:3478"}')
    with pytest.raises(ValueError, match='"urls"'):
        webrtc.parse_ice_servers('[{"username": "user"}]')


def test_configure_video_bitrate(monkeypatch, capsys):
    monkeypatch.setattr(webrtc.vpx, "DEFAULT_BITRATE", 1)
    monkeypatch.setattr(webrtc.vpx, "MIN_BITRATE", 1)
    monkeypatch.setattr(webrtc.vpx, "MAX_BITRATE", 1)
    for name in ("DEFAULT_BITRATE", "MIN_BITRATE", "MAX_BITRATE"):
        monkeypatch.setattr(webrtc.nvenc, name, 1)

    webrtc.configure_video_bitrate(8_000_000, 2_000_000, 12_000_000)

    assert webrtc.vpx.DEFAULT_BITRATE == 8_000_000
    assert webrtc.vpx.MIN_BITRATE == 2_000_000
    assert webrtc.vpx.MAX_BITRATE == 12_000_000
    assert webrtc.nvenc.DEFAULT_BITRATE == 8_000_000
    assert webrtc.nvenc.MIN_BITRATE == 2_000_000
    assert webrtc.nvenc.MAX_BITRATE == 12_000_000
    encoder = webrtc.vpx.Vp8Encoder()
    assert encoder.target_bitrate == 8_000_000
    encoder.target_bitrate = 20_000_000
    assert encoder.target_bitrate == 12_000_000
    encoder.target_bitrate = 1
    assert encoder.target_bitrate == 2_000_000
    assert "8000000 bps" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("target", "minimum", "maximum"),
    [
        (1, 0, 2),
        (1, 2, 3),
        (4, 2, 3),
    ],
)
def test_configure_video_bitrate_rejects_invalid_range(target, minimum, maximum):
    with pytest.raises(ValueError, match="0 < minimum <= target <= maximum"):
        webrtc.configure_video_bitrate(target, minimum, maximum)


@pytest.fixture
def _nvenc(monkeypatch):
    # configure_video_encoder("nvenc") without a GPU: the hardware check
    # passes and the encoder is a stand-in. The patched globals are put back
    # after the test.
    class FakeNvenc:
        pass

    monkeypatch.setattr(webrtc.nvenc, "check_available", lambda: None)
    monkeypatch.setattr(webrtc.nvenc, "NvencH264Encoder", FakeNvenc)
    monkeypatch.setattr(webrtc.rtcrtpsender, "get_encoder", webrtc._aiortc_get_encoder)
    monkeypatch.setattr(webrtc, "_video_encoder", "vp8")
    webrtc.configure_video_encoder("nvenc")
    return FakeNvenc


def test_configure_video_encoder_nvenc(_nvenc):
    from aiortc.rtcrtpparameters import RTCRtpCodecParameters

    h264 = RTCRtpCodecParameters(
        mimeType="video/H264", clockRate=90000, payloadType=102
    )
    vp8 = RTCRtpCodecParameters(mimeType="video/VP8", clockRate=90000, payloadType=96)
    assert isinstance(webrtc.rtcrtpsender.get_encoder(h264), _nvenc)
    assert isinstance(webrtc.rtcrtpsender.get_encoder(vp8), webrtc.vpx.Vp8Encoder)

    webrtc.configure_video_encoder("vp8")
    assert webrtc.rtcrtpsender.get_encoder is webrtc._aiortc_get_encoder


def test_configure_video_encoder_rejects(monkeypatch):
    monkeypatch.setattr(webrtc.rtcrtpsender, "get_encoder", webrtc._aiortc_get_encoder)
    monkeypatch.setattr(webrtc, "_video_encoder", "vp8")
    with pytest.raises(ValueError, match="vp8, nvenc"):
        webrtc.configure_video_encoder("vp9")

    def unavailable():
        raise RuntimeError("no nvh264enc")

    monkeypatch.setattr(webrtc.nvenc, "check_available", unavailable)
    with pytest.raises(RuntimeError, match="no nvh264enc"):
        webrtc.configure_video_encoder("nvenc")
    assert webrtc.rtcrtpsender.get_encoder is webrtc._aiortc_get_encoder
    assert webrtc._video_encoder == "vp8"


def _first_video_codec(sdp):
    # The codec of the first payload type on each m=video line.
    lines = sdp.splitlines()
    names = {}
    for line in lines:
        if line.startswith("a=rtpmap:"):
            payload_type, name = line[len("a=rtpmap:") :].split(" ", 1)
            names[payload_type] = name.split("/")[0]
    return [names[line.split()[3]] for line in lines if line.startswith("m=video")]


@pytest.mark.parametrize("encoder", ["vp8", "nvenc"])
def test_answer_video_codec(request, encoder):
    # Browsers offer VP8 first; with NVENC the answer puts H.264 first so
    # the node sends H.264.
    if encoder == "nvenc":
        request.getfixturevalue("_nvenc")
    codecs = asyncio.run(_run_answer_codecs())
    assert codecs and set(codecs) == {"VP8" if encoder == "vp8" else "H264"}


async def _run_answer_codecs():
    server = webrtc.WebRTCServer(
        on_frame=lambda frame: None, on_session_start=lambda: None
    )
    pc, _ = _browser_peer({})
    try:
        await pc.setLocalDescription(await pc.createOffer())
        assert _first_video_codec(pc.localDescription.sdp)[0] == "VP8"
        return _first_video_codec(await server.answer(pc.localDescription.sdp))
    finally:
        await pc.close()
        await server.close()


def test_theta_and_wrist_track_roles(monkeypatch):
    monkeypatch.setattr(
        video,
        "_view_configuration",
        {"view": "theta360", "wrist_panels": {"enabled": True}},
    )
    assert webrtc.track_roles() == ["theta", "wrist-left", "wrist-right"]


def test_theta_track_without_wrist_panels(monkeypatch):
    monkeypatch.setattr(
        video,
        "_view_configuration",
        {"view": "theta360", "wrist_panels": {"enabled": False}},
    )
    assert webrtc.track_roles() == ["theta"]


def test_all_theta_view_tracks_decode(monkeypatch):
    monkeypatch.setattr(
        video,
        "_view_configuration",
        {"view": "theta360", "wrist_panels": {"enabled": True}},
    )
    jpeg = _encode_jpeg()
    theta._publish(jpeg)
    _push_wrist_jpeg("left", jpeg)
    _push_wrist_jpeg("right", jpeg)
    asyncio.run(_decode_all_theta_view_tracks())


async def _decode_all_theta_view_tracks():
    clock = webrtc._SharedClock()
    tracks = [webrtc._JpegVideoTrack(role, clock) for role in webrtc.track_roles()]
    frames = await asyncio.gather(*(track.recv() for track in tracks))
    assert len(frames) == 3
    assert all((frame.width, frame.height) == (64, 48) for frame in frames)


def _capture_ice_servers(monkeypatch):
    real = webrtc.RTCConfiguration
    captured = []

    def capture(iceServers):
        captured.append(iceServers)
        return real(iceServers=iceServers)

    monkeypatch.setattr(webrtc, "RTCConfiguration", capture)
    return captured


async def _create_and_close_peer(server):
    pc = server._create_peer()
    await pc.close()


def test_peer_built_with_passed_ice_servers(monkeypatch):
    # Servers handed in at construction reach every peer, replacing the
    # default: TURN only works with the credentials the service minted.
    captured = _capture_ice_servers(monkeypatch)
    turn = webrtc.RTCIceServer(
        urls=["turn:turn.example.com:3478"], username="user", credential="pass"
    )
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
        ice_servers=[turn],
    )
    asyncio.run(_create_and_close_peer(server))
    assert captured == [[turn]]


def test_peer_built_with_default_ice_servers(monkeypatch):
    # With none handed in, peers use host candidates only: this is the
    # direct-LAN default and avoids public STUN gathering delays.
    captured = _capture_ice_servers(monkeypatch)
    server = webrtc.WebRTCServer(
        on_frame=lambda payload: None,
        on_session_start=lambda: None,
    )
    asyncio.run(_create_and_close_peer(server))
    assert captured == [[]]


def test_i420_frame_round_trip():
    # Raw frames from the camera node: planes filled, bytes kept for NVENC.
    width, height = 64, 48
    data = bytes(range(256)) * (width * height * 3 // 2 // 256)
    frame = webrtc._i420_frame(data, width, height)
    assert (frame.width, frame.height, frame.format.name) == (width, height, "yuv420p")
    assert frame.to_ndarray().tobytes() == data
    assert frame.opaque is data


def test_configure_video_frame_rate(monkeypatch):
    monkeypatch.setattr(webrtc.nvenc, "FRAME_RATE", 30)
    webrtc.configure_video_frame_rate(50)
    assert webrtc.nvenc.FRAME_RATE == 50
    with pytest.raises(ValueError, match="positive"):
        webrtc.configure_video_frame_rate(0)


def test_print_headset_stats(capsys):
    previous: dict = {}
    first = {
        "t": 0,
        "streams": [{"ssrc": 1, "framesDecoded": 0, "jitterBufferEmittedCount": 0}],
    }
    later = {
        "t": 6000,
        "rtt": 0.012,
        "streams": [
            {
                "ssrc": 1,
                "framesDecoded": 180,
                "jitterBufferEmittedCount": 180,
                "jitterBufferDelay": 5.4,
                "totalDecodeTime": 0.9,
                "totalProcessingDelay": 7.2,
                "packetsLost": 2,
                "freezeCount": 1,
            }
        ],
    }
    webrtc._print_headset_stats(first, previous)
    assert capsys.readouterr().out == ""
    webrtc._print_headset_stats(later, previous)
    out = capsys.readouterr().out
    assert "30 fps" in out
    assert "jitter buffer 30 ms" in out
    assert "decode 5.0 ms" in out
    assert "packet-to-decoded 40 ms" in out
    assert "round trip 12 ms" in out
