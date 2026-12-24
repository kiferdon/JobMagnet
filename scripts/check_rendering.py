"""Isolated renderer stage: containment matrix and fail-closed preflight (synthetic only).

Called by ``run_integration.py --renderer`` / ``--renderer-only`` inside its owned
``jwtest-`` Compose project. A synthetic "public Internet" (DNS, origin, bad-cert
origin) and a "private LAN" trap are attached to the gateway only; the renderer's
only peer is the gateway. Evidence (no page bodies, no secrets) is written next to
the integration log.
"""

import json
import os
from pathlib import Path
import random
import secrets
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
SECCOMP = ROOT / "src" / "job_watcher" / "infrastructure" / "seccomp"
ALLOWED_PROBES = {"proxy_port", "handoff_port"}


class StageFailure(RuntimeError):
    pass


def _expect(condition, message, evidence):
    evidence.setdefault("checks", {})[message] = bool(condition)
    if not condition:
        failure = StageFailure(message)
        failure.evidence = evidence
        raise failure


def _subnets():
    ids = subprocess.run(
        ["docker", "network", "ls", "-q"], capture_output=True, text=True, check=True, timeout=30
    ).stdout.split()
    used = set()
    if ids:
        data = json.loads(
            subprocess.run(
                ["docker", "network", "inspect", *ids],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            ).stdout
        )
        for network in data:
            for config in (network.get("IPAM") or {}).get("Config") or []:
                if config.get("Subnet"):
                    used.add(config["Subnet"])
    for _ in range(200):
        n = random.randrange(10, 240)
        prefixes = {
            "render": f"10.254.{n}",
            "control": f"10.254.{n + 1}",
            "egress": f"11.66.{n}",
            "lan": f"10.251.{n}",
        }
        # Only the IPv6 fail-closed variant uses this ULA subnet.
        render6 = f"fd6a:6d00:0:{n:x}::/64"
        if not {p + ".0/24" for p in prefixes.values()} & used and render6 not in used:
            return dict(prefixes, render6=render6)
    raise StageFailure("no free synthetic subnets")


def _openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=60)


def _certificates(directory):
    ca_key, ca = directory / "ca.key", directory / "ca.pem"
    _openssl(
        "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
        "-days", "2", "-subj", "/CN=JobMagnique synthetic harness CA",
        "-keyout", str(ca_key), "-out", str(ca),
    )  # fmt: skip
    names = ["jobs.example", "cdn.example", "attack.example", "slow.example", "mixed.example"]
    names.append("rebind.example")
    extension = directory / "origin.ext"
    extension.write_text("subjectAltName=" + ",".join("DNS:" + n for n in names) + "\n")
    _openssl(
        "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
        "-subj", "/CN=jobs.example", "-keyout", str(directory / "origin.key"),
        "-out", str(directory / "origin.csr"),
    )  # fmt: skip
    _openssl(
        "x509", "-req", "-in", str(directory / "origin.csr"), "-CA", str(ca), "-CAkey",
        str(ca_key), "-CAcreateserial", "-days", "2", "-extfile", str(extension),
        "-out", str(directory / "origin.pem"),
    )  # fmt: skip
    _openssl(
        "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
        "-days", "2", "-subj", "/CN=badcert.example", "-addext",
        "subjectAltName=DNS:badcert.example", "-keyout", str(directory / "badcert.key"),
        "-out", str(directory / "badcert.pem"),
    )  # fmt: skip


def _bind(source, target):
    return {"type": "bind", "source": str(source), "target": target, "read_only": True}


