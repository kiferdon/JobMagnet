"""Exercise the UI in an isolated Chrome profile with synthetic data only."""

from datetime import UTC, datetime
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Thread
import time

from job_watcher.dashboard.server import create_server


class SyntheticProvider:
    def __init__(self):
        self.calls = 0
        self.detail_calls = 0
        self.action = None
        self.items = []
        for index, (score, coverage, category, role) in enumerate(
            [
                ("1.00", "1.00", "strong", "Senior systems engineer"),
                ("0.50", "0.50", "potential", "Platform engineer"),
                ("0.88", "1.00", "rejected", "Infrastructure engineer"),
            ],
            1,
        ):
            self.items.append(
                dict(
                    id=f"00000000-0000-0000-0000-{index:012}",
                    score=score,
                    coverage=coverage,
                    category=category,
                    role=role,
                    company=["Spruce Labs", "Northstar", "Copperfield"][index - 1],
                    preview='Synthetic C++ and distributed systems opportunity. <img src=x onerror="window.pwned=true">',
                    state="scored",
                    version=1,
                    score_state="scored",
                    sources=["example-channel"],
                    source_count=1,
                    received_at=datetime.now(UTC).isoformat(),
                    blockers=["Hiring country does not match"] if index == 3 else [],
                    unknown=["Work authorization unknown"] if index == 2 else [],
                    profile_id="synthetic",
                    profile_name="Systems profile",
                    results=[],
                )
            )

    def feed(self, filters):
        self.calls += 1
        items = list(self.items)
        if self.calls >= 3:
            items.append(
                {
                    **self.items[1],
                    "id": "00000000-0000-0000-0000-000000000004",
                    "role": "New incoming vacancy",
                }
            )
        q = filters.get("q", "").casefold()
        items = [
            i
            for i in items
            if q in (i["role"] + " " + i["preview"]).casefold()
            and (not filters.get("category") or i["category"] == filters["category"])
        ]
        if filters.get("sort") == "score":
            items.sort(key=lambda i: float(i["score"]), reverse=True)
        return dict(
            items=items,
            total=len(items),
            has_next=False,
            snapshot=datetime.now(UTC).isoformat(),
            profiles=[dict(id="synthetic", name="Systems profile")],
            sources={"example-channel": "@example_jobs"},
        )

    def item(self, ident, publication=0):
        original = next((i for i in self.items if i["id"] == ident), self.items[1])
        result = dict(
            profile_name="Systems profile",
            score=original["score"],
            coverage=original["coverage"],
            category=original["category"],
            violated=original["blockers"],
            unknown=original["unknown"],
            satisfied=["Skills meet the profile"],
            breakdown=[dict(field="skills", outcome="matched", match="1", weight="1")],
        )
        if ident.endswith("000000000003"):
            self.detail_calls += 1
            revision = self.detail_calls
            if revision == 1:
                time.sleep(0.6)
            original = {**original, "role": f"Detail revision {revision}", "version": revision}
        return {
            **original,
            "evaluation": dict(
                profile_results=[result],
                facts={"skills": ["C++", "SQL"]},
                application_url="https://example.test/jobs/42",
                publication_urls=[],
            ),
            "publications": [
                {"text": "Synthetic vacancy body. <script>window.pwned=true</script>"}
            ],
            "revisions": [],
        }

    def status(self):
        return dict(
            services=[
                dict(
                    service=s,
                    state="exited" if self.action == "stop" else "running",
                    health="healthy",
                )
                for s in ["telegram-reader", "matcher", "telegram-bot", "postgres", "rabbitmq"]
            ],
            operation=dict(
                action=self.action,
                state="succeeded",
                output="Synthetic controlled operation output",
            )
            if self.action
            else None,
        )

    def logs(self, services, tail):
        return dict(
            text="matcher | 2026-10-23T10:00:00Z synthetic worker ready\ntelegram-bot | 2026-10-23T10:00:01Z synthetic connection confirmed\n",
            services=services,
            checked_at=datetime.now(UTC).isoformat(),
        )

    def control(self, action):
        self.action = action
        return dict(action=action, state="succeeded")


def main():
    root = Path(__file__).resolve().parents[1]
    workspace = root / ".superpowers/sdd/2026-10-23-live-scored-monitor"
    workspace.mkdir(parents=True, exist_ok=True)
    key = "synthetic-dashboard-browser-key"
    server = create_server(("127.0.0.1", 0), SyntheticProvider(), key)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with tempfile.TemporaryDirectory(prefix="jw-browser-") as directory:
        chrome = subprocess.Popen(
            [
                "google-chrome",
                "--headless",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-background-networking",
                "--no-first-run",
                "--remote-debugging-port=0",
                "--user-data-dir=" + directory,
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            marker = Path(directory) / "DevToolsActivePort"
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                if chrome.poll() is not None:
                    raise RuntimeError("Chrome failed to start")
                time.sleep(0.1)
            port = marker.read_text().splitlines()[0]
            return subprocess.call(
                [
                    "node",
                    str(root / "scripts/check_dashboard_browser.mjs"),
                    port,
                    f"http://127.0.0.1:{server.server_port}/#key={key}",
                    str(workspace),
                ],
                env=os.environ,
            )
        finally:
            chrome.terminate()
            try:
                chrome.wait(timeout=10)
            except subprocess.TimeoutExpired:
                chrome.kill()
                chrome.wait()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
