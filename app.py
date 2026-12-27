import asyncio
import json
import os
import random
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.request import Request, urlopen

import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request as HttpRequest, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).parent
if os.getenv("KRIBBUZZ_DISABLE_DOTENV") != "1":
    load_dotenv(ROOT / ".env", override=False)
DATA = Path(os.getenv("KRIBBUZZ_DATA_DIR", str(ROOT / "data")))
DATA.mkdir(exist_ok=True)
db = sqlite3.connect(DATA / "krikbuzz.sqlite3", check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL, password BLOB NOT NULL, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS balls (seq INTEGER PRIMARY KEY AUTOINCREMENT, match_id TEXT NOT NULL, cycle INTEGER NOT NULL, innings INTEGER NOT NULL, over_no INTEGER NOT NULL, ball_no INTEGER NOT NULL, runs INTEGER NOT NULL, extras INTEGER NOT NULL, wicket INTEGER NOT NULL, batter TEXT NOT NULL, non_striker TEXT NOT NULL, bowler TEXT NOT NULL, commentary TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS predictions (id INTEGER PRIMARY KEY, match_id TEXT NOT NULL, user_id TEXT NOT NULL, cycle INTEGER NOT NULL, innings INTEGER NOT NULL, over_no INTEGER NOT NULL, bucket TEXT NOT NULL, points INTEGER, UNIQUE(match_id,user_id,cycle,innings,over_no));
CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY AUTOINCREMENT, match_id TEXT NOT NULL, user_id TEXT NOT NULL, name TEXT NOT NULL, text TEXT NOT NULL, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS balls_match_seq ON balls(match_id,seq);
CREATE INDEX IF NOT EXISTS balls_innings_over ON balls(match_id,cycle,innings,over_no);
CREATE INDEX IF NOT EXISTS chat_match_id ON chat(match_id,id);
CREATE TABLE IF NOT EXISTS summaries (cycle INTEGER NOT NULL, innings INTEGER NOT NULL, highlights TEXT NOT NULL, PRIMARY KEY(cycle,innings));
""")
row = db.execute("SELECT value FROM settings WHERE key='token_secret'").fetchone()
if row:
    SECRET = row["value"]
else:
    SECRET = os.urandom(32).hex()
    db.execute("INSERT INTO settings VALUES (?,?)", ("token_secret", SECRET))
    db.commit()

MATCH = {"id": "demo", "format": "T20 INTERNATIONAL", "venue": "Melbourne Cricket Ground", "city": "Melbourne", "team_a": "India", "team_b": "Australia"}
BATTERS = {1: ["Rohit Sharma", "Shubman Gill", "Virat Kohli", "Suryakumar Yadav", "Hardik Pandya", "Rishabh Pant", "Ravindra Jadeja", "Axar Patel", "Jasprit Bumrah", "Kuldeep Yadav", "Arshdeep Singh"], 2: ["Travis Head", "David Warner", "Mitchell Marsh", "Glenn Maxwell", "Marcus Stoinis", "Tim David", "Matthew Wade", "Pat Cummins", "Adam Zampa", "Josh Hazlewood", "Mitchell Starc"]}
if "non_striker" not in {r["name"] for r in db.execute("PRAGMA table_info(balls)")}:
    db.execute("ALTER TABLE balls ADD COLUMN non_striker TEXT NOT NULL DEFAULT ''")
    for r in db.execute("SELECT seq,innings,batter FROM balls").fetchall():
        partner = next(n for n in BATTERS[r["innings"]] if n != r["batter"])
        db.execute("UPDATE balls SET non_striker=? WHERE seq=?", (partner,r["seq"]))
    db.commit()
BOWLERS = {1: ["Pat Cummins", "Josh Hazlewood", "Adam Zampa", "Mitchell Starc"], 2: ["Jasprit Bumrah", "Arshdeep Singh", "Ravindra Jadeja", "Kuldeep Yadav"]}
BUCKETS = ["0-5", "6-10", "11+"]
clients = set()
client_seq = {}
gate = asyncio.Lock()
background = set()
redis_bus = None
worker_id = uuid.uuid4().hex
BUS_NAMESPACE = os.getenv("KRIBBUZZ_NAMESPACE", "krikbuzz")
BUS_CHANNEL = f"{BUS_NAMESPACE}:events:demo"
LEADER_KEY = f"{BUS_NAMESPACE}:simulator:demo"

def spawn(coro):
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)

def serialize_ball(r):
    return {"type": "ball", "seq": r["seq"], "matchId": r["match_id"], "cycle": r["cycle"], "innings": r["innings"], "over": r["over_no"], "ball": r["ball_no"], "runs": r["runs"], "extras": r["extras"], "wicket": bool(r["wicket"]), "batter": r["batter"], "bowler": r["bowler"], "commentary": r["commentary"], "created": r["created"]}

def all_balls(since=0):
    return [serialize_ball(r) for r in db.execute("SELECT * FROM balls WHERE match_id='demo' AND seq>? ORDER BY seq", (since,))]

def innings_totals(cycle, innings):
    return db.execute("SELECT COUNT(CASE WHEN extras=0 THEN 1 END) legal, COALESCE(SUM(wicket),0) wickets FROM balls WHERE match_id='demo' AND cycle=? AND innings=?", (cycle,innings)).fetchone()

def finished(cycle, innings):
    totals = innings_totals(cycle,innings)
    return totals["legal"] >= 120 or totals["wickets"] >= 10

def current_cycle():
    r = db.execute("SELECT cycle,innings FROM balls WHERE match_id='demo' ORDER BY seq DESC LIMIT 1").fetchone()
    if r and r["innings"] == 2:
        if finished(r["cycle"],2):
            return r["cycle"] + 1
    return r["cycle"] if r else 1

def current():
    r = db.execute("SELECT * FROM balls WHERE match_id='demo' ORDER BY seq DESC LIMIT 1").fetchone()
    if not r:
        return 1, 1, 0, 0
    totals = innings_totals(r["cycle"],r["innings"])
    legal = totals["legal"]
    if legal >= 120 or totals["wickets"] >= 10:
        return (2, 1, 0, 0) if r["innings"] == 1 else (1, 1, 0, 0)
    return r["innings"], legal // 6 + 1, legal % 6, r["seq"]

def bucket_for(runs):
    return BUCKETS[0 if runs <= 5 else 1 if runs <= 10 else 2]

def basic_commentary(batter, bowler, runs, extras, wicket):
    if wicket:
        return f"WICKET! {bowler} removes {batter}."
    if extras:
        return f"Wide from {bowler}; an extra run for the batting side."
    return {0: f"{batter} defends {bowler}'s delivery.", 1: f"{batter} takes a single off {bowler}.", 2: f"{batter} picks up two runs.", 3: f"{batter} runs three.", 4: f"FOUR! {batter} finds the boundary.", 6: f"SIX! {batter} clears the rope."}[runs]

def add_ball(seed=None):
    innings, over, offset, _ = current()
    cycle = current_cycle()
    if seed is None:
        runs, extras, wicket = random.choices([(0,0,0),(1,0,0),(2,0,0),(4,0,0),(6,0,0),(0,0,1),(0,1,0)], [22,35,12,19,7,3,2])[0]
    else:
        runs, extras, wicket = seed
    wickets = db.execute("SELECT COALESCE(SUM(wicket),0) FROM balls WHERE match_id='demo' AND cycle=? AND innings=?", (cycle,innings)).fetchone()[0]
    previous = db.execute("SELECT * FROM balls WHERE match_id='demo' AND cycle=? AND innings=? ORDER BY seq DESC LIMIT 1", (cycle,innings)).fetchone()
    if previous:
        batter, non_striker = previous["batter"], previous["non_striker"]
        if previous["wicket"] and wickets < 10:
            batter = BATTERS[innings][wickets + 1]
        if previous["runs"] % 2:
            batter, non_striker = non_striker, batter
        if previous["ball_no"] == 6 and not previous["extras"]:
            batter, non_striker = non_striker, batter
    else:
        batter, non_striker = BATTERS[innings][:2]
    bowler = BOWLERS[innings][(over - 1) % 4]
    line = basic_commentary(batter, bowler, runs, extras, wicket)
    cur = db.execute("INSERT INTO balls(match_id,cycle,innings,over_no,ball_no,runs,extras,wicket,batter,non_striker,bowler,commentary,created) VALUES ('demo',?,?,?,?,?,?,?,?,?,?,?,?)", (cycle, innings, over, offset + 1, runs, extras, wicket, batter, non_striker, bowler, line, time.time()))
    if (offset == 5 and not extras) or (wicket and wickets == 9):
        total = db.execute("SELECT SUM(runs+extras) FROM balls WHERE match_id='demo' AND cycle=? AND innings=? AND over_no=?", (cycle, innings, over)).fetchone()[0]
        actual = BUCKETS.index(bucket_for(total))
        for p in db.execute("SELECT id,bucket FROM predictions WHERE match_id='demo' AND cycle=? AND innings=? AND over_no=? AND points IS NULL", (cycle, innings, over)).fetchall():
            distance = abs(BUCKETS.index(p["bucket"]) - actual)
            db.execute("UPDATE predictions SET points=? WHERE id=?", (10 if distance == 0 else 3 if distance == 1 else 0, p["id"]))
    db.commit()
    return serialize_ball(db.execute("SELECT * FROM balls WHERE seq=?", (cur.lastrowid,)).fetchone())

def seed_demo():
    if db.execute("SELECT COUNT(*) FROM balls").fetchone()[0]:
        return
    pattern = [0,1,4,1,0,2, 1,4,0,1,2,1, 4,1,0,6,-1,0, 1,0,4,1,1,2, 0,4,1,-1,0,1, 4,1]
    for n in pattern:
        add_ball((max(n,0),0,int(n < 0)))

def next_prediction():
    inn, over, offset, _ = current()
    cycle = current_cycle()
    started = db.execute("SELECT 1 FROM balls WHERE match_id='demo' AND cycle=? AND innings=? AND over_no=? LIMIT 1", (cycle,inn,over)).fetchone()
    if offset or started:
        over += 1
    if over > 20:
        if inn == 1:
            inn, over = 2, 1
        else:
            cycle, inn, over = cycle + 1, 1, 1
    return cycle, inn, over

def scorecard():
    innings, over, offset, _ = current()
    if not db.execute("SELECT 1 FROM balls LIMIT 1").fetchone():
        innings, over, offset = 1, 1, 0
    r = db.execute("SELECT COALESCE(SUM(runs+extras),0) runs, COALESCE(SUM(wicket),0) wickets, COALESCE(SUM(CASE WHEN extras=0 THEN 1 ELSE 0 END),0) legal FROM balls WHERE match_id='demo' AND cycle=? AND innings=?", (current_cycle(),innings)).fetchone()
    legal = r["legal"]
    pc, pi, po = next_prediction()
    run_rate = round(r["runs"] / (legal / 6), 2) if legal else 0.0
    return {**MATCH, "cycle": current_cycle(), "innings": innings, "batting": "India" if innings == 1 else "Australia", "runs": r["runs"], "wickets": r["wickets"], "overs": f"{legal//6}.{legal%6}", "runRate": run_rate, "nextOver": po, "predictionInnings": pi, "predictionCycle": pc, "seq": db.execute("SELECT COALESCE(MAX(seq),0) FROM balls").fetchone()[0]}

async def broadcast_local(message):
    async def send(ws):
        try:
            if message.get("type") == "ball" and message["seq"] <= client_seq.get(ws, 0):
                return
            await asyncio.wait_for(ws.send_json(message), timeout=0.8)
            if message.get("type") == "ball":
                client_seq[ws] = message["seq"]
        except Exception:
            clients.discard(ws)
            client_seq.pop(ws, None)
    await asyncio.gather(*(send(ws) for ws in list(clients)))

async def broadcast(message):
    if redis_bus is not None:
        try:
            await redis_bus.publish(BUS_CHANNEL, json.dumps(message))
        except Exception:
            await broadcast_local(message)
    else:
        await broadcast_local(message)

async def relay_events(subscription):
    while True:
        try:
            async for event in subscription.listen():
                if event["type"] == "message":
                    async with gate:
                        await broadcast_local(json.loads(event["data"]))
        except Exception:
            await asyncio.sleep(2)
            try:
                await subscription.subscribe(BUS_CHANNEL)
            except Exception:
                continue

def llm_sync(instruction, data):
    key = os.getenv("LLM_API_KEY")
    if not key:
        return None
    base = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
    payload = {"model": os.getenv("LLM_MODEL", "llama-3.3-70b-versatile"), "temperature": 0, "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": json.dumps(data)}]}
    req = Request(base + "/chat/completions", data=json.dumps(payload).encode(), headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=12) as response:
            return json.load(response)["choices"][0]["message"]["content"].strip()
    except Exception:
        return None

async def enrich(ball):
    line = await asyncio.to_thread(llm_sync, "Write one short cricket commentary sentence using only the supplied delivery facts. Do not add details or statistics.", {k: ball[k] for k in ("runs","extras","wicket","batter","bowler")})
    if line and len(line) <= 240:
        async with gate:
            db.execute("UPDATE balls SET commentary=? WHERE seq=?", (line, ball["seq"]))
            db.commit()
            await broadcast({"type": "commentary", "seq": ball["seq"], "commentary": line})

async def summarize(cycle, innings):
    rows = db.execute("SELECT * FROM balls WHERE match_id='demo' AND cycle=? AND innings=? ORDER BY seq", (cycle,innings)).fetchall()
    runs = sum(r["runs"] + r["extras"] for r in rows)
    wickets = sum(r["wicket"] for r in rows)
    boundaries = sum(r["runs"] in (4,6) for r in rows)
    highlights = [f"{runs} runs scored in the innings.", f"{wickets} wickets fell.", f"{boundaries} boundaries were hit."]
    line = await asyncio.to_thread(llm_sync, "Write one short sentence summarizing these innings totals. Use only the supplied facts.", {"runs":runs,"wickets":wickets,"boundaries":boundaries})
    # Keep the three displayed highlights tied directly to computed totals.
    async with gate:
        db.execute("INSERT OR REPLACE INTO summaries VALUES (?,?,?)", (cycle,innings,json.dumps({"highlights":highlights,"summary":line})))
        db.commit()
        await broadcast({"type":"summary","cycle":cycle,"innings":innings,"highlights":highlights})

async def tick():
    async with gate:
        ball = add_ball()
        await broadcast(ball)
        await broadcast({"type": "score", "score": scorecard()})
    if os.getenv("LLM_API_KEY"):
        spawn(enrich(ball))
    if finished(ball["cycle"],ball["innings"]):
        spawn(summarize(ball["cycle"],ball["innings"]))
    return ball

async def simulator():
    while True:
        await asyncio.sleep(3)
        try:
            if redis_bus is not None:
                # Only the holder of the renewable lease produces deliveries.
                lease = await redis_bus.get(LEADER_KEY)
                if lease == worker_id:
                    renewed = await redis_bus.eval(
                        "if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('expire',KEYS[1],10) else return 0 end",
                        1, LEADER_KEY, worker_id)
                    if not renewed:
                        continue
                elif not await redis_bus.set(LEADER_KEY, worker_id, nx=True, ex=10):
                    continue
            await tick()
        except Exception:
            # Retry on the next interval if the event bus or database is unavailable.
            continue

@asynccontextmanager
async def lifespan(app):
    global redis_bus
    seed_demo()
    admin_email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    admin_password = os.getenv("ADMIN_PASSWORD", "")
    if admin_email and 8 <= len(admin_password.encode()) <= 72:
        if not db.execute("SELECT 1 FROM users WHERE email=?", (admin_email,)).fetchone():
            db.execute("INSERT INTO users VALUES (?,?,?,?,?)", (str(uuid.uuid4()),admin_email,"Match admin",bcrypt.hashpw(admin_password.encode(),bcrypt.gensalt()),"admin"))
            db.commit()
    subscription = relay = None
    if os.getenv("REDIS_URL"):
        from redis.asyncio import Redis
        redis_bus = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
        await redis_bus.ping()
        subscription = redis_bus.pubsub()
        await subscription.subscribe(BUS_CHANNEL)
        relay = asyncio.create_task(relay_events(subscription))
    task = asyncio.create_task(simulator()) if os.getenv("DISABLE_SIMULATOR") != "1" else None
    yield
    if task:
        task.cancel()
    if relay:
        relay.cancel()
    if subscription:
        await subscription.aclose()
    if redis_bus:
        await redis_bus.aclose()
        redis_bus = None
    for t in list(background):
        t.cancel()

app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "web"), name="static")

@app.get("/")
def home():
    return FileResponse(ROOT / "web" / "index.html")

@app.get("/favicon.ico")
def favicon():
    return FileResponse(ROOT / "web" / "icon.svg", media_type="image/svg+xml")

@app.get("/icon.svg")
def icon():
    return FileResponse(ROOT / "web" / "icon.svg", media_type="image/svg+xml")

@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(ROOT / "web" / "manifest.webmanifest", media_type="application/manifest+json")

@app.get("/sw.js")
def service_worker():
    return FileResponse(ROOT / "web" / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})

@app.get("/api/health")
def health():
    return {"status": "ok"}

def require_match(id):
    if id != "demo":
        raise HTTPException(404, "Match not found")

class Signup(BaseModel):
    email: str
    password: str
    name: str

class Login(BaseModel):
    email: str
    password: str

def public_user(u):
    return {k: u[k] for k in ("id","email","name","role")}

def token_for(u):
    return jwt.encode({"sub": u["id"], "exp": int(time.time()) + 86400 * 7}, SECRET, algorithm="HS256")

def user_from(request, admin=False):
    auth = request.headers.get("authorization", "")
    try:
        scheme, token = auth.split(" ", 1)
        if scheme.lower() != "bearer":
            raise ValueError()
        uid = jwt.decode(token, SECRET, algorithms=["HS256"])["sub"]
        u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not u:
            raise ValueError()
    except Exception:
        raise HTTPException(401, "Sign in to continue")
    if admin and u["role"] != "admin":
        raise HTTPException(403, "Admin access required")
    return u

@app.post("/api/auth/signup")
def signup(body: Signup):
    email, name = body.email.strip().lower(), body.name.strip()
    if "@" not in email or len(email) > 254 or not 1 <= len(name) <= 60 or not 8 <= len(body.password.encode()) <= 72:
        raise HTTPException(422, "Enter a valid email, name and password of 8–72 bytes")
    uid = str(uuid.uuid4())
    role = "fan"
    try:
        db.execute("INSERT INTO users VALUES (?,?,?,?,?)", (uid,email,name,bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()),role))
        db.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Email already registered")
    u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return {"token": token_for(u), "user": public_user(u)}

@app.post("/api/auth/login")
def login(body: Login):
    u = db.execute("SELECT * FROM users WHERE email=?", (body.email.strip().lower(),)).fetchone()
    if not u or len(body.password.encode()) > 72 or not bcrypt.checkpw(body.password.encode(), u["password"]):
        raise HTTPException(401, "Invalid email or password")
    return {"token": token_for(u), "user": public_user(u)}

@app.get("/api/matches")
def matches():
    return {"matches": [scorecard()]}

@app.get("/api/matches/{id}")
def match_detail(id: str):
    require_match(id)
    return scorecard()

@app.get("/api/matches/{id}/balls")
def balls(id: str, since: int = 0):
    require_match(id)
    return {"balls": all_balls(since)}

@app.websocket("/ws")
async def websocket(ws: WebSocket, matchId: str = "demo", since: int = 0):
    await ws.accept()
    if matchId != "demo":
        await ws.close(code=1008)
        return
    try:
        # Replay a fixed snapshot without holding the live broadcast lock.
        async with gate:
            snapshot = db.execute("SELECT COALESCE(MAX(seq),0) FROM balls WHERE match_id='demo'").fetchone()[0]
        cursor = max(0, since)
        while cursor < snapshot:
            rows = db.execute("SELECT * FROM balls WHERE match_id='demo' AND seq>? AND seq<=? ORDER BY seq LIMIT 500", (cursor,snapshot)).fetchall()
            if not rows:
                break
            for r in rows:
                await ws.send_json(serialize_ball(r))
            cursor = rows[-1]["seq"]
        async with gate:
            for ball in all_balls(max(cursor,snapshot)):
                await ws.send_json(ball)
                cursor = ball["seq"]
            await ws.send_json({"type": "score", "score": scorecard()})
            clients.add(ws)
            client_seq[ws] = max(cursor, snapshot)
        while True:
            await ws.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        clients.discard(ws)
        client_seq.pop(ws, None)

class Prediction(BaseModel):
    innings: int
    over: int
    bucket: str

@app.post("/api/matches/{id}/predictions")
async def predict(id: str, body: Prediction, request: HttpRequest):
    require_match(id)
    u = user_from(request)
    async with gate:
        cycle, inn, next_over = next_prediction()
        if body.bucket not in BUCKETS or (body.innings,body.over) != (inn,next_over):
            raise HTTPException(422, "Predict the next unopened over")
        try:
            db.execute("INSERT INTO predictions(match_id,user_id,cycle,innings,over_no,bucket) VALUES ('demo',?,?,?,?,?)", (u["id"],cycle,body.innings,body.over,body.bucket))
            db.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Prediction already placed")
    return {"status": "placed"}

@app.get("/api/matches/{id}/predictions/me")
def my_predictions(id: str, request: HttpRequest):
    require_match(id)
    u = user_from(request)
    target = next_prediction()
    rows = db.execute(
        "SELECT cycle,innings,over_no,bucket,points FROM predictions WHERE match_id='demo' AND user_id=? ORDER BY cycle DESC,innings DESC,over_no DESC LIMIT 10",
        (u["id"],)).fetchall()
    results = []
    for r in rows:
        key = (r["cycle"],r["innings"],r["over_no"])
        status = "scored" if r["points"] is not None else "placed" if key == target else "locked"
        if status == "locked" and (r["cycle"] < current_cycle() or
                (r["innings"] == 1 and finished(r["cycle"],1) and
                 not db.execute("SELECT 1 FROM balls WHERE match_id='demo' AND cycle=? AND innings=1 AND over_no=? LIMIT 1", (r["cycle"],r["over_no"])).fetchone())):
            status = "void"
        results.append({"cycle":r["cycle"],"innings":r["innings"],"over":r["over_no"],"bucket":r["bucket"],"points":r["points"],"status":status})
    return {"target":{"cycle":target[0],"innings":target[1],"over":target[2]},"predictions":results}

@app.get("/api/matches/{id}/leaderboard")
def leaderboard(id: str):
    require_match(id)
    rows = db.execute("SELECT u.name, COALESCE(SUM(p.points),0) points, COUNT(*) predictions FROM predictions p JOIN users u ON u.id=p.user_id WHERE p.match_id='demo' GROUP BY u.id ORDER BY points DESC, predictions DESC, u.name LIMIT 50").fetchall()
    return {"leaderboard": [dict(r) for r in rows]}

@app.get("/api/matches/{id}/summaries")
def summaries(id: str):
    require_match(id)
    rows = db.execute("SELECT cycle,innings,highlights FROM summaries ORDER BY cycle DESC,innings DESC LIMIT 4").fetchall()
    return {"summaries":[{"cycle":r["cycle"],"innings":r["innings"],**json.loads(r["highlights"])} for r in rows]}

class Chat(BaseModel):
    text: str

@app.get("/api/matches/{id}/chat")
def chat_history(id: str):
    require_match(id)
    rows = db.execute("SELECT id,name,text,created FROM chat WHERE match_id='demo' ORDER BY id DESC LIMIT 50").fetchall()
    return {"messages": [dict(r) for r in reversed(rows)]}

@app.post("/api/matches/{id}/chat")
async def chat_post(id: str, body: Chat, request: HttpRequest):
    require_match(id)
    u = user_from(request)
    value = body.text.strip()
    if not 1 <= len(value) <= 300:
        raise HTTPException(422, "Message must be 1–300 characters")
    verdict = await asyncio.to_thread(llm_sync, 'Moderate a fan chat message. Reply exactly ALLOW or BLOCK. Block abuse, threats and hate.', {"text": value})
    if (verdict and verdict.strip().upper() != "ALLOW") or re.search(r"\b(fuck|shit|bitch|idiot|stupid)\b", value, re.IGNORECASE):
        raise HTTPException(422, "Message blocked by moderation")
    async with gate:
        count = db.execute("SELECT COUNT(*) FROM chat WHERE user_id=? AND created>?", (u["id"],time.time()-10)).fetchone()[0]
        if count >= 5:
            raise HTTPException(429, "Please slow down")
        created = time.time()
        cur = db.execute("INSERT INTO chat(match_id,user_id,name,text,created) VALUES ('demo',?,?,?,?)", (u["id"],u["name"],value,created))
        db.commit()
        msg = {"id": cur.lastrowid, "name": u["name"], "text": value, "created": created}
        await broadcast({"type": "chat", "message": msg})
    return msg

class Question(BaseModel):
    question: str

@app.post("/api/matches/{id}/ask")
async def ask(id: str, body: Question):
    require_match(id)
    q = body.question.strip().lower()
    s = scorecard()
    intent = None
    if "top scorer" in q or "most runs" in q:
        intent = "top"
    elif "run rate" in q:
        intent = "rate"
    elif q in ("score", "what is the score?", "what is the score", "current score", "how many wickets?", "how many overs?", "what is the current score?"):
        intent = "score"
    if os.getenv("LLM_API_KEY"):
        classified = await asyncio.to_thread(llm_sync, "Classify the question into exactly one of TOP, RATE, SCORE, UNKNOWN. TOP means current innings top scorer. RATE means current run rate. SCORE means current team score, wickets or overs. All other questions are UNKNOWN. Return only the label.", {"question": q})
        if classified:
            intent = {"TOP":"top","RATE":"rate","SCORE":"score"}.get(classified.strip().upper())
    if intent == "top":
        r = db.execute("SELECT batter,SUM(runs) runs FROM balls WHERE match_id='demo' AND cycle=? AND innings=? GROUP BY batter ORDER BY runs DESC LIMIT 1", (s["cycle"],s["innings"])).fetchone()
        return {"answer": f"{r['batter']} is the top scorer with {r['runs']} runs in this innings." if r else "No batting data yet."}
    if intent == "rate":
        return {"answer": f"The current run rate is {s['runRate']} runs per over."}
    if intent == "score":
        return {"answer": f"{s['batting']} are {s['runs']}/{s['wickets']} after {s['overs']} overs."}
    return {"answer": "I can answer questions about the current score, overs, wickets, run rate and top scorer from the stored deliveries."}

@app.post("/api/matches/{id}/simulate")
async def simulate(id: str, request: HttpRequest):
    require_match(id)
    user_from(request, admin=True)
    return await tick()
