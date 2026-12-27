"""Run a temporary local server and exercise the public match workflow."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]


def run():
    with tempfile.TemporaryDirectory(prefix="krikbuzz-e2e-", ignore_cleanup_errors=True) as data:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {**os.environ, "KRIBBUZZ_DATA_DIR": data, "DISABLE_SIMULATOR": "1",
               "KRIBBUZZ_DISABLE_DOTENV": "1",
               "ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "test-admin-password"}
        env.pop("LLM_API_KEY", None)
        env.pop("REDIS_URL", None)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
             "--port", str(port), "--no-access-log", "--log-level", "warning"],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags)
        base = f"http://127.0.0.1:{port}"

        def request(path, body=None, token=None):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            req = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                          headers=headers)
            with urlopen(req, timeout=3) as response:
                return json.load(response)

        try:
            for _ in range(60):
                if process.poll() is not None:
                    raise RuntimeError("Server exited during startup")
                try:
                    if request("/api/health")["status"] == "ok":
                        break
                except OSError:
                    time.sleep(0.2)
            else:
                raise RuntimeError("Local server did not become reachable")
            for path in ("/", "/favicon.ico", "/icon.svg", "/manifest.webmanifest", "/static/app.js", "/static/style.css", "/sw.js"):
                with urlopen(base + path, timeout=3) as response:
                    assert response.status == 200 and response.read(), path
            fan = request("/api/auth/signup", {"email":"fan@example.test","password":"test-password","name":"Fan"})
            admin = request("/api/auth/login", {"email":"admin@example.test","password":"test-admin-password"})
            score = request("/api/matches")["matches"][0]
            request("/api/matches/demo/predictions", {"innings":score["predictionInnings"],
                    "over":score["nextOver"],"bucket":"6-10"}, fan["token"])
            with connect(f"ws://127.0.0.1:{port}/ws?matchId=demo&since={score['seq']}") as ws:
                assert json.loads(ws.recv(timeout=3))["type"] == "score"
                request("/api/matches/demo/chat", {"text":"Great ball"}, fan["token"])
                assert json.loads(ws.recv(timeout=3))["type"] == "chat"
                ball = request("/api/matches/demo/simulate", {}, admin["token"])
                assert json.loads(ws.recv(timeout=3))["seq"] == ball["seq"]
                assert json.loads(ws.recv(timeout=3))["type"] == "score"
            with connect(f"ws://127.0.0.1:{port}/ws?matchId=demo&since={score['seq']}") as ws:
                assert json.loads(ws.recv(timeout=3))["seq"] == ball["seq"]
            assert "answer" in request("/api/matches/demo/ask", {"question":"Who is the top scorer?"})
            assert request("/api/matches/demo/leaderboard")["leaderboard"]
        finally:
            process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    run()
    print("Local application end-to-end checks passed.")
