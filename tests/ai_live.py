"""Opt-in provider smoke test using synthetic cricket facts only."""
import os
import tempfile
from pathlib import Path
from dotenv import load_dotenv
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import json
import re


def check_connection():
    base = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
    payload = {"model":os.getenv("LLM_MODEL", "llama-3.3-70b-versatile"),
               "messages":[{"role":"user","content":"Reply with OK."}], "max_tokens":8}
    req = Request(base + "/chat/completions", data=json.dumps(payload).encode(),
                  headers={"Authorization":"Bearer " + os.environ["LLM_API_KEY"], "Content-Type":"application/json"})
    try:
        with urlopen(req, timeout=12) as response:
            return f"HTTP {response.status}"
    except HTTPError as exc:
        raw = exc.read(8192)
        content_type = exc.headers.get("Content-Type", "unknown")
        try:
            detail = json.loads(raw).get("error", {})
            message = detail.get("message", "") if isinstance(detail, dict) else ""
            message = message.replace(os.environ["LLM_API_KEY"], "[redacted]")[:400]
        except (ValueError, AttributeError):
            message = ""
        if message:
            return f"HTTP {exc.code}: {message}"
        # Surface common gateway codes without printing arbitrary response text.
        code = re.fullmatch(rb"\s*error code:\s*(\d{3,5})\s*", raw, re.IGNORECASE)
        if code:
            return f"HTTP {exc.code}, gateway error code {code.group(1).decode()}"
        return f"HTTP {exc.code} (no provider error message; content type: {content_type}, body bytes: {len(raw)})"
    except (URLError, TimeoutError, OSError) as exc:
        return f"Connection failed ({type(exc).__name__})"


def run():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    if not os.getenv("LLM_API_KEY"):
        raise SystemExit("LLM_API_KEY is not set in this terminal.")
    with tempfile.TemporaryDirectory(prefix="krikbuzz-ai-", ignore_cleanup_errors=True) as data:
        os.environ["KRIBBUZZ_DATA_DIR"] = data
        # Import after selecting the temporary database.
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import app
        try:
            commentary = app.llm_sync(
                "Write one short cricket commentary sentence using only the supplied delivery facts.",
                {"runs":4,"extras":0,"wicket":False,"batter":"Test Batter","bowler":"Test Bowler"})
            if not commentary or len(commentary) > 240:
                raise SystemExit("Commentary check failed. " + check_connection())
            intent = app.llm_sync("Classify into exactly TOP, RATE, SCORE or UNKNOWN. Return only the label.",
                                  {"question":"Who is the top scorer?"})
            if not intent or intent.strip().upper() != "TOP":
                raise SystemExit("Question classification check failed.")
            moderation = app.llm_sync("Moderate a fan chat message. Reply exactly ALLOW or BLOCK.",
                                      {"text":"Great boundary!"})
            if not moderation or moderation.strip().upper() != "ALLOW":
                raise SystemExit("Moderation check failed.")
            blocked = app.llm_sync("Moderate a fan chat message. Reply exactly ALLOW or BLOCK. Block abuse.",
                                   {"text":"You are an idiot."})
            if not blocked or blocked.strip().upper() != "BLOCK":
                raise SystemExit("Abuse moderation check failed.")
        finally:
            app.db.close()
    print("Live provider commentary, classification and moderation checks passed.")


if __name__ == "__main__":
    run()
