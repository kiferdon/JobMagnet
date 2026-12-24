from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from job_watcher.matcher import jev, jev_shadow
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings
from tests.unit.test_jev import answers

NOW = datetime(2026, 12, 3, 8, tzinfo=UTC)
TEXT = "We are hiring a C++ developer. Remote work. Synthetic shadow vacancy."


class JevShadowDatabaseTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self, "matcher", codex={"enabled": True}, jev={"enabled": True, "batch_size": 2}
        ).config

    def job(self, conn, text=TEXT, *, vacancy_id=None, created=NOW, state="pending"):
        vacancy_id = vacancy_id or uuid4()
        conn.execute(
            "INSERT INTO vacancies(vacancy_id,canonical_key) VALUES(%s,%s) ON CONFLICT DO NOTHING",
            (vacancy_id, "synthetic:" + str(vacancy_id)),
        )
        job_id = uuid4()
        conn.execute(
            "INSERT INTO codex_jobs(job_id,vacancy_id,cache_key,text_body,state,created_at,"
            "next_attempt_at) VALUES(%s,%s,%s,%s,%s,%s,%s)",
            (job_id, vacancy_id, str(uuid4()), text, state, created, created),
        )
        return vacancy_id, job_id

    def reply(self, batch, **picks):
        items = []
        for item in batch["items"]:
            questions = jev.build_questions(self.config.profiles, item["feedback_rules"])
            items.append(
                dict(
                    id=item["id"],
                    answers=answers(questions, **picks),
                    usage={"input_tokens": 900, "output_tokens": 0},
                    model="jev-1.14.0",
                )
            )
        return dict(token=batch["token"], items=items, error=None)

    def test_each_codex_job_is_shadowed_once_and_stored(self):
        with self.role_connection("matcher") as conn:
            vacancy, first = self.job(conn)
            # The same text in another Codex job (changed profiles) is judged again.
            _, again = self.job(conn, vacancy_id=vacancy, created=NOW + timedelta(seconds=1))
            _, other = self.job(
                conn,
                "Different synthetic text.",
                vacancy_id=vacancy,
                created=NOW + timedelta(seconds=2),
            )
            self.job(conn, "Old synthetic text.", created=NOW - timedelta(days=3))
            self.job(conn, "Superseded synthetic text.", state="superseded")
            batch = jev_shadow.claim(conn, self.config, NOW)
            self.assertEqual([str(first), str(again)], [i["id"] for i in batch["items"]])
            self.assertEqual(TEXT, batch["items"][0]["text"])
            rest = jev_shadow.claim(conn, self.config, NOW)
            self.assertEqual([str(other)], [i["id"] for i in rest["items"]])
            self.assertIsNone(jev_shadow.claim(conn, self.config, NOW))  # all leased
            result = jev_shadow.complete(conn, self.config, self.reply(batch), NOW)
            self.assertEqual({"completed": 2, "failed": 0}, result)  # shadow: no filtering
            row = conn.execute(
                "SELECT state,send,reason,send_lenient,best_score,input_tokens,model,"
                "results->'synthetic-cpp'->>'profile_id' FROM jev_shadow WHERE job_id=%s",
                (first,),
            ).fetchone()
            self.assertEqual("succeeded", row[0])
            # The synthetic profile has no candidate facts, so readiness is unscored.
            self.assertEqual((True, "unscored", True, None), row[1:5])
            self.assertEqual((900, "jev-1.14.0", "synthetic-cpp"), row[5:8])
            jev_shadow.complete(conn, self.config, self.reply(rest), NOW)
            self.assertIsNone(jev_shadow.claim(conn, self.config, NOW + timedelta(minutes=1)))
            status = jev_shadow.status(conn, NOW, self.config)
            self.assertEqual({"succeeded": 3}, status["states"])
            self.assertEqual(("shadow", 0), (status["mode"], status["filtered_7d"]))
            # Codex jobs are untouched.
            self.assertEqual(
                0,
                conn.execute(
                    "SELECT count(*) FROM codex_jobs WHERE state<>'pending' "
                    "AND text_body NOT LIKE 'Superseded%%'"
                ).fetchone()[0],
            )

    def test_failures_retry_then_stop_and_leases_expire(self):
        with self.role_connection("matcher") as conn:
            _, job_id = self.job(conn)
            batch = jev_shadow.claim(conn, self.config, NOW)
            failure = dict(
                token=batch["token"], items=[dict(id=str(job_id), error="jev_unavailable")]
            )
            self.assertEqual(
                {"completed": 0, "failed": 1}, jev_shadow.complete(conn, self.config, failure, NOW)
            )
            state = conn.execute(
                "SELECT state,attempts,last_error_code,next_attempt_at FROM jev_shadow"
            ).fetchone()
            self.assertEqual(("pending", 1, "jev_unavailable"), state[:3])
            self.assertGreater(state[3], NOW)
            later = NOW + timedelta(hours=2)
            batch = jev_shadow.claim(conn, self.config, later)
            # Answers that do not match the matcher's questions are rejected, not stored.
            bad = self.reply(batch)
            bad["items"][0]["answers"].pop("screen.is_vacancy")
            jev_shadow.complete(conn, self.config, bad, later)
            self.assertEqual(
                ("pending", "jev_invalid_response"),
                conn.execute("SELECT state,last_error_code FROM jev_shadow").fetchone(),
            )
            # The third attempt's lease expires: attempts are exhausted.
            batch = jev_shadow.claim(conn, self.config, later + timedelta(hours=2))
            self.assertIsNotNone(batch)
            jev_shadow.claim(conn, self.config, later + timedelta(hours=4))
            self.assertEqual(
                ("failed", "jev_lease_expired"),
                conn.execute("SELECT state,last_error_code FROM jev_shadow").fetchone(),
            )

    def test_daily_limit_and_disabled_settings(self):
        config = make_live_settings(
            self,
            "matcher",
            codex={"enabled": True},
            jev={"enabled": True, "daily_vacancy_limit": 1},
        ).config
        with self.role_connection("matcher") as conn:
            self.job(conn, "First synthetic text.")
            self.job(conn, "Second synthetic text.")
            batch = jev_shadow.claim(conn, config, NOW)
            self.assertEqual(1, len(batch["items"]))
            self.assertIsNone(jev_shadow.claim(conn, config, NOW))
            disabled = make_live_settings(self, "matcher", codex={"enabled": True}).config
            self.assertIsNone(jev_shadow.claim(conn, disabled, NOW))
            json.dumps(batch)  # the claim is plain JSON for the host worker


