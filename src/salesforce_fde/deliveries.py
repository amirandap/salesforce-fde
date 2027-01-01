"""Remembers what was sent, so a retry never repeats a message.

A message is claimed before it is sent. If Slack refuses it, the claim is dropped and a retry sends
it. If the answer never came, nobody knows whether it arrived: the claim stays, the error is
reported and the message is not sent again.
"""

import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError

from .slack import SlackError

KEEP_DAYS = 30


class Deliveries:
    def __init__(self, table: Any):
        self._table = table

    def count(self, key: str) -> int:
        """Adds one to a counter and returns how many there are."""
        counted = self._table.update_item(
            Key={"id": key},
            UpdateExpression="ADD times :one SET expires_at = :end",
            ExpressionAttributeValues={":one": 1, ":end": int(time.time()) + KEEP_DAYS * 86400},
            ReturnValues="UPDATED_NEW",
        )
        return int(counted["Attributes"]["times"])

    def times(self, key: str) -> int:
        found = self._table.get_item(Key={"id": key}, ConsistentRead=True)
        return int(found.get("Item", {}).get("times", 0))

    def has(self, key: str) -> bool:
        return "Item" in self._table.get_item(Key={"id": key}, ConsistentRead=True)

    def recall(self, key: str) -> str | None:
        """What was remembered, unless it was forgotten since."""
        found = self._table.get_item(Key={"id": key}, ConsistentRead=True)
        return found.get("Item", {}).get("value")

    def remember(self, key: str, value: str) -> None:
        """For KEEP_DAYS. Something that is still true is remembered again on each run."""
        end = int(time.time()) + KEEP_DAYS * 86400
        self._table.put_item(Item={"id": key, "value": value, "expires_at": end})

    def forget(self, key: str) -> None:
        self._table.delete_item(Key={"id": key})

    def once(self, key: str, send: Callable[[], Any]) -> bool:
        """Returns False when it was already sent."""
        item = {"id": key, "expires_at": int(time.time()) + KEEP_DAYS * 86400}
        try:
            self._table.put_item(Item=item, ConditionExpression="attribute_not_exists(id)")
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        try:
            send()
        except SlackError as error:
            if error.refused:
                self._table.delete_item(Key={"id": key})
            raise
        return True