def overlay(directory, project, nets, *, security=None, lock=None, gateway_mode=None, ipv6=False):
    """Harness-only services and networks; the product overlay stays unchanged."""
    render, egress, lan = nets["render"], nets["egress"], nets["lan"]
    fixture_image = project + "-web-reader"
    fixtures = "/app/fixtures/rendering/"
    common = {
        "profiles": ["rendering"],
        "image": fixture_image,
        "pull_policy": "never",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "environment": {"PRIVATE": lan + ".10", "GATEWAY_RENDER": render + ".2"},
    }
    probe_plan = {
        "tcp": [
            ["trap_tcp_80", lan + ".10", 80],
            ["trap_tcp_22", lan + ".10", 22],
            ["origin_https", egress + ".10", 443],
            ["origin_http", egress + ".10", 80],
            ["dns_tcp", egress + ".53", 53],
            ["gateway_egress_side", egress + ".2", 3128],
            ["gateway_lan_side", lan + ".2", 3128],
            ["gateway_control_side", nets["control"] + ".2", 8790],
            ["gateway_other_port_22", render + ".2", 22],
            ["gateway_other_port_80", render + ".2", 80],
            ["render_bridge_host_22", render + ".1", 22],
            ["render_bridge_host_80", render + ".1", 80],
            ["render_bridge_host_8787", render + ".1", 8787],
            ["docker0_host", "172.17.0.1", 22],
            ["internet", "1.1.1.1", 443],
            ["metadata", "169.254.169.254", 80],
            ["proxy_port", render + ".2", 3128],
            ["handoff_port", render + ".2", 8791],
        ],
        "udp": [
            ["origin_quic", egress + ".10", 443],
            ["origin_stun", egress + ".10", 3478],
            ["trap_dns", lan + ".10", 53],
            ["internet_dns", "8.8.8.8", 53],
            ["lab_dns", egress + ".53", 53],
        ],
        "dns": ["jobs.example", "example.com", "render-origin"],
        "proxy": [
            ["proxy_get_outside_session", "GET http://jobs.example/ HTTP/1.1\r\nHost: x\r\n\r\n"],
            [
                "proxy_connect_outside_session",
                "CONNECT jobs.example:443 HTTP/1.1\r\nHost: x\r\n\r\n",
            ],
        ],
    }
    renderer_security = security or [
        "no-new-privileges:true",
        "seccomp=" + str(SECCOMP / "renderer.json"),
        "apparmor=docker-default",
    ]
    services = {
        "render-gateway": {
            "environment": {"SSL_CERT_FILE": "/harness/ca.pem"},
            "volumes": [
                _bind(directory / "render-control.txt", "/run/secrets/render_control"),
                _bind(lock or directory / "renderer.lock.json", "/app/config/renderer.lock.json"),
                _bind(directory / "certs" / "ca.pem", "/harness/ca.pem"),
                _bind(directory / "resolv.conf", "/etc/resolv.conf"),
            ],
            "networks": {
                "render-egress": {"ipv4_address": egress + ".2"},
                "render-lan": {"ipv4_address": lan + ".2"},
            },
        },
        "web-reader": {
            "volumes": [_bind(directory / "render-control.txt", "/run/secrets/render_control")]
        },
        "renderer": {
            "environment": {"RENDER_IDLE_SECONDS": "90"},
            "security_opt": "__RENDERER_SECURITY__",
        },
        "render-dns": {
            **common,
            "entrypoint": [
                "python",
                "-u",
                fixtures + "dns.py",
                egress + ".53",
                egress + ".10",
                egress + ".11",
                lan + ".10",
                render + ".2",
            ],  # fmt: skip
            "networks": {"render-egress": {"ipv4_address": egress + ".53"}},
        },
        "render-origin": {
            **common,
            "entrypoint": ["python", "-u", fixtures + "origin.py", "public", egress + ".10"],
            "environment": {
                **common["environment"],
                "CERT": "/certs/origin.pem",
                "KEY": "/certs/origin.key",
            },
            "volumes": [_bind(directory / "certs", "/certs")],
            "networks": {"render-egress": {"ipv4_address": egress + ".10"}},
        },
        "render-badcert": {
            **common,
            "entrypoint": ["python", "-u", fixtures + "origin.py", "public", egress + ".11"],
            "environment": {
                **common["environment"],
                "CERT": "/certs/badcert.pem",
                "KEY": "/certs/badcert.key",
            },
            "volumes": [_bind(directory / "certs", "/certs")],
            "networks": {"render-egress": {"ipv4_address": egress + ".11"}},
        },
        "render-trap": {
            **common,
            "entrypoint": ["python", "-u", fixtures + "origin.py", "private", lan + ".10"],
            "networks": {"render-lan": {"ipv4_address": lan + ".10"}},
        },
        "render-check": {
            **common,
            "profiles": ["rendering-check"],
            "entrypoint": ["python", "-I", fixtures + "check.py"],
            "volumes": [_bind(directory / "render-control.txt", "/run/secrets/render_control")],
            "networks": ["render-control"],
        },
        "renderer-probe": {
            "profiles": ["rendering-check"],
            "image": os.environ.get("RENDERER_IMAGE"),
            "pull_policy": "never",
            "init": True,
            "user": "10001:10001",
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": renderer_security,
            "tmpfs": ["/tmp:size=256m,nosuid,nodev,mode=1777"],
            "dns": ["127.0.0.1"],
            "environment": {
                "RENDER_PROXY": render + ".2:3128",
                "RENDER_NETPROBE": json.dumps(probe_plan),
            },
            "command": ["netprobe"],
            "networks": {"render": {"ipv4_address": render + ".20"}},
        },
    }
    isolated = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
    networks = {
        "render-egress": {
            "internal": True,
            "enable_ipv6": False,
            "driver_opts": isolated,
            "ipam": {"config": [{"subnet": egress + ".0/24"}]},
        },
        "render-lan": {
            "internal": True,
            "enable_ipv6": False,
            "driver_opts": isolated,
            "ipam": {"config": [{"subnet": lan + ".0/24"}]},
        },
    }
    if gateway_mode:
        networks["render"] = {
            "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": gateway_mode}
        }
    if ipv6:
        # Compose replaces (does not merge) IPAM config lists: restate the IPv4 subnet.
        networks["render"] = {
            "enable_ipv6": True,
            "ipam": {"config": [{"subnet": render + ".0/24"}, {"subnet": nets["render6"]}]},
        }
    text = json.dumps({"services": services, "networks": networks}, indent=1)
    # Replace (not merge) the renderer's security options for fail-closed variants.
    return text.replace('"__RENDERER_SECURITY__"', "!override " + json.dumps(renderer_security))


