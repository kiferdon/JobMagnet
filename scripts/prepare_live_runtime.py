"""Create private, service-scoped runtime files; never print profile contents."""

import argparse
import json
import os
from pathlib import Path
import tempfile

from job_watcher.config_live import LiveConfig, load_live_config


def scoped_configurations(master: LiveConfig) -> dict[str, dict]:
    if master.role != "all":
        raise ValueError("setup requires the private master configuration")
    result = {}
    roles = ["telegram_reader", "web_reader", "matcher", "telegram_bot"]
    if master.writer.enabled:
        roles.append("application_writer")
    for role in roles:
        data = master.model_dump(mode="json")
        data.pop("application_owner_id", None)
        data.update(
            role=role,
            reader_credentials_file=None,
            bot_credentials_file=None,
            writer_artifact_credentials_file=None,
        )
        if role != "telegram_bot":
            data["assistant"] = {"enabled": False}
        if role != "application_writer":
            data["writer"] = {"enabled": False}
        else:
            data["writer"].update(
                experience_file="/app/my/experience.md",
                template_directory="/app/private/writer/templates",
                artifact_directory="/app/private/writer/artifacts",
                service_token_file="/run/secrets/writer-service.json",
            )
            data.update(notifications_enabled=False, reader_enabled=False)
        if role != "web_reader":
            data.update(
                hirify_enabled=False,
                hirify_credentials_file=None,
                hirify_webhook_enabled=False,
                hirify_webhook_secret_file=None,
            )
        if role != "matcher":
            data.update(profiles=[], aliases={})
            data["codex"] = {"enabled": False}
            # Other services never read it; omitting it keeps their configuration
            # valid for images built before the setting existed.
            data.pop("jev", None)
            data["admission"] = {"enabled": False}
        if role not in {"matcher", "telegram_reader", "web_reader"}:
            data["content"] = {"enabled": False}
        elif role != "web_reader":
            data["content"].pop("rendering", None)
        if role == "telegram_reader":
            data.update(
                reader_credentials_file="/run/secrets/telegram-reader.json",
                session_directory="/app/private/telegram-session",
                notifications_enabled=False,
                notification_bot_id=None,
                destination_chat_id=None,
            )
        elif role != "web_reader":
            data.update(reader_enabled=False, sources=[])
        if role == "web_reader":
            data.update(
                application_owner_id=master.owner_id,
                reader_enabled=False,
                notifications_enabled=False,
                notification_bot_id=None,
                destination_chat_id=None,
                owner_user_id=None,
            )
            if master.hirify_enabled:
                data.update(hirify_credentials_file="/run/secrets/hirify-key.txt")
            if master.hirify_webhook_enabled:
                data.update(hirify_webhook_secret_file="/app/private/hirify/webhook-secret.txt")
            if master.content.rendering.enabled:
                data["content"]["rendering"]["secret_file"] = "/run/secrets/render_control"
        if role == "matcher":
            data.update(notifications_enabled=False)
            data.update(source_labels={s.id: s.address for s in master.sources if s.enabled})
        if role == "telegram_bot" and master.writer.enabled:
            data["writer_artifact_credentials_file"] = "/run/writer-reader/access.json"
        if role == "telegram_bot":
            data.update(
                bot_credentials_file="/run/secrets/telegram-bot.json"
                if master.bot_credentials_file is not None
                else None,
                approved_profiles={
                    p.id: p.version for p in master.profiles if p.enabled and p.reviewed
                },
                location_countries=next(
                    (
                        list(rule.operand.allowed_countries)
                        for p in master.profiles
                        if p.enabled
                        for rule in p.required
                        if rule.field == "work_options"
                    ),
                    [],
                ),
            )
        if role in {"matcher", "telegram_bot"}:
            data["source_labels"] = {s.id: s.address for s in master.sources if s.enabled}
            if master.hirify_enabled:
                data["source_labels"]["hirify-api"] = "Hirify API"
        LiveConfig.model_validate_json(json.dumps(data))
        result[role] = data
    return result


def write_configurations(configurations, directory: Path, replace=False):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    (directory.parent / "writer-bot").mkdir(parents=True, exist_ok=True, mode=0o700)
    (directory.parent / "hirify").mkdir(parents=True, exist_ok=True, mode=0o700)
    paths = {role: directory / (role.replace("_", "-") + ".json") for role in configurations}
    # Validate every existing target before changing any of them.
    for role, path in paths.items():
        if path.is_symlink():
            raise ValueError("runtime output must not be a symlink")
        if path.exists():
            old = load_live_config(path)
            if not replace or old.role != role or path.stat().st_mode & 0o077:
                raise ValueError("runtime output exists; review before replacing generated files")
    for role, path in paths.items():
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".config-")
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(configurations[role], stream, indent=2)
                stream.write("\n")
            if replace:
                os.replace(temporary, path)
            else:
                os.link(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("private/live"))
    parser.add_argument("--replace-generated", action="store_true")
    args = parser.parse_args(argv)
    try:
        write_configurations(
            scoped_configurations(load_live_config(args.config)),
            args.output,
            args.replace_generated,
        )
    except (OSError, ValueError):
        print("Runtime preparation failed; review private configuration and output paths.")
        return 2
    print("Private runtime configurations prepared; activation flags are preserved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
