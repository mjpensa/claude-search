#!/usr/bin/env python3
"""Search Claude conversations using FTS5.

Usage:
    search.py <query>                    # search all conversations
    search.py <query> --source cli       # CLI only
    search.py <query> --source claude.ai # claude.ai only
    search.py <query> --role user        # only user messages
    search.py <query> --role assistant   # only assistant messages
    search.py <query> --limit 20        # more results (default: 10)
    search.py <query> --context          # show matching text snippets
    search.py --convo <id>              # show full conversation
    search.py --stats                    # show database statistics
    search.py --recent [N]              # show N most recent conversations (default: 20)
"""

import argparse
import json
import os
import sqlite3
import sys
import textwrap
from pathlib import Path

DB_PATH = Path(__file__).parent / "claude_conversations.db"


def get_conn() -> sqlite3.Connection:
    if not DB_PATH.exists():
        print(f"Database not found: {DB_PATH}")
        print("Run build_db.py first.")
        sys.exit(1)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def search(query: str, source: str = None, role: str = None, limit: int = 10, show_context: bool = False):
    conn = get_conn()

    # FTS5 search with ranking
    sql = """
        SELECT
            m.id,
            m.conversation_id,
            m.role,
            m.content,
            m.created_at,
            m.message_index,
            c.title,
            c.source,
            c.created_at as convo_created,
            c.project,
            c.is_subagent,
            rank
        FROM messages_fts fts
        JOIN messages m ON m.id = fts.rowid
        JOIN conversations c ON c.id = m.conversation_id
        WHERE messages_fts MATCH ?
    """
    params = [query]

    if source:
        sql += " AND c.source = ?"
        params.append(source)
    if role:
        sql += " AND m.role = ?"
        params.append(role)

    sql += " ORDER BY rank LIMIT ?"
    params.append(limit)

    rows = conn.execute(sql, params).fetchall()

    if not rows:
        print(f"No results for: {query}")
        return

    print(f"\n  {len(rows)} result(s) for: {query}\n")

    # Group by conversation for cleaner output
    seen_convos = {}
    for row in rows:
        cid = row["conversation_id"]
        if cid not in seen_convos:
            seen_convos[cid] = []
        seen_convos[cid].append(row)

    for cid, matches in seen_convos.items():
        first = matches[0]
        src_badge = f"[{first['source']}]"
        sub_badge = " [subagent]" if first["is_subagent"] else ""
        proj = f" ({first['project']})" if first["project"] else ""
        date = (first["convo_created"] or "")[:10]
        title = first["title"] or "(untitled)"

        print(f"  {src_badge}{sub_badge} {date} — {title}{proj}")
        print(f"  ID: {cid}")

        for match in matches:
            role_label = match["role"].upper()
            if show_context:
                text = match["content"]
                # Show a snippet around the most relevant part
                snippet = _snippet(text, query, width=120)
                print(f"    [{role_label}] {snippet}")
            else:
                text = match["content"][:100].replace("\n", " ")
                print(f"    [{role_label}] {text}...")

        print()

    conn.close()


