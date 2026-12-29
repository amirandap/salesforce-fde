"""Salesforce credentials kept in AWS Secrets Manager."""

import json
from collections.abc import Mapping
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .config import ConfigError

_KEYS = {"client_id": "SF_CLIENT_ID", "client_secret": "SF_CLIENT_SECRET"}


def with_secret(env: Mapping[str, str], secrets: Any = None) -> dict[str, str]:
    """Complete the environment with the secret named in SF_SECRET_ARN, if there is one."""
    arn = env.get("SF_SECRET_ARN")
    if not arn:
        return dict(env)
    try:
        client = secrets or boto3.client("secretsmanager")
        values = json.loads(client.get_secret_value(SecretId=arn)["SecretString"])
        return {**env, **{name: values[key] for key, name in _KEYS.items()}}
    except ClientError as error:
        raise ConfigError(
            f"Could not read SF_SECRET_ARN: {error.response['Error']['Code']}"
        ) from None
    except BotoCoreError as error:
        raise ConfigError(f"Could not read SF_SECRET_ARN: {type(error).__name__}") from None
    except (KeyError, TypeError, ValueError):
        # The original error can quote the secret, so it stops here.
        raise ConfigError(f"SF_SECRET_ARN must hold JSON with {' and '.join(_KEYS)}") from None
