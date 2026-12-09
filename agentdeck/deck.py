#!/usr/bin/env python3
"""agentdeck — одна панель для агентов Claude Code на любых машинах и аккаунтах.

Один и тот же код на каждой машине; роль — подкомандой:
  deck.py serve [--listen 127.0.0.1:8765]   сервер + веб-панель (где угодно; по умолчанию — хаб)
  deck.py agent [--loop]                     операции на ЭТОЙ машине, JSON на stdin -> JSON на stdout
  deck.py link --server hub [--name laptop] машина без входящего доступа сама держит канал к серверу
  deck.py relay --name laptop                серверная сторона link (запускается link'ом по ssh)
  deck.py call <op> [json]                   отладка: выполнить операцию через сервер-конфиг

Машины — machines.json рядом (имя, hostname, ssh-алиас или relay). Какая машина «своя» — по hostname.
Канал к машине: local (та же машина) | ssh (сервер сам ходит: ssh <alias> deck.py agent --loop)
                | relay (машина сама подключилась: unix-сокет ~/.agentdeck/relay-<name>.sock).
"""
import argparse
import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_ops  # noqa: E402
LOG = agent_ops.LOG

RELAY_DIR = Path.home() / ".agentdeck"
DEFAULT_REMOTE_DECK = "~/agentdeck/deck.py"
TIMEOUT = 30


# =========================================================================== channels

class LocalChannel:
    kind = "local"

    def call(self, req, timeout=TIMEOUT):
        return agent_ops.dispatch(req)


class ProcChannel:
    """Постоянный подпроцесс `... deck.py agent --loop` (обычно по ssh); строка запроса -> строка ответа."""
    kind = "ssh"

    def __init__(self, cmd):
        self.cmd, self.proc, self.lock = cmd, None, threading.Lock()

    def _start(self):
        self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0)

    def _kill(self):
        if self.proc:
            try:
                self.proc.kill()
            except OSError:
                pass
        self.proc = None

    def call(self, req, timeout=TIMEOUT):
        with self.lock:
            for attempt in (1, 2):
                if not self.proc or self.proc.poll() is not None:
                    self._start()
                try:
                    _write_all(self.proc.stdin, (json.dumps(req, ensure_ascii=False) + "\n").encode())
                    line = _readline(self.proc.stdout, timeout)
                    if line:
                        return json.loads(line)
                    err = b""
                    if self.proc.poll() is not None:
                        err = self.proc.stderr.read() or b""
                    self._kill()
                    if attempt == 2:
                        return {"error": "нет ответа: " + (err.decode(errors="replace").strip()[-300:] or "таймаут")}
                except (BrokenPipeError, OSError, json.JSONDecodeError) as e:
                    self._kill()
                    if attempt == 2:
                        return {"error": f"канал: {e}"}


class RelayChannel:
    """Машина сама подключилась (deck.py link) — сервер пишет в её unix-сокет."""
    kind = "relay"

    def __init__(self, name):
        self.path = RELAY_DIR / f"relay-{name}.sock"

    def call(self, req, timeout=TIMEOUT):
        if not self.path.exists():
            return {"error": "машина не подключена (нет deck.py link)"}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(str(self.path))
                s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode())
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            return json.loads(buf) if buf.strip() else {"error": "relay: пустой ответ"}
        except (OSError, json.JSONDecodeError) as e:
            return {"error": f"relay: {e}"}


def _write_all(stream, data):
    """Небуферизованный (bufsize=0) write в пайп может записать не всё — большие запросы (картинки)."""
    view = memoryview(data)
    while view:
        n = stream.write(view)
        view = view[n or 0:]


def _readline(stream, timeout):
    """readline с таймаутом по сырому fd (bufsize=0)."""
    fd, buf, end = stream.fileno(), b"", time.time() + timeout
    while True:
        left = end - time.time()
        if left <= 0:
            return None
        r, _, _ = select.select([fd], [], [], left)
        if not r:
            return None
        chunk = os.read(fd, 65536)
        if not chunk:
            return None
        buf += chunk
        if buf.endswith(b"\n"):
            return buf


def load_machines(path=None):
    path = Path(path or os.environ.get("AGENTDECK_MACHINES") or HERE / "machines.json")
    conf = json.loads(path.read_text(encoding="utf-8"))
    me = socket.gethostname()
    machines = {}
    for m in conf["machines"]:
        if m.get("hostname") == me:
            ch = LocalChannel()
        elif m.get("ssh"):
            deck = m.get("deck", DEFAULT_REMOTE_DECK)
            ch = ProcChannel(["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
                              "-o", "ServerAliveCountMax=3", "-o", "ControlPath=none", m["ssh"],
                              f"python3 {deck} agent --loop"])
        elif m.get("relay"):
            ch = RelayChannel(m["name"])
        else:
            continue
        machines[m["name"]] = {"conf": m, "ch": ch}
    return conf, machines


