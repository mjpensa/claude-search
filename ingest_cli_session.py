#!/usr/bin/env python3
"""Ingest a single CLI transcript into the search database.

Usage:
    ingest_cli_session.py <path_to_jsonl>

Can also be called with --all to re-ingest all CLI transcripts.
"""

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = Path(__file__).parent / "claude_conversations.db"


def ingest_session(conn: sqlite3.Connection, jsonl_path: Path) -> bool:
    """Ingest one CLI session. Returns True if successful."""
    if not jsonl_path.exists():
        return False

    # Determine session ID and project from path
    # Path pattern: ~/.claude/projects/{project-slug}/{session-uuid}.jsonl
    # Or subagent: ~/.claude/projects/{project-slug}/{session-uuid}/subagents/{agent}.jsonl
    parts = jsonl_path.parts
    is_subagent = "subagents" in parts

    if is_subagent:
        # .../projects/{slug}/{session}/subagents/{agent}.jsonl
        sub_idx = parts.index("subagents")
        project_slug = parts[sub_idx - 2]  # project dir
        parent_session = parts[sub_idx - 1]  # parent session UUID
        agent_name = jsonl_path.stem
        session_id = f"{parent_session}/subagent/{agent_name}"
    else:
        project_slug = jsonl_path.parent.name
        session_id = jsonl_path.stem

    project_name = project_slug.replace("-", "/")

    # Parse JSONL
    lines = []
    try:
        with open(jsonl_path, "r") as f:
            for line in f:
                line = line.strip()
                if line:
                    lines.append(json.loads(line))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False

    if not lines:
        return False

    # Extract metadata
    first_ts = lines[0].get("timestamp", "")
    last_ts = lines[-1].get("timestamp", "")
    model = ""
    slug = ""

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

    # Delete existing data for this session (for re-ingestion)
    conn.execute("DELETE FROM messages WHERE conversation_id = ?", (session_id,))
    conn.execute("DELETE FROM conversations WHERE id = ?", (session_id,))

    # Insert conversation
    conn.execute(
        "INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?)",
        (session_id, "cli", title, model, project_name, first_ts, last_ts, str(jsonl_path), 1 if is_subagent else 0),
    )

    # Extract and insert messages
    msg_index = 0
    for entry in lines:
        entry_type = entry.get("type", "")
        ts = entry.get("timestamp", "")

        if entry_type == "user":
            msg = entry.get("message", {})
            content = msg.get("content", "")
            if isinstance(content, str) and content.strip():
                conn.execute(
                    "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                    (session_id, "user", content, ts, msg_index),
                )
                msg_index += 1
            elif isinstance(content, list):
                for block in content:
                    if block.get("type") == "tool_result":
                        result_text = block.get("content", "")
                        if isinstance(result_text, str) and len(result_text) > 0:
                            if len(result_text) > 5000:
                                result_text = result_text[:5000] + "\n... [truncated]"
                            conn.execute(
                                "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                                (session_id, "tool_result", result_text, ts, msg_index),
                            )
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
                        msg_index += 1
                elif block_type == "thinking":
                    thinking = block.get("thinking", "")
                    if thinking.strip():
                        conn.execute(
                            "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                            (session_id, "thinking", thinking, ts, msg_index),
                        )
                        msg_index += 1
                elif block_type == "tool_use":
                    tool_name = block.get("name", "")
                    tool_input = block.get("input", {})
                    summary = f"[{tool_name}]"
                    if isinstance(tool_input, dict):
                        if tool_name == "Bash":
                            summary += f" {tool_input.get('command', '')}"
                        elif tool_name in ("Read", "Write", "Edit"):
                            summary += f" {tool_input.get('file_path', '')}"
                        elif tool_name in ("Grep", "Glob"):
                            summary += f" {tool_input.get('pattern', '')}"
                        elif tool_name == "Task":
                            summary += f" {tool_input.get('prompt', '')[:200]}"
                        elif tool_name == "WebSearch":
                            summary += f" {tool_input.get('query', '')}"
                        else:
                            for v in tool_input.values():
                                if isinstance(v, str) and len(v) > 5:
                                    summary += f" {v[:200]}"
                                    break
                    if len(summary) > 10:
                        conn.execute(
                            "INSERT INTO messages (conversation_id, role, content, created_at, message_index) VALUES (?,?,?,?,?)",
                            (session_id, "tool_use", summary, ts, msg_index),
                        )
                        msg_index += 1

    return True


def main():
    if len(sys.argv) < 2:
        print("Usage: ingest_cli_session.py <path_to_jsonl>")
        print("       ingest_cli_session.py --all")
        sys.exit(1)

    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")

    if sys.argv[1] == "--all":
        cli_dir = Path.home() / ".claude" / "projects"
        count = 0
        for project_dir in sorted(cli_dir.iterdir()):
            if not project_dir.is_dir():
                continue
            for jsonl_path in sorted(project_dir.glob("*.jsonl")):
                if ingest_session(conn, jsonl_path):
                    count += 1
            for sub_dir in sorted(project_dir.glob("*/subagents")):
                for jsonl_path in sorted(sub_dir.glob("*.jsonl")):
                    if ingest_session(conn, jsonl_path):
                        count += 1
        conn.commit()
        print(f"Ingested {count} CLI sessions")
    else:
        jsonl_path = Path(sys.argv[1])
        if ingest_session(conn, jsonl_path):
            conn.commit()
        else:
            sys.exit(1)

    conn.close()


if __name__ == "__main__":
    main()
