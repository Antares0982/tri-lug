from types import SimpleNamespace

import pytest

from modules.tri_lug import TriLug
from modules.tri_lug_utils import header
from modules.tri_lug_utils.adapters import MockAdapter
from modules.tri_lug_utils.bridge_message import QQ, TG, BridgeMessage, BridgeUser
from modules.tri_lug_utils.tg_adapter import TelegramAdapter


async def test_configured_chat_controls_bridge(cfg):
    bridge = object.__new__(TriLug)
    bridge.do_init()
    assert isinstance(bridge._tg, TelegramAdapter)
    assert bridge._tg.chat_id == cfg.TriLugConfig.TG_CHAT_ID
    assert isinstance(bridge._qq, MockAdapter)
    assert isinstance(bridge._matrix, MockAdapter)

    update = SimpleNamespace(effective_chat=SimpleNamespace(id=-1))
    await bridge.stop_bridge(update, None)
    assert not bridge._router.paused
    update.effective_chat.id = cfg.TriLugConfig.TG_CHAT_ID
    await bridge.stop_bridge(update, None)
    assert bridge._router.paused
    await bridge.start_bridge(update, None)
    assert not bridge._router.paused


def test_only_enabled_adapters_require_settings(cfg, monkeypatch):
    monkeypatch.delattr(cfg.TriLugConfig, "TG_CHAT_ID")
    bridge = object.__new__(TriLug)
    with pytest.raises(ValueError, match=r"TriLugConfig\.TG_CHAT_ID"):
        bridge.do_init()

    monkeypatch.setattr(cfg.TriLugConfig, "TG_ENABLED", False, raising=False)
    bridge.do_init()
    assert isinstance(bridge._tg, MockAdapter)
    assert len(bridge.mark_handlers()) == 2


async def test_disabled_bridge_needs_no_other_settings(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "TriLugConfig", SimpleNamespace(ENABLED=False))
    bridge = object.__new__(TriLug)
    bridge.do_init()
    assert bridge.mark_handlers() == []
    await bridge.post_init(None)
    await bridge.do_stop()


def test_header_rewrites_use_framework_config(cfg, monkeypatch):
    msg = BridgeMessage(TG, "room", "1", BridgeUser(TG, "2", "Alice"))
    rules = [{"pattern": r"^\[TG\]", "repl": "[Telegram]", "target": QQ}]
    monkeypatch.setattr(cfg.TriLugConfig, "HEADER_REWRITES", rules, raising=False)
    header._rules.cache_clear()
    try:
        assert header.render_header(msg, QQ) == "[Telegram] Alice:"
        assert header.render_header(msg, TG) == "[TG] Alice:"
    finally:
        header._rules.cache_clear()