# =========================================================================== subcommands

def cmd_agent(args):
    if not args.loop:
        print(json.dumps(agent_ops.dispatch(json.load(sys.stdin)), ensure_ascii=False))
        return
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            resp = agent_ops.dispatch(json.loads(line))
        except json.JSONDecodeError as e:
            resp = {"error": f"bad json: {e}"}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def cmd_relay(args):
    """Серверная сторона link: stdin/stdout — это канал к удалённой машине; unix-сокет — для сервера."""
    RELAY_DIR.mkdir(mode=0o700, exist_ok=True)
    path = RELAY_DIR / f"relay-{args.name}.sock"
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    os.chmod(path, 0o600)
    srv.listen(8)
    my_ino = os.stat(path).st_ino
    lock = threading.Lock()
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer

    def watch_socket():
        # переподключился ноутбук -> новый relay пересоздал сокет-файл; этот уже никому не нужен, но к нему больше нет запросов
        # и EOF он не прочитает — без этой проверки такие relay копятся (было ~40 сирот, 2026-10-02)
        while True:
            time.sleep(5)
            try:
                if os.stat(path).st_ino != my_ino:
                    os._exit(0)
            except FileNotFoundError:
                os._exit(0)
    threading.Thread(target=watch_socket, daemon=True).start()

    def handle(conn):
        with conn:
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            with lock:
                stdout.write(buf)
                stdout.flush()
                resp = stdin.readline()
            if not resp:
                os._exit(0)          # link отвалился — сокет больше не обслуживаем
            try:
                conn.sendall(resp)
            except OSError:          # сервер закрыл сокет, не дождавшись (перезапуск serve) — ответ некому отдать
                pass

    try:
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=handle, args=(conn,), daemon=True).start()
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def cmd_link(args):
    """Держит исходящий ssh к серверу и отвечает на его запросы; переподключается сам."""
    name = args.name or socket.gethostname()
    remote = f"python3 {args.remote_deck} relay --name {name}"
    while True:
        print(f"[link] -> {args.server} как '{name}'", file=sys.stderr, flush=True)
        LOG.info("link: подключаюсь к %s как %s", args.server, name)
        t_conn, n_req = time.time(), 0
        # ControlPath=none: долгоживущий канал не должен занимать слот в общем ControlMaster
        # (иначе сервер упирается в MaxSessions и обычные ssh получают «Session open refused»)
        p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
                              "-o", "ServerAliveCountMax=3", "-o", "ControlPath=none", args.server, remote],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        try:
            for line in iter(p.stdout.readline, b""):
                n_req += 1
                try:
                    resp = agent_ops.dispatch(json.loads(line))
                except json.JSONDecodeError as e:
                    LOG.error("link: bad json: %s", e)
                    resp = {"error": f"bad json: {e}"}
                _write_all(p.stdin, (json.dumps(resp, ensure_ascii=False) + "\n").encode())
        except (BrokenPipeError, OSError):
            pass
        p.kill()
        LOG.warning("link: канал закрыт через %.0f с, запросов %d (ssh rc=%s)", time.time() - t_conn, n_req, p.poll())
        print("[link] канал закрыт, переподключение через 5 с", file=sys.stderr, flush=True)
        time.sleep(5)


def cmd_call(args):
    _, machines = load_machines(args.machines)
    req = json.loads(args.json) if args.json else {}
    req["op"] = args.op
    targets = [args.machine] if args.machine else list(machines)
    for n in targets:
        print(f"== {n} ({machines[n]['ch'].kind})")
        print(json.dumps(machines[n]["ch"].call(req), ensure_ascii=False, indent=1)[:4000])


def cmd_serve(args):
    import server
    server.serve(args)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.required = True   # py3.6: add_subparsers(required=) нет
    a = sub.add_parser("agent")
    a.add_argument("--loop", action="store_true")
    a.set_defaults(fn=cmd_agent)
    r = sub.add_parser("relay")
    r.add_argument("--name", required=True)
    r.set_defaults(fn=cmd_relay)
    lk = sub.add_parser("link")
    lk.add_argument("--server", required=True, help="ssh-алиас машины, где крутится serve")
    lk.add_argument("--name", help="имя этой машины в machines.json (по умолчанию hostname)")
    lk.add_argument("--remote-deck", default=DEFAULT_REMOTE_DECK)
    lk.set_defaults(fn=cmd_link)
    c = sub.add_parser("call")
    c.add_argument("op")
    c.add_argument("json", nargs="?")
    c.add_argument("--machine")
    c.add_argument("--machines")
    c.set_defaults(fn=cmd_call)
    s = sub.add_parser("serve")
    s.add_argument("--listen")
    s.add_argument("--machines")
    s.set_defaults(fn=cmd_serve)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
