"""Small Bot API boundary with sanitized failures and injectable HTTP transport."""

from dataclasses import dataclass
from http.client import HTTPException, RemoteDisconnected
import json
from pathlib import Path
import re
import socket
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler, getproxies

from pydantic import Field, SecretStr

from job_watcher.contracts.base import WireModel


TRANSPORT_REASONS = {
    "tls_handshake_timeout",
    "request_timeout",
    "dns_failure",
    "tls_verification_failed",
    "tls_error",
    "connection_reset",
    "connection_closed",
    "connection_refused",
    "network_unreachable",
    "http_protocol_error",
    "transport_error",
}
OPERATIONS = {
    "getMe",
    "getUpdates",
    "sendMessage",
    "editMessageText",
    "answerCallbackQuery",
    "sendDocument",
    "deleteMessage",
    "setMyCommands",
    "setChatMenuButton",
}


def transport_reason(error):
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "tls_verification_failed"
    if isinstance(reason, socket.gaierror):
        return "dns_failure"
    if isinstance(reason, TimeoutError):
        return (
            "tls_handshake_timeout" if "handshake" in str(reason).casefold() else "request_timeout"
        )
    if isinstance(reason, ssl.SSLError):
        return "tls_error"
    if isinstance(reason, ConnectionResetError):
        return "connection_reset"
    if isinstance(reason, RemoteDisconnected):
        return "connection_closed"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(reason, OSError) and reason.errno in {101, 113}:
        return "network_unreachable"
    if isinstance(reason, HTTPException):
        return "http_protocol_error"
    return "transport_error"


class BotApiError(RuntimeError):
    def __init__(self, code, kind="retryable", retry_after=0, *, reason=None, operation=None):
        super().__init__(code)
        self.code, self.kind, self.retry_after = code, kind, retry_after
        self.reason = reason if reason in TRANSPORT_REASONS else None
        self.operation = operation if operation in OPERATIONS else None


class BotIdentity(WireModel):
    id: int = Field(gt=0)
    username: str | None = None


class BotUpdate(WireModel):
    update_id: int = Field(ge=0)
    sender_id: int | None = None
    chat_id: int | None = None
    chat_type: str | None = None
    language_code: str | None = Field(default=None, max_length=35)
    text: str | None = Field(default=None, repr=False)
    is_forwarded: bool = False
    media_kind: str | None = None
    message_id: int | None = None
    reply_to_message_id: int | None = None
    callback_id: str | None = Field(default=None, max_length=256, repr=False)
    callback_data: str | None = Field(default=None, max_length=256, repr=False)


@dataclass(frozen=True)
class SendResult:
    message_id: int
    cleanup_outcome: str | None = None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http_transport(request, timeout):
    return build_opener(NoRedirect()).open(request, timeout=timeout)


def load_bot_token(path: Path):
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError("unsafe permissions")
        value = json.loads(path.read_bytes())
        if set(value) != {"token"} or not re.fullmatch(
            r"\d{5,15}:[A-Za-z0-9_-]{20,}", value["token"]
        ):
            raise ValueError("invalid bot credential")
        return SecretStr(value["token"])
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("bot credential invalid, unreadable, or not private") from None


