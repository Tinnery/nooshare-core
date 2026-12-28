"""Command line interface for nooshare-core."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from nooshare_core.config import Settings, load_settings
from nooshare_core.database import Database, DatabaseError
from nooshare_core.migration import MigrationManager
from nooshare_core.reference import ReferenceDataError, ReferenceRegistry
from nooshare_core.storage import RustFSClient, StorageError
from nooshare_core.tunnel import TunnelConfig, TunnelError, TunnelManager

VERSION = "0.1.0"


class CLIError(Exception):
    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass
class CommandResult:
    payload: dict[str, Any]
    text: str
    exit_code: int = 0


def _add_json_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_leaf",
        default=argparse.SUPPRESS,
        help="emit structured JSON output",
    )


def _leaf(parent, name: str, help_text: str):
    parser = parent.add_parser(name, help=help_text, description=help_text)
    _add_json_option(parser)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nooshare",
        description="NooShare Core infrastructure CLI (config, database, reference data, tunnel, RustFS, migrations)",
    )
    parser.add_argument("--version", action="version", version=f"nooshare-core {VERSION}")
    parser.add_argument(
        "--json", action="store_true", dest="json_root", help="emit structured JSON output"
    )
    sub = parser.add_subparsers(dest="group", required=True)

    config_p = sub.add_parser("config", help="configuration commands")
    config_sub = config_p.add_subparsers(dest="command", required=True)
    _leaf(config_sub, "check", "validate configuration without printing secrets")

    db_p = sub.add_parser("db", help="PostgreSQL access commands")
    db_sub = db_p.add_subparsers(dest="command", required=True)
    _leaf(db_sub, "check", "check database connectivity")
    _leaf(db_sub, "inspect", "inspect database identity and schema metadata")

    ref_p = sub.add_parser("reference", help="reference data commands")
    ref_sub = ref_p.add_subparsers(dest="command", required=True)
    ref_list = _leaf(ref_sub, "list", "list registered reference datasets")
    ref_list.add_argument(
        "--kind",
        choices=["raw", "normalized", "generated"],
        help="filter by dataset kind",
    )
    ref_verify = _leaf(ref_sub, "verify", "verify reference dataset SHA-256 and size")
    ref_verify.add_argument("dataset_id", nargs="?", help="dataset id (default: verify all)")

    tunnel_p = sub.add_parser("tunnel", help="stunnel tunnel commands")
    tunnel_sub = tunnel_p.add_subparsers(dest="command", required=True)
    _leaf(tunnel_sub, "start", "start the local tunnel and wait for readiness")
    _leaf(tunnel_sub, "stop", "stop the local tunnel and clean up secret files")
    _leaf(tunnel_sub, "status", "show tunnel process and readiness status")

    rustfs_p = sub.add_parser("rustfs", help="RustFS object storage commands")
    rustfs_sub = rustfs_p.add_subparsers(dest="command", required=True)
    _leaf(rustfs_sub, "check", "check configured RustFS bucket accessibility")
    _leaf(rustfs_sub, "buckets", "list RustFS buckets")

    migration_p = sub.add_parser("migration", help="Alembic migration commands")
    migration_sub = migration_p.add_subparsers(dest="command", required=True)
    _leaf(migration_sub, "current", "show current database revision")
    _leaf(migration_sub, "history", "show migration history")
    mig_up = _leaf(migration_sub, "upgrade", "upgrade database to a revision")
    mig_up.add_argument(
        "revision", nargs="?", default="head", help="target revision (default: head)"
    )
    mig_down = _leaf(migration_sub, "downgrade", "downgrade database to a revision")
    mig_down.add_argument(
        "revision",
        nargs="?",
        default="-1",
        help="target revision (default: -1, use 'base' for empty)",
    )
    return parser


def _load_settings() -> Settings:
    try:
        return load_settings()
    except ValidationError as exc:
        fields = sorted(
            {".".join(str(part) for part in item.get("loc", ())) for item in exc.errors()}
        )
        raise CLIError(f"Invalid configuration fields: {', '.join(fields)}", 2) from exc


def _config_check(args) -> CommandResult:
    settings = _load_settings()
    errors: list[str] = []
    warnings: list[str] = []
    pg = settings.postgres
    st = settings.stunnel
    rf = settings.rustfs
    if not pg.host or not pg.user or not pg.database:
        errors.append("postgres host/user/database must not be empty")
    if not (1 <= pg.port <= 65535):
        errors.append("postgres port must be between 1 and 65535")
    if not st.host or not st.pg_sni or not st.psk_identity:
        errors.append("stunnel host/pg_sni/psk_identity must not be empty")
    if not (1 <= st.port <= 65535) or not (1 <= st.local_pg_port <= 65535):
        errors.append("stunnel ports must be between 1 and 65535")
    if not rf.endpoint or not rf.endpoint.startswith(("http://", "https://")):
        errors.append("rustfs endpoint must be an http(s) URL")
    if not rf.bucket:
        errors.append("rustfs bucket must not be empty")
    if not pg.password:
        warnings.append("PGPASSWORD is not configured")
    if not st.psk_key:
        warnings.append("STUNNEL_PSK_KEY is not configured")
    if not rf.access_key or not rf.secret_key:
        warnings.append("RUSTFS credentials are not fully configured")
    payload = {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "postgres": pg.safe_summary(),
        "stunnel": {
            "host_configured": bool(st.host),
            "port_configured": 1 <= st.port <= 65535,
            "psk_identity_configured": bool(st.psk_identity),
            "psk_key_configured": bool(st.psk_key),
            "pg_sni_configured": bool(st.pg_sni),
            "local_pg_port": st.local_pg_port,
            "runtime_dir": st.runtime_dir,
            "binary": st.binary,
        },
        "rustfs": rf.safe_summary(),
    }
    lines = ["config: " + ("ok" if payload["ok"] else "invalid")]
    lines.extend(f"error: {item}" for item in errors)
    lines.extend(f"warning: {item}" for item in warnings)
    lines.append(
        "postgres: configured="
        f"{bool(pg.host and pg.user and pg.database)} "
        f"password_configured={bool(pg.password)}"
    )
    lines.append(
        f"stunnel: configured={bool(st.host and st.pg_sni and st.psk_identity)} "
        f"psk_key_configured={bool(st.psk_key)} local_port={st.local_pg_port}"
    )
    lines.append(
        f"rustfs: configured={bool(rf.endpoint and rf.bucket)} "
        f"credentials_configured={bool(rf.access_key and rf.secret_key)}"
    )
    return CommandResult(
        payload=payload, text="\n".join(lines), exit_code=0 if payload["ok"] else 1
    )


def _db_check(args) -> CommandResult:
    settings = _load_settings()
    started = time.monotonic()
    with Database(settings.postgres) as database:
        healthy = database.health_check()
    latency_ms = round((time.monotonic() - started) * 1000, 2)
    payload = {
        "ok": bool(healthy),
        "latency_ms": latency_ms,
        "target": settings.postgres.safe_summary(),
    }
    text = f"database: {'ok' if healthy else 'failed'} ({latency_ms} ms)"
    return CommandResult(payload=payload, text=text, exit_code=0 if healthy else 1)


def _db_inspect(args) -> CommandResult:
    settings = _load_settings()
    with Database(settings.postgres) as database:
        info = database.inspect()
    lines = [
        f"database: {info.get('database')}",
        f"user: {info.get('user')}",
        f"server_version: {info.get('server_version')}",
        f"schemas: {', '.join(info.get('schemas') or [])}",
    ]
    for schema, tables in (info.get("tables") or {}).items():
        lines.append(f"  {schema}: {', '.join(tables)}")
    return CommandResult(payload=info, text="\n".join(lines))


def _reference_list(args) -> CommandResult:
    registry = ReferenceRegistry()
    entries = registry.list_datasets(kind=args.kind)
    payload = {
        "count": len(entries),
        "datasets": [entry.model_dump(mode="json", exclude_none=True) for entry in entries],
    }
    lines = [
        f"{entry.id}\t{entry.kind.value}\t{entry.version}\t{entry.sha256}\t{entry.path}"
        for entry in entries
    ]
    if not lines:
        lines = ["no reference datasets registered"]
    return CommandResult(payload=payload, text="\n".join(lines))


def _reference_verify(args) -> CommandResult:
    registry = ReferenceRegistry()
    results = registry.verify(args.dataset_id)
    ok = all(result.ok for result in results)
    payload = {"ok": ok, "results": [result.to_dict() for result in results]}
    lines = [
        f"{result.dataset_id}: {'ok' if result.ok else 'FAILED'}"
        + (f" ({', '.join(result.errors)})" if result.errors else "")
        for result in results
    ]
    if not lines:
        lines = ["no reference datasets to verify"]
    return CommandResult(payload=payload, text="\n".join(lines), exit_code=0 if ok else 1)


def _tunnel(args) -> CommandResult:
    settings = _load_settings()
    manager = TunnelManager(TunnelConfig.from_settings(settings.stunnel))
    if args.command == "start":
        status = manager.start()
        return CommandResult(
            payload={"ok": True, **status.to_dict()},
            text=(
                f"tunnel started pid={status.pid} "
                f"local={status.local_host}:{status.local_port} ready={status.ready}"
            ),
        )
    if args.command == "stop":
        stopped = manager.stop()
        status = manager.status()
        return CommandResult(
            payload={"stopped": stopped, "status": status.to_dict()},
            text=f"tunnel stopped={stopped}",
        )
    status = manager.status()
    running_ready = status.running and status.ready
    return CommandResult(
        payload=status.to_dict(),
        text=(
            f"tunnel state={status.state} running={status.running} ready={status.ready} "
            f"pid={status.pid}"
        ),
        exit_code=0 if running_ready else 1,
    )


def _rustfs(args) -> CommandResult:
    settings = _load_settings()
    with RustFSClient(settings.rustfs) as client:
        if args.command == "check":
            health = client.check_bucket_health()
            payload = {
                "ok": health.ok,
                "bucket_configured": bool(health.bucket),
                "endpoint_configured": bool(health.endpoint),
                "config": settings.rustfs.safe_summary(),
            }
            return CommandResult(
                payload=payload,
                text=(
                    f"rustfs ok={health.ok} "
                    f"bucket_configured={bool(health.bucket)} "
                    f"endpoint_configured={bool(health.endpoint)}"
                ),
                exit_code=0 if health.ok else 1,
            )
        buckets = client.list_buckets()
    payload = {"count": len(buckets), "buckets": [bucket.to_dict() for bucket in buckets]}
    lines = [bucket.name for bucket in buckets] or ["no buckets"]
    return CommandResult(payload=payload, text="\n".join(lines))


def _migration(args) -> CommandResult:
    settings = _load_settings()
    manager = MigrationManager(settings.postgres)
    try:
        if args.command == "current":
            info = manager.current()
            payload = info
            text = (
                f"current={info['current']} heads={','.join(info['heads'])} "
                f"current_heads={','.join(info['current_heads']) or '-'}"
            )
            return CommandResult(payload=payload, text=text)
        if args.command == "history":
            revisions = manager.history()
            payload = {"revisions": revisions}
            lines = [
                f"{item['revision']}\t{'(head)' if item['is_head'] else ''}\t{item['doc'] or ''}"
                for item in revisions
            ]
            return CommandResult(payload=payload, text="\n".join(lines) or "no revisions")
        if args.command == "upgrade":
            manager.upgrade(args.revision)
            info = manager.current()
            return CommandResult(
                payload={"ok": True, "action": "upgrade", "revision": args.revision, **info},
                text=f"upgraded to {args.revision}; current={info['current']}",
            )
        if args.command == "downgrade":
            manager.downgrade(args.revision)
            info = manager.current()
            return CommandResult(
                payload={"ok": True, "action": "downgrade", "revision": args.revision, **info},
                text=f"downgraded to {args.revision}; current={info['current']}",
            )
    except Exception as exc:
        from alembic.util.exc import CommandError
        from sqlalchemy.exc import SQLAlchemyError

        from nooshare_core.database.exceptions import translate_database_error

        if isinstance(exc, SQLAlchemyError):
            raise CLIError(str(translate_database_error(exc)), 1) from exc
        if isinstance(exc, CommandError):
            message = str(exc)
            for secret in (
                settings.postgres.password,
                settings.stunnel.psk_key,
                settings.rustfs.secret_key,
                settings.rustfs.access_key,
            ):
                if secret:
                    message = message.replace(secret, "<redacted>")
            raise CLIError(f"Migration failed: {message}", 1) from exc
        raise
    raise CLIError(f"Unknown migration command: {args.command}", 2)


def _dispatch(args) -> CommandResult:
    if args.group == "config" and args.command == "check":
        return _config_check(args)
    if args.group == "db" and args.command == "check":
        return _db_check(args)
    if args.group == "db" and args.command == "inspect":
        return _db_inspect(args)
    if args.group == "reference" and args.command == "list":
        return _reference_list(args)
    if args.group == "reference" and args.command == "verify":
        return _reference_verify(args)
    if args.group == "tunnel":
        return _tunnel(args)
    if args.group == "rustfs":
        return _rustfs(args)
    if args.group == "migration":
        return _migration(args)
    raise CLIError("Unknown command", 2)


def _emit_error(message: str, *, json_mode: bool) -> None:
    if json_mode:
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), file=sys.stderr)
    else:
        print(f"error: {message}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 1
    json_mode = bool(getattr(args, "json_root", False) or getattr(args, "json_leaf", False))
    try:
        result = _dispatch(args)
    except CLIError as exc:
        _emit_error(str(exc), json_mode=json_mode)
        return exc.exit_code
    except ValidationError as exc:
        fields = sorted(
            {".".join(str(part) for part in item.get("loc", ())) for item in exc.errors()}
        )
        _emit_error(f"Invalid configuration fields: {', '.join(fields)}", json_mode=json_mode)
        return 2
    except (DatabaseError, StorageError, TunnelError, ReferenceDataError) as exc:
        _emit_error(str(exc) or type(exc).__name__, json_mode=json_mode)
        return 1
    except Exception as exc:  # pragma: no cover - last-resort sanitized error
        _emit_error(f"Unexpected error: {type(exc).__name__}", json_mode=json_mode)
        return 1
    if json_mode:
        print(json.dumps(result.payload, ensure_ascii=False, sort_keys=True, default=str))
    else:
        print(result.text)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