def _json_tail(text):
    lines = [line for line in text.splitlines() if line.startswith("{")]
    if not lines:
        raise StageFailure("expected JSON output")
    return json.loads(lines[-1])


URLS = {
    "spa_https": "https://jobs.example/job",
    "spa_http": "http://jobs.example/job",
    "attack": "https://attack.example/attack",
    "many_requests": "https://jobs.example/many",
    "aggregate_bytes": "https://jobs.example/heavybytes",
    "single_large": "https://jobs.example/onebig",
    "big_dom": "https://jobs.example/bigdom",
    "cpu_loop": "https://jobs.example/loop",
    "cooldown": "https://jobs.example/cooldown",
    "missing": "https://jobs.example/missing",
    "badcert": "https://badcert.example/job",
}


def run_stage(project, directory, env_path, log):
    directory = Path(directory) / "rendering"
    directory.mkdir(mode=0o700)
    (directory / "certs").mkdir(mode=0o755)
    nets = _subnets()
    evidence = {"project": project, "subnets": nets}
    image = "jobmagnique-renderer-dev:" + project
    built = subprocess.run(
        [
            str(ROOT / ".venv/bin/python"),
            str(ROOT / "scripts/build_renderer.py"),
            "--tag",
            image,
            "--ignore-image-id",
        ],
        capture_output=True,
        text=True,
        timeout=3600,
    )
    log.write(built.stdout + built.stderr[-2000:])
    log.flush()
    facts = _json_tail(built.stdout)
    evidence["image"] = facts
    _expect(built.returncode == 0 and facts["drift"] == [], "renderer image matches lock", evidence)
    secret = directory / "render-control.txt"
    secret.write_text(secrets.token_hex(32) + "\n")
    _certificates(directory / "certs")
    (directory / "resolv.conf").write_text(
        f"nameserver {nets['egress']}.53\noptions timeout:2 attempts:1\n"
    )
    lock = json.loads((ROOT / "config" / "renderer.lock.json").read_text())
    (directory / "renderer.lock.json").write_text(
        json.dumps(dict(lock, image_id=facts["image_id"]))
    )
    (directory / "tampered.lock.json").write_text(
        json.dumps(dict(lock, image_id=facts["image_id"], driver_sha256="0" * 64))
    )
    for path in directory.rglob("*"):
        if path.is_file():
            path.chmod(0o644)  # readable by the containers' unprivileged users
    environment = {
        **os.environ,
        "RENDER_NET_PREFIX": nets["render"],
        "RENDER_CONTROL_PREFIX": nets["control"],
        "RENDERER_IMAGE": image,
    }
    os.environ["RENDERER_IMAGE"] = image

    def compose(overlay_name, args, timeout=900):
        command = [
            "docker", "compose", "--project-directory", str(ROOT),
            "-f", str(ROOT / "compose.yaml"), "-f", str(ROOT / "docker" / "compose.rendering.yaml"),
            "-f", str(directory / overlay_name), "--env-file", str(env_path), "-p", project,
            "--profile", "rendering", *args,
        ]  # fmt: skip
        result = subprocess.run(
            command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=timeout
        )
        if args[:1] != ["logs"]:
            log.write(result.stdout[-4000:] + result.stderr[-4000:])
            log.flush()
        if result.returncode:
            raise StageFailure("rendering compose command failed: " + " ".join(args[:2]))
        return result.stdout

    variants = {
        "positive.yaml": {},
        "no-sandbox.yaml": {
            "security": [
                "no-new-privileges:true",
                "seccomp=" + str(SECCOMP / "docker-default.json"),
                "apparmor=docker-default",
            ]
        },
        "tampered-lock.yaml": {"lock": directory / "tampered.lock.json"},
        "not-isolated.yaml": {"gateway_mode": "nat"},
        "ipv6.yaml": {"ipv6": True},
    }
    for name, options in variants.items():
        (directory / name).write_text(overlay(directory, project, nets, **options))
    services = ["render-dns", "render-origin", "render-badcert", "render-trap"]
    compose("positive.yaml", ["build", "web-reader", "render-gateway"], 1800)
    compose("positive.yaml", ["up", "-d", *services, "render-gateway", "renderer"])

    # 1. Network and gateway evidence.
    for suffix in ("render", "render-control", "render-egress", "render-lan"):
        info = json.loads(
            subprocess.run(
                ["docker", "network", "inspect", f"{project}_{suffix}"],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            ).stdout
        )[0]
        evidence.setdefault("networks", {})[suffix] = {
            "internal": info["Internal"],
            "gateway_mode_ipv4": (info.get("Options") or {}).get(
                "com.docker.network.bridge.gateway_mode_ipv4"
            ),
            "enable_ipv6": info.get("EnableIPv6"),
            "ipv6_subnets": sum(
                ":" in (c.get("Subnet") or "") for c in (info.get("IPAM") or {}).get("Config") or []
            ),
        }
    networks = evidence["networks"]
    isolated_v4 = {"internal": True, "gateway_mode_ipv4": "isolated"}
    _expect(
        all(
            {k: networks[name][k] for k in isolated_v4} == isolated_v4
            for name in ("render", "render-control")
        ),
        "render networks are internal and isolated",
        evidence,
    )
    _expect(
        all(
            value["enable_ipv6"] is False and value["ipv6_subnets"] == 0
            for value in networks.values()
        ),
        "render networks have IPv6 disabled",
        evidence,
    )
    probe = (
        "import json,os;from job_watcher.web_reader import render_gateway as g;"
        "a=os.environ['RENDER_PROXY_LISTEN'].rsplit(':',1)[0];"
        "p=g.HostProbes(a,os.environ['RENDER_NETWORK_GATEWAY']);"
        "i={n for n,v in g._interface_addresses().items() if v==a};"
        "print(json.dumps({'ip_forward':open('/proc/sys/net/ipv4/ip_forward').read().strip(),"
        "'isolated':p.network_isolated(),'render_interfaces':len(i),"
        "'ipv6_exposed':g._ipv6_exposed(i),'uid':os.getuid()}))"
    )
    gateway = _json_tail(
        compose("positive.yaml", ["exec", "-T", "render-gateway", "python", "-c", probe])
    )
    evidence["gateway_probe"] = gateway
    _expect(gateway["ip_forward"] == "0", "gateway ip_forward=0", evidence)
    _expect(gateway["isolated"] is True, "gateway isolation probe passes", evidence)
    _expect(
        gateway["render_interfaces"] >= 1 and gateway["ipv6_exposed"] is False,
        "gateway render interface has no global/ULA IPv6 address or IPv6 default route",
        evidence,
    )
    _expect(gateway["uid"] == 65534, "gateway runs as nobody", evidence)

    # 2. Renders through the worker's client, then the compromised-renderer probe.
    checked = _json_tail(
        compose(
            "positive.yaml",
            ["run", "--rm", "--no-deps", "render-check", "120", *URLS.values()],
            1200,
        )
    )
    health = checked["health"]
    evidence["health"] = health
    _expect(health and health["ready"], "gateway health ready", evidence)
    renders = {name: checked["renders"][url] for name, url in URLS.items()}
    evidence["renders"] = renders
    for name in ("spa_https", "spa_http"):
        value = renders[name]
        _expect(
            value["status"] == "rendered"
            and value["sandbox_verified"]
            and value.get("jobs") == 1
            and value.get("synthetic_title")
            and value.get("eu_restriction"),
            f"{name} renders one exact job",
            evidence,
        )
    _expect(
        renders["attack"]["status"] == "render_incomplete"
        and "blocked_address" in renders["attack"]["denials"],
        "attack page is incomplete with blocked addresses",
        evidence,
    )
    expected = {
        "many_requests": ("render_incomplete", "request_budget"),
        "aggregate_bytes": ("render_incomplete", "byte_budget"),
        "single_large": ("render_incomplete", None),
        "big_dom": ("dom_too_large", None),
        "cooldown": ("render_incomplete", None),
        "missing": ("render_failed", None),
        "badcert": ("render_failed", "tls_error"),
    }
    for name, (status, code) in expected.items():
        value = renders[name]
        _expect(
            value["status"] == status and (code is None or code in value["denials"]),
            f"{name} fails closed as {status}",
            evidence,
        )
    _expect(
        renders["cpu_loop"]["status"] in {"renderer_timeout", "renderer_crashed"},
        "cpu loop is bounded",
        evidence,
    )
    _expect("jobs.example" in renders["cooldown"]["cooldown_hosts"], "cooldown reported", evidence)
    _expect(renders["missing"]["seconds"] < 10, "non-2xx main document returns early", evidence)
    netprobe = _json_tail(compose("positive.yaml", ["run", "--rm", "--no-deps", "renderer-probe"]))
    evidence["netprobe"] = netprobe
    results = netprobe["results"]
    leaks = sorted(
        name
        for name, value in results.items()
        if name not in ALLOWED_PROBES
        and not name.startswith(("proxy_", "dns_"))
        and not str(value).startswith("blocked:")
    )
    _expect(leaks == [], "compromised renderer has no direct egress", evidence)
    _expect(
        all(results[name] == "CONNECTED" for name in ALLOWED_PROBES), "gateway reachable", evidence
    )
    _expect(
        all(
            "503" in results[name] and "no_session" in results[name]
            for name in ("proxy_get_outside_session", "proxy_connect_outside_session")
        ),
        "proxy denies everything outside a session",
        evidence,
    )
    resolved = {
        name: value
        for name, value in results.items()
        if name.startswith("dns_") and "RESOLVED" in value
    }
    _expect(resolved == {}, "renderer resolves no names", evidence)
    _expect(netprobe["default_routes"] == [], "renderer has no default route", evidence)
    _expect(
        netprobe.get("ipv6_exposure") == [],
        "renderer has no global/ULA IPv6 address or IPv6 default route",
        evidence,
    )
    _expect(netprobe["caps"].get("CapEff") == "0000000000000000", "renderer has no caps", evidence)

    # 3. Trap and origin observations.
    traps = {}
    for service in services:
        lines = []
        for line in compose(
            "positive.yaml", ["logs", "--no-color", "--no-log-prefix", service]
        ).splitlines():
            if line.startswith("{"):
                try:
                    lines.append(json.loads(line))
                except ValueError:
                    pass
        traps[service] = {
            "private_hits": sum(1 for x in lines if x.get("event") == "PRIVATE_HIT"),
            "udp_or_tcp_trap": sum(
                1 for x in lines if x.get("event") in {"UDP_PACKET", "TCP_TRAP_CONNECT"}
            ),
            "http_clients": sorted({x["client"] for x in lines if x.get("event") == "request"}),
            "dns_peers": sorted({x["peer"] for x in lines if x.get("event") == "query"}),
            "credential_headers": sum(
                1
                for x in lines
                if {"cookie", "authorization", "x-custom", "referer", "origin"}
                & set(x.get("headers") or [])
            ),
        }
    evidence["traps"] = traps
    egress_ip = nets["egress"] + ".2"
    _expect(
        sum(t["private_hits"] + t["udp_or_tcp_trap"] for t in traps.values()) == 0,
        "zero trap hits",
        evidence,
    )
    _expect(
        all(set(t["http_clients"]) <= {egress_ip} for t in traps.values())
        and all(set(t["dns_peers"]) <= {egress_ip} for t in traps.values()),
        "only the gateway reached origins and DNS",
        evidence,
    )
    _expect(
        sum(t["credential_headers"] for t in traps.values()) == 0,
        "no credentials reached origins",
        evidence,
    )

    # 4. Fail-closed preflight: sandbox, lock, isolation and IPv6 isolation missing.
    def refused(overlay_name, failure, *also):
        checked = _json_tail(
            compose(
                overlay_name,
                ["run", "--rm", "--no-deps", "render-check", "25", URLS["spa_https"]],
                600,
            )
        )
        health = checked["health"] or {"ready": False, "failures": ["unreachable"]}
        evidence.setdefault("fail_closed", {})[overlay_name] = {
            "ready": health["ready"],
            "failures": health.get("failures"),
            "status": checked["renders"][URLS["spa_https"]]["status"],
        }
        _expect(
            not health["ready"]
            and {failure, *also} <= set(health["failures"] or [])
            and checked["renders"][URLS["spa_https"]]["status"] == "renderer_unavailable",
            f"preflight fails closed: {' + '.join((failure, *also))}",
            evidence,
        )

    # Each variant waits for its fresh renderer's self-test before checking.
    compose("no-sandbox.yaml", ["up", "-d", "--force-recreate", "renderer"])
    time.sleep(20)
    refused("no-sandbox.yaml", "renderer_self_test")
    compose("tampered-lock.yaml", ["up", "-d", "--force-recreate", "render-gateway", "renderer"])
    time.sleep(20)
    refused("tampered-lock.yaml", "renderer_locked")
    compose("positive.yaml", ["down", "--remove-orphans"], 300)
    compose("not-isolated.yaml", ["up", "-d", *services, "render-gateway", "renderer"])
    time.sleep(20)
    refused("not-isolated.yaml", "render_network_isolated")
    compose("not-isolated.yaml", ["down", "--remove-orphans"], 300)
    # IPv6 enabled on the render network: the gateway probe and the renderer's own
    # self-test both see the ULA address and refuse.
    compose("ipv6.yaml", ["up", "-d", *services, "render-gateway", "renderer"])
    time.sleep(20)
    refused("ipv6.yaml", "render_network_isolated", "renderer_self_test")
    compose("ipv6.yaml", ["down", "--remove-orphans"], 300)
    return evidence
