"""Drop-box capture: voice / photo / text → journal note → git push → one-line receipt.

Pipeline stages, in order: download → transcribe|describe → summarize → write → push.
Any stage can raise StageError(stage, reason); the Telegram layer turns that into
"✗ <stage> failed: <reason>". Success is "✓ saved → <path> — <summary>". Exactly one
reply per message, always.

Also: /bookmarks → xclient.fetch_recent_bookmarks → sources/x/ notes → push.

CLI for local testing (no Telegram):
    python capture.py --audio raw_audio/voice.ogg
    python capture.py --text "a quick thought"
    python capture.py --bookmarks 10
"""

import os
import sys
import shutil
import hashlib
import logging
import datetime
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

import vault
import llm

log = logging.getLogger("capture")

USER_CHAT_ID = int(os.getenv("USER_CHAT_ID", "0"))
BOOKMARKS_PER_RUN = int(os.getenv("BOOKMARKS_PER_RUN", "30"))


class StageError(Exception):
    def __init__(self, stage: str, reason: str):
        super().__init__(f"{stage} failed: {reason}")
        self.stage = stage
        self.reason = reason


@dataclass(frozen=True)
class Saved:
    rel_path: str
    summary: str


# ── Inbox capture ────────────────────────────────────────────────────

def _note_id(now: datetime.datetime, seed: str) -> str:
    """journal filename: YYYY-MM-DD_HHMM_<6hex> — sorts chronologically, unique per capture."""
    h = hashlib.sha256(f"{now.isoformat()}{seed}".encode()).hexdigest()[:6]
    return f"{now:%Y-%m-%d_%H%M}_{h}"


def capture(
    kind: str,                      # telegram_voice | telegram_photo | telegram_text | shortcut
    text: str = "",
    media: Path | None = None,
    caption: str = "",
    telegram_file_id: str = "",
) -> Saved:
    """Run the full pipeline for one capture. Raises StageError with the stage name."""
    source = {"telegram_voice": "audio", "telegram_photo": "image"}.get(kind, "telegram")
    if kind == "shortcut" and media is not None:
        source = "audio"
    needs_description = False

    # 1. media → text
    if source == "audio":
        try:
            text = llm.transcribe(media)
        except Exception as e:
            raise StageError("transcribe", str(e)[:200]) from e
        if not text:
            raise StageError("transcribe", "empty transcript")
    elif kind == "telegram_photo":
        try:
            text = llm.describe_image(media, caption)
        except Exception as e:
            # Vision model unavailable (no balance, outage): keep the photo anyway,
            # flag it, and describe it at review. Losing the image is the worse failure.
            log.warning("describe_image failed, saving photo undescribed: %s", str(e)[:120])
            needs_description = True
            text = caption or "Photo — description pending (vision model unavailable at capture)."
    if not text.strip():
        raise StageError("summarize", "nothing to save")

    # 2. summary + topics + suggested folder
    try:
        meta = llm.summarize(text, "inbox")
    except Exception as e:
        raise StageError("summarize", str(e)[:200]) from e

    # 3. write per TAXONOMY.md — note + the original media beside it
    now = datetime.datetime.now().astimezone()  # aware; honours TZ on Render
    nid = _note_id(now, text)
    rel = f"journal/{now:%Y/%m}/{nid}.md"
    media_rel = ""
    if media is not None:
        media_rel = f"journal/{now:%Y/%m}/media/{nid}{media.suffix.lower() or '.bin'}"
    fm = {
        "id": nid,
        "type": "journal",
        "source": source,
        "category": "journal",
        "suggested_category": meta["suggested_category"],
        "date": now.strftime("%Y-%m-%d"),
        "captured_at": now.isoformat(timespec="seconds"),  # e.g. 2026-09-20T16:27:04-04:00
        "captured_via": kind,
        "telegram_file_id": telegram_file_id,
        "media": f"media/{Path(media_rel).name}" if media_rel else "",
        "needs_description": needs_description,
        "topics": meta["topics"],
        "summary": meta["summary"],
        "status": "inbox",
        "related_to": [],
        "generated_by": "[[projects/hermes]]",
    }
    body = f"# {meta['summary']}\n\n"
    if media_rel:
        body += f"![[{Path(media_rel).name}]]\n\n"   # Obsidian renders audio player / image inline
    body += text.strip()
    if caption and kind == "telegram_photo":
        body += f"\n\n*Caption:* {caption}"
    try:
        paths = [vault.write_note(rel, fm, body)]
        if media_rel:
            paths.append(vault.save_media(media, media_rel))
        vault.append_log(rel, "capture", meta["topics"])
    except Exception as e:
        raise StageError("write", str(e)[:200]) from e

    # 4. push
    try:
        vault.commit_and_push(paths, f"capture: {kind} {now:%Y-%m-%d %H:%M}")
    except Exception as e:
        raise StageError("push", str(e)[:200]) from e

    suffix = " (photo saved, description pending)" if needs_description else ""
    return Saved(rel, meta["summary"] + suffix)


