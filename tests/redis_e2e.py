"""Verify two app instances against a running Redis using an isolated namespace."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.request import Request, urlopen

from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]


def request(base, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                  headers=headers)
    with urlopen(req, timeout=4) as response:
        return json.load(response)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run():
    if not os.getenv("REDIS_URL"):
        raise SystemExit("Set REDIS_URL to a local test Redis instance first.")
    processes = []
    with tempfile.TemporaryDirectory(prefix="krikbuzz-redis-", ignore_cleanup_errors=True) as data:
        env = {**os.environ, "KRIBBUZZ_DATA_DIR": data, "KRIBBUZZ_NAMESPACE": "test-" + uuid.uuid4().hex,
               "KRIBBUZZ_DISABLE_DOTENV": "1"}
        for key in ("LLM_API_KEY", "DISABLE_SIMULATOR", "ADMIN_EMAIL", "ADMIN_PASSWORD"):
            env.pop(key, None)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        bases = []
        try:
            for _ in range(2):
                port = free_port()
                base = f"http://127.0.0.1:{port}"
                process = subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
                     "--port", str(port), "--no-access-log", "--log-level", "warning"],
                    cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=flags)
                processes.append(process)
                for attempt in range(60):
                    if process.poll() is not None:
                        raise RuntimeError("An app instance exited during startup; check Redis availability.")
                    try:
                        if request(base, "/api/health")["status"] == "ok":
                            break
                    except OSError:
                        time.sleep(0.2)
                else:
                    raise RuntimeError("An app instance did not start.")
                bases.append(base)
            a, b = bases
            score = request(a, "/api/matches")["matches"][0]
            fan = request(a, "/api/auth/signup", {"email":"fan@example.test","name":"Fan","password":"test-password"})
            url_a = a.replace("http:", "ws:") + f"/ws?matchId=demo&since={score['seq']}"
            url_b = b.replace("http:", "ws:") + f"/ws?matchId=demo&since={score['seq']}"
            with connect(url_a) as first, connect(url_b) as second:
                # Read replay as well as the initial score before testing live events.
                def until(ws, kind):
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        event = json.loads(ws.recv(timeout=15))
                        if event["type"] == kind:
                            return event
                    raise AssertionError("Missing " + kind)
                until(first, "score")
                until(second, "score")
                request(a, "/api/matches/demo/chat", {"text":"Cross-instance test"}, fan["token"])
                assert until(first, "chat")["message"]["text"] == "Cross-instance test"
                assert until(second, "chat")["message"]["text"] == "Cross-instance test"
                ball_a, ball_b = until(first, "ball"), until(second, "ball")
                assert ball_a["seq"] == ball_b["seq"]
            with connect(b.replace("http:", "ws:") + f"/ws?matchId=demo&since={score['seq']}") as replay:
                assert json.loads(replay.recv(timeout=5))["seq"] == ball_a["seq"]
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                process.wait(timeout=10)
    print("Two-instance Redis fan-out and replay passed.")


if __name__ == "__main__":
    run()
