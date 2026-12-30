"""Results of each run in S3, where Athena reads them, and the baseline a release has to meet."""

import json
from typing import Any

from botocore.exceptions import ClientError

BASELINE = "baseline.json"


def rates(results: list[dict]) -> dict[str, float]:
    """Share of cases that passed, by suite."""
    suites: dict[str, list[bool]] = {}
    for result in results:
        suites.setdefault(result["suite"], []).append(result["passed"])
    return {suite: round(sum(passed) / len(passed), 3) for suite, passed in suites.items()}


def judge(
    now: dict[str, float], before: dict[str, float], minimum: float, tolerance: float
) -> list[str]:
    """Why these results are not good enough, or nothing."""
    problems = []
    for suite, rate in now.items():
        floor = max(minimum, before.get(suite, 0) - tolerance)
        if rate < floor:
            problems.append(f"{suite} passed {rate:.0%} and needs {floor:.0%}")
    missing = sorted(before.keys() - now.keys())
    return problems + [f"{suite} did not run" for suite in missing]


class History:
    def __init__(self, bucket: str, s3: Any):
        self._bucket = bucket
        self._s3 = s3

    def add(self, results: list[dict], commit: str) -> str:
        """One file per run, in the folder of its day."""
        ran_at = results[0]["ran_at"]
        key = f"results/day={ran_at[:10]}/{ran_at[11:19].replace(':', '')}-{commit}.jsonl"
        self._put(key, "\n".join(json.dumps(_row(result, commit)) for result in results) + "\n")
        return key

    def baseline(self) -> dict[str, float]:
        """Rates of the last release that went live. Empty before the first."""
        try:
            saved = self._s3.get_object(Bucket=self._bucket, Key=BASELINE)
        except ClientError as error:
            if error.response["Error"]["Code"] == "NoSuchKey":
                return {}
            raise
        return json.loads(saved["Body"].read())["rates"]

    def accept(self, key: str) -> None:
        """Make a saved run the baseline."""
        saved = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"].read().decode()
        results = [json.loads(line) for line in saved.splitlines()]
        self._put(BASELINE, json.dumps({"run": key, "rates": rates(results)}))

    def _put(self, key: str, body: str) -> None:
        self._s3.put_object(
            Bucket=self._bucket, Key=key, Body=body.encode(), ContentType="application/json"
        )


def _row(result: dict, commit: str) -> dict:
    """Flat, and without the names that SQL reserves."""
    row = {"commit_id": commit, **result, "case_id": result["case"]}
    del row["case"]
    return {
        name: json.dumps(value) if isinstance(value, dict | list) else value
        for name, value in row.items()
        if value is not None
    }
