"""WattWay web server. Python standard library only: run `python server.py`."""
import hmac
import json
import os
import secrets
import threading
import time
import webbrowser
from http import cookies
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import db
import service
from service import Refused

WEB = str(Path(__file__).parent / "web")
PORT = int(os.environ.get("PORT", "8050"))
HOST = os.environ.get("HOST", "127.0.0.1")
logins = {}    # token -> user id
failures = {}  # username -> (count, locked until)

ACTIONS = {  # path -> (role allowed, function, fields)
    "/api/reserve": ("driver", service.reserve, ("bay_id", "in_minutes")),
    "/api/cancel": ("driver", service.cancel, ("reservation_id",)),
    "/api/start": ("driver", service.plug_in, ("reservation_id",)),
    "/api/stop": ("driver", service.stop, ("session_id", "pay_by")),
    "/api/order": ("driver", service.order, ("quantities",)),
    "/api/review": ("driver", service.review, ("plaza_id", "stars", "text")),
    "/api/fault": ("staff", service.set_fault, ("bay_id", "fault")),
    "/api/ready": ("staff", service.mark_ready, ("order_id",)),
}


def log_in(username, password):
    count, until = failures.get(username, (0, 0))
    if time.time() < until:
        raise Refused("Too many wrong tries. Wait 5 minutes.", 429)
    user = db.one("SELECT * FROM users WHERE username=?", username)
    if not user or not hmac.compare_digest(db.hash_password(password, user["salt"]), user["password"]):
        count += 1
        failures[username] = (0, time.time() + 300) if count >= 5 else (count, 0)
        raise Refused("Wrong username or password.", 401)
    failures.pop(username, None)
    token = secrets.token_urlsafe(32)
    logins[token] = user["id"]
    return token


class Handler(SimpleHTTPRequestHandler):
    # Set file types here: some Windows machines report .js as plain text, which browsers refuse to run.
    extensions_map = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css",
                      ".svg": "image/svg+xml", ".webmanifest": "application/manifest+json"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB, **kwargs)

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def token(self):
        jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return jar["vs"].value if "vs" in jar else None

    def user(self):
        uid = logins.get(self.token())
        if not uid:
            raise Refused("Please sign in.", 401)
        return db.one("SELECT * FROM users WHERE id=?", uid)

    def reply(self, value, code=200, cookie=None):
        body = service.dumps(value)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if cookie is not None:
            self.send_header("Set-Cookie", f"vs={cookie}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            if self.path == "/api/state":
                return self.reply(service.state(self.user()))
            if self.path == "/api/events":
                self.user()
                return self.stream()
        except Refused as e:
            return self.reply({"error": str(e)}, e.code)
        return super().do_GET()

    def stream(self):
        """Server-sent events: one message each time the data changes."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        seen, token = -1, self.token()
        try:
            while token in logins:
                with service.changed:
                    service.changed.wait_for(lambda: service.version != seen, timeout=15)
                    message = f"data: {service.version}\n\n" if service.version != seen else ": ping\n\n"
                    seen = service.version
                self.wfile.write(message.encode())
                self.wfile.flush()
        except OSError:
            pass  # the browser closed the page

    def do_POST(self):
        try:
            # JSON only: a form on another website cannot send this content type.
            if self.headers.get("Content-Type") != "application/json":
                raise Refused("Send JSON.", 415)
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= 10_000:
                raise Refused("Request too large.", 413)
            body = json.loads(self.rfile.read(size) or b"{}")
            if self.path == "/api/login":
                token = log_in(str(body.get("username", "")).lower(), str(body.get("password", "")))
                return self.reply({"ok": True}, cookie=token)
            if self.path == "/api/logout":
                logins.pop(self.token(), None)
                return self.reply({"ok": True}, cookie="")
            if self.path not in ACTIONS:
                raise Refused("Not found.", 404)
            role, action, fields = ACTIONS[self.path]
            user = self.user()
            if user["role"] != role:
                raise Refused("Your account cannot do that.", 403)
            action(user, *(body[f] for f in fields))
            service.relay()
            return self.reply({"ok": True})
        except Refused as e:
            return self.reply({"error": str(e)}, e.code)
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply({"error": "Bad request."}, 400)


def ticker():
    while True:
        service.tick()
        time.sleep(0.5)


def main():
    db.start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=ticker, daemon=True).start()
    url = f"http://localhost:{PORT}"
    print(f"WattWay is running at {url}  (close this window to stop it)")
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(0.5, webbrowser.open, [url]).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
