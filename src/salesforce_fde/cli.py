"""Command line: serve the tools or print the pipeline report."""

import argparse
import os
import sys
from functools import lru_cache

import uvicorn

from . import pipeline
from .auth import AuthError
from .aws import with_secret
from .client import SalesforceClient, SalesforceError
from .config import ConfigError, Settings
from .http import RemoteSettings, build_app
from .server import build_server


@lru_cache(maxsize=1)
def connect() -> SalesforceClient:
    return SalesforceClient.from_settings(lambda: Settings.from_env(with_secret(os.environ)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="salesforce-fde", description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("stdio", help="serve one local MCP client (default)")
    http = commands.add_parser("http", help="serve remote clients, access token required")
    http.add_argument("--host", default="127.0.0.1")
    http.add_argument("--port", type=int, default=8000)
    report = commands.add_parser("report", help="print the open deals that need attention")
    report.add_argument("--owner", help="any part of the owner's name")
    options = parser.parse_args(argv)

    try:
        rules = pipeline.Rules.from_env(os.environ)
        if options.command == "report":
            print(pipeline.summary(pipeline.review(connect(), rules, options.owner)))
        elif options.command == "http":
            app = build_app(connect, RemoteSettings.from_env(os.environ), rules)
            uvicorn.run(app, host=options.host, port=options.port)
        else:
            build_server(connect, rules).run("stdio")
    except (AuthError, ConfigError, SalesforceError) as error:
        print(f"salesforce-fde: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
