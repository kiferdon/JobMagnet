"""Drive the render gateway with the worker's own client (harness only).

Runs inside the web-reader image on the render-control network. Prints one JSON
summary: health plus, per URL, the named status, counters, denial codes and the
unchanged extractor's verdict on a rendered DOM. It never prints DOM or page text.

Usage: check.py WAIT_SECONDS URL [URL ...]
"""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from job_watcher.contracts.rendering import RenderRequestV1, RenderingSettings, RequestBudgets
from job_watcher.web_reader.job_pages import PageError, extract_job_page
from job_watcher.web_reader.render_worker import RenderClient


def main(argv):
    wait, urls = float(argv[1]), argv[2:]
    settings = RenderingSettings(
        enabled=True,
        gateway_url=os.environ.get("RENDER_GATEWAY_URL", "http://render-gateway:8790"),
        secret_file=Path("/run/secrets/render_control"),
    )
    client = RenderClient(settings)
    deadline = time.monotonic() + wait
    health = client.health()
    while (health is None or not health.ready) and time.monotonic() < deadline:
        time.sleep(1)
        health = client.health()
    output = {"health": health.model_dump(mode="json") if health else None, "renders": {}}
    for url in urls:
        request = RenderRequestV1(
            request_id=uuid4(),
            url=url,
            deadline_at=datetime.now(UTC) + timedelta(seconds=50),
            budgets=RequestBudgets(),
        )
        started = time.monotonic()
        result = client.render(request)
        summary = {
            "status": result.status,
            "seconds": round(time.monotonic() - started, 2),
            "http_status": result.http_status,
            "counters": result.counters.model_dump(),
            "denials": sorted({d.code for d in result.denials}),
            "denied_hosts": sorted({d.host for d in result.denials if d.host}),
            "cooldown_hosts": sorted({c.host for c in result.host_cooldowns}),
            "sandbox_verified": result.sandbox_verified,
            "renderer": result.renderer.model_dump() if result.renderer else None,
            "dom_bytes": len(result.dom.encode()) if result.dom else None,
        }
        if result.status == "rendered":
            try:
                page = extract_job_page(result.final_url, result.dom, "text/html")
                summary["jobs"] = len(page.jobs)
                summary["job_kind"] = page.jobs[0].source_kind if page.jobs else None
                summary["synthetic_title"] = bool(
                    page.jobs and "Synthetic Platform Engineer" in (page.jobs[0].title or "")
                )
                summary["eu_restriction"] = bool(
                    page.jobs and "Must reside in the EU" in page.jobs[0].text
                )
            except PageError as error:
                summary["extraction_error"] = error.code
        output["renders"][url] = summary
    print(json.dumps(output, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
