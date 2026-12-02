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

import argparse
import asyncio

import numpy as np
import pyarrow as pa
import pytest

from dora_openarm_webxr import video


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # Register the module globals for restore before any test changes
    # them, then start every test from a clean slate.
    monkeypatch.setattr(video, "_view_configuration", video.DEFAULT_VIEW_CONFIGURATION)
    video.reset()
    yield
    video.reset()


def _configure_view(tmp_path, view: str) -> None:
    path = tmp_path / "view.yaml"
    path.write_text(f"view: {view}\n", encoding="utf-8")
    video.configure(argparse.Namespace(view_configuration_file=path))


def _push(eye: str, payload: bytes) -> None:
    video.handle_event(
        {
            "type": "INPUT",
            "id": f"camera_head_{eye}",
            "value": pa.array(np.frombuffer(payload, dtype=np.uint8)),
        }
    )


def _push_wrist(side: str, payload: bytes) -> None:
    video.handle_event(
        {
            "type": "INPUT",
            "id": f"camera_wrist_{side}",
            "value": pa.array(np.frombuffer(payload, dtype=np.uint8)),
        }
    )


def test_eyes_default_mono():
    assert video.eyes() == ["right"]


def test_video_workers_option(monkeypatch):
    monkeypatch.delenv("VIDEO_WORKERS", raising=False)
    parser = argparse.ArgumentParser()
    video.add_arguments(parser)
    assert parser.parse_args([]).video_workers == 0
    monkeypatch.setenv("VIDEO_WORKERS", "2")
    parser = argparse.ArgumentParser()
    video.add_arguments(parser)
    assert parser.parse_args([]).video_workers == 2
    assert parser.parse_args(["--video-workers", "4"]).video_workers == 4


def test_eyes_stereo(tmp_path):
    _configure_view(tmp_path, "stereo")
    assert video.eyes() == ["left", "right"]


def test_eyes_none(tmp_path):
    _configure_view(tmp_path, "none")
    assert video.eyes() == []


def test_eyes_theta360(tmp_path):
    _configure_view(tmp_path, "theta360")
    assert video.eyes() == []
    assert video.track_roles() == ["wrist-left", "wrist-right"]


def test_track_roles_default_mono():
    assert video.track_roles() == ["head-right", "wrist-left", "wrist-right"]


def test_handle_event_ignores_other_inputs():
    assert not video.handle_event({"type": "INPUT", "id": "pose_right"})
    assert not video.handle_event({"type": "STOP"})


def test_wait_next_skips_to_newest():
    # A slow encoder must skip ahead to the newest frame rather than
    # build a queue: only the newest one is worth showing.
    asyncio.run(_run_wait_next_skips())


async def _run_wait_next_skips():
    _push("right", b"one")
    _push("right", b"two")
    payload, sequence = await video.wait_next("right", 0)
    assert payload == b"two"
    assert sequence == 2


def test_wait_next_blocks_until_new_frame():
    asyncio.run(_run_wait_next_blocks())


async def _run_wait_next_blocks():
    _push("right", b"one")
    payload, sequence = await video.wait_next("right", 0)
    assert payload == b"one"

    waiter = asyncio.ensure_future(video.wait_next("right", sequence))
    await asyncio.sleep(0.05)
    assert not waiter.done()

    _push("right", b"two")
    payload, sequence = await asyncio.wait_for(waiter, 5.0)
    assert payload == b"two"
    assert sequence == 2


def test_wait_next_eyes_are_independent():
    asyncio.run(_run_wait_next_eyes())


async def _run_wait_next_eyes():
    _push("left", b"left-frame")
    waiter = asyncio.ensure_future(video.wait_next("right", 0))
    await asyncio.sleep(0.05)
    # A left frame must not wake the right eye's track.
    assert not waiter.done()

    _push("right", b"right-frame")
    payload, _sequence = await asyncio.wait_for(waiter, 5.0)
    assert payload == b"right-frame"


def test_wait_next_wrist_sides_are_independent():
    asyncio.run(_run_wait_next_wrist_sides())


async def _run_wait_next_wrist_sides():
    _push_wrist("left", b"left-wrist")
    waiter = asyncio.ensure_future(video.wait_next_role("wrist-right", 0))
    await asyncio.sleep(0.05)
    assert not waiter.done()

    _push_wrist("right", b"right-wrist")
    payload, sequence = await asyncio.wait_for(waiter, 5.0)
    assert payload == b"right-wrist"
    assert sequence == 1


def test_rectify_file_is_inlined_for_the_page(tmp_path):
    (tmp_path / "rectify.yaml").write_text(
        "image_size: [1920, 1536]\n"
        "lens: {K: [[503.3, 0, 960], [0, 503.3, 768], [0, 0, 1]], D: [0.13, -0.03, 0, 0]}\n"
        "left: {rotation: [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}\n"
        "right: {rotation: [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}\n",
        encoding="utf-8",
    )
    path = tmp_path / "view.yaml"
    path.write_text(
        "view: stereo\nstereo: {rectify_file: rectify.yaml}\n", encoding="utf-8"
    )
    video.configure(argparse.Namespace(view_configuration_file=path))
    rectify = video.view_configuration()["stereo"]["rectify"]
    assert rectify["image_size"] == [1920.0, 1536.0]
    assert rectify["K"][0][0] == 503.3
    assert rectify["D"] == [0.13, -0.03, 0.0, 0.0]
    assert rectify["right"][2] == [0.0, 0.0, 1.0]


def test_missing_rectify_file_leaves_the_raw_view(tmp_path, capsys):
    path = tmp_path / "view.yaml"
    path.write_text(
        "view: stereo\nstereo: {rectify_file: missing.yaml}\n", encoding="utf-8"
    )
    video.configure(argparse.Namespace(view_configuration_file=path))
    assert "rectify" not in video.view_configuration()["stereo"]
    assert "cannot read the rectification file" in capsys.readouterr().out


def test_each_view_gets_its_own_rectify_file(tmp_path):
    for name, f in (("h120.yaml", 1000.0), ("h190.yaml", 503.3)):
        (tmp_path / name).write_text(
            "image_size: [1920, 1536]\n"
            f"lens: {{K: [[{f}, 0, 960], [0, {f}, 768], [0, 0, 1]], D: [0, 0, 0, 0]}}\n"
            "left: {rotation: [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}\n"
            "right: {rotation: [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}\n",
            encoding="utf-8",
        )
    path = tmp_path / "view.yaml"
    path.write_text(
        "view: stereo\n"
        "stereo:\n"
        "  views:\n"
        "    - {pair: H120, mode: straight, rectify_file: h120.yaml}\n"
        "    - {pair: H190, mode: raw}\n"
        "    - {pair: H190, mode: straight, rectify_file: h190.yaml}\n",
        encoding="utf-8",
    )
    video.configure(argparse.Namespace(view_configuration_file=path))
    views = video.view_configuration()["stereo"]["views"]
    assert views[0]["rectify"]["K"][0][0] == 1000.0
    assert "rectify" not in views[1]
    assert views[2]["rectify"]["K"][0][0] == 503.3