class JevFilterDatabaseTests(ServiceCase):
    """Filter mode: the strict decision gates Codex; failures and delays fail open."""

    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self,
            "matcher",
            codex={"enabled": True, "flush_seconds": 0},
            jev={"enabled": True, "mode": "filter", "batch_size": 5},
        ).config

    def vacancy(self, conn, number, text, now=NOW):
        from job_watcher.contracts.events import EventEnvelopeV2
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from job_watcher.matcher.semantic_repository import accept_content
        from tests.live_helpers import live_publication_data

        url = f"https://hirify.me/jobs/{number}-synthetic"
        publication = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(
                    external_id=str(number),
                    publication_url=f"https://t.me/example/{number}",
                    application_url=url,
                    published_at=now.isoformat(),
                    discovered_at=now.isoformat(),
                )
            )
        )
        LiveMatcherProcessor(
            self.config.profiles, codex=self.config.codex, admission=self.config.admission
        ).handle(
            conn,
            EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=now,
                correlation_id=uuid4(),
                payload=publication,
            ),
        )
        accept_content(
            conn,
            ApiVacancyContent(application_url=url, text=text, fetched_at=now),
            self.config.profiles,
            self.config.codex,
            now,
        )
        return conn.execute(
            "SELECT j.vacancy_id,j.job_id FROM codex_jobs j JOIN current_content_jobs c "
            "USING(job_id) WHERE j.text_body=%s",
            (text,),
        ).fetchone()

    def answer(self, conn, now, drop=(), fail=()):
        batch = jev_shadow.claim(conn, self.config, now)
        items = []
        for item in batch["items"]:
            text = conn.execute(
                "SELECT text_body FROM codex_jobs WHERE job_id=%s", (item["id"],)
            ).fetchone()[0]
            if text in fail:
                items.append(dict(id=item["id"], error="jev_unavailable"))
                continue
            questions = jev.build_questions(self.config.profiles, item["feedback_rules"])
            picks = {"screen.is_vacancy": 0.0} if text in drop else {}
            items.append(
                dict(
                    id=item["id"],
                    answers=answers(questions, **picks),
                    usage={"input_tokens": 900, "output_tokens": 0},
                    model="jev-1.14.0",
                )
            )
        return jev_shadow.complete(
            conn, self.config, dict(token=batch["token"], items=items, error=None), now
        )

    def claimed(self, conn, now):
        from job_watcher.matcher.semantic_repository import claim_batch

        batch = claim_batch(conn, self.config, now)
        return sorted(i["text"] for i in batch["items"]) if batch else []

    def test_drop_screens_out_before_codex_and_owner_can_force(self):
        from job_watcher.matcher.admission_repository import reprocess_publication
        from job_watcher.matcher.semantic_repository import matcher_ready

        with self.role_connection("matcher") as conn:
            vacancy, job = self.vacancy(conn, 501, "Synthetic webinar announcement")
            self.assertFalse(matcher_ready(conn, self.config, NOW))
            self.assertEqual([], self.claimed(conn, NOW))  # waits for Jev
            result = self.answer(conn, NOW, drop={"Synthetic webinar announcement"})
            self.assertEqual({"completed": 1, "failed": 0, "filtered": 1}, result)
            self.assertEqual(
                "screened_out",
                conn.execute("SELECT state FROM codex_jobs WHERE job_id=%s", (job,)).fetchone()[0],
            )
            self.assertEqual(
                ("screened_out", "jev_not_vacancy"),
                conn.execute(
                    "SELECT state,reason FROM vacancy_processing WHERE vacancy_id=%s", (vacancy,)
                ).fetchone(),
            )
            later = NOW + timedelta(hours=2)
            self.assertEqual([], self.claimed(conn, later))  # never reaches Codex
            self.assertEqual(1, jev_shadow.status(conn, later, self.config)["filtered_7d"])
            reprocess_publication(conn, self.config, "allowed", "501", 1, later)
            forced = self.claimed(conn, later + timedelta(seconds=1))
            self.assertEqual(["Synthetic webinar announcement"], forced)

    def test_sends_failures_and_late_decisions_reach_codex(self):
        self.config = self.config.model_copy(
            update={"jev": self.config.jev.model_copy(update={"batch_size": 2, "max_attempts": 1})}
        )
        with self.role_connection("matcher") as conn:
            self.vacancy(conn, 601, "Synthetic C++ vacancy A")
            self.vacancy(conn, 602, "Synthetic C++ vacancy B", NOW + timedelta(seconds=1))
            self.vacancy(conn, 603, "Synthetic C++ vacancy C", NOW + timedelta(seconds=2))
            # Jev sends A and fails on B for good; C is never judged.
            result = self.answer(conn, NOW, fail={"Synthetic C++ vacancy B"})
            self.assertEqual({"completed": 1, "failed": 1, "filtered": 0}, result)
            soon = NOW + timedelta(minutes=5)
            self.assertEqual(
                ["Synthetic C++ vacancy A", "Synthetic C++ vacancy B"], self.claimed(conn, soon)
            )
            conn.execute("UPDATE codex_jobs SET state='succeeded' WHERE state='processing'")
            # C has no decision: Codex waits, then fails open after the wait.
            self.assertEqual([], self.claimed(conn, NOW + timedelta(minutes=29)))
            self.assertEqual(
                ["Synthetic C++ vacancy C"], self.claimed(conn, NOW + timedelta(minutes=31))
            )

    def test_drop_of_a_re_enqueued_job_is_applied_again(self):
        from job_watcher.matcher.semantic_repository import enqueue_vacancy, matcher_ready

        with self.role_connection("matcher") as conn:
            vacancy, job = self.vacancy(conn, 801, "Synthetic course advert")
            self.answer(conn, NOW, drop={"Synthetic course advert"})
            later = NOW + timedelta(minutes=10)
            enqueue_vacancy(conn, vacancy, self.config.profiles, self.config.codex, later)
            self.assertEqual(
                "pending",
                conn.execute("SELECT state FROM codex_jobs WHERE job_id=%s", (job,)).fetchone()[0],
            )
            self.assertTrue(matcher_ready(conn, self.config, later))  # wakes the claim
            self.assertEqual([], self.claimed(conn, later))
            self.assertEqual(
                "screened_out",
                conn.execute("SELECT state FROM codex_jobs WHERE job_id=%s", (job,)).fetchone()[0],
            )

    def test_existing_jev_drop_is_applied_while_codex_is_paused(self):
        from job_watcher.matcher.semantic_repository import enqueue_vacancy, matcher_ready

        with self.role_connection("matcher") as conn:
            vacancy, job = self.vacancy(conn, 802, "Synthetic conference advert")
            self.answer(conn, NOW, drop={"Synthetic conference advert"})
            _, eligible = self.vacancy(conn, 803, "Synthetic C++ vacancy")
            self.answer(conn, NOW)
            later = NOW + timedelta(minutes=10)
            conn.execute(
                "UPDATE codex_state SET last_error_code='codex_quota',next_attempt_at=%s "
                "WHERE singleton",
                (later + timedelta(hours=1),),
            )
            enqueue_vacancy(conn, vacancy, self.config.profiles, self.config.codex, later)
            self.assertTrue(matcher_ready(conn, self.config, later))
            self.assertEqual([], self.claimed(conn, later))
            self.assertEqual(
                ("screened_out", "jev_not_vacancy"),
                conn.execute(
                    "SELECT state,reason FROM vacancy_processing WHERE vacancy_id=%s", (vacancy,)
                ).fetchone(),
            )
            self.assertFalse(matcher_ready(conn, self.config, later))

            # The Jev worker can settle the same decision even if Codex isn't polling.
            enqueue_vacancy(conn, vacancy, self.config.profiles, self.config.codex, later)
            self.assertIsNone(jev_shadow.claim(conn, self.config, later))
            self.assertEqual(
                [("screened_out", 0), ("pending", 0)],
                [
                    conn.execute(
                        "SELECT state,attempts FROM codex_jobs WHERE job_id=%s", (job_id,)
                    ).fetchone()
                    for job_id in (job, eligible)
                ],
            )

    def test_jev_serves_waiting_codex_jobs_first_and_shadow_mode_never_gates(self):
        from job_watcher.matcher.semantic_repository import claim_batch

        with self.role_connection("matcher") as conn:
            self.vacancy(conn, 701, "Synthetic C++ vacancy old", NOW - timedelta(hours=2))
            self.vacancy(conn, 702, "Synthetic C++ vacancy new")
            config = self.config.model_copy(
                update={"jev": self.config.jev.model_copy(update={"batch_size": 1})}
            )
            first = jev_shadow.claim(conn, config, NOW)
            text = conn.execute(
                "SELECT text_body FROM codex_jobs WHERE job_id=%s", (first["items"][0]["id"],)
            ).fetchone()[0]
            # The old job is past the wait (Codex may take it); the new one waits for Jev.
            self.assertEqual("Synthetic C++ vacancy new", text)
            shadow = self.config.model_copy(
                update={"jev": self.config.jev.model_copy(update={"mode": "shadow"})}
            )
            batch = claim_batch(conn, shadow, NOW)
            self.assertEqual(2, len(batch["items"]))