def _snippet(text: str, query: str, width: int = 120) -> str:
    """Extract a relevant snippet from text around the query terms."""
    lower_text = text.lower()
    terms = query.lower().split()

    # Find first occurrence of any term
    best_pos = len(text)
    for term in terms:
        # Strip FTS operators
        clean_term = term.strip('"*')
        pos = lower_text.find(clean_term)
        if pos >= 0 and pos < best_pos:
            best_pos = pos

    if best_pos == len(text):
        best_pos = 0

    start = max(0, best_pos - width // 4)
    end = min(len(text), start + width)

    snippet = text[start:end].replace("\n", " ")
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."

    return snippet


def show_conversation(convo_id: str):
    conn = get_conn()

    # Partial ID match
    convos = conn.execute(
        "SELECT * FROM conversations WHERE id = ? OR id LIKE ?",
        (convo_id, f"%{convo_id}%"),
    ).fetchall()

    if not convos:
        print(f"No conversation found matching: {convo_id}")
        return

    if len(convos) > 1:
        print(f"Multiple matches for '{convo_id}':")
        for c in convos:
            print(f"  {c['id']} — {c['title'] or '(untitled)'} [{c['source']}]")
        return

    convo = convos[0]
    print(f"\n  Title:   {convo['title'] or '(untitled)'}")
    print(f"  Source:  {convo['source']}")
    print(f"  Created: {convo['created_at']}")
    print(f"  Model:   {convo['model']}")
    print(f"  Project: {convo['project'] or 'none'}")
    print(f"  File:    {convo['source_path']}")
    print()

    messages = conn.execute(
        "SELECT * FROM messages WHERE conversation_id = ? ORDER BY message_index",
        (convo["id"],),
    ).fetchall()

    for msg in messages:
        role = msg["role"].upper()
        ts = (msg["created_at"] or "")[:19]
        text = msg["content"] or ""

        # Truncate very long messages
        if len(text) > 500:
            text = text[:500] + f"\n    ... [{len(text)} chars total]"

        indent_text = textwrap.indent(text, "    ")
        print(f"  [{role}] {ts}")
        print(indent_text)
        print()

    conn.close()


def show_stats():
    conn = get_conn()

    total_convos = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    ai_convos = conn.execute("SELECT COUNT(*) FROM conversations WHERE source='claude.ai'").fetchone()[0]
    cli_main = conn.execute("SELECT COUNT(*) FROM conversations WHERE source='cli' AND is_subagent=0").fetchone()[0]
    cli_sub = conn.execute("SELECT COUNT(*) FROM conversations WHERE source='cli' AND is_subagent=1").fetchone()[0]
    total_msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    role_counts = conn.execute(
        "SELECT role, COUNT(*) as cnt FROM messages GROUP BY role ORDER BY cnt DESC"
    ).fetchall()

    date_range = conn.execute(
        "SELECT MIN(created_at), MAX(created_at) FROM conversations WHERE created_at != ''"
    ).fetchone()

    size_mb = DB_PATH.stat().st_size / (1024 * 1024)

    print(f"\n  Claude Conversation Search Database")
    print(f"  ====================================")
    print(f"  Conversations: {total_convos}")
    print(f"    Claude.ai:     {ai_convos}")
    print(f"    CLI sessions:  {cli_main}")
    print(f"    CLI subagents: {cli_sub}")
    print(f"  Messages: {total_msgs}")
    for r in role_counts:
        print(f"    {r['role']:15s} {r['cnt']:,}")
    print(f"  Date range: {(date_range[0] or '')[:10]} to {(date_range[1] or '')[:10]}")
    print(f"  DB size: {size_mb:.1f} MB")
    print()

    conn.close()


def show_recent(n: int = 20):
    conn = get_conn()

    rows = conn.execute("""
        SELECT id, source, title, created_at, project, is_subagent,
               (SELECT COUNT(*) FROM messages WHERE conversation_id = c.id) as msg_count
        FROM conversations c
        WHERE is_subagent = 0
        ORDER BY created_at DESC
        LIMIT ?
    """, (n,)).fetchall()

    print(f"\n  {len(rows)} most recent conversations:\n")
    for row in rows:
        src = f"[{row['source']}]"
        date = (row["created_at"] or "")[:10]
        title = row["title"] or "(untitled)"
        proj = f" ({row['project']})" if row["project"] else ""
        msgs = row["msg_count"]
        print(f"  {src:12s} {date} — {title}{proj}  ({msgs} msgs)")

    print()
    conn.close()


def main():
    parser = argparse.ArgumentParser(description="Search Claude conversations")
    parser.add_argument("query", nargs="*", help="Search query (FTS5 syntax)")
    parser.add_argument("--source", choices=["cli", "claude.ai"], help="Filter by source")
    parser.add_argument("--role", choices=["user", "assistant", "thinking", "tool_use", "tool_result"], help="Filter by message role")
    parser.add_argument("--limit", type=int, default=10, help="Max results (default: 10)")
    parser.add_argument("--context", "-c", action="store_true", help="Show text snippets")
    parser.add_argument("--convo", help="Show full conversation by ID (partial match)")
    parser.add_argument("--stats", action="store_true", help="Show database statistics")
    parser.add_argument("--recent", nargs="?", type=int, const=20, help="Show N recent conversations")

    args = parser.parse_args()

    if args.stats:
        show_stats()
    elif args.recent is not None:
        show_recent(args.recent)
    elif args.convo:
        show_conversation(args.convo)
    elif args.query:
        query = " ".join(args.query)
        search(query, source=args.source, role=args.role, limit=args.limit, show_context=args.context)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
