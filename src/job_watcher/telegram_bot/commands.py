"""One owner-facing command catalog and retryable Telegram menu registration."""

from datetime import timedelta
import re

from .api import BotApiError


COMMANDS = (
    ("menu", "List all commands"),
    ("status", "Show bot connection, queues and delivery status"),
    ("health", "Send the weekly system health report now"),
    ("overview", "Show the latest vacancy scores"),
    ("monitor", "Start live overview updates"),
    ("cancel", "Stop live overview updates"),
    ("digest", "Preview current digest candidates"),
    ("profiles", "Turn search profiles on or off and set their weights"),
    ("location", "Choose remote only or remote plus on-site locations"),
    ("pause", "Pause automatic vacancy delivery"),
    ("resume", "Resume automatic vacancy delivery"),
    ("prepare", "Recover CV preparation using /prepare <id>"),
    ("help", "Show command help"),
    ("start", "Connect this private owner chat"),
)


def command_catalog(config):
    commands = [
        {"command": command, "description": description} for command, description in COMMANDS
    ]
    if config.assistant.enabled:
        commands.append(
            {"command": "do", "description": "Send an assistant request using /do <request>"}
        )
    return commands


def render_help(config):
    lines = ["Commands:"]
    lines.extend(f"/{item['command']} — {item['description']}" for item in command_catalog(config))
    if config.assistant.enabled:
        lines.append("/cancel <task-id> — cancel an assistant request")
    lines.append("Collection continues while vacancy delivery is paused.")
    return "\n".join(lines)


class CommandMenu:
    def __init__(self, config):
        self.config = config
        self.languages = {""}
        self.registered = set()
        self.button_registered = False
        self.next_attempt_at = None
        self.failures = 0

    def sync(self, client, now, languages=()):
        config = self.config
        if not (
            config.owner_user_id
            and config.destination_chat_id == config.owner_user_id
            and config.notification_bot_id
        ):
            return None
        for language in languages:
            # User.language_code can be IETF; setMyCommands accepts ISO 639-1.
            value = language.split("-", 1)[0].lower()
            if re.fullmatch(r"[a-z]{2}", value):
                self.languages.add(value)
        if self.next_attempt_at is not None and now < self.next_attempt_at:
            return None
        try:
            for language in sorted(self.languages - self.registered):
                client.set_my_commands(config.owner_user_id, command_catalog(config), language)
                self.registered.add(language)
            if not self.button_registered:
                client.set_chat_menu_button(config.owner_user_id)
                self.button_registered = True
        except BotApiError as error:
            self.failures += 1
            delays = config.retry.delays_seconds
            delay = delays[min(self.failures - 1, len(delays) - 1)] if delays else 30
            self.next_attempt_at = now + timedelta(seconds=max(delay, error.retry_after))
            return error
        self.failures = 0
        self.next_attempt_at = None
        return None
