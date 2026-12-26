"""Incremental bookmark capture, with a one-item probe and bounded pagination."""

from __future__ import annotations
import fcntl
import json
import re
from pathlib import Path
from memory import STATE, VAULT, split, write

LIMIT = 20


def known_ids(vault: Path) -> set[str]:
    found = set()
    for path in (vault / "sources/x").rglob("*.md"):
        meta, _ = split(path.read_text(errors="replace"))
        match = re.search(r"/(?:status|statuses)/(\d+)", str(meta.get("url", "")))
        if match:
            found.add(match[1])
    return found


def sync(
    client,
    uid: str,
    *,
    vault: Path = VAULT,
    state: Path = STATE,
    writer=write,
    limit: int = LIMIT,
) -> dict:
    if not 1 <= limit <= 100:
        raise ValueError("Invalid bookmark read limit")
    state.mkdir(parents=True, exist_ok=True)
    with (state / "bookmarks.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        checkpoint = state / "bookmarks.json"
        previous = json.loads(checkpoint.read_text()) if checkpoint.exists() else {}
        seen = known_ids(vault) | set(previous.get("seen", []))
        cursor = previous.get("resume") if previous.get("user_id") == uid else None
        returned = stored = skipped = requests = 0
        boundary = False

        def persist() -> None:
            # Persist only after the corresponding source note exists.
            temp = checkpoint.with_suffix(".tmp")
            temp.write_text(
                json.dumps(dict(user_id=uid, seen=sorted(seen), resume=cursor))
            )
            temp.chmod(0o600)
            temp.replace(checkpoint)

        while returned < limit:
            size = 1  # X bills returned resources, so stop without paying for a large overlap page.
            params = {"max_results": size, "tweet.fields": "created_at,author_id"}
            if cursor:
                params["pagination_token"] = cursor
            response = client.get(
                f"https://api.x.com/2/users/{uid}/bookmarks", params=params, timeout=20
            )
            response.raise_for_status()
            page = response.json()
            if page.get("errors"):
                raise RuntimeError(
                    "X returned partial bookmark errors; checkpoint retained"
                )
            items = page.get("data", [])
            requests += 1
            returned += len(items)
            # The stopping boundary is a saved bookmark, never a tweet creation date.
            for item in items:
                tid = item["id"]
                if tid in seen:
                    skipped += 1
                    boundary = True
                    continue
                url = "https://x.com/i/status/" + tid
                writer(
                    "personal",
                    "x",
                    f"Saved X bookmark by {item['author_id']}",
                    f"Original: {url}\nPublished: {item.get('created_at')}\n\n{item['text']}",
                    key=url,
                    category="sources/x",
                    coverage="authenticated_bookmark",
                )
                seen.add(tid)
                stored += 1
            cursor = None if boundary else page.get("meta", {}).get("next_token")
            persist()
            if boundary or not cursor or not items:
                break
        return dict(
            returned=returned,
            new=stored,
            already_saved=skipped,
            requests=requests,
            reached_saved_boundary=boundary,
            backlog=bool(cursor),
            daily_read_cap=limit,
        )


if __name__ == "__main__":
    from x_oauth import session

    s = session()
    r = s.get("https://api.x.com/2/users/me", timeout=20)
    r.raise_for_status()
    owner = r.json()["data"]
    if owner["username"].lower() != "jayzhuang1":
        raise SystemExit("Unexpected X account")
    print(json.dumps(sync(s, owner["id"])))
