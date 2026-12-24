"""Service-owned commands with sanitized operational diagnostics."""

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from uuid import UUID

from job_watcher.config import SERVICES, load_config, service_settings
from job_watcher.contracts.publications import PublicationInput
from job_watcher.infrastructure.database import transaction
from job_watcher.infrastructure.diagnostics import read_status
from job_watcher.infrastructure.jobs import replay_failed
from job_watcher.infrastructure.migrations import apply_migrations
from job_watcher.infrastructure.runtime import check_health, run_service
from job_watcher.telegram_bot.repository import list_local_messages


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid command arguments")


def build_parser():
    parser = Parser(prog="job-watcher")
    services = parser.add_subparsers(dest="service", required=True)
    for service in SERVICES:
        commands = services.add_parser(service.replace("_", "-")).add_subparsers(
            dest="command", required=True
        )
        for command in ["run", "migrate", "health", "status", "exec-session"]:
            commands.add_parser(command)
        commands.add_parser("assistant-query")
        commands.add_parser("replay-failed").add_argument("event_id", type=UUID)
        if service == "application_writer":
            for name in [
                "publish-templates",
                "writer-claim",
                "writer-heartbeat",
                "writer-inference",
                "writer-complete",
                "writer-defer",
                "writer-repair-claim",
                "writer-validation-claim",
                "writer-validation",
                "writer-correction-claim",
                "experience-status",
                "templates",
                "artifact-get",
                "artifact-put",
            ]:
                commands.add_parser(name)
            baseline = commands.add_parser("writer-baseline")
            baseline.add_argument("template_id")
            baseline.add_argument("version", type=int)
            baseline.add_argument("language", choices=["en", "ru"])
            baseline.add_argument(
                "--lock", type=Path, default=Path("config/latex-toolchain.lock.json")
            )
            localize = commands.add_parser("localize-template")
            localize.add_argument("template_id")
            localize.add_argument("version", type=int)
            localize.add_argument("language", choices=["en", "ru"])
            localize.add_argument("--bindings", type=Path)
            rescope = commands.add_parser("experience-rescope")
            rescope.add_argument("--apply", action="store_true")
            register = commands.add_parser("register-template")
            register.add_argument("bundle", type=Path)
            register.add_argument("manifest", type=Path)
        if service == "matcher":
            statistics = commands.add_parser("source-stats")
            statistics.add_argument("--days", type=int, default=30)
            statistics.add_argument("--minimum-sample", type=int, default=20)
            admission_page = commands.add_parser("admission-backfill")
            admission_page.add_argument("--limit", type=int, default=100)
            admission_page.add_argument("--after", type=UUID)
            commands.add_parser("admission-preview")
            reprocess = commands.add_parser("reprocess-publication")
            reprocess.add_argument("source_id")
            reprocess.add_argument("external_id")
            reprocess.add_argument("revision", type=int)
            context = commands.add_parser("backfill-application-contexts")
            context.add_argument("--limit", type=int, default=100)
            context.add_argument("--after", type=UUID)
            commands.add_parser("codex-claim")
            commands.add_parser("codex-complete")
            commands.add_parser("codex-status")
            commands.add_parser("codex-ready")
            commands.add_parser("jev-claim")
            commands.add_parser("jev-complete")
            commands.add_parser("jev-status")
            discovery = commands.add_parser("discover-retained")
            discovery.add_argument("--limit", type=int, default=50)
            discovery.add_argument("--after")
            feed = commands.add_parser("feed")
            feed.add_argument("--limit", type=int, default=50)
            feed.add_argument("--page", type=int, default=0)
            feed.add_argument("--sort", choices=["newest", "score"], default="newest")
            for name in ["q", "source", "category", "profile", "min-score", "snapshot"]:
                feed.add_argument("--" + name)
            item = commands.add_parser("feed-item")
            item.add_argument("item_id")
            item.add_argument("--publication", type=int, default=0)
            recheck = commands.add_parser("recheck-profile")
            recheck.add_argument("profile_id")
            recheck.add_argument("--limit", type=int, default=100)
            recheck.add_argument("--after", type=UUID)
            recheck.add_argument("--notify", action="store_true")
            replay = commands.add_parser("replay-retrieval")
            replay.add_argument("--manifest", type=Path, required=True)
            mode = replay.add_mutually_exclusive_group()
            mode.add_argument("--dry-run", action="store_true")
            mode.add_argument("--apply", action="store_true")
            replay.add_argument("--limit", type=int, default=50)
            recover = commands.add_parser("recover-retrieval")
            recover.add_argument("--dry-run", action="store_true")
            recover.add_argument("--limit", type=int, default=20)
        if service == "telegram_reader":
            enrich = commands.add_parser("enrich-retained")
            enrich.add_argument("--limit", type=int, default=100)
            enrich.add_argument("--after", type=int, default=0)
            commands.add_parser("authorize")
            resolve = commands.add_parser("resolve-sources")
            resolve.add_argument(
                "--output", type=Path, default=Path("private/source-identities.json")
            )
            commands.add_parser("reset-reader")
        if service == "web_reader":
            cached = commands.add_parser("publish-cached-content")
            cached.add_argument("--limit", type=int, default=100)
            cached.add_argument("--after", type=int, default=0)
            commands.add_parser("hirify-account")
            commands.add_parser("reset-hirify")
            # Runs in the isolated render-gateway container: no config, DB or broker.
            commands.add_parser("render-gateway")
        if service.endswith("reader"):
            commands.add_parser("submit").add_argument("fixture", type=Path)
        if service == "telegram_bot":
            from .telegram_bot.assistant_commands import COMMANDS

            for command in COMMANDS:
                commands.add_parser(command)
            export = commands.add_parser("export-feedback")
            export.add_argument("--output", type=Path, required=True)
            commands.add_parser("messages")
            verify = commands.add_parser("verify")
            verify.add_argument("--output", type=Path, default=Path("private/bot-identity.json"))
            commands.add_parser("reset-connection")
            commands.add_parser("replay-delivery").add_argument("delivery_id", type=UUID)
    return parser


