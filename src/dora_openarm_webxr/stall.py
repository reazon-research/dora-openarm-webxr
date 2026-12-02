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

"""Log what every thread is doing when the event loop stops turning.

WebRTC, the HUD socket and the dora inputs all share one asyncio loop, so
anything that blocks it freezes the video and makes dora drop inputs
("Discarding event ... due to queue size limit"). A watchdog thread notices
the loop's heartbeat going quiet and prints every thread's stack, which names
the blocking call.
"""

import asyncio
import sys
import threading
import time
import traceback

# Seconds without a heartbeat before the stacks are printed; printed again at
# the later marks if the loop is still stuck, to show whether it moved.
REPORT_AFTER_S = (0.5, 2.0)
_BEAT_S = 0.05
_STACK_DEPTH = 10


def start() -> asyncio.Task:
    """Watch the running loop; keep the returned task referenced."""
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    beat = [time.monotonic()]

    async def heartbeat():
        while True:
            beat[0] = time.monotonic()
            await asyncio.sleep(_BEAT_S)

    def watch():
        reported = 0
        stalled_since = 0.0
        while not loop.is_closed():
            time.sleep(_BEAT_S)
            last = beat[0]
            quiet = time.monotonic() - last
            if reported < len(REPORT_AFTER_S) and quiet > REPORT_AFTER_S[reported]:
                stalled_since = last
                reported += 1
                print(
                    _stacks(f"event loop stalled for {quiet:.1f} s", loop_thread),
                    flush=True,
                )
            elif reported and quiet < _BEAT_S * 4:
                print(
                    f"event loop running again after {last - stalled_since:.1f} s",
                    flush=True,
                )
                reported = 0

    task = loop.create_task(heartbeat())
    threading.Thread(target=watch, name="loop-watchdog", daemon=True).start()
    return task


def _stacks(title: str, loop_thread: int) -> str:
    frames = sys._current_frames()
    lines = [f"{title}; threads:"]
    for thread in threading.enumerate():
        frame = frames.get(thread.ident)
        if frame is None or thread.name == "loop-watchdog":
            continue
        mark = " (event loop)" if thread.ident == loop_thread else ""
        lines.append(f"--- {thread.name}{mark}")
        for entry in traceback.format_stack(frame)[-_STACK_DEPTH:]:
            lines.extend("  " + line for line in entry.rstrip().splitlines())
    return "\n".join(lines)
