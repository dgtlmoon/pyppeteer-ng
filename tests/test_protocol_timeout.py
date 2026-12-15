"""A browser that stops answering, a send that fails and a handler that raises must each cost one call, not the connection."""
import asyncio
import subprocess
import sys
import time

import pytest
from pyppeteer import launch
from pyppeteer.connection import DEFAULT_PROTOCOL_TIMEOUT
from pyppeteer.errors import TimeoutError
from pyppeteer.launcher import waitForWSEndpoint
from syncer import sync

LAUNCH_ARGS = ['--no-sandbox']
NEVER_ANSWERS = '() => new Promise(() => {})'


def test_the_default_is_two_minutes():
    assert DEFAULT_PROTOCOL_TIMEOUT == 120_000


@sync
async def test_a_call_the_browser_never_answers_times_out():
    browser = await launch(args=LAUNCH_ARGS, protocolTimeout=400)
    try:
        page = await browser.newPage()
        started = time.perf_counter()
        with pytest.raises(TimeoutError, match=r'Runtime\.callFunctionOn.*400ms'):
            await page.evaluate(NEVER_ANSWERS)
        assert 0.3 < time.perf_counter() - started < 3
        # only that call is given up on, the page and the connection carry on
        assert await page.evaluate('1 + 1') == 2
        assert not page._client._callbacks
    finally:
        await browser.close()


@sync
async def test_a_slow_call_inside_the_timeout_is_left_alone():
    browser = await launch(args=LAUNCH_ARGS, protocolTimeout=3000)
    try:
        page = await browser.newPage()
        assert await page.evaluate('() => new Promise(resolve => setTimeout(() => resolve(7), 700))') == 7
        assert await page.evaluate('() => new Promise(resolve => setTimeout(() => resolve(8), 700))') == 8
    finally:
        await browser.close()


@sync
async def test_zero_waits_forever():
    browser = await launch(args=LAUNCH_ARGS, protocolTimeout=0)
    try:
        page = await browser.newPage()
        assert browser._connection._protocolTimeoutHandle is None
        with pytest.raises(asyncio.TimeoutError) as raised:
            await asyncio.wait_for(page.evaluate(NEVER_ANSWERS), timeout=0.5)
        assert not isinstance(raised.value, TimeoutError)
    finally:
        await browser.close()


@sync
async def test_an_answer_to_a_call_its_caller_gave_up_on_is_dropped(isolated_page):
    """asyncio.wait_for cancels the call; its answer arriving later used to dispose the connection."""
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            isolated_page.evaluate('() => new Promise(resolve => setTimeout(resolve, 300))'), timeout=0.05
        )
    await asyncio.sleep(0.6)
    assert await isolated_page.evaluate('1 + 1') == 2
    assert isolated_page._client._connection._connected


@sync
async def test_a_handler_that_raises_loses_one_event_not_the_connection(isolated_page):
    def broken_handler(_message):
        raise ValueError('handler bug')

    isolated_page.on('console', broken_handler)
    await isolated_page.evaluate('console.log("hello")')
    await asyncio.sleep(0.2)
    assert await isolated_page.evaluate('1 + 1') == 2
    assert isolated_page._client._connection._connected


@sync
async def test_a_call_that_cannot_be_written_fails_instead_of_waiting():
    browser = await launch(args=LAUNCH_ARGS, protocolTimeout=0)
    try:
        page = await browser.newPage()
        browser._connection._transport._socket_open = False  # what a dropped socket leaves behind
        with pytest.raises(Exception) as raised:
            await asyncio.wait_for(page.evaluate('1 + 1'), timeout=5)
        assert not isinstance(raised.value, asyncio.TimeoutError), 'the call was never failed'
    finally:
        await browser.close()


@sync
async def test_parameters_that_cannot_be_sent_fail_only_that_call(isolated_page):
    with pytest.raises(TypeError):
        await asyncio.wait_for(isolated_page._client.send('Runtime.evaluate', {'expression': object()}), timeout=5)
    assert await isolated_page.evaluate('1 + 1') == 2


@pytest.mark.parametrize(
    'endpoint',
    ['ws://127.0.0.1:9222/devtools/browser/0a1b-2c3d', 'ws://[::1]:9222/devtools/browser/0a1b-2c3d'],
    ids=['ipv4', 'ipv6'],
)
def test_the_endpoint_a_browser_announces_is_read_whole(endpoint):
    """A browser that listens on IPv6 only was given the endpoint "ws://", which nothing can connect to."""
    fake_browser = subprocess.Popen(
        [sys.executable, '-c', f'print("some other line"); print("DevTools listening on {endpoint}")'],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        assert waitForWSEndpoint(fake_browser, 10_000, 'test') == endpoint
    finally:
        fake_browser.wait()
        fake_browser.stdout.close()
