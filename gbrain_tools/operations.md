# GBrain Operations

The vault is ~/.gbrain_vault/markdown. Local writes are available to Codex, Claude Code, Gemini CLI and Antigravity through the same Python CLI. Filesystem MCP exposes the vault to those clients after their configuration is loaded. Existing sessions may need reconnecting. All direct writes must include the taxonomy metadata and an ingestion log entry.

Run from this workspace with /opt/anaconda3/bin/python3.

- gbrain-tools/memory.py search --scope 30plus1 --query 'voice pace'
- gbrain-tools/memory.py search --scope personal --query 'career'
- gbrain-tools/memory.py capture --scope 30plus1 --source codex --title 'Approved production decision' --file /path/to/public-handoff.md

Use sources codex, claude_code, antigravity, gemini or manual. Select a project slug or personal. The shared CLI writes only projects and sources/x with atomic replacement and a write lock. Identity fundamentals remain owned by the existing maintained-identity process. Never store tool outputs, credentials or reasoning. The CLI applies basic secret redaction, which does not replace reviewing an explicit handoff.

Daily capture imports readable Codex user/final/commentary messages, Gemini CLI user/model messages and Antigravity Markdown artifacts. It excludes model reasoning and tool calls. Codex coverage is limited to the local session logs that exist. Antigravity binary trajectories are not a supported conversation export. Its Markdown artifacts are tagged walkthrough_export_only. Each agent should explicitly capture its final decisions and handoff using the CLI. All sources now use Groq summaries of bounded public excerpts. No complete-history coverage is implied. The summary client and historical Claude client share a quota cooldown. Failed summaries are retried on later runs without marking them complete. Capture state and runtime logs are in ~/.local/state/gbrain. The existing Claude importer handles historical summaries every 24 hours, with up to 72 hours between identity updates when evidence is available. Its credential path was repaired and Groq passed a live request.

Private scope is the default for automatic captures whose project cannot be established from the session working directory. Scope is never guessed from a mention in text. Explicitly scoped project handoffs are the reliable retrieval path. Older notes without scope remain personal until reviewed. The Shorts bookmark reader now requires project_scope=30plus1. General research feeds and public repost discovery in the Shorts system retain their separately configured behavior.

Public X reposts are captured into personal GBrain sources every 24 hours. They remain distinct from authenticated bookmarks. Private bookmarks require official OAuth user consent with bookmark.read, tweet.read, users.read and offline.access. Never paste tokens into chat. The OAuth helper is gbrain-tools/x_oauth.py --client-id PUBLIC_CLIENT_ID. Register http://127.0.0.1:8768/callback in the existing app. Sign in as @jayzhuang1. Confidential apps prompt for a secret locally. The connector validates the user and stores refreshable tokens at mode 600. Daily capture fetches up to 500 bookmarks and reports remaining pagination. No app secrets are committed or sent into chat.

The 72-hour Git pull synchronizes remote commits only. Local files are immediately usable by agents on this Mac. This repair does not auto-commit or push the existing modified vault. Remote and phone access to new local notes requires a separately reviewed Git synchronization decision. No deletion or migration of historical notes was performed.

Validation covers scope isolation, atomic write permissions, source metadata, reasoning exclusion and Groq connectivity. Test the CLI with gbrain-tools/test_memory.py. Configuration does not establish that a fresh model session has loaded an MCP server. The CLI remains the common fallback.

Canonical scripts are versioned in gbrain-x-bot/gbrain_tools in the Personal-Memory repository. The parent gbrain-tools entry is a symlink. launchd templates are copied alongside those scripts. The legacy importer’s 24-hour gate is separate from its 72-hour identity gate. All agent summary sources can inform maintained identity sections. Older identity wording and pinned sections remain under the existing preservation rules.
