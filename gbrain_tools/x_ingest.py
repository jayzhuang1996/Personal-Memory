"""Public repost capture and official OAuth bookmark capture. No browser cookies."""

import json
import sys
from pathlib import Path
from memory import write, STATE

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "30plus1/tools"))


def run() -> None:
    from watch import reposts

    rows = []
    status = {}
    try:
        rows = reposts()
        status["reposts"] = len(rows)
    except (RuntimeError, ValueError, KeyError, OSError) as e:
        status["reposts"] = "failed " + type(e).__name__
    from x_oauth import session

    try:
        s = session()
        me = s.get("https://api.x.com/2/users/me", timeout=20)
        me.raise_for_status()
        owner = me.json()["data"]
        if owner["username"].lower() != "jayzhuang1":
            raise ValueError("Unexpected account")
        cursor = None
        bookmarks = []
        for _ in range(5):
            params = {"max_results": 100, "tweet.fields": "created_at,author_id"}
            if cursor:
                params["pagination_token"] = cursor
            response = s.get(
                f"https://api.x.com/2/users/{owner['id']}/bookmarks",
                params=params,
                timeout=20,
            )
            response.raise_for_status()
            data = response.json()
            bookmarks.extend(
                dict(
                    url="https://x.com/i/status/" + t["id"],
                    title=t["text"],
                    author=t["author_id"],
                    date=t.get("created_at"),
                    bookmark=True,
                )
                for t in data.get("data", [])
            )
            cursor = data.get("meta", {}).get("next_token")
            if not cursor:
                break
        rows.extend(bookmarks)
        status["bookmarks"] = dict(fetched=len(bookmarks), complete=not cursor)
    except Exception as error:
        status["bookmarks"] = (
            "blocked: " + type(error).__name__ + "; authorize or reconnect X"
        )
    for r in rows:
        kind = "bookmark" if r.get("bookmark") else "repost"
        write(
            "personal",
            "x",
            f"Saved X {kind} by {r['author']}",
            f"Original: {r['url']}\nPublished: {r.get('date')}\n\n{r['title']}",
            key=r["url"],
            category="sources/x",
            coverage="public_repost" if kind == "repost" else "authenticated_bookmark",
        )
    STATE.mkdir(exist_ok=True, parents=True)
    (STATE / "x-status.json").write_text(json.dumps(status))
    print(json.dumps(status))


if __name__ == "__main__":
    run()
