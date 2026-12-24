"""Interactive terminal authorization with protected session storage."""

from contextlib import contextmanager
import fcntl
from getpass import getpass
import json
import logging
import os
from pathlib import Path
import re

from pydantic import SecretStr
from telethon import TelegramClient, errors

from .client import TelethonSourceClient


def load_reader_credentials(path: Path):
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError("unsafe credential permissions")
        value = json.loads(path.read_bytes())
        ident, digest = value["api_id"], value["api_hash"]
        if type(ident) is not int or ident <= 0 or not re.fullmatch("[a-fA-F0-9]{32}", digest):
            raise ValueError("invalid application credentials")
        if set(value) != {"api_id", "api_hash"}:
            raise ValueError("reader credential file must contain only application credentials")
        return ident, SecretStr(digest)
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("reader credentials invalid, unreadable, or not private") from None


@contextmanager
def session_lock(directory: Path):
    if directory.is_symlink():
        raise ValueError("session directory must not be a symlink")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    lock_path = directory / ".reader.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another reader owns this session") from None
        previous = os.umask(0o077)
        try:
            yield directory
        finally:
            os.umask(previous)
    finally:
        os.close(descriptor)


def create_client(config, *, on_flood_wait=None):
    if config.reader_credentials_file is None:
        raise ValueError("reader credential file required")
    ident, digest = load_reader_credentials(config.reader_credentials_file)
    logger = logging.getLogger("job_watcher.telegram_transport")
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    session = config.session_directory / "reader.session"
    if session.is_symlink():
        raise ValueError("session must not be a symlink")
    network = TelegramClient(
        str(session),
        ident,
        digest.get_secret_value(),
        request_retries=0,
        connection_retries=0,
        auto_reconnect=False,
        flood_sleep_threshold=0,
        base_logger=logger,
        timeout=config.reader_limits.request_timeout_seconds,
    )
    return TelethonSourceClient(config, network, on_flood_wait=on_flood_wait)


async def authorize_reader(config) -> int:
    with session_lock(config.session_directory):
        client = create_client(config)
        try:
            await client._call(client.client.connect)
            if not await client._call(client.client.is_user_authorized):
                phone = getpass("Telegram phone number (local only): ")
                sent = await client._call(client.client.send_code_request, phone)
                code = getpass("Telegram login code (local only): ")
                try:
                    await client._call(
                        client.client.sign_in, phone, code, phone_code_hash=sent.phone_code_hash
                    )
                except errors.SessionPasswordNeededError:
                    await client._call(
                        client.client.sign_in,
                        password=getpass("Telegram 2FA password (local only): "),
                    )
            ident = await client.account_id()
            if config.owner_user_id is not None and ident != config.owner_user_id:
                raise ValueError("authorized account does not match configured owner")
            path = config.session_directory / "owner.json"
            path.write_text(json.dumps({"owner_user_id": ident}) + "\n")
            path.chmod(0o600)
            return ident
        finally:
            await client.close()


async def inspect_reader_sources(config):
    """Resolve only explicit peers without handlers, history reads, or bot actions."""
    from .client import SourceError

    with session_lock(config.session_directory):
        client = create_client(config)
        try:
            await client._call(client.client.connect)
            if not await client._call(client.client.is_user_authorized):
                raise SourceError("auth_required", terminal=True)
            owner_id = await client.account_id()
            if config.owner_user_id is not None and owner_id != config.owner_user_id:
                raise SourceError("wrong_account", terminal=True)
            sources = []
            for source in config.sources:
                if source.enabled:
                    peer = await client.resolve_source(source.address)
                    sources.append({"id": source.id, "address": source.address, "peer_id": peer})
            return {"owner_user_id": owner_id, "sources": sources}
        finally:
            await client.close()
