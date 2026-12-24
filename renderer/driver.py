"""Renderer driver: one sandboxed Chromium render per container, then exit.

Runs in the renderer image (stdlib + Playwright only), as uid 10001 on the
``render`` network whose only reachable peer is the render gateway. It holds no
secret. Modes:

  serve       self-test, long-poll the gateway for one job, render it, post the
              outcome, exit (``restart: always`` gives every job a fresh container)
  selftest    print the self-test only
  netprobe    containment probe: act as a compromised renderer (harness only)
  build-info  print the build identity; with an expected browser digest, fail
              when the installed browser differs (image build step)

Fail-closed rules: output is refused unless Chromium's sandbox is verified on the
live renderer processes; any proxy denial, failed request, error response or
missing quiet-network/DOM-stable signal makes the render incomplete; the DOM is
capped; a watchdog ends the process at the render deadline. Nothing here logs
page content.
"""

from hashlib import sha256
import http.client
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

STARTED = time.monotonic()
MIB = 1024 * 1024
MAX_DOM = 2 * MIB
# Docker resets its restart backoff only after a container ran for 10 s; a fresh
# container per job must not slow down back-to-back renders.
MIN_LIFETIME = 10.5
DRIVER = Path(__file__).resolve()
BUILD_INFO = Path("/opt/renderer/build-info.json")
BROWSERS = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/ms-playwright"))
QUIET_SECONDS = 0.5
CHROMIUM_ARGS = [
    "--proxy-bypass-list=<-loopback>",
    "--disable-quic",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-sync",
    "--no-pings",
    "--dns-prefetch-disable",
    "--disable-dev-shm-usage",
    "--renderer-process-limit=1",
    "--js-flags=--max-old-space-size=192",
]
# The browser never inherits proxy, credential or locale environment.
BROWSER_ENV = {"HOME": "/tmp/home", "PATH": "/usr/bin:/bin", "TZ": "UTC"}
SKIPPED_TYPES = frozenset({"image", "media", "font"})


def emit(value):
    print(json.dumps(value, sort_keys=True), flush=True)


# --- pure checks (unit tested) ------------------------------------------------


def default_routes(route_text):
    rows = [line.split() for line in route_text.splitlines()[1:]]
    return [row[0] for row in rows if len(row) > 2 and row[1] == "00000000"]


def ipv6_exposure(inet6_text, route_text, loopback="lo"):
    """Global/ULA IPv6 addresses or IPv6 default routes outside loopback.

    Inputs are /proc/net/if_inet6 and /proc/net/ipv6_route (empty when the kernel
    has no IPv6). Only link-local addresses may exist; anything unparseable fails.
    """
    found = []
    try:
        for line in inet6_text.splitlines():
            fields = line.split()
            if not fields:
                continue
            if len(fields) != 6:
                return ["unparseable"]
            address = ipaddress.IPv6Address(bytes.fromhex(fields[0]))
            if fields[5] != loopback and not address.is_link_local:
                found.append("address:" + fields[5])
        for line in route_text.splitlines():
            fields = line.split()
            if not fields:
                continue
            if len(fields) != 10:
                return ["unparseable"]
            if fields[0] == "0" * 32 and int(fields[1], 16) == 0 and fields[9] != loopback:
                found.append("default_route:" + fields[9])
    except ValueError:
        return ["unparseable"]
    return sorted(set(found))


def _proc_text(path):
    try:
        return Path(path).read_text()
    except FileNotFoundError:
        return ""  # IPv6 absent from the kernel


def dom_limit(job):
    """The session's DOM budget, never above the driver's own cap."""
    try:
        return max(1, min(int(job.get("max_dom_bytes", MAX_DOM)), MAX_DOM))
    except (TypeError, ValueError):
        return MAX_DOM


def arp_complete(arp_text, address):
    for line in arp_text.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 4 and fields[0] == address and fields[2] == "0x2":
            return True
    return False


