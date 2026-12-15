#!/usr/bin/env python3
"""Used by test_bugs_and_leaks: a page logs far more than a pipe holds, the browser has to stay responsive."""
import asyncio

from pyppeteer import launch


async def main() -> None:
    # --enable-logging=stderr sends every console message to the browser's stderr, which pyppeteer pipes
    browser = await launch(args=['--no-sandbox', '--enable-logging=stderr', '--v=0'])
    try:
        page = await browser.newPage()
        # About 2MB of console output, a pipe holds 64KB
        await asyncio.wait_for(
            page.evaluate('() => { const line = "x".repeat(1000); for (let i = 0; i < 2000; i++) console.log(line); }'),
            20,
        )
        assert await asyncio.wait_for(page.evaluate('() => 1 + 1'), 20) == 2
    finally:
        await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
