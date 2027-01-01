"""What every function reads from AWS: credentials, the team's settings and who someone is."""

import json
import os
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .config import ConfigError
from .operating import SettingsTable

# Variable that names each secret, and where each of its keys ends up.
_SECRETS = {
    "SF_SECRET_ARN": {"client_id": "SF_CLIENT_ID", "client_secret": "SF_CLIENT_SECRET"},
    "SLACK_SECRET_ARN": {"token": "SLACK_TOKEN"},
    "STRIPE_SECRET_ARN": {"key": "STRIPE_KEY"},
    "SLACK_SIGNING_SECRET_ARN": {"signing_secret": "SLACK_SIGNING_SECRET"},
}


def with_secret(
    env: Mapping[str, str], secrets: Any = None, source: str = "SF_SECRET_ARN"
) -> dict[str, str]:
    """Complete the environment with the secret named in `source`, if there is one."""
    keys = _SECRETS[source]
    arn = env.get(source)
    if not arn:
        return dict(env)
    try:
        client = secrets or boto3.client("secretsmanager")
        values = json.loads(client.get_secret_value(SecretId=arn)["SecretString"])
        return {**env, **{name: values[key] for key, name in keys.items()}}
    except ClientError as error:
        raise ConfigError(f"Could not read {source}: {error.response['Error']['Code']}") from None
    except BotoCoreError as error:
        raise ConfigError(f"Could not read {source}: {type(error).__name__}") from None
    except (KeyError, TypeError, ValueError):
        # The original error can quote the secret, so it stops here.
        raise ConfigError(f"{source} must hold JSON with {' and '.join(keys)}") from None


def operating_settings() -> SettingsTable:
    return SettingsTable(boto3.resource("dynamodb").Table(os.environ["SETTINGS_TABLE"]))


def model_cost(operation: str, start: datetime, end: datetime) -> float | None:
    """Dollars that one kind of call to the model took, or None when nothing was recorded."""
    if not (namespace := os.environ.get("METRICS_NAMESPACE")):
        return None
    found = boto3.client("cloudwatch").get_metric_statistics(
        Namespace=namespace,
        MetricName="cost_usd",
        Dimensions=[{"Name": "operation", "Value": f"model.{operation}"}],
        StartTime=start,
        EndTime=end,
        Period=86400,
        Statistics=["Sum"],
    )
    days = [point["Sum"] for point in found["Datapoints"]]
    return round(sum(days), 2) if days else None


def email_of(user: str) -> str:
    """The access token only carries an opaque user id. People recognize an email."""
    pool = os.environ.get("USER_POOL_ID")
    if not pool:
        return user
    identity = boto3.client("cognito-idp")
    try:
        found = identity.admin_get_user(UserPoolId=pool, Username=user)
    except identity.exceptions.UserNotFoundException:
        return user
    return next((a["Value"] for a in found["UserAttributes"] if a["Name"] == "email"), user)