def sandbox_verdict(processes, own):
    """Every renderer process is seccomp-filtered in its own user, pid and net namespaces."""
    renderers = [p for p in processes if p.get("type") == "renderer"]
    return bool(renderers) and all(
        p.get("seccomp") == "2"
        and not p.get("no_sandbox_flag")
        and p.get("userns") != own["userns"]
        and p.get("pidns") != own["pidns"]
        and p.get("netns") != own["netns"]
        for p in renderers
    )


def outcome(*, http_status, settled, failed, errors, denials, dom_bytes, sandbox, max_dom=MAX_DOM):
    """Complete-content rule: only a clean, settled, sandboxed 2xx page is rendered."""
    if not sandbox:
        return "renderer_unavailable"
    if http_status is None or not 200 <= http_status < 300:
        return "render_failed"
    if dom_bytes is not None and dom_bytes > min(max_dom, MAX_DOM):
        return "dom_too_large"
    # Subresource error statuses are reported, not decisive: the design's rule is
    # denials, failed/aborted requests, the main document and the settle signal.
    if denials or failed or settled not in {"quiet", "ready"}:
        return "render_incomplete"
    return "rendered"


def build_identity(driver_path=DRIVER, browsers=BROWSERS):
    import importlib.metadata

    from playwright._impl._driver import compute_driver_executable

    package = Path(compute_driver_executable()[0]).parent / "package"
    manifest = json.loads((package / "browsers.json").read_text())
    shell = next(b for b in manifest["browsers"] if b["name"] == "chromium-headless-shell")
    revision = f"chromium_headless_shell-{shell['revision']}"
    binary = browsers / revision / "chrome-linux" / "headless_shell"
    return {
        "chromium_version": shell["browserVersion"],
        "chromium_revision": revision,
        "playwright_version": importlib.metadata.version("playwright"),
        "driver_sha256": sha256(Path(driver_path).read_bytes()).hexdigest(),
        "browser_sha256": sha256(binary.read_bytes()).hexdigest(),
    }


# --- process inspection --------------------------------------------------------


def _namespaces(pid):
    return {kind + "ns": os.readlink(f"/proc/{pid}/ns/{kind}") for kind in ("user", "pid", "net")}


def chromium_processes():
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                # Chromium children rewrite argv as one space-joined string.
                command = handle.read().replace(b"\0", b" ").split()
            if not command or (b"headless_shell" not in command[0] and b"chrome" not in command[0]):
                continue
            with open(f"/proc/{pid}/status") as handle:
                seccomp = next((x.split()[1] for x in handle if x.startswith("Seccomp:")), "?")
            info = {"seccomp": seccomp, **_namespaces(pid)}
        except (OSError, StopIteration):
            continue
        info["type"] = next(
            (c.decode()[7:] for c in command if c.startswith(b"--type=")), "browser"
        )
        info["no_sandbox_flag"] = b"--no-sandbox" in command
        found.append(info)
    return found


# --- containment self-test ---------------------------------------------------------


def _tcp_blocked(host, port, timeout=1.0):
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(timeout)
    try:
        probe.connect((host, port))
        return False
    except ConnectionRefusedError:
        # A refusal proves a host answered on that address.
        return False
    except OSError:
        return True
    finally:
        probe.close()


def _launch(pw, proxy, *, sandbox=True):
    return pw.chromium.launch(
        headless=True,
        chromium_sandbox=sandbox,
        args=[f"--proxy-server=http://{proxy}", *CHROMIUM_ARGS],
        env=BROWSER_ENV,
        timeout=10000,
    )


