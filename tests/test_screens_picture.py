# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A pop-up picture (a route map, #30) on a protocol 2 screen: the doorbell layout with one JPEG frame, back to the
page it covered on a tap or the screen's timeout, and taken down by the engine if the screen never says so."""
import asyncio
import io

import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_screens import sample  # noqa: F401
from test_screens_p2 import linked

from homespeak.screens import engine as engine_mod
from homespeak.screens import p2
from homespeak.screens.model import ScreenError
from homespeak.screens.render import PICTURE_PAGE
from homespeak.screens.service import Control


def jpeg(w=800, h=480):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 90, 200)).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


async def stop(eng):
    for task in eng.stop():
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_picture_shows_as_doorbell_layout_then_tap_goes_back(tmp_path):
    eng, bus, link = await linked(tmp_path)
    await eng.show("voice_dev", "climate")
    link.out.clear()
    pic = jpeg()
    r = await eng.show_picture("voice_dev", pic, "Maple Middle School", 75)
    assert r == {"ok": True, "page": PICTURE_PAGE}
    msgs = link.msgs()
    layout = [m for m in msgs if m[0] == p2.LAYOUT][-1]
    assert layout[3] == p2.DOORBELL and layout[4] == "Maple Middle School" and layout[6] == [75]
    frames = [m for m in msgs if m[0] == p2.FRAME]
    assert b"".join(m[4] for m in frames) == pic
    assert eng.live["voice_dev"]["page"] == PICTURE_PAGE

    # the screen's tap (or its own timeout) sends bExit with the doorbell card's name
    scr = link.screen if hasattr(link, "screen") else eng.p2links["voice_dev"].screen
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, "cardDoorbell", "bExit"]))
    assert eng.live["voice_dev"]["page"] == "climate"
    assert "picture" not in eng.live["voice_dev"]
    await stop(eng)


async def test_picture_taken_down_if_the_screen_never_closes_it(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "PICTURE_GRACE_S", 0)
    eng, bus, link = await linked(tmp_path)
    await eng.show("voice_dev", "climate")
    await eng.show_picture("voice_dev", jpeg(), "Map", 5)
    task = eng._picture_tasks["voice_dev"]
    monkeypatch.setattr(asyncio, "sleep", _instant(asyncio.sleep))
    await task
    assert eng.live["voice_dev"]["page"] == "climate"
    await stop(eng)


def _instant(real_sleep):
    async def sleep(_s, *a, **k):
        await real_sleep(0)
    return sleep


async def test_sleep_timeout_leaves_the_picture_alone(tmp_path):
    eng, bus, link = await linked(tmp_path)
    await eng.show_picture("voice_dev", jpeg(), "Map", 60)
    scr = eng.p2links["voice_dev"].screen
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, scr.page_id]))
    assert eng.live["voice_dev"]["page"] == PICTURE_PAGE
    await stop(eng)


async def test_picture_refused_over_the_doorbell_offline_or_not_a_jpeg(tmp_path):
    eng, bus, link = await linked(tmp_path)
    with pytest.raises(ScreenError):
        await eng.show_picture("voice_dev", b"not a jpeg", "Map", 60)
    await eng.ring("voice_dev")
    with pytest.raises(ScreenError, match="doorbell"):
        await eng.show_picture("voice_dev", jpeg(), "Map", 60)
    eng.live["voice_dev"]["online"] = False
    with pytest.raises(ScreenError, match="online"):
        await eng.show_picture("voice_dev", jpeg(), "Map", 60)
    await stop(eng)


async def test_control_api_picture_route(tmp_path):
    eng, bus, link = await linked(tmp_path)
    control = Control(eng, token="t")
    from aiohttp import web
    app = web.Application(middlewares=[control._guard])
    app.router.add_post("/picture", control.picture)
    async with TestClient(TestServer(app)) as client:
        r = await client.post("/picture", params={"name": "voice_dev", "caption": "Map", "timeout": "60"},
                              data=jpeg(), headers={"Authorization": "Bearer t"})
        assert r.status == 200 and (await r.json())["ok"]
        r = await client.post("/picture", params={"name": "nope"}, data=jpeg(), headers={"Authorization": "Bearer t"})
        assert r.status == 422
        r = await client.post("/picture", params={"name": "voice_dev"}, data=jpeg())
        assert r.status == 401
    await stop(eng)
