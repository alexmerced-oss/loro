"""`loro audit`: audit delivery, verification, metrics, and collection."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from loro_agent.audit import verify_jsonl_audit
from loro_agent.audit.collector import (
    AuditCollector,
    AuditCollectorError,
    serve_audit_collector,
    token_from_environment,
)
from loro_agent.audit.metrics import OperationalMetrics
from loro_agent.cli._common import _audit, console
from loro_agent.cli.ops import (
    audit_query as ops_audit_query,
)
from loro_agent.cli.ops import (
    audit_report_command as ops_audit_report,
)
from loro_agent.config import (
    load_config,
)

audit_app = typer.Typer(help="Inspect and flush audit delivery.")


audit_app.command("query")(ops_audit_query)
audit_app.command("report")(ops_audit_report)


@audit_app.command("doctor")
def audit_doctor() -> None:
    """Validate audit schema, sink configuration, credentials, and buffer state."""
    diagnostic = _audit().doctor()
    console.print_json(data=diagnostic)
    raise typer.Exit(code=0 if diagnostic["ok"] else 1)


@audit_app.command("flush")
def audit_flush() -> None:
    """Retry delivery of events retained in the external-sink buffer."""
    try:
        result = _audit().flush()
    except RuntimeError as error:
        raise typer.BadParameter(str(error)) from error
    console.print_json(
        data={
            "attempted": result.attempted,
            "delivered": result.delivered,
            "remaining": result.remaining,
        }
    )
    raise typer.Exit(code=0 if result.remaining == 0 else 1)


@audit_app.command("verify")
def audit_verify(
    anchor: Annotated[
        str | None,
        typer.Option(
            "--anchor",
            help="Expected externally stored final SHA-256 event hash.",
        ),
    ] = None,
) -> None:
    """Verify the local JSONL audit hash chain and optional external anchor."""
    config = load_config().audit
    if config.sink != "jsonl":
        raise typer.BadParameter("Local hash verification requires the JSONL audit sink.")
    result = verify_jsonl_audit(config.path, expected_final_hash=anchor)
    console.print_json(data=result.__dict__)
    raise typer.Exit(code=0 if result.ok else 1)


@audit_app.command("metrics")
def audit_metrics() -> None:
    """Render content-free operational metrics in Prometheus text format."""
    config = load_config().audit
    if not config.metrics_enabled:
        raise typer.BadParameter("Operational metrics are disabled in audit configuration.")
    try:
        console.print(OperationalMetrics(config.metrics_path).prometheus(), end="")
    except RuntimeError as error:
        raise typer.BadParameter(str(error)) from error


@audit_app.command("collect")
def audit_collect(
    path: Annotated[
        Path,
        typer.Option("--path", help="SQLite collector database path."),
    ] = Path("~/.local/state/loro/audit-collector.sqlite3"),
    token_env: Annotated[
        str,
        typer.Option("--token-env", help="Environment variable containing the bearer token."),
        # This is an environment variable name, not a credential.
    ] = "LORO_AUDIT_COLLECTOR_TOKEN",  # nosec B107
    host: Annotated[str, typer.Option("--host", help="Collector bind host.")] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", min=1, max=65535, help="Collector bind port."),
    ] = 8788,
    max_body_bytes: Annotated[
        int,
        typer.Option("--max-body-bytes", min=1024, help="Maximum accepted request body."),
    ] = 5_000_000,
) -> None:
    """Run the reference authenticated, deduplicating audit collector."""
    try:
        collector = AuditCollector(
            path,
            token_from_environment(token_env),
            max_body_bytes=max_body_bytes,
        )
    except (AuditCollectorError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    console.print(f"Audit collector listening on http://{host}:{port}")
    serve_audit_collector(collector, host=host, port=port)


@audit_app.command("collector-verify")
def audit_collector_verify(
    path: Annotated[
        Path,
        typer.Option("--path", help="SQLite collector database path."),
    ] = Path("~/.local/state/loro/audit-collector.sqlite3"),
) -> None:
    """Verify the reference collector's durable hash chain."""
    expanded = path.expanduser()
    if not expanded.exists():
        raise typer.BadParameter(f"Audit collector database does not exist: {expanded}")
    try:
        result = AuditCollector(expanded, "verification-only").verify()
    except (AuditCollectorError, ValueError, OSError) as error:
        raise typer.BadParameter(str(error)) from error
    console.print_json(data=result.__dict__)
    raise typer.Exit(code=0 if result.ok else 1)


@audit_app.command("export")
def audit_export(
    format: Annotated[
        str, typer.Option("--format", help="ocsf (OCSF 1.3 JSON lines) or cef (ArcSight CEF).")
    ] = "ocsf",
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="File to write; stdout when omitted.")
    ] = None,
    since: Annotated[
        str | None, typer.Option("--since", help="Only events at or after this ISO-8601 time.")
    ] = None,
) -> None:
    """Convert the local audit log to OCSF JSON or CEF lines for a SIEM.

    Example: loro audit export --format cef --since 2026-09-01T00:00:00Z -o loro.cef

    Live forwarding over syslog is configured with [audit.forward]; this command backfills.
    """

    import json
    from datetime import datetime

    from loro_agent.audit.forwarding import render

    if format not in {"ocsf", "cef"}:
        raise typer.BadParameter("--format must be ocsf or cef.")
    lower = None
    if since:
        try:
            lower = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError as error:
            raise typer.BadParameter("--since must be an ISO-8601 timestamp.") from error
    path = Path(load_config().audit.path).expanduser()
    if not path.exists():
        raise typer.BadParameter(f"No audit log at {path}. Check `loro audit doctor`.")
    lines: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as error:
            raise typer.BadParameter(
                "The audit log contains invalid JSON; run `loro audit verify`."
            ) from error
        if lower is not None:
            try:
                stamp = datetime.fromisoformat(str(event.get("timestamp")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if stamp < lower:
                continue
        lines.append(render(event, format))
    text = "\n".join(lines) + ("\n" if lines else "")
    if output is None:
        typer.echo(text, nl=False)
        return
    output.write_text(text, encoding="utf-8")
    console.print(f"Wrote {len(lines)} {format.upper()} event(s) to {output}", highlight=False)
