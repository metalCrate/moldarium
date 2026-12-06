"""Argument parsing and output only. All logic lives in core.py."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from .core import AgentSync
from .errors import AgentSyncError, NotInitializedError, UsageError
from .models import Event, Session
from .scanner import ScanError


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-sync",
        description="Local-first project knowledge and synchronization for coding agents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json", action="store_true", help="print one JSON document on stdout"
    )
    session_flag = argparse.ArgumentParser(add_help=False)
    session_flag.add_argument(
        "--session",
        metavar="ID",
        default=None,
        help="session id (falls back to AGENT_SYNC_SESSION)",
    )

    p_init = sub.add_parser("init", parents=[common], help="create the project skeleton")
    p_init.add_argument("--root", type=Path, default=None, metavar="PATH")

    sub.add_parser("status", parents=[common], help="revision and session sync state")

    p_session = sub.add_parser("session", help="manage sessions")
    session_sub = p_session.add_subparsers(dest="session_command", required=True)
    p_start = session_sub.add_parser("start", parents=[common])
    p_start.add_argument("--agent", required=True, metavar="NAME")
    p_start.add_argument("--id", default=None, metavar="ID")
    p_start.add_argument("--provider", default=None, metavar="P")
    p_start.add_argument("--model", default=None, metavar="M")
    session_sub.add_parser("end", parents=[common, session_flag])

    sub.add_parser(
        "sync",
        parents=[common, session_flag],
        help="show updates for the session; does NOT acknowledge",
    )

    sub.add_parser(
        "detect",
        parents=[common],
        help="scan for unpublished changes; record an external event",
    )

    p_changes = sub.add_parser("changes", parents=[common], help="list events")
    p_changes.add_argument("--since", required=True, type=int, metavar="N")
    p_changes.add_argument("--limit", type=int, default=None, metavar="N")

    p_publish = sub.add_parser("publish", parents=[common, session_flag])
    p_publish.add_argument("file", metavar="FILE", help="event JSON file, or - for stdin")
    p_publish.add_argument(
        "--as-user",
        action="store_true",
        help="publish as the user; ignores AGENT_SYNC_SESSION",
    )

    p_ack = sub.add_parser("acknowledge", parents=[common, session_flag])
    p_ack.add_argument("event_id", type=int, metavar="N")

    p_knowledge = sub.add_parser("knowledge", help="manage knowledge records")
    knowledge_sub = p_knowledge.add_subparsers(
        dest="knowledge_command", required=True
    )

    k_list = knowledge_sub.add_parser(
        "list", parents=[common], help="list current records"
    )
    k_list.add_argument("--status", default=None, metavar="S")
    k_list.add_argument("--category", default=None, metavar="C")
    k_list.add_argument("--system", default=None, metavar="S")
    k_list.add_argument(
        "--all", action="store_true",
        help="include superseded and invalidated records",
    )

    k_get = knowledge_sub.add_parser(
        "get", parents=[common], help="show one record"
    )
    k_get.add_argument("id", metavar="ID")
    k_get.add_argument(
        "--history", action="store_true", help="include every revision"
    )

    k_search = knowledge_sub.add_parser(
        "search", parents=[common], help="case-insensitive AND search"
    )
    k_search.add_argument("query", metavar="QUERY")
    k_search.add_argument(
        "--all", action="store_true",
        help="include superseded and invalidated records",
    )

    k_put = knowledge_sub.add_parser(
        "put", parents=[common, session_flag], help="write a whole record revision"
    )
    k_put.add_argument(
        "file", metavar="FILE", help="record JSON file, or - for stdin"
    )
    k_put.add_argument(
        "--expected-revision", required=True, type=int, metavar="N",
        help="0 to create; otherwise the current revision",
    )
    k_put.add_argument(
        "--as-user", action="store_true",
        help="write as the user; ignores AGENT_SYNC_SESSION",
    )

    k_accept = knowledge_sub.add_parser(
        "accept", parents=[common],
        help="accept the current content of a record (user only)",
    )
    k_accept.add_argument("id", metavar="ID")
    k_accept.add_argument(
        "--expected-revision", required=True, type=int, metavar="N"
    )
    k_accept.add_argument(
        "--as-user", action="store_true", required=True,
        help="required: only the user may accept (D10)",
    )

    knowledge_sub.add_parser(
        "export", parents=[common],
        help="write .agent-sync/export/records.json",
    )

    k_import = knowledge_sub.add_parser(
        "import", parents=[common],
        help="import an export into a store with no records and no sessions",
    )
    k_import.add_argument("file", metavar="FILE")
    k_import.add_argument(
        "--as-user", action="store_true", required=True,
        help="required: import acts as the user",
    )

    sub.add_parser(
        "conflicts", parents=[common],
        help="list disagreements between active records",
    )

    return parser


def _print_json(document: dict) -> None:
    print(json.dumps(document, ensure_ascii=False, indent=2))


def _event_line(event: Event) -> str:
    author = event.author
    who = (
        f"agent:{author.session_id}" if author.kind == "agent" else author.kind
    )
    return (
        f"[{event.event_id}] {event.timestamp} {event.type} "
        f"(priority {event.priority}, by {who}): {event.summary}"
    )


def _session_line(session: Session) -> str:
    state = "ended" if session.ended_at else "active"
    return (
        f"session {session.session_id} agent={session.agent} "
        f"cursor={session.cursor} ({state})"
    )


def _knowledge_line(record) -> str:
    """One human-readable line: always the status, plus dispute/review marks."""
    marks = ""
    if record.disputed_by:
        marks += " [disputed]"
    if record.review_reasons:
        marks += (
            " [needs review: "
            + ", ".join(r["reason"] for r in record.review_reasons)
            + "]"
        )
    return (
        f"{record.id} r{record.revision} ({record.status}): "
        f"{record.statement}{marks}"
    )


def _knowledge_detail(record) -> list[str]:
    author = record.author
    who = (
        f"agent:{author.session_id}" if author.kind == "agent" else author.kind
    )
    lines = [
        _knowledge_line(record),
        f"  category: {record.category}",
        f"  author: {who}  timestamp: {record.timestamp}  event: {record.event_id}",
    ]
    if record.system is not None:
        lines.append(f"  system: {record.system}")
    if record.rationale is not None:
        lines.append(f"  rationale: {record.rationale}")
    if record.evidence:
        lines.append("  evidence: " + "; ".join(record.evidence))
    if record.files:
        lines.append("  files: " + ", ".join(record.files))
    if record.contradicts:
        lines.append("  contradicts: " + ", ".join(record.contradicts))
    if record.superseded_by is not None:
        lines.append(f"  superseded_by: {record.superseded_by}")
    if record.disputed_by:
        lines.append("  disputed by: " + ", ".join(record.disputed_by))
    for reason in record.review_reasons:
        suffix = f" (event {reason['event_id']})" if "event_id" in reason else ""
        lines.append(f"  needs review: {reason['reason']}{suffix}")
    return lines


def _print_put_result(result, as_json: bool) -> None:
    if as_json:
        _print_json(
            {
                "created": result.created,
                "record": result.record.to_json(),
                "events": [e.to_json() for e in result.events],
            }
        )
    elif result.created:
        print(f"wrote {_knowledge_line(result.record)}")
        for event in result.events:
            print(f"  event {event.event_id}: {event.type}")
    else:
        record = result.record
        print(
            f"{record.id} r{record.revision} already current "
            "(retry after a lost response)"
        )


def _dispatch_knowledge(sync: AgentSync, args: argparse.Namespace) -> None:
    command = args.knowledge_command
    if command == "list":
        records = sync.list_knowledge(
            status=args.status,
            category=args.category,
            system=args.system,
            include_inactive=args.all,
        )
        if args.json:
            _print_json({"records": [r.to_json() for r in records]})
        else:
            print(f"{len(records)} record(s)")
            for record in records:
                print(_knowledge_line(record))
    elif command == "get":
        record = sync.get_knowledge(args.id)
        history = sync.knowledge_history(args.id) if args.history else None
        if args.json:
            if history is None:
                _print_json(record.to_json())
            else:
                _print_json(
                    {
                        "record": record.to_json(),
                        "history": [r.to_json() for r in history],
                    }
                )
        else:
            for line in _knowledge_detail(record):
                print(line)
            if history is not None:
                print(f"  history ({len(history)} revision(s)):")
                for revision in history:
                    author = revision.author
                    who = (
                        f"agent:{author.session_id}"
                        if author.kind == "agent"
                        else author.kind
                    )
                    print(
                        f"    r{revision.revision} ({revision.status}) "
                        f"{revision.timestamp} by {who}: {revision.statement}"
                    )
    elif command == "search":
        records = sync.search_knowledge(args.query, include_inactive=args.all)
        if args.json:
            _print_json({"records": [r.to_json() for r in records]})
        else:
            print(f"{len(records)} record(s)")
            for record in records:
                print(_knowledge_line(record))
    elif command == "put":
        if args.as_user and args.session:
            raise UsageError("--as-user cannot be combined with --session")
        data = _read_event_json(args.file)
        if args.as_user:
            result = sync.put_knowledge(
                data, expected_revision=args.expected_revision, author_kind="user"
            )
        else:
            sid = args.session or os.environ.get("AGENT_SYNC_SESSION") or None
            result = sync.put_knowledge(
                data, expected_revision=args.expected_revision, session_id=sid
            )
        _print_put_result(result, args.json)
    elif command == "accept":
        record = sync.get_knowledge(args.id)
        data = {
            "id": record.id,
            "category": record.category,
            "statement": record.statement,
            "status": "accepted",
            "evidence": list(record.evidence),
            "files": list(record.files),
            "contradicts": list(record.contradicts),
        }
        if record.system is not None:
            data["system"] = record.system
        if record.rationale is not None:
            data["rationale"] = record.rationale
        # superseded_by is dropped: it is forbidden unless status is superseded.
        result = sync.put_knowledge(
            data, expected_revision=args.expected_revision, author_kind="user"
        )
        _print_put_result(result, args.json)
    elif command == "export":
        path = sync.export_knowledge()
        if args.json:
            _print_json({"path": str(path)})
        else:
            print(f"exported knowledge to {path}")
    elif command == "import":
        count = sync.import_knowledge(args.file)
        if args.json:
            _print_json({"imported": count})
        else:
            print(f"imported {count} revision(s)")


def _resolve_session(args: argparse.Namespace) -> str:
    sid = getattr(args, "session", None) or os.environ.get("AGENT_SYNC_SESSION")
    if not sid:
        raise UsageError("no session: pass --session ID or set AGENT_SYNC_SESSION")
    return sid


def _read_event_json(source: str) -> object:
    try:
        if source == "-":
            raw = sys.stdin.buffer.read()
        else:
            raw = Path(source).read_bytes()
    except OSError as exc:
        raise AgentSyncError(f"cannot read {source}: {exc}") from exc
    try:
        text = raw.decode("utf-8-sig")  # D12: tolerate PowerShell BOMs
    except UnicodeDecodeError as exc:
        raise AgentSyncError(f"{source} is not valid UTF-8: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise AgentSyncError(f"invalid JSON in {source}: {exc}") from exc


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "init":
        root = args.root if args.root is not None else Path.cwd()
        with AgentSync.init(root) as sync:
            if args.json:
                _print_json({"root": str(sync.root), "database": str(sync.db_path)})
            else:
                print(f"Initialized AgentSync at {sync.root}")
                print(f"Database: {sync.db_path}")
        return 0

    with AgentSync.open() as sync:
        if args.command == "status":
            status = sync.status()
            if args.json:
                _print_json(status.to_json())
            else:
                print(f"revision: {status.revision}")
                for item in status.sessions:
                    state = "ended" if item.session.ended_at else "active"
                    print(
                        f"  {item.session.session_id} agent={item.session.agent} "
                        f"cursor={item.session.cursor} unseen={item.unseen} ({state})"
                    )
        elif args.command == "session":
            if args.session_command == "start":
                session = sync.register_session(
                    args.agent,
                    session_id=args.id,
                    provider=args.provider,
                    model=args.model,
                )
            else:
                session = sync.end_session(_resolve_session(args))
            if args.json:
                _print_json(session.to_json())
            else:
                print(_session_line(session))
        elif args.command == "sync":
            sid = _resolve_session(args)
            events = sync.get_updates(sid)
            if args.json:
                _print_json(
                    {"session_id": sid, "events": [e.to_json() for e in events]}
                )
            else:
                print(f"{len(events)} update(s) for session {sid}")
                for event in events:
                    print(_event_line(event))
        elif args.command == "detect":
            result = sync.detect_changes()
            if args.json:
                _print_json(result.to_json())
            else:
                print(f"status: {result.status}")
                if result.event is not None:
                    print(_event_line(result.event))
                if result.unreadable:
                    print(f"unreadable: {len(result.unreadable)} path(s)")
        elif args.command == "changes":
            events = sync.get_events(since=args.since, limit=args.limit)
            if args.json:
                _print_json({"events": [e.to_json() for e in events]})
            else:
                for event in events:
                    print(_event_line(event))
        elif args.command == "publish":
            if args.as_user and args.session:
                raise UsageError("--as-user cannot be combined with --session")
            data = _read_event_json(args.file)
            if args.as_user:
                result = sync.publish_event(data, author_kind="user")
            else:
                sid = args.session or os.environ.get("AGENT_SYNC_SESSION") or None
                result = sync.publish_event(data, session_id=sid)
            if args.json:
                _print_json(
                    {"created": result.created, "event": result.event.to_json()}
                )
            elif result.created:
                print(f"published event {result.event.event_id}")
            else:
                print(
                    f"event {result.event.event_id} already exists (idempotent retry)"
                )
        elif args.command == "acknowledge":
            session = sync.acknowledge(_resolve_session(args), args.event_id)
            if args.json:
                _print_json(session.to_json())
            else:
                print(_session_line(session))
        elif args.command == "knowledge":
            _dispatch_knowledge(sync, args)
        elif args.command == "conflicts":
            conflicts = sync.list_conflicts()
            if args.json:
                _print_json({"conflicts": [c.to_json() for c in conflicts]})
            else:
                print(f"{len(conflicts)} conflict(s)")
                for conflict in conflicts:
                    print(
                        f"{conflict.a.id} ({conflict.a.status}) <-> "
                        f"{conflict.b.id} ({conflict.b.status})"
                    )
                    print(f"  {conflict.a.id}: {conflict.a.statement}")
                    print(f"  {conflict.b.id}: {conflict.b.statement}")
    return 0


def _fail(message: object, code: int) -> int:
    text = " ".join(str(message).splitlines())
    print(f"error: {text}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # D12: output is UTF-8 regardless of the console code page.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    try:
        return _dispatch(args)
    except NotInitializedError as exc:
        return _fail(exc, 3)
    except UsageError as exc:
        return _fail(exc, 2)
    except AgentSyncError as exc:
        return _fail(exc, 1)
    except ScanError as exc:  # detect: the scan could not be completed
        return _fail(exc, 1)
    # ValueError: lone surrogates in text. OverflowError: integers beyond 64 bits.
    except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
        return _fail(exc, 1)
