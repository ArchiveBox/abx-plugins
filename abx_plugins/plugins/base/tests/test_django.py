"""Exercise bounded replay streaming with real files and executor work."""

import asyncio
import sys

import pytest

from abx_plugins.plugins.base.django import (
    RangedFileReader,
    _stream_ranged_file_async,
)


@pytest.mark.parametrize("size", [0, 1, 65536, 65537])
def test_completed_range_does_not_schedule_an_eof_read(tmp_path, size):
    payload = tmp_path / "capture.bin"
    content = bytes(range(256)) * 257
    payload.write_bytes(content)
    source = payload.open("rb")
    reader = RangedFileReader(source, start=7, stop=7 + size)
    calls = []

    def observe(code, offset):
        calls.append(code)

    # Observe the real executor submissions, without replacing the stream,
    # filesystem, or asyncio. A known range needs one read per body chunk and
    # one close, never another round trip merely to rediscover its boundary.
    tool_id = next(tool for tool in range(6) if sys.monitoring.get_tool(tool) is None)
    sys.monitoring.use_tool_id(tool_id, "range-executor-calls")
    sys.monitoring.register_callback(tool_id, sys.monitoring.events.PY_START, observe)
    sys.monitoring.set_local_events(
        tool_id,
        asyncio.to_thread.__code__,
        sys.monitoring.events.PY_START,
    )

    async def consume():
        return b"".join([chunk async for chunk in _stream_ranged_file_async(reader)])

    try:
        assert asyncio.run(consume()) == content[7 : 7 + size]
        assert source.closed
        assert len(calls) == (size + reader.block_size - 1) // reader.block_size + 1
    finally:
        sys.monitoring.set_local_events(tool_id, asyncio.to_thread.__code__, 0)
        sys.monitoring.register_callback(tool_id, sys.monitoring.events.PY_START, None)
        sys.monitoring.free_tool_id(tool_id)
        source.close()
