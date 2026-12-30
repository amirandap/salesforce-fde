"""Move traffic to the newest version of every function, through CodeDeploy.

    python scripts/release.py APPLICATION

Terraform publishes versions, this makes them live. CodeDeploy shifts the traffic at the pace of
the environment and goes back on its own when the alarm of a function rings. The functions of a
release belong together, so if one goes back the ones that finished go back too.
"""

import json
import sys
import time
from typing import Any

import boto3

ALIAS = "live"
EVERY = 10  # seconds between two looks
AT_ONCE = "CodeDeployDefault.LambdaAllAtOnce"
OVER = ("Succeeded", "Failed", "Stopped")


def release(application: str, codedeploy: Any, functions: Any, wait=time.sleep) -> bool:
    names = _pages(
        codedeploy, "list_deployment_groups", "deploymentGroups", applicationName=application
    )
    moves = {}
    for name in names:
        before, after = _live(functions, name), _newest(functions, name)
        if before != after:
            moves[name] = (before, after)
    if not moves:
        print("Every function already runs its newest version")
        return True

    results = _shift(codedeploy, application, moves, wait)
    if all(results.values()):
        return True
    finished = {name: moves[name][::-1] for name, done in results.items() if done}
    if finished:
        print("Going back with the functions that had finished")
        _shift(codedeploy, application, finished, wait, deploymentConfigName=AT_ONCE)
    return False


def _shift(codedeploy: Any, application: str, moves: dict, wait, **options) -> dict[str, bool]:
    started = {}
    for name, (before, after) in moves.items():
        print(f"{name}: {before} -> {after}")
        started[name] = codedeploy.create_deployment(
            applicationName=application,
            deploymentGroupName=name,
            revision={
                "revisionType": "AppSpecContent",
                "appSpecContent": {"content": _appspec(name, before, after)},
            },
            **options,
        )["deploymentId"]
    results = {}
    while started.keys() - results.keys():
        for name, deployment_id in started.items():
            if name in results:
                continue
            found = codedeploy.get_deployment(deploymentId=deployment_id)["deploymentInfo"]
            if found["status"] in OVER:
                results[name] = found["status"] == "Succeeded"
                reason = found.get("errorInformation", {}).get("message", "")
                print(f"{name}: {found['status'].lower()} {reason}".rstrip())
        if started.keys() - results.keys():
            wait(EVERY)
    return results


def _appspec(name: str, before: str, after: str) -> str:
    properties = {"Name": name, "Alias": ALIAS, "CurrentVersion": before, "TargetVersion": after}
    function = {"Type": "AWS::Lambda::Function", "Properties": properties}
    return json.dumps({"version": 0.0, "Resources": [{"function": function}]})


def _live(functions: Any, name: str) -> str:
    return functions.get_alias(FunctionName=name, Name=ALIAS)["FunctionVersion"]


def _newest(functions: Any, name: str) -> str:
    versions = _pages(functions, "list_versions_by_function", "Versions", FunctionName=name)
    return max((v["Version"] for v in versions if v["Version"] != "$LATEST"), key=int)


def _pages(client: Any, operation: str, key: str, **arguments) -> list:
    pages = client.get_paginator(operation).paginate(**arguments)
    return [item for page in pages for item in page[key]]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    done = release(sys.argv[1], boto3.client("codedeploy"), boto3.client("lambda"))
    raise SystemExit(0 if done else 1)
