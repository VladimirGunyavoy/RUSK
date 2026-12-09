"""agentdeck server — HTTP + веб-панель поверх каналов к машинам (stdlib only).

Слушает ТОЛЬКО localhost (это пульт, который печатает в агентов). Снаружи — ssh -L.
Защита:
  * Host должен быть localhost/127.0.0.1 (DNS rebinding);
  * API требует заголовок X-Deck-Token = секрет из ~/.agentdeck/token (600) — чужой сайт в браузере
    не может ни прочитать его, ни послать кастомный заголовок без CORS (а CORS мы не отвечаем); другие
    процессы на машине с туннелем без файла токена тоже не пройдут;
  * CSP script-src 'self' — текст из транскриптов не исполнится как скрипт, даже если где-то не экранирован.
Токен передаётся во фрагменте URL (#t=...), который браузер не шлёт на сервер.
"""
import hmac
import os
import secrets
import json
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import deck

STATIC = Path(__file__).resolve().parent / "static"
TOKEN_FILE = Path.home() / ".agentdeck" / "token"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
       "img-src 'self' data:; media-src 'self' blob:; font-src 'self'; frame-src 'self'; base-uri 'none'; frame-ancestors 'none'")
PLOT_PNG = Path(os.environ.get("AGENTDECK_PLOT_PNG") or Path.home() / "claude-work/projects/myproject/.claude/agents_plot.png")   # agents_plot_watcher.py, окно «Агенты» в деке
GRAFANA = ("127.0.0.1", 3000)   # локальная Grafana (~/grafana), окно «Графики» в деке — iframe на /grafana/ (проксируем сюда)
PASS_OPS = {"read", "screen", "send", "key", "spawn", "next_name", "projects", "catalog", "transcribe", "accounts", "ping", "upload", "image", "file", "dialog", "dialog_act"}
MAX_BODY = 24 * 1024 * 1024   # картинка 15 МБ в base64 + запас
SESSIONS_TTL = 3.0


class Deck:
    def __init__(self, machines):
        self.machines = machines
        self.pool = ThreadPoolExecutor(max_workers=max(4, 2 * len(machines)))
        self._sess_cache = (0.0, None)

    def call(self, name, req, timeout=deck.TIMEOUT):
        m = self.machines.get(name)
        if not m:
            return {"error": f"нет машины {name!r}"}
        return m["ch"].call(req, timeout)

    def fanout(self, req, timeout=20):
        """Опрос всех машин параллельно с ОБЩИМ дедлайном: зависшая машина (gpu1 с полумёртвым туннелем) не блокирует остальных.
        Пока прошлый запрос к машине ещё висит, новый ей не шлём (иначе зависшие потоки забивают пул и замок канала, и виснет всё)."""
        import concurrent.futures as cf
        inflight = self.__dict__.setdefault("_inflight", {})
        futs, out = {}, {}
        for n in self.machines:
            old = inflight.get(n)
            if old is not None and not old.done():
                out[n] = {"error": "машина не отвечает (прошлый запрос ещё висит)"}
                continue
            futs[n] = inflight[n] = self.pool.submit(self.call, n, req, timeout)
        done, _ = cf.wait(futs.values(), timeout=timeout)
        for n, f in futs.items():
            if f not in done:
                out[n] = {"error": f"таймаут {timeout} с — машина не отвечает"}
                continue
            try:
                out[n] = f.result()
            except Exception as e:
                out[n] = {"error": str(e)}
        return out

    def sessions(self, days):
        ts, cached = self._sess_cache
        if cached and time.time() - ts < SESSIONS_TTL and cached["days"] == days:
            return cached
        res = self.fanout({"op": "sessions", "days": days}, timeout=8)   # живые машины отвечают за <1 с; зависшая не должна держать панель
        sessions, status = [], {}
        for n, r in res.items():
            m = self.machines[n]
            status[n] = {"kind": m["ch"].kind, "ok": "error" not in r, "error": r.get("error")}
            for s in r.get("sessions", []):
                s["machine"] = n
                sessions.append(s)
        sessions.sort(key=lambda s: (not s["live"], -(s.get("updated_at") or 0)))
        out = {"days": days, "machines": status, "sessions": sessions, "ts": time.time()}
        self._sess_cache = (time.time(), out)
        return out