def _load_publications(path):
    raw = json.loads(path.read_bytes())
    items = raw if isinstance(raw, list) else [raw]
    return [PublicationInput.model_validate_json(json.dumps(item)) for item in items]


WRITER_FILE_COMMANDS = {
    "register-template",
    "templates",
    "experience-status",
    "experience-rescope",
    "localize-template",
    "writer-baseline",
}


def main(argv=None) -> int:
    try:
        args = build_parser().parse_args(argv)
        service = args.service.replace("-", "_")
        if args.command == "exec-session":
            from job_watcher.exec_session import serve

            return serve(args.service)
        if args.command == "render-gateway":
            from job_watcher.web_reader.render_gateway import main as render_gateway

            return render_gateway()
        config = load_config(
            Path(os.environ.get("JOB_WATCHER_CONFIG", "config/live.local.json")), os.environ
        )
        if args.command == "authorize":
            import asyncio
            from job_watcher.config_live import LiveConfig
            from job_watcher.telegram_reader.auth import authorize_reader

            if not isinstance(config, LiveConfig):
                raise ValueError("authorization requires explicit live configuration")
            asyncio.run(authorize_reader(config))
            print(json.dumps({"authorized": True, "owner_id_saved_privately": True}))
            return 0
        if args.command in {"verify", "resolve-sources"}:
            from job_watcher.config_live import LiveConfig
            from job_watcher.infrastructure.private_setup import save_setup_metadata

            if not isinstance(config, LiveConfig):
                raise ValueError("private setup requires explicit live configuration")
            if args.command == "verify":
                from job_watcher.telegram_bot.live_runtime import create_bot_client

                identity = create_bot_client(config).get_me()
                if (
                    config.notification_bot_id is not None
                    and identity.id != config.notification_bot_id
                ):
                    raise ValueError("bot differs from reviewed identity")
                save_setup_metadata(
                    args.output, "jobmagnique-bot-identity", {"notification_bot_id": identity.id}
                )
            else:
                import asyncio
                from job_watcher.telegram_reader.auth import inspect_reader_sources

                metadata = asyncio.run(inspect_reader_sources(config))
                save_setup_metadata(args.output, "jobmagnique-source-identities", metadata)
            print(json.dumps({"verified": True, "metadata_saved_privately": True}))
            return 0
        # Template and inventory maintenance runs on the host against private files. These
        # commands never touch the database, so they need no service credentials.
        offline = service == "application_writer" and args.command in WRITER_FILE_COMMANDS
        settings = None if offline else service_settings(config, service, os.environ)
        if args.command == "source-stats":
            from .matcher.source_statistics import source_statistics

            with transaction(settings.database) as conn:
                result = source_statistics(
                    conn,
                    config,
                    datetime.now(UTC),
                    days=args.days,
                    minimum_sample=args.minimum_sample,
                )
            print(json.dumps(result))
        elif args.command in {"admission-preview", "admission-backfill", "reprocess-publication"}:
            from .matcher.admission_repository import backfill_admission, reprocess_publication

            with transaction(settings.database) as conn:
                if args.command == "reprocess-publication":
                    result = reprocess_publication(
                        conn,
                        config,
                        args.source_id,
                        args.external_id,
                        args.revision,
                        datetime.now(UTC),
                    )
                elif args.command == "admission-backfill":
                    result = backfill_admission(
                        conn, config, datetime.now(UTC), limit=args.limit, after=args.after
                    )
                else:
                    result = [
                        dict(
                            source_id=s,
                            external_id=e,
                            source_revision=r,
                            state=st,
                            reason=reason,
                            template_hits=hits,
                        )
                        for s, e, r, st, reason, hits in conn.execute(
                            "SELECT a.source_id,a.external_id,a.source_revision,a.state,a.reason,a.template_hits "
                            "FROM publication_admission a JOIN observation_heads h "
                            "USING(source_id,external_id,source_revision) ORDER BY a.decided_at DESC LIMIT 100"
                        ).fetchall()
                    ]
            print(json.dumps(result))
        elif args.command == "assistant-query":
            from .assistant.project_query import service_query

            incoming = json.loads(sys.stdin.read(1048577))
            if isinstance(incoming, dict) and incoming.get("operation") in {
                "read_data",
                "read_catalog",
            }:
                from .assistant.reads import handle_read

                if service == "matcher":
                    from .matcher.assistant_reads import refresh_read_policy

                    with transaction(settings.database) as conn:
                        refresh_read_policy(conn, config)
                result = handle_read(os.environ, service, incoming)
            else:
                with transaction(settings.database) as conn:
                    result = service_query(conn, settings, incoming, datetime.now(UTC))
            print(json.dumps(result))
        elif service == "telegram_bot" and args.command.startswith("assistant-"):
            from .telegram_bot.assistant_commands import handle_assistant_command

            incoming = (
                None
                if args.command in {"assistant-ready", "assistant-claim", "assistant-deploy-claim"}
                else json.loads(sys.stdin.read(1048577))
            )
            with transaction(settings.database) as conn:
                result = handle_assistant_command(
                    conn, config, args.command, incoming, datetime.now(UTC)
                )
            print(json.dumps(result))
        elif service == "application_writer" and args.command == "writer-baseline":
            from job_watcher.application_writer.artifacts import ArtifactStore
            from job_watcher.application_writer.baseline import record_baseline
            from job_watcher.application_writer.compiler import CompileError
            from job_watcher.dashboard.writer_worker import resolve_image

            options = config.writer
            try:
                result = record_baseline(
                    options.template_directory,
                    args.template_id,
                    args.version,
                    args.language,
                    ArtifactStore(options.artifact_directory, options.artifact_max_bytes),
                    image=options.compiler_image,
                    lock_file=args.lock,
                    resolve_image=resolve_image,
                    timeout_seconds=options.compiler_timeout_seconds,
                )
            except CompileError as error:
                print(json.dumps({"error": error.code}))
                return 1
            print(json.dumps(result))
        elif service == "application_writer" and args.command == "localize-template":
            from job_watcher.application_writer.artifacts import ArtifactStore
            from job_watcher.application_writer.localization import (
                LocalizationError,
                derive_variant,
                parse_binding_texts,
            )
            from job_watcher.application_writer.phrasebook import load_phrasebook
            from job_watcher.application_writer.templates import load_master, write_snapshot

            options = config.writer
            master = load_master(options.template_directory, args.template_id, args.version)
            if master.metadata.owner_id != config.owner_id:
                raise ValueError("template owner differs from configured owner")
            try:
                texts = None
                if args.bindings is not None:
                    if args.bindings.is_symlink() or not args.bindings.is_file():
                        raise ValueError("binding texts require a regular file")
                    texts = parse_binding_texts(args.bindings.read_bytes())
                variant = derive_variant(
                    master,
                    load_phrasebook(options.phrasebook_file),
                    args.language,
                    ArtifactStore(options.artifact_directory),
                    texts,
                )
            except LocalizationError as error:
                # Owner terminal only: the words tell which phrases the phrasebook lacks.
                print(json.dumps({"error": error.code, "words": list(error.words)}))
                return 1
            write_snapshot(options.template_directory, variant, replace_variant=True)
            print(
                json.dumps(
                    {
                        "localized": args.template_id,
                        "version": args.version,
                        "language": args.language,
                        "reference_text": texts is not None,
                        "baseline": False,
                    }
                )
            )
        elif service == "application_writer" and args.command == "experience-rescope":
            from job_watcher.application_writer.rescope import rescope_inventory

            options = config.writer
            print(
                json.dumps(
                    rescope_inventory(
                        options.experience_file,
                        options.template_directory,
                        apply=args.apply,
                        backup_directory=Path("private/backups/resumes"),
                    )
                )
            )
        elif service == "application_writer" and args.command in {
            "register-template",
            "experience-status",
            "templates",
        }:
            from job_watcher.application_writer.artifacts import ArtifactStore
            from job_watcher.application_writer.experience import load_experience
            from job_watcher.application_writer.templates import (
                TemplateRegistration,
                TemplateSnapshot,
                register_template,
                write_snapshot,
            )

            options = config.writer
            if args.command == "register-template":
                metadata = TemplateRegistration.model_validate_json(args.manifest.read_bytes())
                if metadata.owner_id != config.owner_id:
                    raise ValueError("template owner differs from configured owner")
                template = register_template(
                    args.bundle, metadata, ArtifactStore(options.artifact_directory)
                )
                write_snapshot(options.template_directory, template)
                print(
                    json.dumps(
                        {
                            "registered": metadata.template_id,
                            "version": metadata.version,
                            "language": metadata.language,
                        }
                    )
                )
            elif args.command == "experience-status":
                inventory = load_experience(options.experience_file)
                print(
                    json.dumps(
                        {
                            "facts": len(inventory.facts),
                            "confirmed": len(inventory.confirmed_facts),
                            "version": inventory.sha256,
                        }
                    )
                )
            else:
                templates = [
                    TemplateSnapshot.model_validate_json(path.read_bytes())
                    for path in sorted(options.template_directory.glob("*/*.json"))
                    if not path.is_symlink()
                ]
                print(
                    json.dumps(
                        [
                            dict(
                                id=t.metadata.template_id,
                                version=t.metadata.version,
                                language=t.metadata.language,
                                derived=t.derived_from is not None,
                                baseline=t.baseline_pdf is not None,
                            )
                            for t in templates
                        ]
                    )
                )
        elif service == "application_writer" and args.command in {"artifact-get", "artifact-put"}:
            from job_watcher.application_writer.artifact_exec import handle, request_limit
            from job_watcher.application_writer.artifacts import ArtifactStore

            options = config.writer
            store = ArtifactStore(options.artifact_directory, options.artifact_max_bytes)
            raw = sys.stdin.read(request_limit(store.max_bytes) + 1)
            print(json.dumps(handle(store, args.command, raw)))
        elif service == "application_writer" and args.command == "publish-templates":
            from job_watcher.application_writer.catalog import publish_catalog

            with transaction(settings.database) as conn:
                count = publish_catalog(conn, config, datetime.now(UTC))
            print(json.dumps({"templates": count}))
        elif service == "application_writer" and args.command in {
            "writer-claim",
            "writer-heartbeat",
            "writer-inference",
            "writer-complete",
            "writer-defer",
            "writer-repair-claim",
            "writer-validation-claim",
            "writer-validation",
            "writer-correction-claim",
        }:
            from job_watcher.application_writer.repository import (
                GenerationClaim,
                claim_generation,
                save_inference,
                complete_generation,
                defer_generation,
                reserve_repair,
                pinned_options,
                renew_generation,
            )
            from job_watcher.application_writer.validation_repository import (
                reserve_validation,
                save_validation,
                reserve_correction,
            )

            incoming = (
                None if args.command == "writer-claim" else json.loads(sys.stdin.read(2097153))
            )
            with transaction(settings.database) as conn:
                now = datetime.now(UTC)
                if args.command == "writer-claim":
                    claim = claim_generation(conn, settings, now)
                    result = claim.model_dump(mode="json") if claim else None
                    if result:
                        for key in (
                            "experience_file",
                            "template_directory",
                            "artifact_directory",
                            "service_token_file",
                        ):
                            result["options"].pop(key, None)
                else:
                    claim = GenerationClaim.model_validate_json(json.dumps(incoming["claim"]))
                    snapshot = conn.execute(
                        "SELECT input_snapshot FROM draft_jobs WHERE job_id=%s",
                        (claim.request.job_id,),
                    ).fetchone()
                    if not snapshot:
                        raise ValueError("writer_job_not_found")
                    claim = claim.model_copy(
                        update={"options": pinned_options(snapshot[0], config.writer)}
                    )
                    if args.command == "writer-heartbeat":
                        renew_generation(conn, claim, now)
                    elif args.command == "writer-inference":
                        save_inference(
                            conn,
                            claim,
                            incoming["response"],
                            incoming.get("usage", {}),
                            now,
                            invocation_token=incoming.get("invocation_token"),
                        )
                    elif args.command == "writer-complete":
                        complete_generation(conn, claim, incoming["result"], now)
                    elif args.command == "writer-repair-claim":
                        result = reserve_repair(conn, claim, now)
                    elif args.command == "writer-validation-claim":
                        result = reserve_validation(conn, claim, now)
                    elif args.command == "writer-correction-claim":
                        result = reserve_correction(conn, claim, now)
                    elif args.command == "writer-validation":
                        save_validation(
                            conn,
                            claim,
                            incoming["response"],
                            incoming.get("usage", {}),
                            now,
                            invocation_token=incoming["invocation_token"],
                        )
                    else:
                        defer_generation(
                            conn,
                            claim,
                            incoming["error_code"],
                            now,
                            terminal=incoming.get("terminal", False),
                            usage=incoming.get("usage"),
                            invocation_token=incoming.get("invocation_token"),
                        )
                    if args.command not in {
                        "writer-repair-claim",
                        "writer-validation-claim",
                        "writer-correction-claim",
                    }:
                        result = {"accepted": True}
            print(json.dumps(result))
        elif service == "telegram_bot" and args.command == "export-feedback":
            from job_watcher.telegram_bot.feedback import export_feedback
            from job_watcher.application_writer.artifacts import private_write

            with transaction(settings.database) as conn:
                rows = export_feedback(conn, config.owner_id)
            private_write(args.output, json.dumps(rows, ensure_ascii=False, indent=2).encode())
            print(json.dumps({"records": len(rows)}))
        elif args.command == "discover-retained":
            from .matcher.opportunities import discover_retained

            with transaction(settings.database) as conn:
                result = discover_retained(
                    conn, config, datetime.now(UTC), limit=args.limit, after=args.after
                )
            print(json.dumps(result))
        elif args.command == "backfill-application-contexts":
            from job_watcher.matcher.application_context import backfill_application_contexts

            with transaction(settings.database) as conn:
                result = backfill_application_contexts(
                    conn, args.limit, args.after, datetime.now(UTC)
                )
            print(json.dumps(result))
        elif args.command in {"codex-claim", "codex-complete", "codex-status", "codex-ready"}:
            from job_watcher.matcher.semantic_repository import (
                claim_batch,
                complete_batch,
                semantic_status,
                matcher_ready,
                sync_jobs,
            )

            if args.command != "codex-ready" and (
                not getattr(config, "codex", None) or not config.codex.enabled
            ):
                raise ValueError("Codex matching is disabled")
            incoming = None
            if args.command == "codex-complete":
                incoming = json.loads(sys.stdin.read(200001))
                if not isinstance(incoming, dict):
                    raise ValueError("invalid Codex completion")
            with transaction(settings.database) as conn:
                now = datetime.now(UTC)
                if args.command == "codex-ready":
                    result = {"ready": matcher_ready(conn, config, now)}
                elif args.command == "codex-claim":
                    from job_watcher.matcher.feedback_learning import claim_interpretation

                    result = claim_interpretation(conn, config, now)
                    if result is None:
                        sync_jobs(conn, config, now)
                        if config.content.enabled and config.content.structural_triage:
                            from job_watcher.matcher.post_segmentation import claim_segmentation

                            result = claim_segmentation(conn, config, now)
                            from job_watcher.matcher.opportunities import apply_ready_segmentations

                            apply_ready_segmentations(conn, config, now)
                        if result is None:
                            result = claim_batch(conn, config, now)
                elif args.command == "codex-complete":
                    result = complete_batch(
                        conn,
                        config,
                        incoming["token"],
                        incoming.get("response"),
                        incoming.get("usage", {}),
                        now,
                        error=incoming.get("error"),
                    )
                else:
                    result = semantic_status(conn, config.codex, now)
            print(json.dumps(result))
        elif args.command in {"jev-claim", "jev-complete", "jev-status"}:
            from job_watcher.matcher import jev_shadow

            if not getattr(config, "jev", None) or not config.jev.enabled:
                raise ValueError("Jev pre-filter is disabled")
            incoming = None
            if args.command == "jev-complete":
                incoming = json.loads(sys.stdin.read(jev_shadow.MAX_COMPLETION_CHARACTERS + 1))
            with transaction(settings.database) as conn:
                now = datetime.now(UTC)
                if args.command == "jev-claim":
                    result = jev_shadow.claim(conn, config, now)
                elif args.command == "jev-complete":
                    result = jev_shadow.complete(conn, config, incoming, now)
                else:
                    result = jev_shadow.status(conn, now, config)
            print(json.dumps(result))
        elif args.command == "publish-cached-content":
            from job_watcher.web_reader.hirify_processor import publish_cached_content

            with transaction(settings.database) as conn:
                result = publish_cached_content(conn, args.limit, args.after)
            print(json.dumps(result))
        elif args.command == "enrich-retained":
            from job_watcher.config_live import LiveConfig
            from job_watcher.telegram_reader.enrichment import request_retained

            if not isinstance(config, LiveConfig):
                raise ValueError("enrichment requires live configuration")
            with transaction(settings.database) as conn:
                result = request_retained(conn, config, limit=args.limit, after=args.after)
            print(json.dumps(result))
        elif args.command in {"hirify-account", "reset-hirify"}:
            from job_watcher.web_reader.hirify_api import HirifyClient
            from psycopg.types.json import Jsonb

            if not getattr(config, "hirify_enabled", False):
                raise ValueError("Hirify is disabled")
            client = HirifyClient(
                config.hirify_credentials_file, timeout=config.hirify_request_timeout_seconds
            )
            setup = client.request("GET", "/setup/status")
            account = client.request("GET", "/me")
            if args.command == "reset-hirify":
                with transaction(settings.database) as conn:
                    conn.execute(
                        "UPDATE hirify_api_state SET blocked_code=NULL,last_error_code=NULL,next_request_at=NULL,last_account_check_at=%s,account=%s,notice=NULL WHERE singleton",
                        (datetime.now(UTC), Jsonb(account)),
                    )
            print(
                json.dumps(
                    {
                        "verified": True,
                        "setup": setup,
                        "quota": account.get("quota"),
                        "limits": account.get("limits"),
                    }
                )
            )
        elif args.command == "submit":
            publications = _load_publications(args.fixture)
            adapter = import_module(f"job_watcher.{service}.adapter")
            for publication in publications:
                adapter.validate_source(config, publication.source_id)
            for publication in publications:
                result = adapter.submit_fixture(settings, publication)
                print(json.dumps(asdict(result), default=str))
        elif args.command in {"feed", "feed-item"}:
            from job_watcher.matcher.feed import list_feed, read_item

            with transaction(settings.database) as conn:
                if args.command == "feed":
                    data = list_feed(
                        conn,
                        config=config,
                        limit=args.limit,
                        page=args.page,
                        sort=args.sort,
                        q=args.q or "",
                        source=args.source,
                        category=args.category,
                        profile=args.profile,
                        min_score=args.min_score,
                        snapshot=args.snapshot,
                    )
                    data.update(
                        profiles=[
                            dict(id=p.id, name=p.name, version=p.version) for p in config.profiles
                        ],
                        sources=config.source_labels,
                        match_thresholds=config.match_thresholds.model_dump(mode="json")
                        if config.match_thresholds
                        else None,
                    )
                else:
                    data = read_item(conn, args.item_id, args.publication, config=config)
            print(json.dumps(data))
        elif args.command == "replay-retrieval":
            from job_watcher.matcher import retrieval_replay

            content = getattr(config, "content", None)
            if not 1 <= args.limit <= retrieval_replay.MAX_LIMIT:
                raise ValueError("replay limit out of range")
            if content is None or not content.enabled:
                raise ValueError("retrieval replay requires enabled content retrieval")
            with args.manifest.open("rb") as handle:
                raw = handle.read(1048577)
            if len(raw) > 1048576:
                raise ValueError("manifest too large")
            manifest = json.loads(raw)
            now = datetime.now(UTC)
            with transaction(settings.database) as conn:
                if args.apply:
                    result = retrieval_replay.apply_retrieval_replay(
                        conn,
                        manifest,
                        now,
                        current_extraction_version=content.extraction_fingerprint,
                        limit=args.limit,
                    )
                else:
                    conn.execute("SET TRANSACTION READ ONLY")
                    result = retrieval_replay.plan_retrieval_replay(
                        conn, manifest, limit=args.limit, now=now
                    )
            print(json.dumps(result))
        elif args.command == "recover-retrieval":
            from job_watcher.matcher.retrieval_recovery import recover_retrievals

            content = getattr(config, "content", None)
            if not 1 <= args.limit <= 200:
                raise ValueError("recovery limit out of range")
            if content is None or not content.enabled:
                raise ValueError("retrieval recovery requires enabled content retrieval")
            with transaction(settings.database) as conn:
                if args.dry_run:
                    conn.execute("SET TRANSACTION READ ONLY")
                result = recover_retrievals(
                    conn,
                    datetime.now(UTC),
                    current_extraction_version=content.extraction_fingerprint,
                    limit=args.limit,
                    dry_run=args.dry_run,
                )
            print(json.dumps(result))
        elif args.command == "recheck-profile":
            from job_watcher.config_live import LiveConfig
            from job_watcher.matcher.live_processor import recheck_profile

            if not isinstance(config, LiveConfig):
                raise ValueError("recheck requires live configuration")
            with transaction(settings.database) as conn:
                page = recheck_profile(
                    conn,
                    config.profiles,
                    args.profile_id,
                    args.limit,
                    args.after,
                    args.notify,
                    config.aliases,
                    scored=config.scored_monitoring,
                    codex=config.codex,
                    content=config.content,
                )
            print(json.dumps(asdict(page), default=str))
        elif args.command in {"reset-connection", "replay-delivery", "reset-reader"}:
            from job_watcher.config_live import LiveConfig

            if not isinstance(config, LiveConfig):
                raise ValueError("recovery requires explicit live configuration")
            now = datetime.now(UTC)
            if args.command == "reset-reader":
                import asyncio
                from job_watcher.telegram_reader.auth import inspect_reader_sources

                if config.owner_user_id is None:
                    raise ValueError("pin the account owner before recovery")
                metadata = asyncio.run(inspect_reader_sources(config))
                with transaction(settings.database) as conn:
                    for source in metadata["sources"]:
                        configured = next(s for s in config.sources if s.id == source["id"])
                        if configured.peer_id != source["peer_id"]:
                            raise ValueError("pin source identities before recovery")
                        row = conn.execute(
                            "SELECT peer_id FROM telegram_source_state WHERE source_id=%s",
                            (source["id"],),
                        ).fetchone()
                        if row and row[0] != source["peer_id"]:
                            raise ValueError("source identity changed; use a new source ID")
                        conn.execute(
                            "UPDATE telegram_source_state SET next_retry_at=NULL,last_error_code=NULL,consecutive_failures=0 WHERE source_id=%s",
                            (source["id"],),
                        )
            else:
                from job_watcher.telegram_bot.live_runtime import (
                    create_bot_client,
                    reset_bot_connection,
                )

                client = create_bot_client(config)
                reset_bot_connection(settings, client, now)
                if args.command == "replay-delivery":
                    from job_watcher.telegram_bot.delivery import replay_delivery

                    with transaction(settings.database) as conn:
                        replayed = replay_delivery(conn, args.delivery_id, now)
                    print(json.dumps({"replayed": replayed}))
                    return 0 if replayed else 1
            print(json.dumps({"connection_reset": True}))
        elif args.command == "messages":
            with transaction(settings.database) as conn:
                messages = list_local_messages(conn, config.owner_id)
            print(json.dumps([asdict(message) for message in messages], default=str))
        elif args.command == "replay-failed":
            with transaction(settings.database) as conn:
                replayed = replay_failed(conn, args.event_id, datetime.now(UTC))
            print(json.dumps({"event_id": str(args.event_id), "replayed": replayed}))
            return 0 if replayed else 1
        elif args.command == "migrate":
            with transaction(settings.database) as conn:
                apply_migrations(conn, service)
        elif args.command == "status":
            with transaction(settings.database) as conn:
                status = read_status(conn, service, config)
            print(json.dumps(status))
        elif args.command == "health":
            check_health(settings)
        else:
            run_service(settings)
        return 0
    except (ValueError, OSError):
        print(
            "Configuration or input error; check command, fields, and required environment variables.",
            file=sys.stderr,
        )
        return 2
    except Exception as error:
        from job_watcher.infrastructure.diagnostics import safe_error_code

        print(
            json.dumps({"state": "failed", "error_code": safe_error_code(error)}), file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
