"""page.screenshot() and elementHandle.screenshot() take keyword arguments or one puppeteer style options dict.

Self-contained (own browser, no server) so it can run on its own: pytest --noconftest tests/test_screenshot_options.py
"""
import asyncio
import base64

import pytest
from pyppeteer import launch
from pyppeteer.helpers import screenshot_options_to_kwargs

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
JPEG_MAGIC = b'\xff\xd8\xff'


def run_in_page(test):
    async def runner():
        browser = await launch(args=['--no-sandbox'])
        try:
            page = await browser.newPage()
            await page.setContent('<h1>Hello</h1>')
            return await test(page)
        finally:
            await browser.close()

    return asyncio.run(runner())


def test_options_dict_becomes_kwargs():
    options = {'path': 'example.jpg', 'type': 'jpeg', 'quality': 50}
    assert screenshot_options_to_kwargs(options) == {'path': 'example.jpg', 'type_': 'jpeg', 'quality': 50}
    # The caller's dict is left as it was
    assert options == {'path': 'example.jpg', 'type': 'jpeg', 'quality': 50}


def test_page_screenshot_keyword_path(tmp_path):
    target = tmp_path / 'example.png'
    result = run_in_page(lambda page: page.screenshot(path=str(target)))
    # With a path the image is streamed to the file and not also returned
    assert result == b''
    assert target.read_bytes().startswith(PNG_MAGIC)


def test_page_screenshot_options_dict(tmp_path):
    # The form the README used to show, and how puppeteer and pyppeteer 1.x are called
    target = tmp_path / 'example.png'
    result = run_in_page(lambda page: page.screenshot({'path': str(target)}))
    assert result == b''
    assert target.read_bytes().startswith(PNG_MAGIC)


def test_page_screenshot_options_dict_type_and_encoding():
    result = run_in_page(lambda page: page.screenshot({'type': 'jpeg', 'quality': 50, 'encoding': 'base64'}))
    assert base64.b64decode(result).startswith(JPEG_MAGIC)


def test_page_screenshot_options_dict_unknown_option():
    with pytest.raises(TypeError):
        run_in_page(lambda page: page.screenshot({'path': 'example.png', 'nosuchoption': True}))


def test_element_screenshot_options_dict(tmp_path):
    target = tmp_path / 'element.png'

    async def test(page):
        element = await page.J('h1')
        return await element.screenshot({'path': str(target)})

    result = run_in_page(test)
    assert result == b''
    assert target.read_bytes().startswith(PNG_MAGIC)
