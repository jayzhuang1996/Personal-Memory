"""Sunday 21:00 digest: what you captured this week + one follow-up question, via Telegram.

Reads journal/ notes and log.md from the vault clone, asks the LLM for a short synthesis
and a single specific question, sends it. Your reply is just a normal capture — it lands
in journal/ like anything else.

    python weekly.py          send the digest now (local test)
    python weekly.py --dry    print it, don't send
"""

import os
import re
import sys
import json
import logging
import datetime
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

import httpx

import vault
import llm

log = logging.getLogger("weekly")

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
USER_CHAT_ID = os.environ["USER_CHAT_ID"].strip()
DIGEST_DAYS = 7


def _week_notes(days: int) -> list[dict]:
    """journal/ notes whose date falls in the last `days` days, oldest first."""
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    out = []
    for p in sorted((vault.MARKDOWN / "journal").rglob("*.md")):
        t = p.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r'^date: "?(\d{4}-\d{2}-\d{2})"?', t, re.M)
        if not m or m.group(1) < since:
            continue
        end = t.find("\n---", 3)
        body = t[end + 4:].strip() if end != -1 else t
        body = re.sub(r"^# .*\n+", "", body, count=1)          # drop the H1 (it's the summary)
        s = re.search(r'^summary: "?(.*?)"?$', t, re.M)
        via = re.search(r'^captured_via: "?(\w+)"?', t, re.M)
        out.append({
            "date": m.group(1),
            "via": via.group(1) if via else "",
            "summary": s.group(1) if s else "",
            "text": body[:1500],
        })
    return out


def _week_bookmarks(days: int) -> int:
    since = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    n = 0
    if vault.LOG_MD.exists():
        for line in vault.LOG_MD.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"## \[(\d{4}-\d{2}-\d{2}) [^\]]*\] bookmark \|", line)
            if m and m.group(1) >= since:
                n += 1
    return n


_SYSTEM = (
    "You write Jay's Sunday-evening review of his own notes from the past week. "
    "Return JSON: "
    '{"bullets": [3-5 strings, each one concrete thing he wrote about, in his voice, ≤ 20 words], '
    '"question": one specific follow-up question that picks up a thread he left open — '
    "something he said he'd do, a feeling he didn't finish explaining, a contradiction between two notes. "
    "Not generic. Not 'how do you feel about that'. ≤ 25 words.}"
    " No code fences, no prose outside the JSON."
)


def build_digest(days: int = DIGEST_DAYS) -> str:
    notes = _week_notes(days)
    n_bm = _week_bookmarks(days)
    today = datetime.date.today()
    span = f"{(today - datetime.timedelta(days=days - 1)):%b %-d}–{today:%b %-d}"

    if not notes:
        return (f"📓 Week of {span}\nNo notes this week. {n_bm} bookmark{'s' if n_bm != 1 else ''}.\n\n"
                "One question: what's one thing from this week you'd want to remember in a year?")

    corpus = "\n\n".join(f"[{n['date']} · {n['via']}] {n['summary']}\n{n['text']}" for n in notes)
    client, model = llm._SUMMARY
    r = client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": _SYSTEM}, {"role": "user", "content": corpus[:14000]}],
        temperature=0.4,
        **llm.chat_kwargs(600),
    )
    d = llm._extract_json(r.choices[0].message.content or "")
    bullets = [str(b) for b in d.get("bullets", [])][:5] or [n["summary"] for n in notes[:4]]
    question = str(d.get("question") or "What's one thing from this week you'd want to remember in a year?")

    lines = [f"📓 Week of {span}", f"{len(notes)} note{'s' if len(notes) != 1 else ''} · {n_bm} bookmark{'s' if n_bm != 1 else ''}", ""]
    lines += [f"• {b}" for b in bullets]
    lines += ["", f"One question: {question}", "(reply here — it's saved like any other note)"]
    return "\n".join(lines)


def send(text: str) -> None:
    r = httpx.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": USER_CHAT_ID, "text": text},
        timeout=20,
    )
    r.raise_for_status()


async def cmd_weekly(update, context) -> None:
    """/weekly — send the digest on demand."""
    import asyncio
    if str(update.effective_chat.id) != USER_CHAT_ID:
        return
    try:
        vault._git("pull", "--rebase", "--quiet", check=False)
        await update.message.reply_text(await asyncio.to_thread(build_digest))
    except Exception as e:
        await update.message.reply_text(f"✗ weekly digest failed: {type(e).__name__}: {str(e)[:160]}")


async def job(context) -> None:
    """python-telegram-bot JobQueue entry — Sunday 21:00 in TZ."""
    try:
        vault._git("pull", "--rebase", "--quiet", check=False)
        send(build_digest())
    except Exception as e:
        log.exception("weekly digest failed")
        try:
            send(f"✗ weekly digest failed: {type(e).__name__}: {str(e)[:160]}")
        except Exception:
            pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
    vault.ensure_clone()
    text = build_digest()
    print(text)
    if "--dry" not in sys.argv:
        send(text)
        print("\n(sent)")
