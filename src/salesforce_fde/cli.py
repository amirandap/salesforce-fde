"""Command line: serve the tools, print the pipeline report, or run the Temporal processes."""

import argparse
import asyncio
import json
import os
import sys
from functools import lru_cache

import uvicorn

from . import pipeline
from .auth import AuthError
from .aws import operating_settings, with_secret
from .client import SalesforceClient, SalesforceError
from .config import ConfigError, Settings
from .engine import engine
from .http import RemoteSettings, build_app
from .operating import InvalidSettings
from .server import build_server


@lru_cache(maxsize=1)
def connect(seconds: float = 20) -> SalesforceClient:
    return SalesforceClient.from_settings(
        lambda: Settings.from_env(with_secret(os.environ)), seconds
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="salesforce-fde", description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("stdio", help="serve one local MCP client (default)")
    http = commands.add_parser("http", help="serve remote clients, access token required")
    http.add_argument("--host", default="127.0.0.1")
    http.add_argument("--port", type=int, default=8000)
    report = commands.add_parser("report", help="print the open deals that need attention")
    report.add_argument("--owner", help="any part of the owner's name")
    team = commands.add_parser("settings", help="print the team's settings, or save a JSON file")
    team.add_argument("file", nargs="?", type=argparse.FileType())
    commands.add_parser("setup", help="Temporal: create the tables and the schedules")
    worker = commands.add_parser("worker", help="Temporal: take work from one queue")
    worker.add_argument("queue", choices=["approvals", "jobs", "writer"])
    slack = commands.add_parser("slack", help="Temporal: receive what happens in Slack")
    slack.add_argument("--host", default="127.0.0.1")
    slack.add_argument("--port", type=int, default=8080)
    options = parser.parse_args(argv)

    try:
        rules = pipeline.Rules.from_env(os.environ)
        if options.command == "report":
            print(pipeline.summary(pipeline.review(connect(), rules, options.owner)))
        elif options.command == "http":
            app = build_app(connect, RemoteSettings.from_env(os.environ), *_team_rules(rules))
            uvicorn.run(app, host=options.host, port=options.port)
        elif options.command == "settings":
            _settings(options.file)
        elif options.command == "setup":
            from .temporal import worker as processes

            asyncio.run(processes.setup())
        elif options.command == "worker":
            from .temporal import worker as processes

            asyncio.run(processes.serve(options.queue))
        elif options.command == "slack":
            from .temporal import gateway

            uvicorn.run(gateway.app(), host=options.host, port=options.port)
        else:
            build_server(connect, *_team_rules(rules)).run("stdio")
    except ImportError as error:
        if (error.name or "").split(".")[0] != "temporalio":
            raise
        print("salesforce-fde: install salesforce-fde[temporal] to use Temporal", file=sys.stderr)
        return 1
    except InvalidSettings as error:
        for field, problem in error.fields.items():
            print(f"salesforce-fde: {field}: {problem}", file=sys.stderr)
        return 1
    except (AuthError, ConfigError, SalesforceError) as error:
        print(f"salesforce-fde: {error}", file=sys.stderr)
        return 1
    return 0


def _team_rules(rules: pipeline.Rules) -> tuple:
    """Changes can be proposed from here only with Temporal. On AWS the MCP function does it."""
    if os.environ.get("WORKFLOW_ENGINE") != "temporal":
        return (rules,)
    chosen = operating_settings().current()
    workflow = engine().workflow(chosen.approval_hours) if chosen.approvals_enabled else None
    return chosen.rules, workflow


def _settings(file) -> None:
    table = operating_settings()
    if file:
        try:
            values = json.load(file)
        except ValueError:
            raise ConfigError(f"{file.name} is not JSON") from None
        latest = table.history(1)
        who = os.environ.get("USER", "command line")
        table.save(values, latest[0]["version"] if latest else 0, who)
    print(table.current().model_dump_json(indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
