"""Vault = a git clone of the gbrain-vault repo. This module owns every write to it.

Two modes, chosen by whether VAULT_DIR is already a git repo:
  - Mac (local test): VAULT_DIR=~/.gbrain_vault, already cloned, pushes via keychain.
  - Render:           VAULT_DIR=/app/vault, cloned at boot with GITHUB_TOKEN.

Rule from TAXONOMY.md: the bot only CREATES files under journal/ and sources/x/.
It never edits and never touches anything else, so `git pull --rebase` on the
Mac and here can never conflict.
"""

import os
import json
import shutil
import logging
import subprocess
import datetime
from pathlib import Path

log = logging.getLogger("vault")

VAULT_DIR = Path(os.getenv("VAULT_DIR", str(Path.home() / ".gbrain_vault")))
VAULT_REPO = os.getenv("VAULT_REPO", "jayzhuang1996/gbrain-vault")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
MARKDOWN = VAULT_DIR / "markdown"
LOG_MD = MARKDOWN / "log" / "log.md"

GIT_AUTHOR = ["-c", "user.name=gbrain-bot", "-c", "user.email=bot@gbrain.local"]
PUSH_ATTEMPTS = 3


class VaultError(Exception):
    pass


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git", *GIT_AUTHOR, "-C", str(VAULT_DIR), *args]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if check and r.returncode != 0:
        raise VaultError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r


def ensure_clone() -> None:
    """Clone the vault if it isn't there yet (Render boot). No-op on the Mac."""
    if (VAULT_DIR / ".git").exists():
        log.info("vault present at %s", VAULT_DIR)
        return
    if not GITHUB_TOKEN:
        raise VaultError("no vault at VAULT_DIR and no GITHUB_TOKEN to clone with")
    url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{VAULT_REPO}.git"
    log.info("cloning %s → %s", VAULT_REPO, VAULT_DIR)
    r = subprocess.run(
        ["git", "clone", "--depth", "1", "--quiet", url, str(VAULT_DIR)],
        capture_output=True, text=True, timeout=300,
    )
    if r.returncode != 0:
        # never echo the URL — it carries the token
        raise VaultError(f"clone failed: {r.stderr.replace(GITHUB_TOKEN, '***')[:300]}")


# ── Frontmatter ──────────────────────────────────────────────────────

def _yaml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        if not v:
            return "[]"
        return "\n" + "\n".join(f"  - {json.dumps(str(x), ensure_ascii=False)}" for x in v)
    return json.dumps(str(v), ensure_ascii=False)


def render_note(frontmatter: dict, body: str) -> str:
    lines = ["---"]
    for k, v in frontmatter.items():
        lines.append(f"{k}: {_yaml_value(v)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body.rstrip() + "\n"


# ── Writes ───────────────────────────────────────────────────────────

def write_note(rel_path: str, frontmatter: dict, body: str) -> Path:
    """Create a new note at markdown/<rel_path>. Refuses to overwrite."""
    if not (rel_path.startswith("journal/") or rel_path.startswith("sources/x/")):
        raise VaultError(f"bot may only create under journal/ or sources/x/, not {rel_path}")
    path = MARKDOWN / rel_path
    if path.exists():
        raise VaultError(f"refusing to overwrite {rel_path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_note(frontmatter, body), encoding="utf-8")
    return path


def save_media(src: Path, rel_path: str) -> Path:
    """Copy a voice/photo original into the vault next to its note (journal/YYYY/MM/media/)."""
    if not rel_path.startswith("journal/"):
        raise VaultError(f"media may only be stored under journal/, not {rel_path}")
    dst = MARKDOWN / rel_path
    if dst.exists():
        raise VaultError(f"refusing to overwrite {rel_path}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return dst


def append_log(rel_path: str, kind: str, topics: list[str]) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    LOG_MD.parent.mkdir(parents=True, exist_ok=True)
    with LOG_MD.open("a", encoding="utf-8") as f:
        f.write(f"## [{ts}] {kind} | {rel_path} | topic: {' '.join(topics)}\n")


def existing_tweet_ids() -> set[str]:
    """Tweet IDs already in sources/x/ — read from each note's url: line."""
    ids: set[str] = set()
    for p in (MARKDOWN / "sources" / "x").rglob("*.md"):
        try:
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines()[:25]:
                if line.startswith("url:") and "/status/" in line:
                    ids.add(line.rsplit("/status/", 1)[1].strip().strip('"').split("?")[0])
                    break
        except OSError:
            continue
    return ids


# ── Commit + push ────────────────────────────────────────────────────

def commit_and_push(paths: list[Path], message: str) -> None:
    """Stage the given files + log.md, commit, push. Rebase-and-retry on rejection."""
    rels = [str(p.relative_to(VAULT_DIR)) for p in paths] + [str(LOG_MD.relative_to(VAULT_DIR))]
    _git("add", "--", *rels)
    r = _git("commit", "--quiet", "-m", message, check=False)
    if r.returncode != 0 and "nothing to commit" not in (r.stdout + r.stderr):
        raise VaultError(f"commit: {r.stderr.strip()[:300]}")

    last = ""
    for attempt in range(1, PUSH_ATTEMPTS + 1):
        r = _git("push", "--quiet", check=False)
        if r.returncode == 0:
            return
        last = r.stderr.strip()[:300]
        log.warning("push attempt %d/%d failed: %s", attempt, PUSH_ATTEMPTS, last)
        # someone (the Mac) pushed first — replay our commit on top and retry
        _git("pull", "--rebase", "--quiet", check=False)
    raise VaultError(f"push failed after {PUSH_ATTEMPTS} attempts: {last}")
