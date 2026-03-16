#!/usr/bin/env python3
"""Build SQLite + FTS5 search database from Claude conversations.

Sources:
  1. Claude.ai exports:  ~/Documents/claude-ai-export/json_v2/*.json
  2. CLI transcripts:     ~/.claude/projects/*/*.jsonl (+ subagents)

Database:  ~/Documents/claude-search/claude_conversations.db
"""

import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "claude_conversations.db"
CLAUDE_AI_DIR = Path.home() / "Documents" / "claude-ai-export" / "json_v2"
CLI_PROJECTS_DIR = Path.home() / ".claude" / "projects"


def create_schema(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,           -- UUID
            source TEXT NOT NULL,          -- 'claude.ai' or 'cli'
            title TEXT,                    -- conversation name/title
            model TEXT,                    -- model used
            project TEXT,                  -- project name (claude.ai) or project dir (cli)
            created_at TEXT,               -- ISO 8601
            updated_at TEXT,               -- ISO 8601
            source_path TEXT,              -- original file path
            is_subagent INTEGER DEFAULT 0  -- 1 for CLI subagent sessions
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            role TEXT NOT NULL,            -- 'user', 'assistant', 'tool_use', 'tool_result', 'thinking'
            content TEXT,                  -- message text
            created_at TEXT,               -- ISO 8601
            message_index INTEGER,         -- ordering within conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id)
        );

        CREATE INDEX IF NOT EXISTS idx_messages_convo ON messages(conversation_id);
        CREATE INDEX IF NOT EXISTS idx_conversations_source ON conversations(source);
        CREATE INDEX IF NOT EXISTS idx_conversations_created ON conversations(created_at);

        -- FTS5 virtual table for full-text search
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            content,
            conversation_id UNINDEXED,
            role UNINDEXED,
            content=messages,
            content_rowid=id,
            tokenize='porter unicode61'
        );

        -- Triggers to keep FTS in sync
        CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, content, conversation_id, role)
            VALUES (new.id, new.content, new.conversation_id, new.role);
        END;

        CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content, conversation_id, role)
            VALUES ('delete', old.id, old.content, old.conversation_id, old.role);
        END;

        CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content, conversation_id, role)
            VALUES ('delete', old.id, old.content, old.conversation_id, old.role);
            INSERT INTO messages_fts(rowid, content, conversation_id, role)
            VALUES (new.id, new.content, new.conversation_id, new.role);
        END;
    """)


def import_claude_ai(conn: sqlite3.Connection) -> int:
    """Import claude.ai JSON exports."""
    seen_uuids = set()
    count = 0
    msg_count = 0

    for fpath in sorted(CLAUDE_AI_DIR.glob("*.json")):
        try:
            data = json.loads(fpath.read_text())
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            print(f"  SKIP (parse error): {fpath.name}: {e}")
            continue

        convo_id = data.get("uuid", "")
        if not convo_id or convo_id in seen_uuids:
            continue
        seen_uuids.add(convo_id)

        project_name = None
        if data.get("project"):
            project_name = data["project"].get("name")

        conn.execute(
            "INSERT OR REPLACE INTO conversations VALUES (?,?,?,?,?,?,?,?,?)",
            (
                convo_id,
                "claude.ai",
                data.get("name", ""),
                data.get("model", ""),
                project_name,
                data.get("created_at", ""),
                data.get("updated_at", ""),
                str(fpath),
                0,
            ),
        )

        messages = data.get("chat_messages", [])
        for msg in messages:
            text = msg.get("text", "")
            if not text:
                continue
            sender = msg.get("sender", "")
            role = "user" if sender == "human" else "assistant"
            conn.execute(
                "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                (convo_id, role, text, msg.get("created_at", ""), msg.get("index", 0)),
            )
            msg_count += 1

        count += 1

    print(f"  Claude.ai: {count} conversations, {msg_count} messages")
    return count


def import_cli_transcripts(conn: sqlite3.Connection) -> int:
    """Import CLI JSONL transcripts."""
    count = 0
    msg_count = 0

    for project_dir in sorted(CLI_PROJECTS_DIR.iterdir()):
        if not project_dir.is_dir():
            continue

        # Derive project path from directory name
        project_name = project_dir.name.replace("-", "/")
        if project_name.startswith("/"):
            project_name = project_name  # e.g., /Users/mjp

        # Main session transcripts
        for jsonl_path in sorted(project_dir.glob("*.jsonl")):
            session_id = jsonl_path.stem
            result = _import_one_cli_session(
                conn, jsonl_path, session_id, project_name, is_subagent=False
            )
            if result:
                count += 1
                msg_count += result

        # Subagent transcripts
        for sub_dir in sorted(project_dir.glob("*/subagents")):
            for jsonl_path in sorted(sub_dir.glob("*.jsonl")):
                agent_name = jsonl_path.stem
                parent_session = sub_dir.parent.name
                session_id = f"{parent_session}/subagent/{agent_name}"
                result = _import_one_cli_session(
                    conn, jsonl_path, session_id, project_name, is_subagent=True
                )
                if result:
                    count += 1
                    msg_count += result

    print(f"  CLI: {count} sessions, {msg_count} messages")
    return count


def _import_one_cli_session(
    conn: sqlite3.Connection,
    jsonl_path: Path,
    session_id: str,
    project_name: str,
    is_subagent: bool,
) -> int:
    """Import a single CLI session. Returns message count or 0 on skip."""
    lines = []
    try:
        with open(jsonl_path, "r") as f:
            for line in f:
                line = line.strip()
                if line:
                    lines.append(json.loads(line))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print(f"  SKIP (parse error): {jsonl_path}: {e}")
        return 0

    if not lines:
        return 0

    # Extract metadata from first/last lines
    first_ts = lines[0].get("timestamp", "")
    last_ts = lines[-1].get("timestamp", "")
    model = ""
    slug = ""

    # Find title (slug) and model from the lines
    for entry in lines:
        if entry.get("slug") and not slug:
            slug = entry["slug"]
        if entry.get("type") == "assistant":
            msg = entry.get("message", {})
            if msg.get("model") and not model:
                model = msg["model"]
        if slug and model:
            break

    title = slug if slug else session_id.split("/")[-1][:8]

    conn.execute(
        "INSERT OR REPLACE INTO conversations VALUES (?,?,?,?,?,?,?,?,?)",
        (
            session_id,
            "cli",
            title,
            model,
            project_name,
            first_ts,
            last_ts,
            str(jsonl_path),
            1 if is_subagent else 0,
        ),
    )

    # Extract messages
    msg_count = 0
    msg_index = 0

    for entry in lines:
        entry_type = entry.get("type", "")
        ts = entry.get("timestamp", "")

        if entry_type == "user":
            msg = entry.get("message", {})
            content = msg.get("content", "")

            if isinstance(content, str) and content.strip():
                # Human text input
                conn.execute(
                    "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                    (session_id, "user", content, ts, msg_index),
                )
                msg_count += 1
                msg_index += 1
            elif isinstance(content, list):
                # Tool results — extract text content
                for block in content:
                    if block.get("type") == "tool_result":
                        result_text = block.get("content", "")
                        if isinstance(result_text, str) and len(result_text) > 0:
                            # Truncate very large tool outputs (e.g., file reads)
                            if len(result_text) > 5000:
                                result_text = result_text[:5000] + "\n... [truncated]"
                            conn.execute(
                                "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                                (session_id, "tool_result", result_text, ts, msg_index),
                            )
                            msg_count += 1
                            msg_index += 1

        elif entry_type == "assistant":
            msg = entry.get("message", {})
            content_blocks = msg.get("content", [])

            for block in content_blocks:
                block_type = block.get("type", "")

                if block_type == "text":
                    text = block.get("text", "")
                    if text.strip():
                        conn.execute(
                            "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                            (session_id, "assistant", text, ts, msg_index),
                        )
                        msg_count += 1
                        msg_index += 1

                elif block_type == "thinking":
                    thinking = block.get("thinking", "")
                    if thinking.strip():
                        # Store thinking separately — useful for search but keep role distinct
                        conn.execute(
                            "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                            (session_id, "thinking", thinking, ts, msg_index),
                        )
                        msg_count += 1
                        msg_index += 1

                elif block_type == "tool_use":
                    tool_name = block.get("name", "")
                    tool_input = block.get("input", {})
                    # Store tool calls as searchable text
                    summary = f"[{tool_name}]"
                    if isinstance(tool_input, dict):
                        # Include key details based on tool type
                        if tool_name == "Bash":
                            summary += f" {tool_input.get('command', '')}"
                        elif tool_name in ("Read", "Write", "Edit"):
                            summary += f" {tool_input.get('file_path', '')}"
                        elif tool_name == "Grep":
                            summary += f" {tool_input.get('pattern', '')}"
                        elif tool_name == "Glob":
                            summary += f" {tool_input.get('pattern', '')}"
                        elif tool_name == "Task":
                            summary += f" {tool_input.get('prompt', '')[:200]}"
                        elif tool_name == "WebSearch":
                            summary += f" {tool_input.get('query', '')}"
                        else:
                            # Generic: include first string value
                            for v in tool_input.values():
                                if isinstance(v, str) and len(v) > 5:
                                    summary += f" {v[:200]}"
                                    break
                    if len(summary) > 10:  # Skip bare tool names with no info
                        conn.execute(
                            "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                            (session_id, "tool_use", summary, ts, msg_index),
                        )
                        msg_count += 1
                        msg_index += 1

    return msg_count


def build_stats(conn: sqlite3.Connection):
    """Print database statistics."""
    total_convos = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    ai_convos = conn.execute("SELECT COUNT(*) FROM conversations WHERE source='claude.ai'").fetchone()[0]
    cli_sessions = conn.execute("SELECT COUNT(*) FROM conversations WHERE source='cli' AND is_subagent=0").fetchone()[0]
    cli_subagents = conn.execute("SELECT COUNT(*) FROM conversations WHERE source='cli' AND is_subagent=1").fetchone()[0]
    total_msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    fts_count = conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]

    print(f"\n  Database: {DB_PATH}")
    print(f"  Conversations: {total_convos} total")
    print(f"    Claude.ai:     {ai_convos}")
    print(f"    CLI sessions:  {cli_sessions}")
    print(f"    CLI subagents: {cli_subagents}")
    print(f"  Messages: {total_msgs} total")
    print(f"  FTS indexed: {fts_count}")
    size_mb = DB_PATH.stat().st_size / (1024 * 1024)
    print(f"  DB size: {size_mb:.1f} MB")


def main():
    print("Building Claude conversation search database...")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Remove old DB to rebuild fresh
    if DB_PATH.exists():
        DB_PATH.unlink()

    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")

    create_schema(conn)

    print("\nImporting claude.ai conversations...")
    import_claude_ai(conn)

    print("Importing CLI transcripts...")
    import_cli_transcripts(conn)

    conn.commit()
    build_stats(conn)
    conn.close()
    print("\nDone!")


if __name__ == "__main__":
    main()
