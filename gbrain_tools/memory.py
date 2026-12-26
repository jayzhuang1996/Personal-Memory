"""Local shared memory. Only explicit public message text enters summaries."""

from __future__ import annotations
import argparse
import fcntl
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import yaml

VAULT = Path.home() / ".gbrain_vault/markdown"
STATE = Path.home() / ".local/state/gbrain"
SCOPE = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")


def redact(text: str) -> str:
    text = re.sub(r"(?is)<(?:analysis|think)>.*?</(?:analysis|think)>", "", text)
    return re.sub(
        r'(?i)(?:Bearer\s+\S+|(?:sk-|ghp_|xoxb-)[A-Za-z0-9_-]{10,}|(?:api[_-]?key|token|password)\s*[:=]\s*["\']?[^\s"\']+)',
        "[redacted]",
        text,
    )


def split(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        a = text.split("---", 2)
        try:
            return yaml.safe_load(a[1]) or {}, a[2]
        except yaml.YAMLError:
            return {}, text
    return {}, text


def write(
    scope: str,
    source: str,
    title: str,
    body: str,
    key: str = "",
    category: str = "projects",
    coverage: str = "explicit_capture",
) -> Path:
    if not SCOPE.fullmatch(scope) or source not in (
        "codex",
        "claude_code",
        "antigravity",
        "gemini",
        "manual",
        "x",
    ):
        raise ValueError("Invalid scope or source")
    if category not in ("projects", "sources/x"):
        raise ValueError("Invalid category")
    now = datetime.now(timezone.utc)
    digest = hashlib.sha256(
        (key or scope + source + title + body).encode()
    ).hexdigest()[:16]
    rel = (
        f"projects/{now:%Y}/{scope}/{source}_{digest}.md"
        if category == "projects"
        else f"sources/x/{now:%Y/%m}/x_{now:%Y_%m_%d}_{digest}.md"
    )
    if category == "sources/x":
        existing = list((VAULT / "sources/x").glob(f"*/*/*_{digest}.md"))
        if existing:
            return existing[0]
    p = VAULT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    meta = dict(
        id=digest,
        type="project" if category == "projects" else "source_post",
        source=source,
        category=category,
        date=f"{now:%Y-%m-%d}",
        project_scope=scope,
        topics=[scope],
        title=title,
        status="inbox",
        summary=title,
        current_state=redact(body)[:1200],
        coverage=coverage,
        generated_by="gbrain-shared",
        related_to=[],
    )
    if category == "sources/x":
        meta["url"] = key
        meta["captured_via"] = (
            "gbrain_bookmark"
            if coverage == "authenticated_bookmark"
            else "gbrain_public_repost"
        )
    content = (
        "---\n"
        + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
        + "---\n\n"
        + redact(body).strip()
        + "\n"
    )
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "write.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = p.read_text() if p.exists() else ""
        if old == content:
            return p
        fd, tmp = tempfile.mkstemp(dir=p.parent)
        with os.fdopen(fd, "w") as out:
            out.write(content)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        log = VAULT / "log/log.md"
        log.parent.mkdir(exist_ok=True)
        with log.open("a") as out:
            out.write(
                f"\n## [{now:%Y-%m-%d %H:%M}] shared_capture | {rel} | scope: {scope}\n"
            )
    return p


def scope_of(meta: dict, path: Path) -> str:
    if meta.get("project_scope"):
        return meta["project_scope"]
    # Only explicit project identity establishes a legacy scope. Topics alone never do.
    project = str(meta.get("project", "")) + " " + str(meta.get("source_path", ""))
    if re.search(r"(?:^|[/\\ ])30plus1(?:$|[/\\ ])", project):
        return "30plus1"
    return "personal"


def search(query: str, scope: str) -> list[dict]:
    if scope != "all" and not SCOPE.fullmatch(scope):
        raise ValueError("Invalid scope")
    terms = re.findall(r"\w+", query.lower())
    found = []
    for p in VAULT.rglob("*.md"):
        if "log" in p.relative_to(VAULT).parts:
            continue
        text = p.read_text(errors="replace")
        meta, body = split(text)
        actual = scope_of(meta, p)
        if scope != "all" and actual != scope:
            continue
        score = sum(text.lower().count(t) for t in terms)
        if score:
            found.append(
                dict(
                    path=str(p.relative_to(VAULT)),
                    scope=actual,
                    title=meta.get("title", p.stem),
                    score=score,
                )
            )
    return sorted(found, key=lambda x: -x["score"])[:12]


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["search", "capture"])
    p.add_argument("--scope", required=True)
    p.add_argument("--source", default="manual")
    p.add_argument("--title", default="Agent handoff")
    p.add_argument("--file", type=Path)
    p.add_argument("--query", default="")
    a = p.parse_args()
    if a.action == "search":
        print(json.dumps(search(a.query, a.scope), indent=2))
    else:
        if not a.file:
            p.error("--file is required")
        print(write(a.scope, a.source, a.title, a.file.read_text()))