def make_handler(state, allowed_hosts, token):
    class H(BaseHTTPRequestHandler):
        server_version = "agentdeck"

        def log_message(self, fmt, *a):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _guard(self, api):
            if self.headers.get("Host", "") not in allowed_hosts:
                self._send(403, {"error": "bad host"})
                return False
            if api and not hmac.compare_digest(self.headers.get("X-Deck-Token", ""), token):
                self._send(403, {"error": "нужен токен: открой ссылку с #t=... из вывода serve"})
                return False
            return True

        def _grafana(self, method):
            """Прокси /grafana/* -> Grafana на localhost (одним туннелем с декой). Без токена: Grafana отдаёт только просмотр."""
            import http.client
            if not self._guard(False):
                return
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if 0 < n <= MAX_BODY else None
            hdr = {k: v for k, v in self.headers.items() if k.lower() in ("cookie", "accept", "accept-encoding", "content-type", "if-none-match", "user-agent", "x-grafana-org-id")}
            hdr["Host"] = self.headers.get("Host", "")
            try:
                c = http.client.HTTPConnection(*GRAFANA, timeout=30)
                c.request(method, self.path, body=body, headers=hdr)
                r = c.getresponse()
                data = r.read()
            except OSError as e:
                return self._send(502, {"error": f"Grafana недоступна: {e}"})
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() in ("transfer-encoding", "connection", "content-length", "x-frame-options", "content-security-policy", "server"):
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_PUT = lambda self: self._grafana("PUT") if self.path.startswith("/grafana/") else self._send(404, {"error": "not found"})
        do_DELETE = lambda self: self._grafana("DELETE") if self.path.startswith("/grafana/") else self._send(404, {"error": "not found"})

        def do_GET(self):
            u = urlparse(self.path)
            if u.path.startswith("/grafana"):
                return self._grafana("GET")
            if u.path == "/plot/agents.png":
                if not self._guard(False):
                    return
                try:
                    return self._send(200, PLOT_PNG.read_bytes(), "image/png")
                except OSError:
                    return self._send(404, {"error": "нет agents_plot.png — запусти agents_plot_watcher.py"})
            if not u.path.startswith("/api/"):
                if not self._guard(False):
                    return
                f = STATIC / ("index.html" if u.path in ("/", "") else u.path.lstrip("/"))
                if not f.resolve().is_relative_to(STATIC.resolve()) or not f.is_file():
                    return self._send(404, {"error": "not found"})
                ctype = {"html": "text/html", "js": "text/javascript", "css": "text/css", "svg": "image/svg+xml", "woff2": "font/woff2"}.get(f.suffix[1:], "text/plain")
                return self._send(200, f.read_bytes(), ctype + "; charset=utf-8")
            if not self._guard(True):
                return
            q = dict(x.split("=", 1) for x in u.query.split("&") if "=" in x)
            if u.path == "/api/sessions":
                return self._send(200, state.sessions(float(q.get("days", 2))))
            if u.path == "/api/file":      # скачивание файла из uploads: локальная машина — стримом (без base64 и лимита ленты), остальные — через op file
                from urllib.parse import unquote
                import agent_ops
                m, path = state.machines.get(unquote(q.get("machine", ""))), unquote(q.get("path", ""))
                if not m:
                    return self._send(404, {"error": "нет такой машины"})
                try:
                    if m["ch"].kind == "local":
                        p = agent_ops.upload_file_path(path)
                        size, src = p.stat().st_size, open(p, "rb")
                    else:
                        r = state.call(unquote(q.get("machine", "")), {"op": "file", "path": path}, timeout=300)
                        if r.get("error"):
                            raise ValueError(r["error"])
                        import base64, io
                        raw = base64.b64decode(r["data"]); size, src = len(raw), io.BytesIO(raw)
                except (ValueError, OSError) as e:
                    return self._send(404, {"error": str(e)})
                from urllib.parse import quote
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(os.path.basename(path)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                with src:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                return
            if u.path == "/api/machines":
                return self._send(200, {n: {"kind": m["ch"].kind, **m["conf"]} for n, m in state.machines.items()})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path.startswith("/grafana/"):
                return self._grafana("POST")
            if not self._guard(True):
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "bad length"})
            if n < 0 or n > MAX_BODY:
                return self._send(413, {"error": f"слишком большой запрос ({n} байт)"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad json"})
            if urlparse(self.path).path != "/api/op":
                return self._send(404, {"error": "not found"})
            machine, op = body.pop("machine", None), body.get("op")
            if op not in PASS_OPS:
                return self._send(400, {"error": f"op {op!r} не разрешена"})
            timeout = 90 if op in ("upload", "image", "file") else 180 if op == "transcribe" else None
            res = state.call(machine, body, **({"timeout": timeout} if timeout else {}))
            if op in ("spawn", "send", "key", "dialog_act"):
                state._sess_cache = (0.0, None)   # список сразу увидит изменения
            self._send(200, res)

    return H


def load_token():
    TOKEN_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    if not TOKEN_FILE.exists():
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_urlsafe(32))
    os.chmod(TOKEN_FILE, 0o600)
    return TOKEN_FILE.read_text().strip()


def serve(args):
    conf, machines = deck.load_machines(args.machines)
    listen = args.listen or conf.get("listen", "127.0.0.1:8765")
    host, port = listen.rsplit(":", 1)
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("agentdeck слушает только localhost; снаружи — ssh -L")
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
    state = Deck(machines)
    token = load_token()
    httpd = ThreadingHTTPServer((host, int(port)), make_handler(state, allowed, token))
    # сам токен в вывод/лог не пишем: ссылка = http://localhost:PORT/#t=$(cat ~/.agentdeck/token)
    print(f"[agentdeck] http://localhost:{port}/#t=<содержимое {TOKEN_FILE}>", flush=True)
    print(f"[agentdeck] машины: " +
          ", ".join(f"{n}({m['ch'].kind})" for n, m in machines.items()), flush=True)
    httpd.serve_forever()
