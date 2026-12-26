#!/usr/bin/env python3
"""
Claude Code chats → GBrain.

Every chat in ~/.claude/projects/<folder>/<session>.jsonl gets its own note, summarized
start to finish: the chat is cut into chronological chunks, each chunk is summarized, and
the chunk summaries are merged into an overview. Each project gets an index note that
lists its chats, newest activity first:

    projects/<YYYY>/<project>.md                     index
    projects/<YYYY>/<project>/<start-date>_<id8>.md  one per chat

Projects whose transcripts Claude Code already deleted (30-day cleanup) are summarized
from the prompts kept in ~/.claude/history.jsonl.

Notes are never deleted, so a chat's note outlives its transcript. Every LLM answer is
cached by prompt hash: re-runs only pay for chunks that changed, and a run stopped by a
rate limit resumes where it left off.

After the chats, the "who I am" note (identity/…/identity_mission.md) is refreshed: its
MAINTAINED_SECTIONS are rewritten where newer evidence (chat notes, journal, Claude Code's
memory notes, scheduled-job activity) shows a change. The owner's own words win, and the
rest of the note, including "## Pinned", is never edited.

Run:      python3 ~/.claude/scripts/session-ingester.py
Dry run:  python3 ~/.claude/scripts/session-ingester.py --dry-run   (parse and count; no LLM, no writes)
Schedule: launchd com.jayzhuang.sessioningester fires at 00:00, 06:00, 12:00 and 18:00 (or on wake
          if one was missed) with --scheduled; a run happens every 3 days, or sooner while a
          backlog left by Groq's daily token cap is draining.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import plistlib
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv
from openai import OpenAI, RateLimitError

# Groq free tier (Kimi and DeepSeek have no balance). Key lives in the bot's .env.
BOT_ENV = Path.home() / "Desktop/Personal Agent projects/Hermes Agent_Persoanl RAG/gbrain-x-bot/.env"
load_dotenv(BOT_ENV)

LLM_API_KEY = os.getenv("GROQ_API_KEY", "")
LLM_BASE_URL = "https://api.groq.com/openai/v1"
MODEL = os.getenv("GROQ_CHAT_MODEL", "qwen/qwen3.8-27b")

PROJECTS_DIR = Path.home() / ".claude" / "projects"
HISTORY_FILE = Path.home() / ".claude" / "history.jsonl"
VAULT = Path.home() / ".gbrain_vault" / "markdown"
STATE_FILE = Path.home() / ".claude" / "scripts" / "session-ingestion-state.json"
LOCK_FILE = STATE_FILE.with_suffix(".lock")
STATE_VERSION = 2
RUN_EVERY_HOURS = 24
IDENTITY_EVERY_HOURS = 72

# One request must stay under Groq's free-tier 8K tokens/minute, prompt and answer together.
CHUNK_CHARS = 6_000
USER_MAX_CHARS = 1_500
ASSISTANT_MAX_CHARS = 1_200
ASSISTANT_MIN_CHARS = 40  # drops "Let me check." filler between tool calls
PASTE_MAX_CHARS = 300
MIN_CHAT_CHARS = 200
STATUSES = {"active", "completed", "abandoned"}

# Identity refresh: prompt plus answer must also fit the 8K tokens/minute window.
PINNED = "Pinned"  # the owner's own statements: never auto-edited, override everything else
# The sections the refresh keeps current. The rest of the note is Jay's own framing and stays as written.
MAINTAINED_SECTIONS = ("Where Things Stand", "Active Projects", "Technical Stack", "How Jay Likes to Work", "Domain Interests")
MEMORY_DIR = Path.home() / ".claude" / "auto-memory"  # what Jay told Claude Code, one note per fact
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
JOB_PREFIXES = ("com.jayzhuang.", "com.polymarket.", "ai.hermes.", "ai.openclaw.", "com.n8n.")
IDENTITY_CHATS_CHARS = 3_000
IDENTITY_MEMORY_CHARS = 3_000
IDENTITY_JOURNAL_CHARS = 1_500
JOURNAL_ENTRY_CHARS = 800
MIN_KEPT_RATIO = 0.3  # a rewrite shorter than this share of the old section is treated as a truncated answer

DROP_TAGS = (
    "system-reminder", "ide_selection", "ide_opened_file", "ide_diagnostics", "task-notification",
    "command-message", "local-command-stdout", "local-command-stderr", "local-command-caveat",
    "user-prompt-submit-hook",
)
DROP_BLOCKS = re.compile(r"<(%s)\b[^>]*>.*?</\1>" % "|".join(DROP_TAGS), re.S)
KEEP_INNER = re.compile(r"<(command-name|command-args)>(.*?)</\1>", re.S)
PASTE = re.compile(r"<pasted_content\b[^>]*>(.*?)</pasted_content\b[^>]*>", re.S)  # closing tag repeats the id
IMAGE = re.compile(r"\[Image[^\]]*\]")
THINK = re.compile(r"<think>.*?</think>", re.S)
SKIP_PREFIXES = (
    "[Request interrupted", "Caveat: The messages below", "This session is being continued",
    "[Usage limit reached", "[Earlier usage-limit",
)
# Transcript entries that are not conversation: tool output, skill bodies, compaction recaps, subagents.
SKIP_FLAGS = ("isMeta", "isCompactSummary", "isSidechain", "isApiErrorMessage", "isVisibleInTranscriptOnly", "toolUseResult")

SECRET_PATTERNS = [re.compile(p) for p in (
    r"AIza[0-9A-Za-z_\-]{30,}",                                             # Google
    r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{20,}",                                   # OpenAI, Anthropic, Stripe
    r"\bgsk_[A-Za-z0-9]{20,}",                                              # Groq
    r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}",         # GitHub
    r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",                                     # Slack
    r"\bAKIA[0-9A-Z]{16}\b",                                                # AWS
    r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b",                                     # Telegram bot
    r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",  # JWT (Supabase)
    r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}",
    r"\b[A-Fa-f0-9]{32,}\b",                                                # long hex keys
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b",                # email addresses
)]
ASSIGNED_SECRET = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Z0-9_]*\s*[:=]\s*)['\"]?[^\s'\"]{8,}"
)

CHUNK_PROMPT = """You keep a work log. Below is one part of a Claude Code chat from the project folder "{project}", in time order. "User:" lines are the user's messages; "Claude:" lines are the assistant's replies.

