# claude-search

Full-text search across all Claude conversations — both [claude.ai](https://claude.ai) web exports and [Claude Code](https://docs.anthropic.com/en/docs/claude-code) CLI transcripts.

Built on SQLite + FTS5 with porter stemming for fast, typo-tolerant search across thousands of conversations.

## Setup

Requires Python 3.10+ (uses only stdlib — no dependencies).

```bash
# Build the database from your exports
python build_db.py

# Search
python search.py "your query"
```

### Data sources

| Source | Location | Format |
|--------|----------|--------|
| claude.ai | `~/Documents/claude-ai-export/json_v2/*.json` | JSON (from [claude.ai export](https://support.anthropic.com/en/articles/9450526-how-can-i-export-my-claude-ai-data)) |
| CLI | `~/.claude/projects/*/*.jsonl` | JSONL (Claude Code transcripts) |

## Usage

```bash
# Basic search
python search.py "docker colima"

# Exact phrase
python search.py '"exact phrase"'

# OR operator
python search.py "python OR javascript"

# Prefix wildcard
python search.py "debug*"

# Filter by source
python search.py "prompt" --source cli
python search.py "prompt" --source claude.ai

# Filter by role
python search.py "error" --role user
python search.py "error" --role assistant

# Show context snippets
python search.py "safari" --context

# Limit results
python search.py "python" --limit 5

# Recent conversations
python search.py --recent
python search.py --recent 50

# View full conversation (partial ID match)
python search.py --convo abc123

# Database stats
python search.py --stats
```

## Auto-archival hook (Claude Code)

The `ingest_cli_session.py` script can be wired as a Claude Code `SessionEnd` hook to automatically index new transcripts as you finish sessions.

Example `~/.claude/settings.json` hook config:

```json
{
  "hooks": {
    "SessionEnd": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/archive-transcript.sh",
            "timeout": 5000
          }
        ]
      }
    ]
  }
}
```

Where `archive-transcript.sh` reads the session JSON from stdin and calls:

```bash
python ingest_cli_session.py "$TRANSCRIPT_PATH"
```

## Schema

- **conversations** — one row per conversation/session (ID, source, title, model, project, timestamps, source path)
- **messages** — one row per message block (role: user/assistant/thinking/tool_use/tool_result)
- **messages_fts** — FTS5 virtual table with porter stemming, kept in sync via triggers

## Files

| File | Purpose |
|------|---------|
| `build_db.py` | Full rebuild — imports all claude.ai exports + CLI transcripts |
| `search.py` | Search CLI — FTS5 queries, conversation viewer, stats |
| `ingest_cli_session.py` | Incremental ingestion of a single CLI session (for hooks) |
