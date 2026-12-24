"""Local HTTP Bot API double; never uses a real account or records tokens."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from urllib.request import Request, urlopen


class HttpBotServer:
    def __init__(self):
        self.messages = []
        self.updates = []
        self.edits = []
        self.deletions = []
        self.delete_error = None
        self.edit_error = None
        self.edit_result = None
        self.command_requests = []
        self.menu_requests = []
        self.menu_error = None
        self.poll_requests = 0

    def __enter__(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/getMe"):
                    result = {"id": 987654, "is_bot": True, "username": "ExampleBot"}
                elif self.path.endswith("/getUpdates"):
                    owner.poll_requests += 1
                    result = [u for u in owner.updates if u["update_id"] >= value["offset"]]
                elif self.path.endswith(("/setMyCommands", "/setChatMenuButton")):
                    requests = (
                        owner.command_requests
                        if self.path.endswith("/setMyCommands")
                        else owner.menu_requests
                    )
                    requests.append(value)
                    if owner.menu_error:
                        body = json.dumps({"ok": False, **owner.menu_error}).encode()
                        self.send_response(owner.menu_error["error_code"])
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    result = True
                elif self.path.endswith("/deleteMessage"):
                    owner.deletions.append(value)
                    if owner.delete_error:
                        body = json.dumps({"ok": False, **owner.delete_error}).encode()
                        self.send_response(owner.delete_error["error_code"])
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    result = True
                elif self.path.endswith("/editMessageText"):
                    if owner.edit_error:
                        body = json.dumps({"ok": False, **owner.edit_error}).encode()
                        self.send_response(owner.edit_error["error_code"])
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    owner.edits.append(value)
                    result = owner.edit_result or {
                        "message_id": value["message_id"],
                        "chat": {"id": value["chat_id"], "type": "private"},
                    }
                else:
                    owner.messages.append(value)
                    result = {
                        "message_id": len(owner.messages) + 10,
                        "chat": {"id": value["chat_id"], "type": "private"},
                    }
                body = json.dumps({"ok": True, "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def transport(self, request, timeout):
        path = request.full_url.split("api.telegram.org", 1)[1]
        return urlopen(
            Request(
                "http://127.0.0.1:" + str(self.server.server_port) + path,
                data=request.data,
                headers=dict(request.header_items()),
                method="POST",
            ),
            timeout=timeout,
        )

    def client(self):
        from job_watcher.telegram_bot.api import BotApiClient

        return BotApiClient("987654:synthetic-secret-not-real", transport=self.transport)

    def __exit__(self, *args):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
