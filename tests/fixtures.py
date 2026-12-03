"""Synthetic Claude files; no user configuration is read by these helpers."""
import importlib.machinery
import importlib.util
import http.client
import json
import os
from pathlib import Path
import tempfile
import socket

ROOT = Path(__file__).resolve().parents[1]


def http_request(port, method, path, body=None, headers=None, timeout=10):
    """Send each small fixture request in one write before reading a response.

    Rejected requests close early. Separate header/body writes can otherwise
    race that close on Windows before the client reads the 403/409 response.
    """
    data = (body or "").encode("utf-8")
    headers = dict(headers or {})
    headers.setdefault("Host", "127.0.0.1:{}".format(port))
    headers["Content-Length"] = str(len(data))
    request = "{} {} HTTP/1.1\r\n{}\r\n\r\n".format(
        method, path, "\r\n".join("{}: {}".format(k, v) for k, v in headers.items()))
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as conn:
        conn.sendall(request.encode("latin-1") + data)
        with http.client.HTTPResponse(conn) as response:
            response.begin()
            return response.status, dict(response.getheaders()), response.read()


def load_app():
    loader = importlib.machinery.SourceFileLoader("cc_session_restore_test", str(ROOT / "cc-session-restore"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    # Never touch your real saved tab order.
    module.ORDER_FILE = Path(tempfile.mkdtemp(prefix="ccsr-order-")) / "order.json"
    return module


class Fixture:
    def __init__(self, cwd=None):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = self.root / "config"
        self.projects = self.config / "projects" / "encoded-project"
        self.registry = self.config / "sessions"
        self.projects.mkdir(parents=True)
        self.registry.mkdir()
        self.cwd = Path(cwd) if cwd else self.root / "work-project"
        self.cwd.mkdir(exist_ok=True)

    def transcript(self, sid, when, lines=None, cwd=None, entrypoint="cli"):
        path = self.projects / (sid + ".jsonl")
        rows = [{"cwd": str(cwd or self.cwd), "entrypoint": entrypoint}] + (lines or [])
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        os.utime(str(path), (when, when))
        return path

    def session(self, sid, when, **extra):
        data = {"sessionId": sid, "pid": 2147483647, "startedAt": 1000,
                "updatedAt": when * 1000, "entrypoint": "cli", "kind": "interactive"}
        data.update(extra)
        path = self.registry / (str(len(list(self.registry.iterdir()))) + ".json")
        path.write_text(json.dumps(data), encoding="utf-8")
        os.utime(str(path), (when, when))
        return path

    def close(self):
        self.temp.cleanup()
