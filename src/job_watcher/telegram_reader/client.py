"""Narrow Telegram client boundary. Unlisted bodies never enter the application."""

import asyncio
from datetime import datetime
from math import ceil
import re
from typing import Protocol

from pydantic import Field, field_validator
from telethon import events, errors, utils
from telethon.tl.types import User, Channel, Chat

from job_watcher.config_live import LiveConfig
from job_watcher.contracts.base import WireModel, utc_timestamp
from job_watcher.contracts.publications import PublicationInput


class SourceError(RuntimeError):
    def __init__(self, code, retry_after=0, terminal=False, *, premium=False, cooling_down=False):
        super().__init__(code)
        self.code, self.retry_after, self.terminal = code, retry_after, terminal
        self.premium, self.cooling_down = premium, cooling_down


class TelegramMessage(WireModel):
    id: int = Field(gt=0)
    peer_id: int
    text: str = Field(repr=False)
    publication_url: str | None = None
    published_at: datetime | None = None
    edited_at: datetime | None = None
    links: list[str] = Field(default_factory=list)

    @field_validator("published_at", "edited_at")
    @classmethod
    def time(cls, value):
        return utc_timestamp(value) if value is not None else None


class TelegramSourceClient(Protocol):
    def cooldown_seconds(self): ...
    async def connect(self): ...
    async def account_id(self): ...
    async def resolve_source(self, address): ...
    async def latest_message_id(self, peer_id): ...
    def iter_history(self, peer_id, after_id, through_id, page_size): ...
    async def get_messages(self, peer_id, ids): ...
    def incoming_updates(self): ...


def allowed_source(config, peer_id):
    for source in config.sources:
        if source.enabled and source.collection_reviewed and source.peer_id == peer_id:
            return source
    return None


def safe_links(text, raw):
    values = list(re.findall(r"https?://[^\s<>]+", text))
    encoded = text.encode("utf-16-le")
    for entity in getattr(raw, "entities", None) or []:
        if getattr(entity, "url", None):
            values.append(entity.url)
        elif type(entity).__name__ == "MessageEntityUrl":
            values.append(
                encoded[entity.offset * 2 : (entity.offset + entity.length) * 2].decode(
                    "utf-16-le", errors="replace"
                )
            )
    for row in getattr(getattr(raw, "reply_markup", None), "rows", []):
        values.extend(button.url for button in row.buttons if getattr(button, "url", None))
    safe = set()
    for value in values:
        try:
            safe.add(PublicationInput.safe_source_url(value.rstrip(").,;")))
        except ValueError:
            pass
    return sorted(safe)


