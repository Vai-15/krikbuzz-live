import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch

# Keep contract runs separate from the live demo database.
test_dir = tempfile.TemporaryDirectory()
os.environ["KRIBBUZZ_DATA_DIR"] = test_dir.name
os.environ["DISABLE_SIMULATOR"] = "1"
os.environ["KRIBBUZZ_DISABLE_DOTENV"] = "1"
os.environ["ADMIN_EMAIL"] = "admin@example.test"
os.environ["ADMIN_PASSWORD"] = "test-admin-password"
os.environ.pop("LLM_API_KEY", None)
os.environ.pop("REDIS_URL", None)

import app as service
from fastapi.testclient import TestClient


class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(service.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        service.db.close()
        test_dir.cleanup()

    def test_contract(self):
        c = self.client
        self.assertEqual(c.get("/api/health").json(), {"status": "ok"})
        score = c.get("/api/matches").json()["matches"][0]
        self.assertIn("runRate", score)
        self.assertEqual(c.get("/api/matches/demo").json()["id"], "demo")
        self.assertEqual(c.get("/api/matches/nope").status_code, 404)
        seq = score["seq"]
        balls = c.get("/api/matches/demo/balls?since=0").json()["balls"]
        self.assertEqual(len(balls), seq)
        self.assertEqual(score["runs"], sum(b["runs"] + b["extras"] for b in balls))
        self.assertEqual(c.get("/api/matches/nope/balls").status_code, 404)
        user = c.post("/api/auth/signup", json={"email":"fan@example.test","password":"test-password","name":"Fan"}).json()
        self.assertEqual(user["user"]["role"], "fan")
        fan = {"Authorization": "Bearer " + user["token"]}
        login = c.post("/api/auth/login", json={"email":"admin@example.test","password":"test-admin-password"}).json()
        self.assertEqual(login["user"]["role"], "admin")
        admin = {"Authorization": "Bearer " + login["token"]}
        self.assertEqual(c.post("/api/matches/demo/simulate", headers=fan).status_code, 403)
        self.assertEqual(c.post("/api/matches/demo/simulate").status_code, 401)
        pred = {"innings":score["predictionInnings"], "over":score["nextOver"], "bucket":"6-10"}
        self.assertEqual(c.post("/api/matches/demo/predictions", json=pred, headers=fan).status_code, 200)
        mine = c.get("/api/matches/demo/predictions/me", headers=fan).json()["predictions"]
        self.assertEqual(mine[0]["status"], "placed")
        self.assertEqual(c.post("/api/matches/demo/predictions", json=pred, headers=fan).status_code, 409)
        self.assertEqual(c.post("/api/matches/demo/predictions", json={**pred,"over":1}, headers=fan).status_code, 422)
        self.assertEqual(c.post("/api/matches/demo/chat", json={"text":"idiot!"}, headers=fan).status_code, 422)
        self.assertEqual(c.post("/api/matches/demo/chat", json={"text":"idiot"}, headers=fan).status_code, 422)
        for _ in range(5):
            self.assertEqual(c.post("/api/matches/demo/chat", json={"text":"Great ball"}, headers=fan).status_code, 200)
        self.assertEqual(c.post("/api/matches/demo/chat", json={"text":"Again"}, headers=fan).status_code, 429)
        answer = c.post("/api/matches/demo/ask", json={"question":"Who is the top scorer?"}).json()["answer"]
        self.assertIn("runs", answer)
        self.assertIn("can answer", c.post("/api/matches/demo/ask", json={"question":"Who will win?"}).json()["answer"])
        delivered = c.post("/api/matches/demo/simulate", headers=admin).json()
        with c.websocket_connect(f"/ws?matchId=demo&since={seq}") as ws:
            self.assertEqual(ws.receive_json()["seq"], delivered["seq"])
            self.assertEqual(ws.receive_json()["type"], "score")
        latest = delivered["seq"]
        with ExitStack() as stack:
            sockets = [stack.enter_context(c.websocket_connect(f"/ws?matchId=demo&since={latest}")) for _ in range(50)]
            for ws in sockets:
                self.assertEqual(ws.receive_json()["type"], "score")
            started = time.monotonic()
            event = c.post("/api/matches/demo/simulate", headers=admin).json()
            for ws in sockets:
                self.assertEqual(ws.receive_json()["seq"], event["seq"])
                self.assertEqual(ws.receive_json()["type"], "score")
            self.assertLess(time.monotonic() - started, 1)
        # Finish the predicted over using known legal deliveries.
        def complete_over():
            while service.current()[1] < pred["over"] or (service.current()[1] == pred["over"] and service.current()[2] < 6):
                ball = service.add_ball((1,0,0))
                if ball["innings"] == pred["innings"] and ball["over"] == pred["over"] and ball["ball"] == 6:
                    break
        complete_over()
        leaders = c.get("/api/matches/demo/leaderboard").json()["leaderboard"]
        self.assertEqual(leaders[0]["points"], 10)
        mine = c.get("/api/matches/demo/predictions/me", headers=fan).json()["predictions"]
        self.assertEqual((mine[0]["status"], mine[0]["points"]), ("scored", 10))

    def test_llm_workflows(self):
        def model(instruction, data):
            if "Classify" in instruction:
                return "TOP"
            if "Moderate" in instruction:
                return "BLOCK"
            return "A grounded commentary line."
        with patch.dict(os.environ, {"LLM_API_KEY":"test"}), patch.object(service, "llm_sync", side_effect=model):
            answer = self.client.post("/api/matches/demo/ask", json={"question":"Who is the top scorer?"}).json()
            self.assertIn("runs", answer["answer"])
            user = self.client.post("/api/auth/signup", json={"email":"moderated@example.test","password":"test-password","name":"Fan"}).json()
            response = self.client.post("/api/matches/demo/chat", json={"text":"Example message"}, headers={"Authorization":"Bearer " + user["token"]})
            self.assertEqual(response.status_code, 422)
            ball = service.all_balls()[-1]
            self.client.portal.call(service.enrich, ball)
            self.assertEqual(service.all_balls()[-1]["commentary"], "A grounded commentary line.")
            self.client.portal.call(service.summarize, ball["cycle"], ball["innings"])
            self.assertEqual(len(self.client.get("/api/matches/demo/summaries").json()["summaries"][0]["highlights"]), 3)

    def test_public_asset_routes(self):
        c = self.client
        for path in ("/", "/favicon.ico", "/icon.svg", "/manifest.webmanifest", "/sw.js",
                     "/static/app.js", "/static/style.css", "/static/icon.svg"):
            response = c.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertTrue(response.content, path)

    def test_buckets(self):
        self.assertEqual([service.bucket_for(n) for n in (0,5,6,10,11)], ["0-5","0-5","6-10","6-10","11+"])

    def test_empty_inputs_and_unknown_questions(self):
        c = self.client
        for question in ("", "   ", "Who will win?", "What is tomorrow's weather?"):
            answer = c.post("/api/matches/demo/ask", json={"question":question}).json()["answer"]
            self.assertIn("can answer", answer)
        user = c.post("/api/auth/signup", json={"email":"another@example.test","password":"test-password","name":"Another"}).json()
        headers = {"Authorization":"Bearer " + user["token"]}
        for text in ("", "   ", "x" * 301):
            self.assertEqual(c.post("/api/matches/demo/chat", json={"text":text}, headers=headers).status_code, 422)
        self.assertEqual(c.post("/api/matches/demo/chat", json={"text":"x" * 300}, headers=headers).status_code, 200)

    def test_replay_boundaries(self):
        c = self.client
        balls = c.get("/api/matches/demo/balls").json()["balls"]
        last = balls[-1]["seq"]
        self.assertEqual(c.get(f"/api/matches/demo/balls?since={last}").json()["balls"], [])
        self.assertEqual(c.get(f"/api/matches/demo/balls?since={last-1}").json()["balls"][0]["seq"], last)
        self.assertEqual([b["seq"] for b in balls], sorted({b["seq"] for b in balls}))

    def test_z_legal_balls_and_loop(self):
        while service.current()[2]:
            service.add_ball((0,0,0))
        cycle, innings, over, _ = service.current_cycle(), *service.current()[:2], None
        before = service.scorecard()["overs"]
        service.add_ball((0,1,0))
        self.assertEqual(service.scorecard()["overs"], before)
        self.assertNotEqual(service.next_prediction()[2], over)
        for _ in range(250):
            service.add_ball((0,0,0))
        self.assertGreater(service.current_cycle(), cycle)
        self.assertEqual(service.scorecard()["wickets"], 0)


if __name__ == "__main__":
    unittest.main()
