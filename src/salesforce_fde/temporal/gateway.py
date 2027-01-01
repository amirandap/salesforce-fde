"""The two addresses that Slack calls, for a deployment without API Gateway."""

import contextlib

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from .. import change_functions, functions

MOST_BYTES = 200_000


def _route(path: str, function) -> Route:
    async def answer(request: Request) -> Response:
        body = b""
        async for part in request.stream():
            body += part
            if len(body) > MOST_BYTES:
                return Response(status_code=413)
        with contextlib.suppress(UnicodeDecodeError):
            event = {"headers": dict(request.headers), "body": body.decode()}
            if "x-slack-signature" not in event["headers"]:
                return Response(status_code=401)
            answer = await run_in_threadpool(function, event, None)
            return PlainTextResponse(answer.get("body", ""), answer["statusCode"])
        return Response(status_code=400)

    return Route(path, answer, methods=["POST"])


def app() -> Starlette:
    return Starlette(
        routes=[
            _route("/slack/actions", change_functions.decision),
            _route("/slack/events", functions.questions),
            Route("/health", lambda request: PlainTextResponse("ok")),
        ]
    )