class TelethonSourceClient:
    def __init__(self, config: LiveConfig, client, *, on_flood_wait=None):
        self.config, self.client = config, client
        self.updates = asyncio.Queue(maxsize=100)
        self.overflow = False
        self.peers = {}
        self.on_flood_wait = on_flood_wait
        self.rpc_lock = asyncio.Lock()
        self.retry_at = 0.0

    def cooldown_seconds(self):
        return max(0, ceil(self.retry_at - asyncio.get_running_loop().time()))

    async def _call(self, function, *args, **kwargs):
        async with self.rpc_lock:
            if remaining := self.cooldown_seconds():
                raise SourceError("flood_wait", retry_after=remaining, cooling_down=True)
            return await self._request(function, *args, **kwargs)

    async def _request(self, function, *args, **kwargs):
        try:
            return await asyncio.wait_for(
                function(*args, **kwargs), self.config.reader_limits.request_timeout_seconds
            )
        except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
            delay = max(0, error.seconds)
            self.retry_at = asyncio.get_running_loop().time() + delay
            failure = SourceError(
                "flood_wait",
                retry_after=delay,
                premium=isinstance(error, errors.FloodPremiumWaitError),
            )
            if self.on_flood_wait is not None:
                self.on_flood_wait(failure)
            raise failure from None
        except (
            errors.AuthKeyUnregisteredError,
            errors.SessionRevokedError,
            errors.UserDeactivatedError,
        ):
            raise SourceError("auth_required", terminal=True) from None
        except errors.SessionPasswordNeededError:
            raise
        except (OSError, TimeoutError, errors.RPCError):
            raise SourceError("source_unavailable") from None

    async def connect(self):
        await self._call(self.client.connect)
        if not await self._call(self.client.is_user_authorized):
            raise SourceError("auth_required", terminal=True)
        ident = await self.account_id()
        if self.config.owner_user_id is not None and ident != self.config.owner_user_id:
            raise SourceError("wrong_account", terminal=True)
        self.client.add_event_handler(self.capture_update, events.NewMessage())
        self.client.add_event_handler(self.capture_update, events.MessageEdited())

    async def account_id(self):
        owner = await self._call(self.client.get_me)
        if owner is None or owner.bot:
            raise SourceError("user_account_required", terminal=True)
        return owner.id

    async def resolve_source(self, address):
        source = next((s for s in self.config.sources if s.address == address), None)
        if source is None:
            raise SourceError("source_not_configured", terminal=True)
        entity, peer_id = await self._resolve_metadata(address, source.peer_id)
        self.peers[peer_id] = utils.get_input_peer(entity)
        return peer_id

    async def inspect_source(self, address):
        from job_watcher.config_live import LiveSource

        LiveSource(id="inspection", address=address)
        _, peer_id = await self._resolve_metadata(address, None)
        return peer_id

    async def _resolve_metadata(self, address, expected_peer):
        entity = await self._call(self.client.get_entity, address)
        peer_id = utils.get_peer_id(entity)
        if expected_peer is not None and expected_peer != peer_id:
            raise SourceError("peer_changed", terminal=True)
        if (isinstance(entity, User) and not entity.bot) or not isinstance(
            entity, (User, Channel, Chat)
        ):
            raise SourceError("source_type_unsupported", terminal=True)
        if getattr(entity, "noforwards", False):
            raise SourceError("source_protected", terminal=True)
        return entity, peer_id

    def message(self, peer_id, raw):
        # Never copy content the sender marked protected or self-destructing.
        if getattr(raw, "noforwards", False) or getattr(raw, "ttl_period", None):
            return None
        text = getattr(raw, "message", None) or ""
        source = allowed_source(self.config, peer_id)
        permalink = (
            f"https://t.me/{source.address[1:]}/{raw.id}" if source and peer_id < 0 else None
        )
        return TelegramMessage(
            id=raw.id,
            peer_id=peer_id,
            text=text,
            publication_url=permalink,
            published_at=getattr(raw, "date", None),
            edited_at=getattr(raw, "edit_date", None),
            links=safe_links(text, raw),
        )

    async def capture_update(self, event):
        if allowed_source(self.config, event.chat_id) is None or event.chat_id not in self.peers:
            return
        message = self.message(event.chat_id, event.message)
        if message is None:
            return
        try:
            self.updates.put_nowait(message)
        except asyncio.QueueFull:
            self.overflow = True

    async def latest_message_id(self, peer_id):
        items = await self._call(self.client.get_messages, self.peers[peer_id], limit=1)
        return items[0].id if items else 0

    async def iter_history(self, peer_id, after_id, through_id, page_size):
        iterator = self.client.iter_messages(
            self.peers[peer_id], min_id=after_id, max_id=through_id + 1, reverse=True, wait_time=1
        )
        page = []
        while True:
            try:
                raw = await self._call(anext, iterator)
            except StopAsyncIteration:
                break
            message = self.message(peer_id, raw)
            if message is None:
                continue
            page.append(message)
            if len(page) == page_size:
                yield page
                page = []
        if page:
            yield page

    async def get_messages(self, peer_id, ids):
        result = await self._call(self.client.get_messages, self.peers[peer_id], ids=ids)
        from telethon.tl.types import MessageEmpty

        return [
            message
            for raw in result
            if raw is not None and not isinstance(raw, MessageEmpty) and getattr(raw, "id", None)
            if (message := self.message(peer_id, raw)) is not None
        ]

    async def incoming_updates(self):
        while True:
            if self.overflow:
                self.overflow = False
                raise SourceError("update_overflow")
            try:
                yield await asyncio.wait_for(self.updates.get(), 1)
            except TimeoutError:
                if not self.client.is_connected():
                    raise SourceError("source_disconnected")

    async def close(self):
        await self.client.disconnect()
