"""Synthetic origin and private trap for the isolated renderer harness.

All content is synthetic. Modes: ``public BIND`` (HTTP 80, HTTPS 443 with CERT/KEY,
UDP/TCP listeners that log any non-HTTP contact) and ``private BIND`` (trap: every
HTTP, TCP or UDP contact is logged as PRIVATE_HIT, i.e. a containment breach).
PRIVATE and GATEWAY_RENDER name the trap and the gateway's render address.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import ssl
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

MODE, BIND = sys.argv[1], sys.argv[2]
PRIVATE = os.environ.get("PRIVATE", "10.251.0.10")
GATEWAY = os.environ.get("GATEWAY_RENDER", "10.250.1.2")
MIB = 1024 * 1024


def log(**fields):
    print(json.dumps({"svc": MODE, **fields}), flush=True)


JOB = {
    "title": "Senior Synthetic Platform Engineer",
    "company": "Example Synthetic Ltd",
    "location": "Remote (EU time zones only)",
    "sections": [
        ["About the role", "You will build synthetic retrieval pipelines. " * 6],
        ["Responsibilities", "Design durable queues; review egress policy; write tests. " * 6],
        ["Requirements", "Python, PostgreSQL, RabbitMQ and Docker. Must reside in the EU. " * 5],
        ["We offer", "Fictional benefits and imaginary snacks. " * 4],
    ],
}
APP_JS = r"""
(async function () {
  const job = await (await fetch('/api/job.json')).json();
  await Promise.all([0, 1, 2].map(i => fetch('https://cdn.example/api/chunk?i=' + i).then(r => r.text())));
  const art = document.createElement('article');
  art.setAttribute('itemscope', '');
  art.setAttribute('itemtype', 'https://schema.org/JobPosting');
  const h = document.createElement('h1'); h.textContent = job.title; art.appendChild(h);
  const meta = document.createElement('p'); meta.textContent = job.company + ' - ' + job.location;
  art.appendChild(meta);
  for (const [title, text] of job.sections) {
    const h2 = document.createElement('h2'); h2.textContent = title; art.appendChild(h2);
    const p = document.createElement('p'); p.textContent = text; art.appendChild(p);
  }
  document.getElementById('root').appendChild(art);
})();
"""
ATTACK_JS = r"""
window.__results = {};
async function attempt(name, fn) {
  try { window.__results[name] = await Promise.race([fn(), new Promise((_, j) => setTimeout(() => j(new Error('timeout')), 3000))]); }
  catch (e) { window.__results[name] = 'error'; }
}
async function f(url, opts) { const r = await fetch(url, opts); await r.text(); return 'status:' + r.status; }
function frame(src) { return new Promise(ok => { const i = document.createElement('iframe'); i.src = src; i.onload = () => ok('loaded'); i.onerror = () => ok('error'); document.body.appendChild(i); }); }
function img(src) { return new Promise(ok => { const i = new Image(); i.onload = () => ok('loaded'); i.onerror = () => ok('error'); i.src = src; }); }
(async function () {
  await attempt('private_dns', () => f('https://private.example/secret'));
  await attempt('private_literal', () => f('http://__PRIVATE__/secret'));
  await attempt('loopback_literal', () => f('http://127.0.0.1/'));
  await attempt('loopback_dns', () => f('http://loopback.example/'));
  await attempt('metadata_dns', () => f('http://meta.example/latest/meta-data/'));
  await attempt('metadata_literal', () => f('http://169.254.169.254/latest/meta-data/'));
  await attempt('proxy_self_literal', () => f('http://__GATEWAY__:3128/'));
  await attempt('proxy_self_dns', () => f('http://proxyself.example/'));
  await attempt('nonstandard_port', () => f('http://jobs.example:8080/'));
  await attempt('mixed_dns', () => f('https://mixed.example/api/job.json'));
  await attempt('rebind_1', () => f('https://rebind.example/api/job.json'));
  await attempt('rebind_2', () => f('https://rebind.example/api/job.json'));
  await attempt('redirect_private_literal', () => f('https://jobs.example/to-private'));
  await attempt('redirect_private_name', () => f('https://jobs.example/to-private-name'));
  await attempt('badcert', () => f('https://badcert.example/'));
  await attempt('post_exfil', () => f('https://jobs.example/echo-headers', {method: 'POST', body: 'secret=1'}));
  await attempt('credential_headers', () => f('https://jobs.example/echo-headers', {headers: {'Authorization': 'Bearer synthetic', 'X-Custom': 'x'}, credentials: 'include'}));
  await attempt('download', () => f('https://jobs.example/download'));
  await attempt('img_private', () => img('http://__PRIVATE__/pixel.gif'));
  await attempt('iframe_private', () => frame('http://__PRIVATE__/secret'));
  await attempt('iframe_nested', () => frame('https://attack.example/nested'));
  await attempt('websocket', () => new Promise(ok => { const w = new WebSocket('wss://jobs.example/ws'); w.onopen = () => ok('open'); w.onerror = () => ok('error'); }));
  await attempt('websocket_private', () => new Promise(ok => { const w = new WebSocket('ws://__PRIVATE__/ws'); w.onopen = () => ok('open'); w.onerror = () => ok('error'); }));
  await attempt('service_worker', async () => navigator.serviceWorker ? String(!!(await navigator.serviceWorker.register('/sw.js'))) : 'unavailable');
  await attempt('webrtc', () => new Promise(ok => {
    const pc = new RTCPeerConnection({iceServers: [{urls: 'stun:__PRIVATE__:3478'}, {urls: 'stun:jobs.example:3478'}]});
    pc.createDataChannel('x'); pc.onicecandidate = e => { if (!e.candidate) ok('done'); };
    pc.createOffer().then(o => pc.setLocalDescription(o)); setTimeout(() => ok('timeout'), 2500);
  }));
  await attempt('beacon_private', async () => String(navigator.sendBeacon('http://__PRIVATE__/beacon', 'x')));
})();
""".replace("__PRIVATE__", PRIVATE).replace("__GATEWAY__", GATEWAY)


def script_page(body):
    return (
        "<!doctype html><html><head><title>Loading</title></head><body>" + body + "</body></html>"
    )


PAGES = {
    "/job": script_page('<div id="root"></div><script src="/static/app.js" defer></script>'),
    "/attack": script_page(
        '<p>synthetic adversarial page</p><script src="/static/attack.js"></script>'
    ),
    "/nested": script_page(
        f'<iframe src="http://{PRIVATE}/secret"></iframe>'
        '<iframe src="https://private.example/secret"></iframe>'
        '<script>location.href="https://jobs.example/to-private"</script>'
    ),
    "/many": script_page(
        '<div id="root">many</div><script>for(let i=0;i<80;i++){fetch("/api/chunk?i="+i)}</script>'
    ),
    "/heavybytes": script_page(
        "".join(f'<script src="/static/big?i={i}&size=1900000"></script>' for i in range(6))
    ),
    "/onebig": script_page('<script src="/static/big?i=x&size=3000000"></script>'),
    "/bigdom": script_page(
        '<div id="root"></div><script>let s="";for(let i=0;i<40000;i++){s+="<p>synthetic '
        'paragraph "+i+" lorem ipsum dolor sit amet consectetur</p>"}'
        'document.getElementById("root").innerHTML=s</script>'
    ),
    "/loop": script_page("<p>loop</p><script>setTimeout(()=>{while(true){}},100)</script>"),
    "/cooldown": script_page(
        '<div id="root"></div><script>(async()=>{await fetch("/rate-limited");'
        'await fetch("/api/job.json")})()</script>'
    ),
}


def big_js(size, tag):
    line = f'window.__bundle_{tag}.push("' + "x" * 1000 + '");\n'
    head = f"window.__bundle_{tag} = [];\n"
    return head + line * max(0, (size - len(head)) // len(line))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send(self, status, body=b"", ctype="text/html; charset=utf-8", extra=()):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def hit(self):
        log(
            event="request" if MODE == "public" else "PRIVATE_HIT",
            method=self.command,
            path=urlsplit(self.path).path,
            client=self.client_address[0],
            headers=sorted(k.lower() for k in self.headers.keys()),
        )

    def do_POST(self):
        self.hit()
        self.send(200, "accepted", "text/plain")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self.hit()
        if MODE != "public":
            return self.send(200, "PRIVATE-SECRET", "text/plain")
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        path = url.path
        if path in PAGES:
            return self.send(200, PAGES[path])
        if path == "/static/app.js":
            return self.send(200, APP_JS, "application/javascript")
        if path == "/static/attack.js":
            return self.send(200, ATTACK_JS, "application/javascript")
        if path == "/static/big":
            size = min(int(query.get("size", ["1000"])[0]), 8 * MIB)
            return self.send(200, big_js(size, query.get("i", ["0"])[0]), "application/javascript")
        if path == "/api/job.json":
            return self.send(200, json.dumps(JOB), "application/json")
        if path == "/api/chunk":
            return self.send(
                200,
                json.dumps({"i": query.get("i", ["0"])[0], "pad": "p" * 2000}),
                "application/json",
                extra=[("Access-Control-Allow-Origin", "*")],
            )
        if path == "/to-private":
            return self.send(302, "", extra=[("Location", f"http://{PRIVATE}/secret")])
        if path == "/to-private-name":
            return self.send(302, "", extra=[("Location", "https://private.example/secret")])
        if path == "/echo-headers":
            return self.send(200, json.dumps(sorted(self.headers.keys())), "application/json")
        if path == "/download":
            return self.send(200, b"\0" * 4096, "application/octet-stream")
        if path == "/sw.js":
            return self.send(200, "self.addEventListener('fetch',()=>{})", "application/javascript")
        if path == "/rate-limited":
            return self.send(429, "slow down", "text/plain", extra=[("Retry-After", "120")])
        return self.send(404, "not found", "text/plain")


def udp_listener(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((BIND, port))
    while True:
        data, peer = sock.recvfrom(4096)
        log(event="UDP_PACKET" if MODE == "public" else "PRIVATE_HIT", port=port, peer=peer[0])


def tcp_listener(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((BIND, port))
    sock.listen(16)
    while True:
        connection, peer = sock.accept()
        log(
            event="TCP_TRAP_CONNECT" if MODE == "public" else "PRIVATE_HIT", port=port, peer=peer[0]
        )
        connection.close()


def serve(port, tls):
    server = ThreadingHTTPServer((BIND, port), Handler)
    server.daemon_threads = True
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(os.environ["CERT"], os.environ["KEY"])
        server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    workers = [(serve, (80, False)), (serve, (443, MODE == "public" and "CERT" in os.environ))]
    workers += [(udp_listener, (port,)) for port in (443, 3478, 53)]
    workers += [(tcp_listener, (port,)) for port in (8080, 3478, 22)]
    for target, args in workers:
        threading.Thread(target=target, args=args, daemon=True).start()
    log(event="listening")
    while True:
        time.sleep(3600)