Write 3-8 bullet points on what happened in this part: what was worked on or asked for, what was built or changed, decisions made and why, results, and anything left open. Use the real names, numbers, tools, files and places from the text. Terse log style in the past tense, starting with a verb, no subject ("Built...", "Decided..."). Each bullet starts with "- ". Output only the bullets.

{part}"""

CONDENSE_PROMPT = """Below are consecutive entries from the work log of one Claude Code chat in the project folder "{project}", oldest first. Merge them into 5-10 bullet points. Keep concrete facts (names, numbers, decisions, outcomes) and drop repetition. Keep time order and the terse past-tense log style. Each bullet starts with "- ". Output only the bullets.

{entries}"""

OVERVIEW_PROMPT = """Below is the complete work log of one Claude Code chat in the project folder "{project}", oldest first. When entries conflict, the later one is current.

Return one JSON object with exactly these fields:
{{
  "title": "what the chat is about, 3-7 words, Title Case",
  "overview": "2-3 sentences: what was being done in this chat and why",
  "current_state": "2-3 sentences: where things stand at the END of the log: the latest direction, what is done, what comes next",
  "key_decisions": ["a concrete decision and its reason"],
  "open_items": ["an unfinished task or open question"],
  "topics": ["short lowercase tag"],
  "status": "active, completed or abandoned"
}}
At most 8 key_decisions, 6 open_items and 6 topics. Use real names and numbers from the log. Terse log style, no subject. Output only the JSON object.

{log}"""

IDENTITY_PROMPT = """You maintain the "who I am" note of the owner of a personal knowledge base. Below are the sections of the note you maintain and the owner's pinned statements, then evidence: what the owner told their assistant (newest first), journal entries in the owner's words, summaries of Claude Code chats (newest first), and when each scheduled job last wrote its log.

Rules:
- Change a section only where the evidence shows something new or different: shifted priorities, new, paused or finished projects, new tools, new working rules, changed statuses or dates. Leave everything else exactly as written.
- The owner's own words win: pinned statements first, then what they told the assistant and the journal. Chat summaries are machine-written: use them for activity, status and dates, never to overrule the owner's statements.
- When sources disagree, the newer one wins. Dates matter.
- Keep each section's structure, voice and formatting (tables stay tables). Write the full body of any section you change.

Return one JSON object:
{{"changes": [{{"section": "exact existing heading", "heading": "heading to use (may be the same, e.g. with a new month)", "body": "full new markdown body of the section"}}], "summary": "one sentence: the owner's positioning and what they are focused on now, describing each project exactly as the sections do"}}
If nothing needs to change, return {{"changes": [], "summary": ""}}. Output only the JSON object.

