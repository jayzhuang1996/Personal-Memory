"""Incremental public-text capture. Excludes reasoning, tool calls and tool outputs."""

from __future__ import annotations
import argparse
import json
import re
from pathlib import Path
from memory import STATE, write, redact

ROOT = Path(__file__).resolve().parents[2]


def plain(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            plain(x.get("text", ""))
            for x in value
            if isinstance(x, dict)
            and x.get("type") in ("text", "input_text", "output_text")
        )
    return ""


def turns(path: Path, source: str) -> tuple[str, list[str]]:
    out = []
    cwd = ""
    if source == "claude_code":
        for line in path.read_text().splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            cwd = d.get("cwd") or cwd
            if d.get("type") not in ("user", "assistant") or d.get("isSidechain"):
                continue
            message = d.get("message") or {}
            text = plain(message.get("content"))
            if text:
                out.append(d["type"] + ": " + text[:5000])
    elif source == "codex":
        for line in path.read_text().splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload", {})
            if d.get("type") == "session_meta":
                cwd = p.get("cwd", "")
            if (
                d.get("type") != "response_item"
                or p.get("type") != "message"
                or p.get("role") not in ("user", "assistant")
            ):
                continue
            if p.get("role") == "assistant" and p.get("channel") not in (
                "final",
                "commentary",
            ):
                continue
            text = plain(p.get("content"))
            if text and not text.lstrip().startswith(
                ("<environment_context>", "# AGENTS.md")
            ):
                out.append(p["role"] + ": " + text[:5000])
    elif source == "gemini":
        d = json.loads(path.read_text())
        for m in d.get("messages", []):
            if m.get("type") in ("user", "gemini"):
                text = plain(m.get("content"))
                if text:
                    out.append(m["type"] + ": " + text[:5000])
    else:
        # Antigravity uses binary trajectory storage. Only its readable task exports are supported.
        out = [
            "Artifact export, not a complete conversation:\n" + path.read_text()[:22000]
        ]
    return cwd, out


def run(limit: int) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    statepath = STATE / "capture.json"
    state = json.loads(statepath.read_text()) if statepath.exists() else {}
    jobs = [
        ("claude_code", list((Path.home() / ".claude/projects").glob("*/*.jsonl"))),
        ("codex", list((Path.home() / ".codex/sessions").rglob("*.jsonl"))),
        ("gemini", list((Path.home() / ".gemini/tmp").rglob("session-*.json"))),
        (
            "antigravity",
            list((Path.home() / ".gemini/antigravity/brain").glob("*/*.md")),
        ),
    ]
    count = 0
    failures = []
    for source, paths in jobs:
        per_source = 0
        for p in sorted(paths, key=lambda x: -x.stat().st_mtime):
            if per_source >= limit:
                break
            stamp = str(p.stat().st_mtime_ns)
            key = str(p)
            if state.get(key) == stamp:
                continue
            try:
                cwd, texts = turns(p, source)
            except (OSError, ValueError):
                continue
            if not texts:
                continue
            scope = (
                "30plus1" if re.search(r"[/\\]30plus1(?:[/\\]|$)", cwd) else "personal"
            )
            text = redact("\n\n".join(texts))
            # Capture recent public exchanges; never silently represent this as full history.
            body = "Source path: " + str(p) + "\n\n" + text[-26000:]
            from summarize import summarize

            try:
                summary = summarize(body, source, scope)
            except Exception as error:
                failures.append(dict(source=source, error=type(error).__name__))
                print("Summary failed", source, type(error).__name__, flush=True)
                break
            write(
                scope,
                source,
                "Conversation summary " + p.stem,
                summary,
                key=key,
                coverage="recent_public_exchanges_summary"
                if source != "antigravity"
                else "artifact_summary_only",
            )
            state[key] = stamp
            count += 1
            per_source += 1
    tmp = statepath.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.chmod(0o600)
    tmp.replace(statepath)
    (STATE / "capture-status.json").write_text(
        json.dumps(dict(updated=count, errors=failures))
    )
    print("Updated summaries", count)
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=3)
    a = p.parse_args()
    run(a.limit)
