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
import time

from dora_openarm_webxr import stall


def _block_the_loop():
    time.sleep(0.5)


def test_stall_names_the_blocking_call(monkeypatch, capsys):
    monkeypatch.setattr(stall, "REPORT_AFTER_S", (0.2,))

    async def main():
        task = stall.start()
        await asyncio.sleep(0.1)
        _block_the_loop()
        await asyncio.sleep(0.3)
        task.cancel()

    asyncio.run(main())
    out = capsys.readouterr().out
    assert "event loop stalled for" in out
    assert "(event loop)" in out
    assert "_block_the_loop" in out
    assert "event loop running again after" in out


def test_no_report_while_the_loop_turns(monkeypatch, capsys):
    monkeypatch.setattr(stall, "REPORT_AFTER_S", (0.2,))

    async def main():
        task = stall.start()
        await asyncio.sleep(0.5)
        task.cancel()

    asyncio.run(main())
    assert "stalled" not in capsys.readouterr().out
