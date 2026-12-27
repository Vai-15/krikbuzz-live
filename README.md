# Krikbuzz Live

A mobile-first live cricket match centre with a continuously running demo, persisted deliveries, predictions, fan chat and grounded match questions.

## Run locally

Requires Python 3.11 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000 --no-access-log --log-level warning
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The demo starts with a seeded India–Australia T20 score and adds a delivery every three seconds. It rolls into the next innings and then a new match cycle. Data persists in `data/krikbuzz.sqlite3`.

## AI and admin configuration

The app runs without a provider using deterministic commentary, limited local chat filtering and database-backed answers. For LLM commentary, moderation and question classification, set these environment variables before starting the server.

You can also edit the `.env` file beside `app.py`. Set `LLM_API_KEY` to your Groq key, save the file and restart the app. The app loads this file automatically. Variables already set in the terminal take precedence. The `.env.example` file is a shareable template.

```powershell
$env:LLM_API_KEY = "your-provider-key"
$env:LLM_BASE_URL = "https://api.groq.com/openai/v1"
$env:LLM_MODEL = "llama-3.3-70b-versatile"
```

Any OpenAI-compatible chat completions endpoint can be used. Commentary is generated after the delivery is committed and broadcast. Questions are classified into supported intents and answered from stored totals. The model does not supply numeric answers. If the provider fails, the app uses its local fallback. Chat text and questions are sent to the configured provider when enabled.

To provision an admin on first startup, set `ADMIN_EMAIL` and `ADMIN_PASSWORD` before starting the app. The account is created only if that email does not already exist. Normal signups are fans. Admins can call the simulate endpoint using their login token.

## API

| Method | Path | Body or response |
| --- | --- | --- |
| GET | `/api/health` | `{"status":"ok"}` |
| POST | `/api/auth/signup` | `{email,password,name}` → token and user |
| POST | `/api/auth/login` | `{email,password}` → token and user |
| GET | `/api/matches` | Match scorecards |
| GET | `/api/matches/demo/balls?since=32` | All deliveries after sequence 32 |
| POST | `/api/matches/demo/predictions` | `{innings,over,bucket}` |
| GET | `/api/matches/demo/leaderboard` | Ranked prediction points |
| GET / POST | `/api/matches/demo/chat` | History / `{text}` |
| POST | `/api/matches/demo/ask` | `{question}` → `{answer}` |
| POST | `/api/matches/demo/simulate` | Admin only, creates a delivery |
| GET | `/api/matches/demo/summaries` | Recent innings highlights |

Authenticated requests use `Authorization: Bearer <token>`. Overs and innings in predictions are one-based. Buckets are `0-5`, `6-10` and `11+`. The match response includes `predictionInnings` and `nextOver` for the next unopened over. A correct bucket earns 10 points and an adjacent bucket earns 3. Wides do not count as legal balls. A new cycle allows new predictions.

Connect to `/ws?matchId=demo&since=<last-seq>`. Delivery messages have `type: "ball"` and an increasing `seq`. Other messages include score, commentary, chat and summary events.

## Reconnection and scaling

The hub first replays a fixed snapshot of stored deliveries in sequence order. It then takes the broadcast lock, sends any remaining deliveries, sends the score and registers the socket for live events. This prevents a gap between replay and live delivery. Clients retain their last sequence and reconnect with backoff.

The default deployment uses one FastAPI process and SQLite in WAL mode. Set `REDIS_URL` to enable Redis pub/sub and the simulator leader lease. The included Compose setup runs two app instances against a shared SQLite volume on one host.

```powershell
docker compose up --build
```

Open [instance one](http://127.0.0.1:8000) and [instance two](http://127.0.0.1:8001). Both should receive the same deliveries and chat events. The lease selects one simulator. The app needs Redis at startup when this option is enabled.

At 100,000 fans, socket fan-out, memory, replay bursts and SQLite write contention become constraints. A production deployment needs a shared database such as Postgres, multiple socket gateways with bounded per-client queues, durable event recovery and load testing. The Compose setup is a single-host demonstration.

## Offline and voice

The service worker caches the application shell and the client keeps the latest score and current-cycle deliveries locally for offline scorecard viewing. Live actions require a connection. Forms and feedback appear within the page. Voice input is disabled to avoid microphone permission prompts. Service workers require localhost or HTTPS.

## Tests

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python tests/e2e.py
```

The contract tests use a temporary database and cover authentication, roles, replay, 50-client fan-out, prediction scoring, chat moderation and rate limiting, legal balls and looping.
The end-to-end script starts a temporary local server without opening a browser or console window. It checks static assets, HTTP workflows, live WebSocket messages and reconnect replay.

If an existing virtual environment has newer packages, reinstall the pinned versions with `python -m pip install -r requirements-dev.txt` inside that environment before running the contract tests.

### Optional live verification

With your provider variables set in the terminal, run `python tests/ai_live.py`. This makes four provider requests using synthetic cricket examples and may consume API quota. It checks commentary, question classification and moderation.

With a local Redis running, set `REDIS_URL` to its connection URL and run `python tests/redis_e2e.py`. The script starts two temporary app instances with an isolated database and event namespace. It checks cross-instance chat, simulator deliveries and reconnect replay.

The normal test suite does not require an external provider or Redis.

## Container

```powershell
docker build -t krikbuzz-live .
docker run --rm -p 8000:8000 -v krikbuzz-data:/app/data krikbuzz-live
```

For a public demo, deploy the container with a persistent volume and a host that supports WebSocket upgrades. Configure the provider variables on the host if AI features are needed.
