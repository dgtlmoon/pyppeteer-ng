"""What a page logs to its console must cost next to nothing when nobody listens for it."""
import asyncio
import logging

from pyppeteer import helpers
from syncer import sync

LINES = 200


async def tasks_made_while(page, script: str) -> int:
    loop = asyncio.get_event_loop()
    made = 0
    create_task = loop.create_task

    def counting(*args, **kwargs):
        nonlocal made
        made += 1
        return create_task(*args, **kwargs)

    loop.create_task = counting
    try:
        await page.evaluate(script)
        await page.evaluate('1')
        await asyncio.sleep(0.2)
    finally:
        del loop.create_task
    return made


@sync
async def test_unheard_console_lines_of_plain_values_make_no_tasks(isolated_page):
    made = await tasks_made_while(
        isolated_page, '() => { for (let i = 0; i < %d; i++) console.log("line", i, "of many"); }' % LINES
    )
    assert made < 10, f'{made} tasks for {LINES} console lines nobody listens to'


@sync
async def test_unheard_console_objects_are_released_with_one_call_each(isolated_page):
    released = []
    send = isolated_page._client.send

    def recording(method, params=None):
        if method == 'Runtime.releaseObject':
            released.append(params['objectId'])
        return send(method, params)

    isolated_page._client.send = recording
    try:
        made = await tasks_made_while(
            isolated_page, '() => { for (let i = 0; i < %d; i++) console.log("line", i, {a: i}); }' % LINES
        )
    finally:
        del isolated_page._client.send
    assert len(released) == LINES, 'every object the browser held for a message is released'
    assert made < LINES + 10, f'{made} tasks: more than the one send per object'
    assert not isolated_page._client._callbacks


@sync
async def test_console_messages_still_arrive_when_listened_for(isolated_page):
    messages = []
    isolated_page.on('console', lambda message: messages.append(message))
    await isolated_page.evaluate('() => console.log("hello", 5, {foo: "bar"})')
    await asyncio.sleep(0.2)
    assert [message.text for message in messages] == ['hello 5 JSHandle@object']
    assert await messages[0].args[2].jsonValue() == {'foo': 'bar'}


@sync
async def test_failing_to_release_an_object_of_a_page_that_has_gone_is_not_an_error(caplog):
    class GonePage:
        async def send(self, method, params):
            raise RuntimeError('Target closed')

    with caplog.at_level(logging.DEBUG, logger='pyppeteer'):
        await helpers.releaseObject(GonePage(), {'objectId': 'object-1'})
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
