"""The US keyboard layout: every printable key carries the single character it types.

Self-contained (own browser, no server) so it can run on its own: pytest --noconftest tests/test_keyboard_layout.py
"""
import asyncio

from pyppeteer import launch
from pyppeteer.us_keyboard_layout import keyDefinitions


def test_single_character_definitions_type_themselves():
    # '(' and '<' were written as '\(' and '\<', a JavaScript escape that is two characters in Python
    for name, definition in keyDefinitions.items():
        if len(name) == 1 and name.isprintable():
            assert definition['key'] == name, f'key {name!r} is defined as typing {definition["key"]!r}'
    assert keyDefinitions['Comma']['shiftKey'] == '<'


def test_typing_brackets_and_angle_brackets():
    async def runner():
        browser = await launch(args=['--no-sandbox'])
        try:
            page = await browser.newPage()
            await page.setContent('<input id="text">')
            await page.focus('#text')
            await page.keyboard.type('a(b)c<d>e')
            await page.keyboard.down('Shift')
            await page.keyboard.press('Comma')
            await page.keyboard.up('Shift')
            return await page.evaluate('() => document.querySelector("#text").value')
        finally:
            await browser.close()

    assert asyncio.run(runner()) == 'a(b)c<d>e<'
