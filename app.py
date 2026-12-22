"""Entry point.

  python app.py            Render: FastAPI + Telegram webhook on $PORT, plus POST /ingest
  python app.py --poll     Mac:    Telegram long-polling, no public URL needed (local test)

Env: TELEGRAM_BOT_TOKEN, USER_CHAT_ID, GROQ_API_KEY, GEMINI_API_KEY,
     GITHUB_TOKEN, VAULT_REPO, VAULT_DIR, X_AUTH_TOKEN, X_CT0,
     RENDER_EXTERNAL_URL (set by Render), INGEST_TOKEN (bearer for /ingest).
"""

import os
import sys
import logging
import asyncio
import tempfile
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
log = logging.getLogger("app")

import vault
import capture

from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
PORT = int(os.getenv("PORT", "8000"))
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
INGEST_TOKEN = os.getenv("INGEST_TOKEN", "").strip()


def build_telegram_app() -> Application:
    import datetime
    from zoneinfo import ZoneInfo
    import weekly

    # PTB defaults to 5 s timeouts. A voice/photo download from a flaky Telegram edge needs more.
    tg = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .connect_timeout(15)
        .read_timeout(45)
        .write_timeout(45)
        .pool_timeout(15)
        .build()
    )
    tg.add_handler(CommandHandler("start", capture.cmd_start))
    tg.add_handler(CommandHandler("bookmarks", capture.cmd_bookmarks))
    tg.add_handler(CommandHandler("retweets", capture.cmd_retweets))
    tg.add_handler(CommandHandler("weekly", weekly.cmd_weekly))
    tg.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, capture.handle_voice))
    tg.add_handler(MessageHandler(filters.PHOTO, capture.handle_photo))
    tg.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, capture.handle_text))

    # Sunday 21:00 in Jay's zone. PTB's `days` is 0=Sunday … 6=Saturday (NOT datetime.weekday()).
    # Verified 2026-09-21: days=(6,) scheduled Saturday and the first digest was missed.
    tz = ZoneInfo(os.getenv("TZ", "America/New_York"))
    tg.job_queue.run_daily(weekly.job, time=datetime.time(21, 0, tzinfo=tz), days=(0,), name="weekly-digest")
    return tg


# ── Webhook mode (Render) ────────────────────────────────────────────

def build_web_app():
    from fastapi import FastAPI, Request, HTTPException, UploadFile, File, Form, Header
    from fastapi.responses import JSONResponse

    tg = build_telegram_app()
    app = FastAPI()

    @app.on_event("startup")
    async def _startup():
        vault.ensure_clone()
        await tg.initialize()
        await tg.start()
        if PUBLIC_URL:
            await tg.bot.set_webhook(url=f"{PUBLIC_URL}/telegram-webhook", drop_pending_updates=True)
            log.info("webhook set: %s/telegram-webhook", PUBLIC_URL)
        else:
            log.warning("RENDER_EXTERNAL_URL not set — webhook not registered")

    @app.on_event("shutdown")
    async def _shutdown():
        await tg.stop()
        await tg.shutdown()

    @app.post("/telegram-webhook")
    async def telegram_webhook(request: Request):
        update = Update.de_json(await request.json(), tg.bot)
        await tg.process_update(update)
        return JSONResponse({"ok": True})

    @app.post("/ingest")
    async def ingest(
        authorization: str = Header(default=""),
        text: str = Form(default=""),
        audio: UploadFile | None = File(default=None),
    ):
        """iOS Shortcut entry: bearer token + either `text` or an `audio` file."""
        if not INGEST_TOKEN or authorization != f"Bearer {INGEST_TOKEN}":
            raise HTTPException(401, "bad token")
        try:
            if audio is not None:
                tmp = Path(tempfile.mkdtemp()) / (audio.filename or "audio.m4a")
                tmp.write_bytes(await audio.read())
                saved = await asyncio.to_thread(capture.capture, "shortcut", "", tmp, "", "")
            elif text.strip():
                saved = await asyncio.to_thread(capture.capture, "shortcut", text, None, "", "")
            else:
                raise HTTPException(400, "send `text` or `audio`")
        except capture.StageError as e:
            return JSONResponse({"ok": False, "error": f"{e.stage} failed: {e.reason}"}, status_code=500)
        return {"ok": True, "path": saved.rel_path, "summary": saved.summary}

    @app.get("/health")
    async def health():
        return {"ok": True, "vault": str(vault.VAULT_DIR), "cloned": (vault.VAULT_DIR / ".git").exists()}

    return app


# ── Polling mode (Mac) ───────────────────────────────────────────────

def run_polling() -> None:
    vault.ensure_clone()
    tg = build_telegram_app()
    log.info("polling as bot; send a message to the bot now. Ctrl-C to stop.")
    tg.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    if "--poll" in sys.argv:
        run_polling()
    else:
        import uvicorn
        uvicorn.run(build_web_app(), host="0.0.0.0", port=PORT)