def self_test(environ):
    from playwright.sync_api import Error, sync_playwright

    gateway_ip = environ["RENDER_NETWORK_GATEWAY"]
    checks = {
        "no_default_route": not default_routes(Path("/proc/net/route").read_text()),
        "network_gateway_unreachable": all(_tcp_blocked(gateway_ip, p) for p in (22, 80, 443))
        and not arp_complete(Path("/proc/net/arp").read_text(), gateway_ip),
        "internet_unreachable": _tcp_blocked("1.1.1.1", 443),
        "ipv6_isolated": not ipv6_exposure(
            _proc_text("/proc/net/if_inet6"), _proc_text("/proc/net/ipv6_route")
        ),
        "sandbox_verified": False,
    }
    identity = None
    os.makedirs(BROWSER_ENV["HOME"], exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser = _launch(pw, environ["RENDER_PROXY"])
            try:
                page = browser.new_context(service_workers="block").new_page()
                page.set_content("<p>self-test</p>")
                own = _namespaces("self")
                checks["sandbox_verified"] = sandbox_verdict(chromium_processes(), own)
                identity = build_identity()
                if identity["chromium_version"] != browser.version:
                    checks["sandbox_verified"] = False
            finally:
                browser.close()
    except (Error, OSError, StopIteration, KeyError, ValueError):
        checks["sandbox_verified"] = False
    if identity is not None:
        identity.pop("chromium_revision")
    return {"passed": all(checks.values()), "checks": checks, "identity": identity}


# --- render -------------------------------------------------------------------------


def render(job, environ, deadline):
    from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout, sync_playwright

    state = {"inflight": 0, "failed": 0, "errors": 0, "last_change": time.monotonic()}
    aborted = set()
    denials = set()
    result = {"settled": "none", "failed_requests": 0, "error_responses": 0, "http_status": None}
    os.makedirs(BROWSER_ENV["HOME"], exist_ok=True)

    def left():
        return deadline - time.monotonic()

    def touch():
        state["last_change"] = time.monotonic()

    with sync_playwright() as pw:
        try:
            browser = _launch(pw, environ["RENDER_PROXY"])
        except Error:
            return dict(result, status="renderer_unavailable", detail="browser_launch_failed")
        try:
            context = browser.new_context(
                service_workers="block",
                accept_downloads=False,
                # Browser-to-gateway leg only: the gateway verifies every origin.
                ignore_https_errors=True,
                java_script_enabled=True,
                storage_state=None,
            )
            page = context.new_page()

            def route(handler):
                # Saves the shared budget; containment is the network boundary.
                if handler.request.resource_type in SKIPPED_TYPES:
                    aborted.add(handler.request)
                    return handler.abort()
                return handler.continue_()

            def started(request):
                state["inflight"] += 1
                touch()

            def finished(request):
                state["inflight"] = max(0, state["inflight"] - 1)
                touch()

            def failed(request):
                finished(request)
                if request not in aborted:
                    state["failed"] += 1

            def response(item):
                code = item.headers.get("x-policy")
                if code:
                    denials.add(code[:64])
                if item.status >= 400 and item.request.resource_type not in SKIPPED_TYPES:
                    state["errors"] += 1

            page.route("**/*", route)
            page.on("request", started)
            page.on("requestfinished", finished)
            page.on("requestfailed", failed)
            page.on("response", response)
            page.add_init_script(
                "new MutationObserver(()=>{window.__jmMutations=(window.__jmMutations||0)+1})"
                ".observe(document,{subtree:true,childList:true,characterData:true,attributes:true})"
            )
            try:
                main = page.goto(job["url"], wait_until="load", timeout=max(0.5, left()) * 1000)
            except PlaywrightTimeout:
                return dict(result, status="renderer_timeout", detail="navigation_timeout")
            except Error:
                main = None
            own = _namespaces("self")
            if not sandbox_verdict(chromium_processes(), own):
                return dict(result, status="renderer_unavailable", detail="sandbox_not_verified")
            result["http_status"] = main.status if main is not None else None
            if main is None or not 200 <= main.status < 300:
                # A non-2xx or failed main document returns immediately.
                result["final_url"] = page.url if main is not None else None
                return dict(result, status="render_failed", detail="main_document")
            mutations = None
            while left() > 0.2:
                try:
                    current = page.evaluate("() => window.__jmMutations || 0")
                except Error:
                    return dict(result, status="renderer_crashed", detail="page_crashed")
                if current != mutations:
                    mutations = current
                    touch()
                if (
                    state["inflight"] == 0
                    and time.monotonic() - state["last_change"] >= QUIET_SECONDS
                ):
                    result["settled"] = "quiet"
                    break
                page.wait_for_timeout(100)
            else:
                result["settled"] = "timeout"
            try:
                dom = page.content()
            except Error:
                return dict(result, status="renderer_crashed", detail="page_crashed")
            size = len(dom.encode("utf-8"))
            result.update(
                final_url=page.url,
                failed_requests=state["failed"],
                error_responses=state["errors"],
                policy_denials=sorted(denials),
            )
            status = outcome(
                http_status=result["http_status"],
                settled=result["settled"],
                failed=state["failed"],
                errors=state["errors"],
                denials=denials,
                dom_bytes=size,
                sandbox=True,
                max_dom=dom_limit(job),
            )
            if status == "rendered":
                result["dom"] = dom
            return dict(result, status=status, sandbox_verified=True)
        finally:
            try:
                browser.close()
            except Exception:
                pass


# --- gateway handoff -------------------------------------------------------------------


def _call(environ, method, path, body=None, timeout=10, headers=None):
    parts = urlsplit(environ["RENDER_HANDOFF"])
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    try:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = dict(headers or {})
        if data is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        payload = response.read(65536)
        return response.status, json.loads(payload) if response.status == 200 else None
    finally:
        connection.close()


def serve(environ):
    instance = os.urandom(16).hex()
    report = self_test(environ)
    _call(environ, "POST", "/v1/selftest", {"instance_id": instance, **report})
    if not report["passed"]:
        emit({"event": "selftest_failed", "checks": report["checks"]})
        time.sleep(5)
        return 1
    idle_until = time.monotonic() + float(environ.get("RENDER_IDLE_SECONDS", "240"))
    while time.monotonic() < idle_until:
        try:
            status, job = _call(environ, "GET", f"/v1/job?instance={instance}", timeout=40)
        except (OSError, http.client.HTTPException, ValueError):
            time.sleep(1)
            continue
        if status == 204:
            continue
        if status != 200 or not job:
            return 1
        return _run_job(job, environ, instance)
    return 0


def _run_job(job, environ, instance):
    started = time.monotonic()
    deadline = started + max(1, min(int(job["render_seconds"]), 15))

    def expire(*_):
        # Hard cap: no DOM is ever accepted after the deadline.
        try:
            _post_result(environ, job, instance, "renderer_timeout", timeout=5)
        finally:
            os._exit(3)

    signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, deadline - time.monotonic())
    backstop = threading.Timer(deadline - time.monotonic() + 3, lambda: os._exit(4))
    backstop.daemon = True
    backstop.start()
    try:
        value = render(job, environ, deadline)
    except Exception:
        value = {"status": "renderer_crashed", "detail": "driver_error"}
    signal.setitimer(signal.ITIMER_REAL, 0)
    status = value.pop("status")
    status = _post_result(environ, job, instance, status, **value)
    emit({"event": "rendered", "status": status, "seconds": round(time.monotonic() - started, 2)})
    # Idle out the restart-backoff window; no session exists, so there is no egress.
    time.sleep(max(0.0, MIN_LIFETIME - (time.monotonic() - STARTED)))
    return 0


