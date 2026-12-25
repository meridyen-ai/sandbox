"""Only as many Python runs at once as the container's memory holds; the rest
wait in a short queue or are told the service is busy."""
from __future__ import annotations

import asyncio
import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from sandbox.core.exceptions import SandboxError
from sandbox.execution import python_executor as pe
from sandbox.execution.base import ExecutionContext


def slow_child(code, input_data, allowed, mem, timeout, output, writer, workdir):
    time.sleep(0.5)
    pe._send_result(writer, {"status": "success", "variables": {}})


@pytest.fixture
def slow_runs(monkeypatch):
    monkeypatch.setattr(pe, "_execute_confined", slow_child)


async def run(executor):
    return await executor.execute(ExecutionContext(), code="x = 1")


async def watch_peak(tasks):
    peak = 0
    while not all(t.done() for t in tasks):
        peak = max(peak, len(multiprocessing.active_children()))
        await asyncio.sleep(0.02)
    return peak


async def test_runs_at_once_are_capped(slow_runs, monkeypatch):
    monkeypatch.setenv("SANDBOX_PYTHON_MAX_CONCURRENT", "2")
    executor = pe.PythonExecutor()
    tasks = [asyncio.create_task(run(executor)) for _ in range(6)]
    assert await watch_peak(tasks) == 2
    assert all(t.result().is_success() for t in tasks)


async def test_a_full_queue_answers_busy(slow_runs, monkeypatch):
    monkeypatch.setenv("SANDBOX_PYTHON_MAX_CONCURRENT", "1")
    monkeypatch.setenv("SANDBOX_PYTHON_QUEUE_LIMIT", "1")
    executor = pe.PythonExecutor()
    running = [asyncio.create_task(run(executor)) for _ in range(2)]
    await asyncio.sleep(0.1)
    with pytest.raises(SandboxError) as refused:
        await run(executor)
    assert refused.value.error_code == "SandboxBusy"
    await asyncio.gather(*running)


async def test_a_run_does_not_need_the_default_thread_pool(slow_runs):
    release = threading.Event()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    held = loop.run_in_executor(None, release.wait, 20)
    try:
        result = await asyncio.wait_for(run(pe.PythonExecutor()), 5)
        assert result.is_success()
    finally:
        release.set()
        await held


async def test_an_abandoned_run_is_killed(monkeypatch):
    def hang(*args):
        time.sleep(30)

    monkeypatch.setattr(pe, "_execute_confined", hang)
    executor = pe.PythonExecutor()
    task = asyncio.create_task(run(executor))
    await asyncio.sleep(0.5)
    task.cancel()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
    assert multiprocessing.active_children() == []


@pytest.mark.parametrize(
    "limit, run_mb, expected",
    [("8589934592", 512, 8), ("2147483648", 512, 2), ("536870912", 512, 1)],
)
def test_the_cap_follows_the_container_memory(tmp_path, monkeypatch, limit, run_mb, expected):
    monkeypatch.delenv("SANDBOX_PYTHON_MAX_CONCURRENT", raising=False)
    path = tmp_path / "memory.max"
    path.write_text(limit)
    monkeypatch.setattr("sandbox.core.memory._CGROUP_MEMORY_FILES", (str(path),))
    assert pe.python_slots(run_mb) == expected