# ── Bookmarks ────────────────────────────────────────────────────────

def _save_x_tweets(tweets: list[dict], captured_via: str, log_kind: str, commit_label: str) -> tuple[int, int]:
    """Write unseen X tweets (bookmarks or retweets) into sources/x/ and push."""
    seen = vault.existing_tweet_ids()
    written: list[Path] = []
    skipped = 0
    for t in tweets:
        tid = t["url"].rsplit("/status/", 1)[-1].split("?")[0]
        if tid in seen:
            skipped += 1
            continue
        try:
            meta = llm.summarize(t["text"], "bookmark")
        except Exception as e:
            raise StageError("summarize", str(e)[:200]) from e
        posted = _parse_x_date(t["captured_at"]) or datetime.datetime.now()
        h = hashlib.sha256(t["url"].encode()).hexdigest()[:16]
        nid = f"x_{posted:%Y_%m_%d}_{h}"
        rel = f"sources/x/{posted:%Y/%m}/{nid}.md"
        fm = {
            "id": nid,
            "type": "source_post",
            "source": "x",
            "category": "sources/x",
            "mode": meta["mode"],
            "date": posted.strftime("%Y-%m-%d"),
            "author": t["author"],
            "url": t["url"],
            "has_media": bool(t.get("media_urls")),
            "topics": meta["topics"],
            "summary": meta["summary"],
            "status": "inbox",
            "captured_via": captured_via,
            "related_to": [],
        }
        body = f"# {meta['summary']}\n\n{t['text'].strip()}"
        if t.get("media_urls"):
            body += "\n\n**Media:**\n" + "\n".join(f"- {u}" for u in t["media_urls"])
        try:
            written.append(vault.write_note(rel, fm, body))
            vault.append_log(rel, log_kind, meta["topics"])
        except Exception as e:
            raise StageError("write", str(e)[:200]) from e
        seen.add(tid)

    if written:
        try:
            vault.commit_and_push(written, f"{commit_label}: {len(written)} new")
        except Exception as e:
            raise StageError("push", str(e)[:200]) from e
    return len(written), skipped


def save_bookmarks(limit: int = BOOKMARKS_PER_RUN) -> tuple[int, int]:
    """Fetch recent X bookmarks, write the new ones to sources/x/, push. Returns (new, skipped)."""
    import xclient
    try:
        tweets = xclient.fetch_recent_bookmarks(limit)
    except xclient.CookiesExpired as e:
        raise StageError("x-auth", "X cookies expired — refresh X_AUTH_TOKEN / X_CT0 from browser") from e
    except Exception as e:
        raise StageError("x-fetch", str(e)[:200]) from e
    return _save_x_tweets(tweets, "telegram_bookmarks", "bookmark", "bookmarks")


def save_retweets(limit: int = BOOKMARKS_PER_RUN, screen_name: str = "") -> tuple[int, int]:
    """Fetch recent X retweets, write the new ones to sources/x/, push. Returns (new, skipped)."""
    import xclient
    try:
        tweets = xclient.fetch_recent_retweets(screen_name=screen_name, limit=limit)
    except xclient.CookiesExpired as e:
        raise StageError("x-auth", "X cookies expired — refresh X_AUTH_TOKEN / X_CT0 from browser") from e
    except Exception as e:
        raise StageError("x-fetch", str(e)[:200]) from e
    return _save_x_tweets(tweets, "telegram_retweets", "retweet", "retweets")


def _parse_x_date(s: str) -> datetime.datetime | None:
    try:
        return datetime.datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y").astimezone().replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


# ── Telegram layer ───────────────────────────────────────────────────

def _authorized(update) -> bool:
    return bool(USER_CHAT_ID) and update.effective_chat and update.effective_chat.id == USER_CHAT_ID


