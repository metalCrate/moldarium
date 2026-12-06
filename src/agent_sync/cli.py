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
