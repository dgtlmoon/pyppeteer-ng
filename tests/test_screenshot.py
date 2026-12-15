#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import base64
import io
import tempfile
from pathlib import Path
from unittest import TestCase

from PIL import Image
from syncer import sync

from pyppeteer import launch

root_path = Path(__file__).resolve().parent
blank_png_path = root_path / 'blank_800x600.png'
blank_pdf_path = root_path / 'blank.pdf'


def same_image(png_bytes: bytes, sample_path: Path) -> bool:
    """Compare the pixels, not the file: browsers differ in the PNG chunks they write for the same picture."""
    with Image.open(io.BytesIO(png_bytes)) as result, Image.open(sample_path) as sample:
        return result.size == sample.size and result.convert('RGBA').tobytes() == sample.convert('RGBA').tobytes()


class TestScreenShot(TestCase):
    def setUp(self):
        self.browser = sync(launch(args=['--no-sandbox']))
        # A file of its own: tests run in parallel and shared one path in the tests folder
        self.target_dir = tempfile.TemporaryDirectory()
        self.target_path = Path(self.target_dir.name) / 'test.png'

    def tearDown(self):
        self.target_dir.cleanup()
        sync(self.browser.close())

    @sync
    async def test_screenshot(self):
        page = await self.browser.newPage()
        await page.goto('about:blank')
        options = {'path': str(self.target_path)}
        self.assertFalse(self.target_path.exists())
        await page.screenshot(**options)
        self.assertTrue(self.target_path.exists())

        self.assertTrue(same_image(self.target_path.read_bytes(), blank_png_path))

    @sync
    async def test_screenshot_binary(self):
        page = await self.browser.newPage()
        await page.goto('about:blank')
        result = await page.screenshot()
        self.assertTrue(same_image(result, blank_png_path))

    @sync
    async def test_screenshot_base64(self):
        page = await self.browser.newPage()
        await page.goto('about:blank')
        options = {'encoding': 'base64'}
        result = await page.screenshot(**options)
        self.assertTrue(same_image(base64.b64decode(result), blank_png_path))

    @sync
    async def test_screenshot_element(self):
        page = await self.browser.newPage()
        await page.setContent('<h1>Hello</h1>')
        element = await page.J('h1')
        options = {'path': str(self.target_path)}
        self.assertFalse(self.target_path.exists())
        await element.screenshot(**options)
        self.assertTrue(self.target_path.exists())

    @sync
    async def test_unresolved_mimetype(self):
        page = await self.browser.newPage()
        await page.goto('about:blank')
        options = {'path': 'example.unsupported'}
        with self.assertRaises(ValueError, msg='mime type: unsupported'):
            await page.screenshot(**options)


class TestPDF(TestCase):
    def setUp(self):
        self.browser = sync(launch(args=['--no-sandbox']))
        # A file of its own: tests run in parallel and shared one path in the tests folder
        self.target_dir = tempfile.TemporaryDirectory()
        self.target_path = Path(self.target_dir.name) / 'test.pdf'

    @sync
    async def test_pdf(self):
        page = await self.browser.newPage()
        await page.goto('about:blank')
        self.assertFalse(self.target_path.exists())
        await page.pdf(path=str(self.target_path))
        self.assertTrue(self.target_path.exists())
        self.assertTrue(self.target_path.stat().st_size >= 800)

    def tearDown(self):
        self.target_dir.cleanup()
        sync(self.browser.close())