async def _reply(update, fn, *args):
    """Run a sync pipeline fn off the event loop; always answer exactly once."""
    import asyncio
    if not _authorized(update):
        return
    try:
        result = await asyncio.to_thread(fn, *args)
    except StageError as e:
        await update.message.reply_text(f"✗ {e.stage} failed: {e.reason}")
        return
    except Exception as e:  # anything unexpected still gets reported
        log.exception("unhandled")
        await update.message.reply_text(f"✗ failed: {type(e).__name__}: {str(e)[:160]}")
        return
    if isinstance(result, Saved):
        await update.message.reply_text(f"✓ saved → {result.rel_path}\n— {result.summary}")
    else:
        new, skipped = result
        await update.message.reply_text(f"✓ {new} new bookmark{'s' if new != 1 else ''} saved ({skipped} already in vault)")


async def _download(context, file_id: str, suffix: str, attempts: int = 3) -> Path:
    """Fetch a Telegram file. Telegram's edge returns Bad Gateway / stalls now and then;
    retry with backoff rather than fail the whole capture on one bad second."""
    import asyncio
    from telegram.error import NetworkError, TimedOut
    tmp = Path(tempfile.mkdtemp()) / f"media{suffix}"
    last: Exception | None = None
    for i in range(1, attempts + 1):
        try:
            tg_file = await context.bot.get_file(file_id, read_timeout=30, connect_timeout=15)
            await tg_file.download_to_drive(str(tmp), read_timeout=90, connect_timeout=15)
            return tmp
        except (NetworkError, TimedOut) as e:   # TimedOut is a NetworkError subclass; listed for clarity
            last = e
            log.warning("download attempt %d/%d failed: %s", i, attempts, e)
            if i < attempts:
                await asyncio.sleep(2 * i)
    raise last  # type: ignore[misc]


async def handle_voice(update, context):
    v = update.message.voice or update.message.audio
    if not v or not _authorized(update):
        return
    try:
        path = await _download(context, v.file_id, ".ogg")
    except Exception as e:
        await update.message.reply_text(f"✗ download failed: {str(e)[:160]}")
        return
    try:
        await _reply(update, capture, "telegram_voice", "", path, "", v.file_id)
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


async def handle_photo(update, context):
    if not update.message.photo or not _authorized(update):
        return
    largest = update.message.photo[-1]
    try:
        path = await _download(context, largest.file_id, ".jpg")
    except Exception as e:
        await update.message.reply_text(f"✗ download failed: {str(e)[:160]}")
        return
    try:
        await _reply(update, capture, "telegram_photo", "", path, update.message.caption or "", largest.file_id)
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


async def handle_text(update, context):
    if not update.message.text or not _authorized(update):
        return
    await _reply(update, capture, "telegram_text", update.message.text, None, "", "")


async def cmd_bookmarks(update, context):
    if not _authorized(update):
        return
    await update.message.reply_text("fetching bookmarks…")
    await _reply(update, save_bookmarks, BOOKMARKS_PER_RUN)


async def cmd_retweets(update, context):
    if not _authorized(update):
        return
    await update.message.reply_text("fetching retweets…")
    await _reply(update, save_retweets, BOOKMARKS_PER_RUN)


async def cmd_start(update, context):
    if not _authorized(update):
        return
    await update.message.reply_text(
        "Drop box for your vault. Send a voice note, photo, or text — I save it to journal/ "
        "and reply with the path. /bookmarks pulls X bookmarks; /retweets pulls X retweets."
    )


# ── CLI (local test) ─────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", type=Path)
    ap.add_argument("--text")
    ap.add_argument("--bookmarks", type=int, nargs="?", const=BOOKMARKS_PER_RUN)
    ap.add_argument("--retweets", type=int, nargs="?", const=BOOKMARKS_PER_RUN)
    ap.add_argument("--screen-name", default="")
    a = ap.parse_args()
    vault.ensure_clone()
    try:
        if a.audio:
            s = capture("telegram_voice", media=a.audio, telegram_file_id="local-test")
            print(f"✓ saved → {s.rel_path}\n— {s.summary}")
        elif a.text:
            s = capture("telegram_text", text=a.text)
            print(f"✓ saved → {s.rel_path}\n— {s.summary}")
        elif a.bookmarks is not None:
            n, k = save_bookmarks(a.bookmarks)
            print(f"✓ {n} new bookmarks saved ({k} already in vault)")
        elif a.retweets is not None:
            n, k = save_retweets(a.retweets, screen_name=a.screen_name)
            print(f"✓ {n} new retweets saved ({k} already in vault)")
        else:
            ap.print_help()
    except StageError as e:
        print(f"✗ {e.stage} failed: {e.reason}")
        sys.exit(1)