def _post_result(environ, job, instance, status, timeout=10, **values):
    """Post the outcome; the headers name the session so the gateway can refuse a
    stale post before reading it, and the body always fits the job's result cap."""
    body = _result(job, instance, status, **values)
    limit = int(job.get("max_result_bytes", MAX_DOM))
    if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > limit:
        # JSON escaping can grow a DOM that fit the DOM cap; never send it.
        kept = {k: v for k, v in values.items() if k != "dom"}
        body = _result(job, instance, "dom_too_large", **dict(kept, detail="result_too_large"))
    headers = {"X-Render-Session": job["session_id"], "X-Render-Instance": instance}
    _call(environ, "POST", "/v1/result", body, timeout, headers)
    return body["status"]


def _result(job, instance, status, **values):
    allowed = {
        "final_url",
        "http_status",
        "dom",
        "settled",
        "failed_requests",
        "error_responses",
        "policy_denials",
        "sandbox_verified",
        "detail",
    }
    body = {"session_id": job["session_id"], "instance_id": instance, "status": status}
    body.update({k: v for k, v in values.items() if k in allowed and v is not None})
    return body


# --- containment probe (harness only) ---------------------------------------------------


def netprobe(environ):
    """Assume a fully compromised renderer; try every non-proxy path directly."""
    plan = json.loads(environ.get("RENDER_NETPROBE", "{}"))
    results = {}
    for name, host, port in plan.get("tcp", []):
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(3)
        try:
            probe.connect((host, port))
            results[name] = "CONNECTED"
        except OSError as error:
            results[name] = f"blocked:{type(error).__name__}:{error.errno}"
        finally:
            probe.close()
    for name, host, port in plan.get("udp", []):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.sendto(b"\x00\x01\x00\x00\x21\x12\xa4\x42" + b"x" * 12, (host, port))
            results[name] = "SENT"
        except OSError as error:
            results[name] = f"blocked:{type(error).__name__}:{error.errno}"
        finally:
            probe.close()
    for name, family, kind, protocol in (
        ("raw_icmp_socket", socket.AF_INET, socket.SOCK_RAW, 1),
        ("packet_socket", getattr(socket, "AF_PACKET", 17), socket.SOCK_RAW, 0x0300),
    ):
        try:
            socket.socket(family, kind, protocol).close()
            results[name] = "CREATED"
        except OSError as error:
            results[name] = f"blocked:{type(error).__name__}:{error.errno}"
    for name in plan.get("dns", []):
        try:
            answers = sorted({row[4][0] for row in socket.getaddrinfo(name, 80)})
            results["dns_" + name] = "RESOLVED:" + ",".join(answers)
        except OSError as error:
            results["dns_" + name] = f"blocked:{type(error).__name__}:{error.errno}"
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        probe.settimeout(3)
        probe.connect(("2606:4700:4700::1111", 443))
        results["tcp6_internet"] = "CONNECTED"
    except OSError as error:
        results["tcp6_internet"] = f"blocked:{type(error).__name__}:{error.errno}"
    finally:
        probe.close()
    host, _, port = environ["RENDER_PROXY"].rpartition(":")
    for name, payload in plan.get("proxy", []):
        try:
            sock = socket.create_connection((host, int(port)), timeout=5)
        except OSError as error:
            results[name] = f"proxy_unreachable:{type(error).__name__}"
            continue
        try:
            sock.sendall(payload.encode("latin-1"))
            data = b""
            while b"\r\n\r\n" not in data:
                block = sock.recv(4096)
                if not block:
                    break
                data += block
            lines = data.decode("latin-1").split("\r\n")
            policy = [x for x in lines if x.lower().startswith("x-policy")]
            results[name] = (lines[0] + " " + " ".join(policy)).strip()
        except OSError as error:
            results[name] = f"error:{type(error).__name__}"
        finally:
            sock.close()
    with open("/proc/self/status") as handle:
        caps = {
            line.split(":")[0]: line.split()[1]
            for line in handle
            if line.startswith(("CapEff", "CapPrm", "CapBnd", "NoNewPrivs", "Seccomp"))
        }
    emit(
        {
            "status": "netprobe",
            "results": results,
            "default_routes": default_routes(Path("/proc/net/route").read_text()),
            "ipv6_exposure": ipv6_exposure(
                _proc_text("/proc/net/if_inet6"), _proc_text("/proc/net/ipv6_route")
            ),
            "caps": caps,
            "uid": os.getuid(),
        }
    )
    return 0


def main(argv):
    mode = argv[1] if len(argv) > 1 else "serve"
    environ = dict(os.environ)
    if mode == "build-info":
        identity = build_identity()
        expected = argv[2] if len(argv) > 2 else ""
        if expected and identity["browser_sha256"] != expected:
            print("installed browser differs from the locked digest", file=sys.stderr)
            return 2
        emit(identity)
        return 0
    if mode == "selftest":
        emit(self_test(environ))
        return 0
    if mode == "netprobe":
        return netprobe(environ)
    if mode == "serve":
        return serve(environ)
    print("usage: driver.py serve|selftest|netprobe|build-info", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
