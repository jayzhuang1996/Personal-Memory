"""Model calls. Google Gemini + Groq Whisper via the OpenAI wire format (zero Chinese models).

  transcribe(path)      Groq    whisper-large-v3        voice -> text (free tier)
  describe_image(path)  Google  gemini-2.5-flash-lite   photo -> text (multimodal)
  summarize(text, kind) Google  gemini-2.5-flash-lite   text  -> {summary, topics, ...}
"""

import os
import json
import base64
import logging
from pathlib import Path

from openai import OpenAI

log = logging.getLogger("llm")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")

# Full v3, not turbo: turbo dropped words and mangled names ("Dekalog" -> "Dead Clock") on real notes.
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "whisper-large-v3")
# Whisper's `prompt` primes vocabulary — proper nouns you say often, so they're spelled right.
WHISPER_PROMPT = os.getenv(
    "WHISPER_PROMPT",
    "Kieślowski, Dekalog, Modiano, Kafka, Handke, ETA, search fund, Hermes, GBrain, Obsidian, "
    "Claude Code, Render, Supabase, Telegram, Toronto, Element Fleet.",
)

INBOX_CATEGORIES = ["journal", "identity", "evergreen", "people", "ideas", "projects"]


def _groq_client() -> OpenAI:
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Missing GROQ_API_KEY for Whisper transcription")
    return OpenAI(api_key=key, base_url="https://api.groq.com/openai/v1")


def _gemini_client() -> OpenAI:
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("Missing GEMINI_API_KEY (set it in Render env / .env)")
    return OpenAI(api_key=key, base_url=GEMINI_BASE_URL)


def transcribe(path: Path) -> str:
    with path.open("rb") as f:
        r = _groq_client().audio.transcriptions.create(
            model=WHISPER_MODEL, file=f, response_format="text", prompt=WHISPER_PROMPT, temperature=0,
        )
    text = r if isinstance(r, str) else getattr(r, "text", str(r))
    return text.strip()


def describe_image(path: Path, caption: str = "") -> str:
    b64 = base64.b64encode(path.read_bytes()).decode()
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    prompt = (
        "Describe this image for a personal notes archive: what it shows, any text in it "
        "(transcribe it exactly), and why someone might have saved it. Be concrete, 3-6 sentences."
    )
    if caption:
        prompt += f'\n\nThe sender added this caption: "{caption}"'
    r = _gemini_client().chat.completions.create(
        model=GEMINI_MODEL,
        messages=[{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            {"type": "text", "text": prompt},
        ]}],
        max_tokens=600,
        temperature=0.2,
    )
    return (r.choices[0].message.content or "").strip()


_SUMMARY_SYSTEM = {
    "inbox": (
        "You file personal notes for Jay's knowledge vault. Given a raw note (voice transcript, "
        "photo description, or typed text), return JSON with:\n"
        '  "summary": one sentence, first person if the note is, <= 30 words\n'
        '  "topics": 2-4 short lowercase tags\n'
        f'  "suggested_category": one of {INBOX_CATEGORIES} — journal for diary/reflection, '
        "identity for beliefs or biography, evergreen for a reusable concept, people for someone "
        "specific, ideas for content angles, projects for work-in-progress\n"
        "Return only the JSON object."
    ),
    "bookmark": (
        "You summarize X posts for Jay's knowledge vault. Given the post text (possibly with a "
        "thread continuation and linked-article text), return JSON with:\n"
        '  "summary": one sentence, <= 35 words, the actual claim or content — not "this post discusses"\n'
        '  "topics": 2-4 short lowercase tags\n'
        '  "mode": "operating_philosophy" (meaning, art, human condition, identity) or '
        '"operating_system" (tech, business, tools, tactics)\n'
        "Return only the JSON object."
    ),
}


def _extract_json(raw: str) -> dict:
    """Parse a JSON object out of a reply that may carry fences or stray prose."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`").split("\n", 1)[-1] if "\n" in raw else raw.strip("`")
        raw = raw.removeprefix("json").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        return {}
    try:
        return json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        log.warning("summarize: non-JSON reply: %s", raw[:120])
        return {}


def summarize(text: str, kind: str = "inbox") -> dict:
    r = _gemini_client().chat.completions.create(
        model=GEMINI_MODEL,
        messages=[
            {"role": "system", "content": _SUMMARY_SYSTEM[kind] + " No code fences, no prose."},
            {"role": "user", "content": text[:12000]},
        ],
        temperature=0.2,
        max_tokens=400,
        response_format={"type": "json_object"},
    )
    d = _extract_json(r.choices[0].message.content or "")
    d.setdefault("summary", text[:120].replace("\n", " "))
    d["topics"] = [str(t).strip().lower() for t in d.get("topics", [])][:4] or ["uncategorized"]
    if kind == "inbox" and d.get("suggested_category") not in INBOX_CATEGORIES:
        d["suggested_category"] = "journal"
    if kind == "bookmark" and d.get("mode") not in ("operating_philosophy", "operating_system"):
        d["mode"] = "operating_system"
    return d
