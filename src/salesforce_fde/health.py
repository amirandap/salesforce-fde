"""Whether the work that nobody asks for is being done. An alarm says that something failed. This
also says that something did not even start, like a schedule that was turned off.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from .deliveries import Deliveries

# Hours that each one can be silent. The ones of every hour may miss one.
EXPECTED = {
    "pipeline_summary": 3,
    "renewal_radar": 3,
    "find_prospects": 3,
    "support_results": 3,
    "order_watch": 3,
    "commissions": 3,
    "find_meetings": 2,
    "find_cases": 2,
}


class Health:
    def __init__(self, deliveries: Deliveries, now: Callable[[], datetime] | None = None):
        self._kept = deliveries
        self._now = now or (lambda: datetime.now(UTC))

    def ran(self, job: str) -> None:
        if job in EXPECTED:
            self._kept.remember(f"ran {job}", self._now().isoformat(timespec="seconds"))

    def failed(self, job: str, error: BaseException) -> None:
        day = self._now().date()
        self._kept.count(f"failed {job} {day}")
        self._kept.remember(f"error {job} {day}", type(error).__name__)

    def report(self, jobs: list[str]) -> str:
        """Always says something, so a day without this message is a sign too."""
        now = self._now()
        problems = self._silent(now) + self._failures(jobs, now)
        if not problems:
            return "Everything ran in the last day and nothing failed."
        return "\n".join(["Needs a look:", *(f"  - {one}" for one in problems)])

    def _silent(self, now: datetime) -> list[str]:
        started = self._kept.recall("health since")
        self._kept.remember("health since", started or now.isoformat(timespec="seconds"))
        known = started and now - datetime.fromisoformat(started) > timedelta(hours=3)
        found = []
        for job, hours in EXPECTED.items():
            last = self._kept.recall(f"ran {job}")
            if not last:
                if known:
                    found.append(f"{_name(job)} has never run")
            elif now - (at := datetime.fromisoformat(last)) > timedelta(hours=hours):
                found.append(f"{_name(job)} has not run since {at:%Y-%m-%d %H:%M} UTC")
        return found

    def _failures(self, jobs: list[str], now: datetime) -> list[str]:
        """Yesterday and what goes of today, because a day has an hour in the middle."""
        found = []
        for job in jobs:
            for day in (now.date() - timedelta(days=1), now.date()):
                if times := self._kept.times(f"failed {job} {day}"):
                    error = self._kept.recall(f"error {job} {day}")
                    often = "once" if times == 1 else f"{times} times"
                    found.append(f"{_name(job)} failed {often} on {day}. Last error: {error}")
        return found


def _name(job: str) -> str:
    return job.replace("_", " ").capitalize()
