"""Telegram ↔ QQ ↔ Matrix message bridge.

The antares-bot module entry point: builds the three adapters around a shared
Router + IdMap, runs the hourly IdMap purge, and registers the Telegram
handlers (the bridged-group message handler plus /stop_bridge and
/start_bridge).

Each platform is independently switchable via its `*_ENABLED` config flag: a
disabled side gets a MockAdapter that only logs its outbound renders, so the
bot still runs (and the slash commands still work) with one or two sides wired.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from antares_bot.bot_logging import get_logger
from antares_bot.framework import command_callback_wrapper, msg_handle_wrapper
from antares_bot.module_base import TelegramBotModuleBase

from modules.config import TriLugConfig
from modules.tri_lug_utils.adapters import MockAdapter
from modules.tri_lug_utils.bridge_message import MATRIX, QQ, TG
from modules.tri_lug_utils.idmap import IdMap
from modules.tri_lug_utils.matrix_adapter import MatrixAdapter
from modules.tri_lug_utils.qq_adapter import QQAdapter
from modules.tri_lug_utils.qq_rabbitmq import RabbitMQQQTransport
from modules.tri_lug_utils.router import Router
from modules.tri_lug_utils.tg_adapter import TelegramAdapter

if TYPE_CHECKING:
    from antares_bot.context import RichCallbackContext
    from antares_bot.framework import CallbackBase
    from telegram import Update
    from telegram.ext import Application, BaseHandler

_LOGGER = get_logger(__name__)

# Single bridged room for now; multi-room support is a later config concern.
ROOM_KEY = "default"


class TriLug(TelegramBotModuleBase):
    def do_init(self) -> None:
        cfg = TriLugConfig
        self._enabled = cfg.get("ENABLED", True)
        if not self._enabled:
            return
        self._idmap = IdMap(cfg.require("DB_PATH"))
        self._dry_run = cfg.get("DRY_RUN", False)
        self._router = Router(self._idmap, dry_run=self._dry_run)
        self._purge_task: asyncio.Task | None = None
        self._tg = self._build_tg_adapter(cfg)
        self._qq = self._build_qq_adapter(cfg)
        self._matrix = self._build_matrix_adapter(cfg)
        for adapter in (self._tg, self._qq, self._matrix):
            self._router.register(adapter)

    def _build_tg_adapter(self, cfg: type[TriLugConfig]):
        """Real TelegramAdapter when enabled, else a MockAdapter so the bridge's
        TG side is detached: the bot still talks to Telegram for slash commands,
        but no group message is bridged in (handler not registered) or out (the
        mock only logs, never calls bot.send_*)."""
        if not cfg.get("TG_ENABLED", True):
            return MockAdapter(TG, ROOM_KEY)
        return TelegramAdapter(ROOM_KEY, cfg.require("TG_CHAT_ID"))

    def _build_qq_adapter(self, cfg: type[TriLugConfig]):
        """Real QQAdapter (RabbitMQ → relay → NapCat) when QQ_ENABLED, else a
        MockAdapter: no broker connection is opened and outbound renders are
        only logged."""
        if not cfg.get("QQ_ENABLED", False):
            return MockAdapter(QQ, ROOM_KEY)
        transport = RabbitMQQQTransport(
            host=cfg.require("RMQ_HOST"),
            port=cfg.require("RMQ_PORT"),
            user=cfg.require("RMQ_USER"),
            password=cfg.require("RMQ_PASS"),
            vhost=cfg.require("RMQ_VHOST"),
            cafile=cfg.require("RMQ_CAFILE"),
            certfile=cfg.require("RMQ_CERTFILE"),
            keyfile=cfg.require("RMQ_KEYFILE"),
            exchange=cfg.require("QQ_EXCHANGE"),
        )
        qq = QQAdapter(
            ROOM_KEY, cfg.require("QQ_GROUP_ID"), cfg.require("QQ_SELF_UIN"), transport
        )
        transport.bind_adapter(qq)
        return qq

    def _build_matrix_adapter(self, cfg: type[TriLugConfig]):
        """Real MatrixAdapter (appservice puppeting) when MATRIX_ENABLED, else a
        MockAdapter: no appservice listener is started and outbound renders are
        only logged."""
        if not cfg.get("MATRIX_ENABLED", False):
            return MockAdapter(MATRIX, ROOM_KEY)
        return MatrixAdapter(
            ROOM_KEY,
            homeserver=cfg.require("MATRIX_HS_URL"),
            server_name=cfg.require("MATRIX_SERVER_NAME"),
            as_id=cfg.require("MATRIX_AS_ID"),
            as_token=cfg.require("MATRIX_AS_TOKEN"),
            hs_token=cfg.require("MATRIX_HS_TOKEN"),
            bot_localpart=cfg.require("MATRIX_BOT_LOCALPART"),
            ghost_prefix=cfg.require("MATRIX_GHOST_PREFIX"),
            room_id=cfg.require("MATRIX_ROOM_ID"),
            listen_host=cfg.require("MATRIX_LISTEN_HOST"),
            listen_port=cfg.require("MATRIX_LISTEN_PORT"),
        )

    async def post_init(self, app: Application) -> None:
        if not self._enabled:
            _LOGGER.info("[tri_lug] disabled via config, not starting bridge")
            return
        if isinstance(self._tg, TelegramAdapter):
            self._tg.attach_app(app)
        await self._idmap.open()
        for adapter in (self._tg, self._qq, self._matrix):
            await adapter.start()
        await self._router.start()
        self._purge_task = asyncio.create_task(self._purge_loop())
        _LOGGER.info(
            "[tri_lug] bridge started (tg=%s, qq=%s, matrix=%s, dry_run=%s)",
            "real" if isinstance(self._tg, TelegramAdapter) else "mock",
            "real" if isinstance(self._qq, QQAdapter) else "mock",
            "real" if isinstance(self._matrix, MatrixAdapter) else "mock",
            self._dry_run,
        )

    async def _purge_loop(self) -> None:
        """Hourly: drop IdMap rows older than its TTL (24h)."""
        while True:
            try:
                await asyncio.sleep(3600)
                await self._idmap.purge_old()
            except asyncio.CancelledError:
                return
            except Exception:
                _LOGGER.exception("[tri_lug] idmap purge failed")

    def mark_handlers(self):
        # When the bridge is disabled the module is fully inert — no handlers,
        # so /stop_bridge and /start_bridge are not registered either.
        if not self._enabled:
            return []
        # Command handlers first so a bare "/stop_bridge" is consumed as a
        # command (one handler per group) instead of also being bridged. These
        # are always registered — slash commands keep working even when the TG
        # adapter is disabled.
        handlers: list[CallbackBase | BaseHandler] = [
            command_callback_wrapper(self.stop_bridge),
            command_callback_wrapper(self.start_bridge),
        ]
        # The bridge message handler only when the TG adapter is live; when
        # disabled there's no real adapter (hence no `matches`) and TG group
        # messages should not be bridged at all.
        if isinstance(self._tg, TelegramAdapter):
            handlers.append(
                msg_handle_wrapper(filters=self._tg.matches)(self._on_tg_message)
            )
        return handlers

    async def _on_tg_message(self, update: Update, context: RichCallbackContext):
        # Registered only when the TG adapter is live (see mark_handlers), so the
        # isinstance check also satisfies the type narrowing for on_update.
        if not self._enabled or not isinstance(self._tg, TelegramAdapter):
            return
        await self._tg.on_update(update)

    async def stop_bridge(self, update: Update, context: RichCallbackContext):
        """暂停消息桥接，直到进程重启或 /start_bridge。"""
        await self._toggle_bridge(update, paused=True)

    async def start_bridge(self, update: Update, context: RichCallbackContext):
        """恢复被 /stop_bridge 暂停的消息桥接。"""
        await self._toggle_bridge(update, paused=False)

    async def _toggle_bridge(self, update: Update, *, paused: bool) -> None:
        if not self._enabled:
            return
        chat = update.effective_chat
        if chat is None or chat.id != TriLugConfig.get("TG_CHAT_ID"):
            return
        self._router.set_paused(paused)

    async def do_stop(self) -> None:
        if not self._enabled:
            return
        if self._purge_task is not None:
            self._purge_task.cancel()
            self._purge_task = None
        await self._router.stop()
        for adapter in (self._tg, self._qq, self._matrix):
            await adapter.stop()
        await self._idmap.close()
