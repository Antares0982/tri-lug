"""Shared fixtures and helpers for the network-free tri_lug test suite.

Everything here is stubbed: no RabbitMQ / NapCat / Matrix / Telegram, and the
Router's `sleep` is injected so the 3s pacing is asserted via recorded durations
rather than by blocking.
"""

from __future__ import annotations

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

# antares_bot reads its config once at import, before pytest fixtures run.
_TEST_CONFIG = """\
class BasicConfig:
    TOKEN = "000000:test"
    MASTER_ID = 1


class AntaresBotConfig:
    PIKA_LOGGER_ENABLED = False


class TriLugConfig:
    HEADER_REWRITES = []
"""

with TemporaryDirectory() as _dir, pytest.MonkeyPatch.context() as _patch:
    _path = Path(_dir) / "bot_cfg.py"
    _path.write_text(_TEST_CONFIG, encoding="utf-8")
    _patch.setenv("ANTARES_BOT_CONFIG", str(_path))
    from antares_bot import init_hooks

# The bridge also imports bot_cfg directly for header rewrites.
sys.modules["bot_cfg"] = init_hooks._user_cfg

from modules.tri_lug_utils.adapters import MockAdapter
from modules.tri_lug_utils.bridge_message import MATRIX, QQ, TG
from modules.tri_lug_utils.idmap import IdMap
from modules.tri_lug_utils.qq_adapter import QQTransport
from modules.tri_lug_utils.qq_rabbitmq import (
    RK_ACTION,
    RK_AVATAR_REQ,
    RabbitMQQQTransport,
)
from modules.tri_lug_utils.router import Router

ROOM = "default"
GROUP_ID = 222
SELF_UIN = 10000


def gif_bytes(frames: int = 1) -> bytes:
    """A structurally valid GIF with `frames` image descriptors.

    Hand-built rather than generated with an image library so the suite stays
    dependency-free, and so the *structure* (not just a magic-byte prefix) is
    what `media.is_animated_image` gets to walk. The pixel data is a real 1x1
    LZW stream, but nothing here has to decode — only parse."""
    header = b"GIF89a" if frames > 1 else b"GIF87a"
    # Logical screen descriptor: 1x1, no global colour table.
    out = [header, b"\x01\x00\x01\x00\x00\x00\x00"]
    for _ in range(frames):
        if frames > 1:
            # Graphic control extension (delay), only meaningful when animating.
            out.append(b"\x21\xf9\x04\x00\x0a\x00\x00\x00")
        # Image descriptor: 1x1 at 0,0, no local colour table.
        out.append(b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00")
        # LZW minimum code size, one sub-block, block terminator.
        out.append(b"\x02\x02\x4c\x01\x00")
    out.append(b"\x3b")  # trailer
    return b"".join(out)


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    return len(payload).to_bytes(4, "big") + ctype + payload + b"\x00\x00\x00\x00"


def png_bytes(*, animated: bool = False) -> bytes:
    """A PNG, optionally an APNG (an `acTL` chunk ahead of the first `IDAT`).
    CRCs are zeroed — the detector parses chunk framing, it does not verify."""
    out = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", b"\x00" * 13)]
    if animated:
        out.append(_png_chunk(b"acTL", b"\x00" * 8))
    out.append(_png_chunk(b"IDAT", b"\x00" * 4))
    return b"".join(out)


def webp_bytes(*, animated: bool = False) -> bytes:
    """A RIFF/WEBP file; when animated, an extended `VP8X` header with the
    ANIMATION flag (0x02) set."""
    if animated:
        body = b"VP8X" + (10).to_bytes(4, "little") + b"\x02" + b"\x00" * 9
    else:
        body = b"VP8 " + (8).to_bytes(4, "little") + b"\x00" * 8
    return b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body


class FakeQQTransport(QQTransport):
    """Records action calls and hands back a synthetic message_id."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._mid = 1000

    async def call_action(self, action: str, params: dict) -> dict | None:
        self.calls.append((action, params))
        self._mid += 1
        return {"message_id": self._mid}


def make_group_event(segments, user_id=456, message_id=789):
    """A OneBot11 group message event wrapping the given message segments."""
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": GROUP_ID,
        "user_id": user_id,
        "message_id": message_id,
        "sender": {"user_id": user_id, "nickname": "Alice", "card": "GroupAlice"},
        "message": segments,
    }


def make_text_event(text):
    """A minimal single-text-segment group event (no card on the sender)."""
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": GROUP_ID,
        "user_id": 456,
        "message_id": 789,
        "sender": {"user_id": 456, "nickname": "Alice"},
        "message": [{"type": "text", "data": {"text": text}}],
    }


@pytest.fixture
async def make_bridge():
    """Factory yielding (router, idmap, sleeps, {platform: MockAdapter}).

    A fresh in-memory IdMap + Router (sleep stubbed) wired to three mock
    adapters. All created bridges are torn down at the end of the test.
    """
    created: list[tuple[Router, IdMap]] = []

    async def _factory(dry_run=False):
        idmap = IdMap(":memory:")
        await idmap.open()
        sleeps: list[float] = []

        async def fake_sleep(d):
            sleeps.append(d)  # record but don't actually wait

        router = Router(idmap, dry_run=dry_run, send_gap_seconds=3.0, sleep=fake_sleep)
        adapters = {p: MockAdapter(p, ROOM) for p in (TG, QQ, MATRIX)}
        for a in adapters.values():
            router.register(a)
        await router.start()
        created.append((router, idmap))
        return router, idmap, sleeps, adapters

    yield _factory

    for router, idmap in created:
        await router.stop()
        await idmap.close()


@pytest.fixture
async def idmap():
    """A fresh, opened in-memory IdMap, closed on teardown."""
    im = IdMap(":memory:")
    await im.open()
    yield im
    await im.close()


@pytest.fixture
def make_qq_transport():
    """Factory for a test-wired RabbitMQQQTransport: no real connection; `_send`
    immediately fakes a NapCat action response so call_action resolves."""

    def _factory():
        t = RabbitMQQQTransport(
            host="x",
            port=0,
            user="",
            password="",
            vhost="/",
            cafile="",
            certfile="",
            keyfile="",
        )
        t._exchange = object()  # sentinel so call_action doesn't early-return
        t.published = []

        async def fake_send(routing_key, payload):
            t.published.append((routing_key, payload))
            if routing_key == RK_ACTION:
                await t._dispatch(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "echo": payload["echo"],
                        "data": {"message_id": 555},
                    }
                )
            elif routing_key == RK_AVATAR_REQ:
                # No avatar bytes in this stub; resolve the RPC promptly so the
                # background fetch doesn't linger.
                await t._dispatch({"echo": payload["echo"]})

        t._send = fake_send
        return t

    return _factory
