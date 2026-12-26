# Shared GBrain Tools

Canonical source for the local GBrain repair. The parent workspace exposes this folder as gbrain-tools. No secrets or runtime state live here.

Capture and summarize public material from Claude Code, Codex and Gemini CLI, plus Antigravity readable artifacts. All use the same summary contract. Credentials are loaded locally from the bot environment. Artifacts are not full transcripts. Explicit scoped handoffs remain supported through memory.py.

Daily jobs run ingestion, the legacy Claude importer and X captures. Vault pulls run every 72 hours. Maintained identity updates run no more often than every 72 hours and can use summaries from all four sources. The legacy importer shares the Groq cooldown with the unified importer. Request sizes stay within the observed output quota.

Run test_memory.py for scope isolation and exclusion of private reasoning. Configure official X bookmarks through x_oauth.py. Tokens are stored only under ~/.config/gbrain with mode 600. No browser cookies or auto-posting are used.

See operations.md for commands, schedules and the remaining coverage limits. Client configs require the filesystem MCP server to allow ~/.gbrain_vault. Active client sessions may require reconnection.
