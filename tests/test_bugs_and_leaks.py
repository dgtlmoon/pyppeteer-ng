"""Regression tests for bugs and leaks found by reading the code, each failed before its fix."""
import asyncio
import base64
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pyppeteer.errors import TimeoutError
from pyppeteer.events import Events
from pyppeteer.helpers import valueFromRemoteObject, waitForEvent
from pyppeteer.launcher import BrowserRunner, waitForWSEndpoint
from pyppeteer.task_queue import TaskQueue
from syncer import sync

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'


def listener_count(emitter, event) -> int:
    return len(emitter.listeners(event))


@sync
async def test_waitForRequest_timeout_removes_its_listener(isolated_page, server):
    manager = isolated_page._frameManager.networkManager
    before = listener_count(manager, Events.NetworkManager.Request)
    for _ in range(3):
        with pytest.raises(TimeoutError):
            await isolated_page.waitForRequest('http://never.requested/', timeout=50)
    assert listener_count(manager, Events.NetworkManager.Request) == before


@sync
async def test_waitForEvent_cancelled_removes_its_listener(isolated_page):
    before = listener_count(isolated_page, 'console')
    waiting = waitForEvent(isolated_page, 'console', lambda _: True, 0, asyncio.get_event_loop())
    assert listener_count(isolated_page, 'console') == before + 1
    waiting.cancel()
    await asyncio.sleep(0)
    assert listener_count(isolated_page, 'console') == before


@sync
async def test_waitForTarget_timeout_removes_its_listeners(shared_browser):
    before = (
        listener_count(shared_browser, Events.Browser.TargetCreated),
        listener_count(shared_browser, Events.Browser.TargetChanged),
    )
    with pytest.raises(asyncio.TimeoutError):
        await shared_browser.waitForTarget(lambda target: False, timeout=50)
    assert before == (
        listener_count(shared_browser, Events.Browser.TargetCreated),
        listener_count(shared_browser, Events.Browser.TargetChanged),
    )


@sync
async def test_interception_bookkeeping_is_emptied(isolated_page, server):
    manager = isolated_page._frameManager.networkManager
    await isolated_page.setRequestInterception(True)
    isolated_page.on('request', lambda request: asyncio.ensure_future(request.continue_()))
    for _ in range(3):
        await isolated_page.goto(server / 'one-style.html')
    await isolated_page.goto(server.empty_page)
    assert manager._requestIdToRequestWillBeSent == {}
    assert manager._requestIdToInterceptionId == {}
    assert manager._requestIdToRequest == {}


def test_unserializable_values_are_returned():
    assert valueFromRemoteObject({'type': 'number', 'unserializableValue': 'Infinity'}) == math.inf
    assert valueFromRemoteObject({'type': 'number', 'unserializableValue': '-Infinity'}) == -math.inf
    assert valueFromRemoteObject({'type': 'number', 'value': 3}) == 3


@sync
async def test_evaluate_returns_infinity(isolated_page):
    assert await isolated_page.evaluate('() => Infinity') == math.inf
    assert await isolated_page.evaluate('() => -Infinity') == -math.inf


@sync
async def test_task_queue_gives_the_error_to_its_caller_and_keeps_going():
    queue = TaskQueue()

    async def fails():
        raise ValueError('boom')

    async def works():
        return 'ok'

    first = queue.post_task(fails())
    second = queue.post_task(works())
    with pytest.raises(ValueError):
        await first
    assert await second == 'ok'


@sync
async def test_screenshot_base64_with_path_writes_the_image(isolated_page, tmp_path):
    target = tmp_path / 'shot.png'
    result = await isolated_page.screenshot(path=str(target), encoding='base64')
    assert base64.b64decode(result).startswith(PNG_MAGIC)
    assert target.read_bytes().startswith(PNG_MAGIC)


@sync
async def test_screenshot_error_reaches_the_caller(isolated_page, tmp_path):
    with pytest.raises(OSError):
        await isolated_page.screenshot(path=str(tmp_path / 'no-such-folder' / 'shot.png'))


@sync
async def test_pdf_options_dict(isolated_page, tmp_path):
    target = tmp_path / 'page.pdf'
    await isolated_page.pdf({'path': str(target)})
    assert target.read_bytes().startswith(b'%PDF')


@sync
async def test_wait_for_file_chooser(isolated_page, tmp_path):
    upload = tmp_path / 'upload.txt'
    upload.write_text('hello')
    await isolated_page.setContent('<input type=file>')
    chooser, _ = await asyncio.gather(isolated_page.waitForFileChooser(), isolated_page.click('input'))
    assert chooser.isMultiple is False
    await chooser.accept([str(upload)])
    assert await isolated_page.evaluate('() => document.querySelector("input").files[0].name') == 'upload.txt'


@sync
async def test_wait_for_file_chooser_times_out(isolated_page):
    with pytest.raises(TimeoutError):
        await isolated_page.waitForFileChooser(timeout=50)
    assert isolated_page._fileChooserInterceptors == set()


def test_launch_timeout_is_enforced():
    # A process that keeps printing but never announces a DevTools endpoint
    proc = subprocess.Popen(
        [sys.executable, '-u', '-c', 'import time\nwhile True:\n    print("starting"); time.sleep(0.02)'],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        started = time.perf_counter()
        with pytest.raises(TimeoutError):
            waitForWSEndpoint(proc, 300, 'test')
        assert time.perf_counter() - started < 5
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def test_browser_output_is_drained():
    """A launched browser that logs more than a pipe holds must not stall."""
    script = Path(__file__).parent / 'noisy_browser.py'
    env = dict(os.environ, PYTHONPATH=str(script.parent.parent))  # this checkout, not an installed copy
    result = subprocess.run(
        [sys.executable, str(script)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60, env=env
    )
    assert result.returncode == 0, result.stdout.decode()[-2000:]


def test_kill_does_not_wait_for_the_browsers_children():
    """A child of the browser can keep its output pipe open after the browser itself is gone."""
    fake_browser = (
        'import subprocess, sys, time\n'
        'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
        'print("DevTools listening on ws://127.0.0.1:1/devtools/browser/x", flush=True)\n'
        'time.sleep(60)\n'
    )
    runner = BrowserRunner(sys.executable, ['-c', fake_browser])
    runner.start()
    waitForWSEndpoint(runner.proc, 10_000, 'test')
    runner._start_reading_output()
    time.sleep(0.2)
    started = time.perf_counter()
    runner.kill()
    assert time.perf_counter() - started < 3
    assert runner.proc.poll() is not None