class BotApiClient:
    def __init__(self, token, timeout=10, transport=None):
        self._token = token if isinstance(token, SecretStr) else SecretStr(token)
        if transport is None:
            from .http_transport import PersistentHttpTransport

            # Retain existing explicitly configured HTTPS proxy behavior.
            transport = http_transport if getproxies().get("https") else PersistentHttpTransport()
        self.timeout, self.transport = timeout, transport

    def close(self):
        close = getattr(self.transport, "close", None)
        if close:
            close()

    def transport_statistics(self):
        statistics = getattr(self.transport, "statistics", None)
        return statistics() if statistics else {}

    def _request(self, method, data, *, encoded=None, content_type=None):
        request = Request(
            "https://api.telegram.org/bot" + self._token.get_secret_value() + "/" + method,
            data=encoded if encoded is not None else json.dumps(data, ensure_ascii=False).encode(),
            headers={"Content-Type": content_type or "application/json"},
            method="POST",
        )
        status = 200
        uncertain = (
            "uncertain"
            if method in {"sendMessage", "editMessageText", "answerCallbackQuery", "sendDocument"}
            else "retryable"
        )
        try:
            try:
                response = self.transport(request, timeout=self.timeout)
            except HTTPError as error:
                response = error
                status = error.code
            with response:
                status = getattr(response, "status", status)
                body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise BotApiError("oversize_response", uncertain)
            try:
                value = json.loads(body)
            except (ValueError, UnicodeError):
                raise BotApiError("invalid_response", uncertain) from None
            if not isinstance(value, dict):
                raise BotApiError("invalid_response", uncertain)
            if value.get("ok") is not True or status >= 400:
                code = value.get("error_code", status)
                parameters = value.get("parameters", {})
                delay = parameters.get("retry_after", 0) if isinstance(parameters, dict) else 0
                delay = delay if type(delay) is int and 0 <= delay <= 2147483647 else 0
                if code == 429:
                    raise BotApiError("rate_limited", "rate_limited", delay)
                if code in (400, 401, 403, 404, 409):
                    description = value.get("description", "")
                    if code == 409 and method == "getUpdates" and isinstance(description, str):
                        if "other getupdates" in description.casefold():
                            raise BotApiError("polling_conflict", "retryable")
                    if (
                        code == 400
                        and isinstance(description, str)
                        and any(
                            phrase in description.casefold()
                            for phrase in [
                                "reply message not found",
                                "message to be replied not found",
                            ]
                        )
                    ):
                        raise BotApiError("reply_target_missing", "permanent")
                    if code == 400 and method == "deleteMessage" and isinstance(description, str):
                        if "message to delete not found" in description.casefold():
                            return True
                        if any(
                            phrase in description.casefold()
                            for phrase in ["message can't be deleted", "message cannot be deleted"]
                        ):
                            raise BotApiError("message_undeletable", "permanent")
                    if code == 400 and method == "editMessageText" and isinstance(description, str):
                        if "message is not modified" in description.casefold():
                            raise BotApiError("message_not_modified", "permanent")
                        if any(
                            phrase in description.casefold()
                            for phrase in ["message to edit not found", "message can't be edited"]
                        ):
                            raise BotApiError("message_uneditable", "permanent")
                    raise BotApiError(
                        {
                            400: "bad_request",
                            401: "unauthorized",
                            403: "destination_forbidden",
                            404: "endpoint_not_found",
                            409: "webhook_conflict",
                        }[code],
                        "permanent",
                    )
                raise BotApiError("api_unavailable", uncertain)
            if "result" not in value:
                raise BotApiError("invalid_response", uncertain)
            return value["result"]
        except (URLError, OSError, TimeoutError, HTTPException) as error:
            raise BotApiError(
                "transport_failure", uncertain, reason=transport_reason(error), operation=method
            ) from None

    def get_me(self):
        value = self._request("getMe", {})
        try:
            if not isinstance(value, dict) or value.get("is_bot") is not True:
                raise ValueError("bot identity required")
            return BotIdentity(id=value["id"], username=value.get("username"))
        except (ValueError, KeyError, TypeError):
            raise BotApiError("invalid_identity", "permanent") from None

    def get_updates(self, offset):
        result = self._request(
            "getUpdates",
            {
                "offset": offset,
                "timeout": 0,
                "limit": 100,
                "allowed_updates": ["message", "callback_query"],
            },
        )
        try:
            updates = []
            if not isinstance(result, list):
                raise ValueError("invalid update list")
            for value in result:
                callback = value.get("callback_query") or {}
                message = callback.get("message") or value.get("message") or {}
                sender = callback.get("from") or message.get("from") or {}
                chat = message.get("chat") or {}
                updates.append(
                    BotUpdate(
                        update_id=value["update_id"],
                        sender_id=sender.get("id"),
                        chat_id=chat.get("id"),
                        chat_type=chat.get("type"),
                        language_code=sender.get("language_code"),
                        text=None if callback else message.get("text") or message.get("caption"),
                        is_forwarded=False
                        if callback
                        else any(
                            message.get(key) is not None
                            for key in [
                                "forward_origin",
                                "forward_from",
                                "forward_from_chat",
                                "forward_sender_name",
                                "via_bot",
                            ]
                        ),
                        media_kind=next(
                            (
                                kind
                                for kind in [
                                    "photo",
                                    "document",
                                    "voice",
                                    "video",
                                    "audio",
                                    "sticker",
                                    "animation",
                                    "video_note",
                                ]
                                if kind in message
                            ),
                            "unsupported" if not callback and not message.get("text") else None,
                        ),
                        message_id=message.get("message_id"),
                        reply_to_message_id=(message.get("reply_to_message") or {}).get(
                            "message_id"
                        ),
                        callback_id=callback.get("id"),
                        callback_data=callback.get("data"),
                    )
                )
            return sorted(updates, key=lambda update: update.update_id)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise BotApiError("invalid_updates", "retryable") from None

    def set_my_commands(self, chat_id, commands, language_code=""):
        if type(chat_id) is not int or chat_id <= 0:
            raise ValueError("private owner chat required")
        if (
            self._request(
                "setMyCommands",
                {
                    "commands": commands,
                    "scope": {"type": "chat", "chat_id": chat_id},
                    "language_code": language_code,
                },
            )
            is not True
        ):
            raise BotApiError("invalid_confirmation", "retryable")

    def set_chat_menu_button(self, chat_id):
        if type(chat_id) is not int or chat_id <= 0:
            raise ValueError("private owner chat required")
        if (
            self._request(
                "setChatMenuButton",
                {
                    "chat_id": chat_id,
                    "menu_button": {"type": "commands"},
                },
            )
            is not True
        ):
            raise BotApiError("invalid_confirmation", "retryable")

    def delete_message(self, message_id, chat_id):
        if (
            type(message_id) is not int
            or message_id <= 0
            or type(chat_id) is not int
            or chat_id <= 0
        ):
            raise ValueError("invalid private delete target")
        result = self._request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        if result is not True:
            raise BotApiError("invalid_confirmation", "retryable")
        return SendResult(message_id, "deleted")

    def answer_callback(self, callback_id, text="Action received"):
        self._request("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:150]})

    def send_message(
        self, chat_id, text, *, parse_mode=None, reply_markup=None, reply_to_message_id=None
    ):
        if (
            type(chat_id) is not int
            or chat_id <= 0
            or not text
            or len(text.encode("utf-16-le")) // 2 > 4096
            or parse_mode not in (None, "HTML")
        ):
            raise ValueError("invalid private message destination or size")
        data = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if parse_mode is not None:
            data["parse_mode"] = parse_mode
        if reply_markup is not None:
            data["reply_markup"] = reply_markup
        if reply_to_message_id is not None:
            data["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True,
            }
        value = self._request("sendMessage", data)
        try:
            if (
                type(value["message_id"]) is not int
                or value["message_id"] <= 0
                or value["chat"]["id"] != chat_id
                or value["chat"]["type"] != "private"
            ):
                raise ValueError("unexpected message confirmation")
            return SendResult(value["message_id"])
        except (ValueError, KeyError, TypeError):
            raise BotApiError("invalid_confirmation", "uncertain") from None

    def edit_message(self, message_id, chat_id, text, *, reply_markup=None, parse_mode=None):
        if (
            type(message_id) is not int
            or message_id <= 0
            or type(chat_id) is not int
            or chat_id <= 0
            or not text
            or len(text.encode("utf-16-le")) // 2 > 4096
            or parse_mode not in (None, "HTML")
        ):
            raise ValueError("invalid private edit target or size")
        try:
            value = self._request(
                "editMessageText",
                dict(
                    message_id=message_id,
                    chat_id=chat_id,
                    text=text,
                    link_preview_options={"is_disabled": True},
                    **({"reply_markup": reply_markup} if reply_markup is not None else {}),
                    **({"parse_mode": parse_mode} if parse_mode is not None else {}),
                ),
            )
        except BotApiError as error:
            if error.code == "message_not_modified":
                return SendResult(message_id)
            raise
        try:
            if (
                type(value["message_id"]) is not int
                or value["message_id"] != message_id
                or value["chat"]["id"] != chat_id
                or value["chat"]["type"] != "private"
            ):
                raise ValueError("unexpected edit confirmation")
            return SendResult(message_id)
        except (ValueError, KeyError, TypeError):
            raise BotApiError("invalid_confirmation", "uncertain") from None

    def send_document(
        self,
        chat_id,
        document,
        filename,
        *,
        caption="",
        reply_to_message_id=None,
        reply_markup=None,
    ):
        from uuid import uuid4

        if (
            type(chat_id) is not int
            or chat_id <= 0
            or not isinstance(document, bytes)
            or not 0 < len(document) <= 20971520
            or not re.fullmatch(r"[\w .,+#&()-]{1,100}", filename)
            or filename.startswith((".", " "))
            or len(caption.encode("utf-16-le")) // 2 > 1024
        ):
            raise ValueError("invalid document destination, filename or size")
        data = {"chat_id": str(chat_id), "caption": caption}
        if reply_to_message_id is not None:
            data["reply_parameters"] = json.dumps(
                {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
            )
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        boundary = "resume-" + uuid4().hex
        chunks = []
        for name, value in data.items():
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            )
        chunks.extend(
            [
                f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode(),
                document,
                f"\r\n--{boundary}--\r\n".encode(),
            ]
        )
        value = self._request(
            "sendDocument",
            {},
            encoded=b"".join(chunks),
            content_type="multipart/form-data; boundary=" + boundary,
        )
        try:
            if (
                type(value["message_id"]) is not int
                or value["message_id"] <= 0
                or value["chat"]["id"] != chat_id
                or value["chat"]["type"] != "private"
            ):
                raise ValueError("invalid confirmation")
            return SendResult(value["message_id"])
        except (KeyError, ValueError, TypeError):
            raise BotApiError("invalid_confirmation", "uncertain") from None