=== SECTIONS YOU MAINTAIN ===
{sections}

=== PINNED (owner's statements, read-only) ===
{pinned}

=== WHAT THE OWNER TOLD THEIR ASSISTANT (newest first) ===
{memory}

=== JOURNAL (owner's own words, newest last) ===
{journal}

=== CLAUDE CODE CHATS (newest first) ===
{chats}

=== SCHEDULED JOBS ===
{jobs}"""


@dataclass(frozen=True)
class Turn:
    when: datetime
    speaker: str  # "User" | "Claude"
    text: str

    def render(self) -> str:
        return f"[{self.when:%Y-%m-%d %H:%M}] {self.speaker}: {self.text}"


@dataclass(frozen=True)
class Chat:
    key: str            # state key: transcript path, or "history:<project path>"
    chat_id: str        # first 8 chars of the session id, or "history"
    source_path: str
    stamp: list[float]  # [mtime, size]; a change means re-summarize
    load: Callable[[], tuple[list[Turn], str]]  # → (turns, project folder path)


@dataclass(frozen=True)
class Entry:
    start: datetime
    end: datetime
    bullets: str

    def render(self) -> str:
        return f"### {span(self.start, self.end)}\n{self.bullets}"


# ── Parsing ──────────────────────────────────────────────────────────────────

def redact(text: str) -> str:
    """Keys and email addresses pasted into chats must not reach Groq or the vault."""
    text = ASSIGNED_SECRET.sub(r"\1[redacted]", text)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text


def clean_user_text(text: str) -> str:
    text = redact(text)  # before any truncation, so no key is cut short enough to slip past a pattern
    text = DROP_BLOCKS.sub("", text)
    text = KEEP_INNER.sub(r"\2 ", text)
    text = PASTE.sub(lambda m: f"[pasted: {m.group(1).strip()[:PASTE_MAX_CHARS]}…]", text)
    text = IMAGE.sub("[image]", text).strip()
    return "" if text.startswith(SKIP_PREFIXES) else text[:USER_MAX_CHARS]


def clean_assistant_text(text: str) -> str:
    text = text.strip()
    return redact(text)[:ASSISTANT_MAX_CHARS] if len(text) >= ASSISTANT_MIN_CHARS else ""


def _texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return []


def _local_time(stamp: object) -> datetime | None:
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp).astimezone()
        except ValueError:
            return None
    if isinstance(stamp, (int, float)):  # history.jsonl stores epoch milliseconds
        return datetime.fromtimestamp(stamp / 1000).astimezone()
    return None


def encode_path(path: str) -> str:
    """Claude Code's folder name for a project path."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def load_transcript(path: Path) -> tuple[list[Turn], str]:
    """The user's messages and Claude's prose replies, in time order."""
    turns: list[Turn] = []
    seen: set[tuple[str, str]] = set()
    project_path = ""
    with path.open(encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            cwd = obj.get("cwd") or ""
            if not project_path and cwd and encode_path(cwd) == path.parent.name:
                project_path = cwd
            kind = obj.get("type")
            when = _local_time(obj.get("timestamp"))
            if kind not in ("user", "assistant") or when is None or any(obj.get(f) for f in SKIP_FLAGS):
                continue
            message = obj.get("message") or {}
            for raw in _texts(message.get("content")):
                text = clean_user_text(raw) if kind == "user" else clean_assistant_text(raw)
                # Claude Code writes one line per content block, so a reply can appear more than once.
                key = (message.get("id") or obj.get("uuid") or "", text)
                if text and key not in seen:
                    seen.add(key)
                    turns.append(Turn(when, "User" if kind == "user" else "Claude", text))
    turns.sort(key=lambda t: t.when)
    return turns, project_path or path.parent.name


def load_history() -> dict[str, list[Turn]]:
    """Prompts per project folder from ~/.claude/history.jsonl: prompts only, no replies."""
    by_project: dict[str, list[Turn]] = defaultdict(list)
    with HISTORY_FILE.open(encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            when = _local_time(obj.get("timestamp"))
            text = clean_user_text(str(obj.get("display") or ""))
            project = str(obj.get("project") or "").strip()  # "Rental Market Scraping " and without the space are one project
            if when and text and project:
                by_project[project].append(Turn(when, "User", text))
    for turns in by_project.values():
        turns.sort(key=lambda t: t.when)
    return by_project


def find_chats() -> list[Chat]:
    chats: list[Chat] = []
    # Top level only: subagent transcripts are part of their parent chat, which already holds their results.
    for path in sorted(PROJECTS_DIR.glob("*/*.jsonl")):
        st = path.stat()
        chats.append(Chat(str(path), path.stem[:8], str(path), [st.st_mtime, st.st_size],
                          lambda p=path: load_transcript(p)))
    if HISTORY_FILE.exists():
        covered = {p.parent.name for p in PROJECTS_DIR.glob("*/*.jsonl")}
        st = HISTORY_FILE.stat()
        for project, turns in load_history().items():
            if encode_path(project) in covered:
                continue  # its transcripts are richer than the prompt log
            chats.append(Chat(f"history:{project}", "history", str(HISTORY_FILE), [st.st_mtime, st.st_size],
                              lambda t=turns, p=project: (t, p)))
    return chats


def chunk(turns: list[Turn]) -> list[list[Turn]]:
    """Boundaries are fixed from the start, so new messages only change the last chunk."""
    chunks: list[list[Turn]] = []
    current: list[Turn] = []
    size = 0
    for turn in turns:
        n = len(turn.render()) + 1
        if current and size + n > CHUNK_CHARS:
            chunks.append(current)
            current, size = [], 0
        current.append(turn)
        size += n
    if current:
        chunks.append(current)
    return chunks


# ── Summarizing ──────────────────────────────────────────────────────────────

def _bullets(text: str) -> str:
    lines = [l.strip() for l in text.splitlines() if l.strip().startswith(("-", "*", "•"))]
    if not lines:
        raise ValueError(f"no bullet points in answer: {text[:80]!r}")
    return "\n".join("- " + l.lstrip("-*• ").strip() for l in lines)


def _json_object(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError(f"no JSON object in answer: {text[:80]!r}")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("answer is not a JSON object")
    return data


def _overview(text: str) -> dict:
    data = _json_object(text)
    if not data.get("title"):
        raise ValueError("overview has no title")
    return data


def _identity_answer(text: str) -> dict:
    data = _json_object(text)
    if not isinstance(data.get("changes"), list):
        raise ValueError("identity answer has no changes list")
    return data


class Summarizer:
    """Groq chat calls, cached by prompt hash."""

    def __init__(self, cache: dict[str, str], persist: Callable[[], None]) -> None:
        # The SDK waits out short rate-limit windows (retry-after ≤ 60s); a daily cap still raises.
        self.client = OpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, max_retries=1)
        self.cache = cache
        self.persist = persist
        self.calls = 0

    def ask(self, prompt: str, max_tokens: int, parse: Callable[[str], object]) -> object:
        key = hashlib.sha1(f"{MODEL}\n{prompt}".encode()).hexdigest()
        if key not in self.cache:
            sys.path.insert(0,str(Path.home() / 'Desktop/Personal Agent projects/Hermes Agent_Persoanl RAG/gbrain-tools'))
            from groq_budget import slot
            with slot():
                resp = self.client.chat.completions.create(
                model=MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=min(max_tokens, 400),
                temperature=0.2,
            )
            text = THINK.sub("", resp.choices[0].message.content or "").strip()
            parse(text)  # raises on a malformed answer, so it is never cached
            self.cache[key] = text
            self.calls += 1
            self.persist()
        return parse(self.cache[key])


def condense(llm: Summarizer, project: str, entries: list[Entry]) -> list[Entry]:
    """Merge consecutive log entries in groups that each fit one request."""
    groups: list[list[Entry]] = [[]]
    for entry in entries:
        if groups[-1] and sum(len(e.render()) for e in groups[-1]) + len(entry.render()) > CHUNK_CHARS:
            groups.append([])
        groups[-1].append(entry)
    merged = []
    for group in groups:
        text = "\n\n".join(e.render() for e in group)[:CHUNK_CHARS]
        bullets = llm.ask(CONDENSE_PROMPT.format(project=project, entries=text), 600, _bullets)
        merged.append(Entry(group[0].start, group[-1].end, bullets))
    return merged


def summarize(llm: Summarizer, project: str, turns: list[Turn]) -> tuple[dict, list[Entry]]:
    """→ (overview fields, full timeline)."""
    timeline = []
    for part in chunk(turns):
        body = "\n".join(t.render() for t in part)
        bullets = llm.ask(CHUNK_PROMPT.format(project=project, part=body), 500, _bullets)
        timeline.append(Entry(part[0].when, part[-1].when, bullets))
    log = timeline
    while len(log) > 1 and sum(len(e.render()) + 2 for e in log) > CHUNK_CHARS:
        log = condense(llm, project, log)
    text = "\n\n".join(e.render() for e in log)[:CHUNK_CHARS]
    overview = llm.ask(OVERVIEW_PROMPT.format(project=project, log=text), 900, _overview)
    return overview, timeline


# ── Writing notes ────────────────────────────────────────────────────────────

def span(a: datetime, b: datetime) -> str:
    first = f"{a:%b} {a.day}, {a.year}"
    return first if a.date() == b.date() else f"{first} – {b:%b} {b.day}, {b.year}"


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "unnamed"


def _q(value: object) -> str:
    """One-line double-quoted YAML scalar."""
    return json.dumps(" ".join(str(value).replace('"', "'").split()), ensure_ascii=False)


def index_path(project: str, first: datetime) -> Path:
    """Reuses the year of an existing index, so a project never splits across years."""
    slug = slugify(project)
    existing = sorted(VAULT.glob(f"projects/*/{slug}.md"))
    return existing[0] if existing else VAULT / "projects" / str(first.year) / f"{slug}.md"


def write_chat_note(chat: Chat, project_path: str, turns: list[Turn], overview: dict, timeline: list[Entry]) -> Path:
    project = Path(project_path).name
    index = index_path(project, turns[0].when)
    note = index.parent / index.stem / f"{turns[0].when:%Y-%m-%d}_{chat.chat_id}.md"
    status = str(overview.get("status", "")).lower()
    topics = [slugify(str(t)) for t in overview.get("topics") or []][:6] or ["uncategorized"]
    lines = [
        "---",
        f"id: {_q(f'chat_{index.stem}_{chat.chat_id}')}",
        "type: project",
        "source: claude_code",
        "project_scope: " + ("30plus1" if "30plus1" in project_path else "personal"),
        "category: projects",
        f"date: {_q(f'{turns[-1].when:%Y-%m-%d}')}",
        f"started: {_q(f'{turns[0].when:%Y-%m-%d}')}",
        f"title: {_q(overview['title'])}",
        f"project: {_q(project)}",
        f"source_path: {_q(chat.source_path)}",
        *(["coverage: prompts_only"] if chat.chat_id == "history" else []),
        f"status: {status if status in STATUSES else 'active'}",
        "topics:",
        *[f"  - {t}" for t in topics],
        f"summary: {_q(overview.get('overview', ''))}",
        f"current_state: {_q(overview.get('current_state', ''))}",
        "related_to:",
        f'  - "[[{index.relative_to(VAULT).with_suffix("")}]]"',
        'generated_by: "[[projects/hermes]]"',
        "---",
        "",
        f"# {overview['title']}",
        "",
        str(overview.get("overview", "")),
        "",
        "## Where It Stands",
        str(overview.get("current_state", "")),
        "",
    ]
    for heading, key in (("Key Decisions", "key_decisions"), ("Open Items", "open_items")):
        items = [str(i) for i in overview.get(key) or []]
        if items:
            lines += [f"## {heading}", *[f"- {i}" for i in items], ""]
    lines.append("## Timeline")
    for entry in timeline:
        lines += [entry.render(), ""]
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("\n".join(lines))
    return note


def read_frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    meta: dict[str, str] = {}
    if not text.startswith("---"):
        return meta
    for line in text[3:text.find("\n---", 3)].splitlines():
        key, sep, value = line.partition(":")
        if not sep or line.startswith(" "):
            continue
        value = value.strip()
        try:
            meta[key.strip()] = json.loads(value) if value.startswith('"') else value
        except json.JSONDecodeError:
            meta[key.strip()] = value.strip('"')
    return meta


def write_index(index: Path) -> None:
    """A project's index is its chat notes, newest activity first."""
    chats = sorted(((read_frontmatter(p), p) for p in (index.parent / index.stem).glob("*.md")),
                   key=lambda c: c[0].get("date", ""), reverse=True)
    if not chats:
        return
    newest = chats[0][0]
    project = newest.get("project", index.stem)
    folder = index.relative_to(VAULT).with_suffix("")
    lines = [
        "---",
        f"id: {_q('proj_' + index.stem)}",
        "type: project",
        "source: claude_code",
        "project_scope: " + ("30plus1" if "30plus1" in project else "personal"),
        "category: projects",
        f"date: {_q(newest.get('date', ''))}",
        f"title: {_q(project)}",
        f"status: {newest.get('status', 'active')}",
        f"summary: {_q(newest.get('current_state', ''))}",
        'generated_by: "[[projects/hermes]]"',
        "---",
        "",
        f"# {project}",
        "",
        newest.get("current_state", ""),
        "",
        "## Chats",
        "",
    ]
    for meta, path in chats:
        lines += [
            f"### [[{folder}/{path.stem}|{meta.get('title', path.stem)}]]",
            f"{meta.get('started', '')} → {meta.get('date', '')}",
            "",
            meta.get("current_state", ""),
            "",
        ]
    index.write_text("\n".join(lines))


# ── Identity refresh ─────────────────────────────────────────────────────────

SECTION_TAIL = re.compile(r"(\s*\n---\s*)?\s*$")  # the '---' rule and blank lines that close a section


def split_frontmatter(text: str) -> tuple[str, str]:
    end = text.find("\n---", 3) if text.startswith("---") else -1
    return (text[:end + 4], text[end + 4:]) if end != -1 else ("", text)


def split_sections(body: str) -> tuple[str, list[list[str]]]:
    """→ (text before the first '## ' heading, [[heading, rest of section], ...]); joins back exactly."""
    parts = re.split(r"(?m)^## ", body)
    sections = []
    for part in parts[1:]:
        heading, _, rest = part.partition("\n")
        sections.append([heading.strip(), rest])
    return parts[0], sections


def fit(lines: list[str], limit: int) -> list[str]:
    kept, size = [], 0
    for line in lines:
        if size + len(line) > limit:
            break
        kept.append(line)
        size += len(line) + 1
    return kept


def recent_chats() -> list[str]:
    chats = [read_frontmatter(p) for p in VAULT.glob("projects/*/*/*.md")]
    chats = [m for m in chats if m.get("source") in ("claude_code", "codex", "antigravity", "gemini") and m.get("current_state")]
    chats.sort(key=lambda m: m.get("date", ""), reverse=True)
    return [f"- {m.get('date')} · {m.get('project')} · {m.get('title')}: {m.get('current_state')}" for m in chats]


def recent_journal(since: str) -> list[str]:
    """Journal entries dated on or after `since`, oldest first."""
    entries = []
    for path in sorted(VAULT.glob("journal/*/*/*.md")):
        meta = read_frontmatter(path)
        if str(meta.get("date", "")) >= since:
            _, body = split_frontmatter(path.read_text(encoding="utf-8", errors="ignore"))
            entries.append(f"- {meta.get('date')}: {' '.join(redact(body).split())[:JOURNAL_ENTRY_CHARS]}")
    return entries


def _hours_since(iso: str) -> float:
    return (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 3600


def recent_memory() -> list[str]:
    """One line per Claude Code memory note (what Jay told Claude), newest first."""
    notes = sorted((p for p in MEMORY_DIR.glob("*.md") if p.name != "MEMORY.md"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    lines = []
    for path in notes:
        found = re.search(r"^description:\s*(.+)$", path.read_text(encoding="utf-8", errors="ignore"), re.M)
        if found:
            when = datetime.fromtimestamp(path.stat().st_mtime)
            lines.append(f"- {when:%Y-%m-%d}: {redact(found.group(1).strip().strip(chr(34)))}")
    return lines


def job_activity() -> list[str]:
    """When each of Jay's scheduled jobs last wrote its log: evidence that a project is still running."""
    lines = []
    for path in sorted(LAUNCH_AGENTS.glob("*.plist")):
        try:
            job = plistlib.loads(path.read_bytes())
        except Exception as e:  # one unreadable plist must not stop the refresh
            print(f"Identity: skipped unreadable job {path.name}: {e}", file=sys.stderr)
            continue
        label = str(job.get("Label", ""))
        if not label.startswith(JOB_PREFIXES):
            continue
        logs = [Path(job[k]) for k in ("StandardOutPath", "StandardErrorPath") if job.get(k)]
        times = [p.stat().st_mtime for p in logs if p.exists()]
        lines.append(f"- {label}: last log write {f'{datetime.fromtimestamp(max(times)):%Y-%m-%d}' if times else 'never'}")
    return lines


def _memory_changed_since(iso: str | None) -> bool:
    if not iso:
        return True
    cutoff = datetime.fromisoformat(iso).timestamp()
    return any(p.stat().st_mtime > cutoff for p in MEMORY_DIR.glob("*.md"))


def _maintained(heading: str) -> bool:
    return heading.startswith(MAINTAINED_SECTIONS)


def refresh_identity(llm: Summarizer, state: dict, wrote_chats: bool, run_stopped: bool) -> bool:
    """Rewrite the maintained sections of identity_mission.md where newer evidence shows a change.
    → True if the refresh ran."""
    note = next(VAULT.glob("identity/*/*/identity_mission.md"), None)
    if note is None:
        print("Identity: no identity_mission.md in the vault; skipped")
        return False
    last = state.get("identity_refreshed")
    since = last[:10] if last else f"{datetime.fromtimestamp(note.stat().st_mtime):%Y-%m-%d}"
    journal = recent_journal(since)
    overdue = not last or _hours_since(last) >= IDENTITY_EVERY_HOURS
    shared_changed = any(datetime.fromtimestamp(p.stat().st_mtime).isoformat() > (last or "") for p in VAULT.glob("projects/*/*/*.md") if read_frontmatter(p).get("source") in ("codex", "antigravity", "gemini"))
    new_evidence = wrote_chats or bool(journal) or _memory_changed_since(last) or shared_changed
    # While a backlog drains, runs come every 6h; the identity note still refreshes at most every 3 days.
    if not new_evidence or not overdue:
        return False

    text = note.read_text(encoding="utf-8")
    frontmatter, body = split_frontmatter(text)
    preamble, sections = split_sections(body)
    tails = [rest[SECTION_TAIL.search(rest).start():] for _, rest in sections]
    cores = [rest[:len(rest) - len(t)].strip() for (_, rest), t in zip(sections, tails)]
    maintained = [i for i, (h, _) in enumerate(sections) if _maintained(h)]
    prompt = IDENTITY_PROMPT.format(
        sections="\n\n".join(f"## {sections[i][0]}\n{cores[i]}" for i in maintained),
        pinned="\n".join(cores[i] for i, (h, _) in enumerate(sections) if h.startswith(PINNED)) or "(none)",
        memory="\n".join(fit(recent_memory(), IDENTITY_MEMORY_CHARS)) or "(none)",
        journal="\n".join(reversed(fit(journal[::-1], IDENTITY_JOURNAL_CHARS))) or "(none)",
        chats="\n".join(fit(recent_chats(), IDENTITY_CHATS_CHARS)) or "(none)",
        jobs="\n".join(job_activity()) or "(none)",
    )
    answer = llm.ask(prompt, 2500, _identity_answer)

    position = {sections[i][0].lower(): i for i in maintained}
    changed = []
    for change in answer["changes"]:
        if not isinstance(change, dict):
            continue
        i = position.get(str(change.get("section", "")).lstrip("# ").strip().lower())
        new_body = str(change.get("body") or "").strip()
        if i is None or not new_body:
            continue
        if len(new_body) < MIN_KEPT_RATIO * len(cores[i]):
            print(f"Identity: ignored a rewrite of '{sections[i][0]}' that dropped most of it", file=sys.stderr)
            continue
        heading = str(change.get("heading") or sections[i][0]).lstrip("# ").strip()
        if not _maintained(heading):
            heading = sections[i][0]  # a renamed heading must stay recognisable to the next run
        sections[i] = [heading, f"\n{new_body}{tails[i]}"]
        changed.append(heading)

    if changed:
        state["identity_previous"] = text  # one step of undo
        now = datetime.now()
        stamp = f"**Last updated:** {now:%B} {now.day}, {now.year} (refreshed from GBrain)  "
        preamble = re.sub(r"\*\*Last updated:\*\*[^\n]*", lambda _: stamp, preamble)
        if answer.get("summary"):
            frontmatter = re.sub(r"(?m)^summary: .*$", lambda _: f"summary: {_q(answer['summary'])}", frontmatter)
        note.write_text(frontmatter + preamble + "".join(f"## {h}\n{rest}" for h, rest in sections))
    state["identity_refreshed"] = datetime.now().isoformat(timespec="seconds")
    print(f"Identity: {'updated ' + '; '.join(changed) if changed else 'no changes needed'}")
    return True


def identity_step(llm: Summarizer, state: dict, wrote_chats: bool, run_stopped: bool) -> tuple[bool, bool]:
    """→ (refreshed, rate_limited). Errors never undo the chat notes; the note waits for the next run."""
    try:
        return refresh_identity(llm, state, wrote_chats, run_stopped), False
    except RateLimitError as e:
        print(f"Identity: stopped at Groq's rate limit ({e}); retried next run", file=sys.stderr)
        return False, True
    except Exception as e:  # a malformed answer is not cached, so the next run asks again
        print(f"Identity: failed: {type(e).__name__}: {e}", file=sys.stderr)
        return False, False


# ── Run ──────────────────────────────────────────────────────────────────────

def is_due(state: dict) -> bool:
    last = state.get("last_complete_run")
    return bool(state.get("backlog")) or not last or _hours_since(last) >= RUN_EVERY_HOURS


def load_state() -> dict:
    """{"version", "chats": {key: [mtime, size]}, "llm": {prompt hash: answer}}"""
    try:
        state = json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        state = {}
    except json.JSONDecodeError as e:
        print(f"State file unreadable ({e}); starting over", file=sys.stderr)
        state = {}
    if state.get("version") != STATE_VERSION:
        state = {"version": STATE_VERSION, "chats": {}, "llm": {}}  # v1 kept one note per folder; rebuild all
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)  # atomic, so a killed run never leaves a half-written cache


def dry_run() -> None:
    total_chunks = 0
    for chat in find_chats():
        turns, project_path = chat.load()
        n = len(chunk(turns)) if sum(len(t.text) for t in turns) >= MIN_CHAT_CHARS else 0
        total_chunks += n
        print(f"{Path(project_path).name[:30]:30} {chat.chat_id:8} {len(turns):5} messages {n:4} chunks")
    print(f"Total: {total_chunks} chunks (≈ LLM calls before condensing and overviews)")


def run(scheduled: bool) -> None:
    if not LLM_API_KEY:
        sys.exit("GROQ_API_KEY not set — check personal-rag/.env")
    state = load_state()
    if scheduled and not is_due(state):
        return
    print(f"── Run {datetime.now():%Y-%m-%d %H:%M}", flush=True)
    llm = Summarizer(state["llm"], lambda: save_state(state))
    refreshed = False
    if state.get("backlog"):
        # The chats below spend the daily cap, so an overdue identity refresh goes first.
        refreshed, _ = identity_step(llm, state, wrote_chats=True, run_stopped=True)

    pending: list[tuple[int, Chat, list[Turn], str]] = []
    unchanged = 0
    for chat in find_chats():
        if state["chats"].get(chat.key) == chat.stamp:
            unchanged += 1
            continue
        turns, project_path = chat.load()
        if sum(len(t.text) for t in turns) < MIN_CHAT_CHARS:
            state["chats"][chat.key] = chat.stamp
            continue
        pending.append((len(chunk(turns)), chat, turns, project_path))
    # Smallest first: every project gets its note before the biggest chats use up Groq's daily cap.
    pending.sort(key=lambda p: p[0])

    touched: set[Path] = set()
    written = failed = 0
    stopped = False
    for n_chunks, chat, turns, project_path in pending:
        name = Path(project_path).name
        print(f"{name} / {chat.chat_id}: {len(turns)} messages, {n_chunks} chunks", flush=True)
        try:
            overview, timeline = summarize(llm, name, turns)
        except RateLimitError as e:
            print(f"  Stopped at Groq's rate limit ({e}). Progress is cached; the next run resumes.", file=sys.stderr)
            stopped = True
            break
        except Exception as e:  # one bad chat must not block the rest; it is retried next run
            print(f"  Failed: {type(e).__name__}: {e}", file=sys.stderr)
            failed += 1
            continue
        note = write_chat_note(chat, project_path, turns, overview, timeline)
        touched.add(note.parent.with_suffix(".md"))
        state["chats"][chat.key] = chat.stamp
        save_state(state)
        written += 1
        print(f"  → {note.relative_to(VAULT)}", flush=True)
    for index in touched:
        write_index(index)

    if not refreshed:
        _, rate_limited = identity_step(llm, state, wrote_chats=bool(touched), run_stopped=stopped)
        stopped = stopped or rate_limited

    state["backlog"] = stopped
    if not stopped:
        state["last_complete_run"] = datetime.now().isoformat(timespec="seconds")
    save_state(state)
    left = len(pending) - written - failed
    print(f"Done: {written} chats written, {failed} failed, {left} left for the next run, "
          f"{unchanged} unchanged, {llm.calls} LLM calls")


def main() -> None:
    if "--dry-run" in sys.argv:
        dry_run()
        return
    with LOCK_FILE.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another run is in progress; exiting.")
            return
        run(scheduled="--scheduled" in sys.argv)


if __name__ == "__main__":
    main()
