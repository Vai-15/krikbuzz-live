"""Opt-in provider smoke test using synthetic cricket facts only."""
import os
import tempfile


def run():
    if not os.getenv("LLM_API_KEY"):
        raise SystemExit("LLM_API_KEY is not set in this terminal.")
    with tempfile.TemporaryDirectory(prefix="krikbuzz-ai-", ignore_cleanup_errors=True) as data:
        os.environ["KRIBBUZZ_DATA_DIR"] = data
        # Import after selecting the temporary database.
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import app
        try:
            commentary = app.llm_sync(
                "Write one short cricket commentary sentence using only the supplied delivery facts.",
                {"runs":4,"extras":0,"wicket":False,"batter":"Test Batter","bowler":"Test Bowler"})
            if not commentary or len(commentary) > 240:
                raise SystemExit("Commentary check failed. Check provider availability and model configuration.")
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
