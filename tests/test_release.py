import json

import pytest

from scripts.release import AT_ONCE, release


class Aws:
    """Lambda and CodeDeploy, as far as a release needs them."""

    def __init__(self, functions, fails=()):
        self.functions, self.fails = functions, fails
        self.deployments = []

    def get_paginator(self, operation):
        self.operation = operation
        return self

    def paginate(self, applicationName=None, FunctionName=None):
        if applicationName:
            return [{"deploymentGroups": [name]} for name in self.functions]
        versions = [{"Version": str(n)} for n in range(1, self.functions[FunctionName][1] + 1)]
        return [{"Versions": [{"Version": "$LATEST"}]}, {"Versions": versions}]

    def get_alias(self, FunctionName, Name):
        assert Name == "live"
        return {"FunctionVersion": str(self.functions[FunctionName][0])}

    def create_deployment(self, revision, **request):
        spec = json.loads(revision["appSpecContent"]["content"])
        properties = spec["Resources"][0]["function"]["Properties"]
        assert properties["Name"] == request["deploymentGroupName"]
        move = (properties["Name"], properties["CurrentVersion"], properties["TargetVersion"])
        self.deployments.append((*move, request.get("deploymentConfigName")))
        self.looks = 0
        return {"deploymentId": str(len(self.deployments) - 1)}

    def get_deployment(self, deploymentId):
        self.looks += 1
        if self.looks < 3:
            return {"deploymentInfo": {"status": "InProgress"}}
        name, *_ = self.deployments[int(deploymentId)]
        if name in self.fails:
            why = {"message": "One or more alarms have been activated"}
            return {"deploymentInfo": {"status": "Stopped", "errorInformation": why}}
        return {"deploymentInfo": {"status": "Succeeded"}}


@pytest.fixture
def waits():
    return []


def test_only_functions_with_a_new_version_move(waits):
    aws = Aws({"mcp": (9, 10), "jobs": (4, 4)})
    assert release("app", aws, aws, waits.append)
    assert aws.deployments == [("mcp", "9", "10", None)]
    assert waits


def test_nothing_to_do(waits):
    aws = Aws({"mcp": (2, 2)})
    assert release("app", aws, aws, waits.append)
    assert aws.deployments == []


def test_when_one_goes_back_the_finished_ones_follow(waits, capsys):
    aws = Aws({"mcp": (1, 2), "jobs": (3, 5), "writer": (1, 1)}, fails=["mcp"])
    assert not release("app", aws, aws, waits.append)
    assert aws.deployments[2:] == [("jobs", "5", "3", AT_ONCE)]
    assert "alarms have been activated" in capsys.readouterr().out
