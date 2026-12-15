"""Pages that are hard on a browser client: very tall, never still, spinning, or replacing their own document.

Each is a situation a long-running page monitor met in production. They are kept here so the calls
such a client depends on (full page and beyond-viewport screenshots, pausing a page's scripts,
terminating a runaway script, reading a page that navigates again) keep working.
"""
import asyncio
import base64
import io
import time

import pytest
from PIL import Image
from pyppeteer import launch
from pyppeteer.errors import NetworkError, TimeoutError
from syncer import sync

RED, GREEN, BLUE, BLACK = (255, 0, 0), (0, 255, 0), (0, 0, 255), (0, 0, 0)
PAGE_HEIGHT = 30000


def demanding(server, name: str) -> str:
    return f'{server.base}/demanding/{name}'


def pixels(image_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(image_bytes)).convert('RGB')


@pytest.mark.timeout(60)
@sync
async def test_full_page_screenshot_of_a_very_tall_page_that_never_stops_animating(isolated_page, server):
    await isolated_page.goto(demanding(server, 'tall_animated.html'))
    assert await isolated_page.evaluate('document.documentElement.scrollHeight') == PAGE_HEIGHT

    image = pixels(await isolated_page.screenshot(fullPage=True))

    assert image.size == (800, PAGE_HEIGHT)
    assert [image.getpixel((400, y)) for y in (5000, 15000, 29000)] == [RED, GREEN, BLUE]
    assert image.getpixel((400, 20)) == BLACK, 'the fixed header is at the top'
    assert image.getpixel((400, 15020)) == GREEN, 'and is not repeated further down'
    # the page is still alive and where it was
    assert await isolated_page.evaluate('[window.scrollY, window.innerHeight]') == [0, 600]
    assert 'The tall page text is here' in await isolated_page.content


@sync
async def test_a_band_far_below_the_viewport_is_captured_without_resizing_or_scrolling(isolated_page, server):
    version = await isolated_page.browser.version()
    if int(version.split('/')[1].split('.')[0]) < 87:
        pytest.skip(f'captureBeyondViewport needs Chrome 87 or newer, this is {version}')
    await isolated_page.goto(demanding(server, 'tall_animated.html'))
    # As page.screenshot() does: a tab in the background is not painted
    await isolated_page._client.send('Target.activateTarget', {'targetId': isolated_page._target._targetId})
    bands = []
    for y in (0, 10000, 20000):
        result = await isolated_page._client.send(
            'Page.captureScreenshot',
            {
                'format': 'jpeg',
                'quality': 60,
                'captureBeyondViewport': True,
                'clip': {'x': 0, 'y': y, 'width': 800, 'height': 10000, 'scale': 1},
            },
        )
        bands.append(pixels(base64.b64decode(result['data'])))

    assert [band.size for band in bands] == [(800, 10000)] * 3
    for band, colour in zip(bands, (RED, GREEN, BLUE)):
        seen = band.getpixel((400, 5000))
        assert all(abs(a - b) < 60 for a, b in zip(seen, colour)), f'{seen} is not {colour}'
    assert await isolated_page.evaluate('[window.scrollY, window.innerHeight]') == [0, 600]


@pytest.mark.timeout(60)
@sync
async def test_screenshot_with_the_pages_scripts_held_still(isolated_page, server):
    await isolated_page.goto(demanding(server, 'tall_animated.html'))
    await isolated_page._client.send('Emulation.setScriptExecutionDisabled', {'value': True})
    try:
        image = pixels(await isolated_page.screenshot(fullPage=True))
    finally:
        await isolated_page._client.send('Emulation.setScriptExecutionDisabled', {'value': False})

    assert image.size == (800, PAGE_HEIGHT)
    # the timer may not have fired once before the scripts were held, so there may be no count yet
    ticks = await isolated_page.evaluate('window.ticks || 0')
    await isolated_page.waitForFunction(f'(window.ticks || 0) > {ticks}', timeout=5000)


@pytest.mark.timeout(90)  # several 30000px images, slow on a small machine
@sync
async def test_many_screenshots_of_a_tall_page_do_not_pile_up_calls(isolated_page, server):
    await isolated_page.goto(demanding(server, 'tall_animated.html'))
    connection = isolated_page._client._connection
    for _ in range(3):
        assert len(await isolated_page.screenshot(fullPage=True, type_='jpeg', quality=40)) > 10_000
    assert not isolated_page._client._callbacks
    assert not connection._callbacks


@sync
async def test_a_page_that_spins_forever_is_given_up_on_and_then_read():
    """Its load event fires, then a script holds the renderer: every call that runs script queues behind it."""
    browser = await launch(args=['--no-sandbox'], protocolTimeout=1500)
    try:
        page = await browser.newPage()
        await page.setContent(
            '<p>The spinning page text is here</p>'
            '<script>setTimeout(() => { while (true) {} }, 100)</script>'
        )
        await asyncio.sleep(0.4)

        started = time.perf_counter()
        with pytest.raises(TimeoutError):
            await page.evaluate('1 + 1')
        assert time.perf_counter() - started < 5

        # a caller with a deadline of its own gives up sooner; that used to break the connection
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(page.evaluate('1 + 1'), timeout=0.2)

        await page._client.send('Runtime.terminateExecution')
        assert await page.evaluate('1 + 1') == 2
        assert 'The spinning page text is here' in await page.content
        assert len(await page.screenshot()) > 1000

        # and the browser's other pages were never affected
        other = await browser.newPage()
        assert await other.evaluate('6 * 7') == 42
    finally:
        await browser.close()


@sync
async def test_a_page_that_replaces_its_document_several_times_is_read_at_the_end(isolated_page, server):
    await isolated_page.goto(demanding(server, 'hop.html?n=3'))

    deadline = time.perf_counter() + 10
    late_text = None
    while late_text is None and time.perf_counter() < deadline:
        try:
            late_text = await isolated_page.evaluate('(document.querySelector("#late") || {}).textContent || null')
        except NetworkError:
            pass  # the document asked was replaced before it answered: an error, never a hang
        await asyncio.sleep(0.05)

    assert late_text == 'Rendered late by script'
    assert isolated_page.url.endswith('/demanding/final.html')
    assert 'The final document text is here' in await isolated_page.content


@sync
async def test_a_page_that_navigates_on_from_its_load_event_does_not_hang_goto(isolated_page, server):
    started = time.perf_counter()
    await isolated_page.goto(demanding(server, 'onload_redirect.html'), timeout=5000)
    assert time.perf_counter() - started < 5

    await isolated_page.waitForSelector('#late', timeout=5000)
    assert await isolated_page.title == 'Final document'


@sync
async def test_a_very_long_document_comes_back_whole(isolated_page):
    """Several megabytes in one protocol answer."""
    await isolated_page.setContent('<div id="rows"></div>')
    await isolated_page.evaluate(
        '''() => {
            const rows = [];
            for (let i = 0; i < 60000; i++) rows.push(`<p>Row ${i} ${'x'.repeat(60)}</p>`);
            document.querySelector('#rows').innerHTML = rows.join('');
        }'''
    )
    content = await isolated_page.content
    assert len(content) > 4_000_000
    assert 'Row 0 ' in content and 'Row 59999 ' in content
    assert await isolated_page.evaluate('document.querySelectorAll("#rows p").length') == 60000
