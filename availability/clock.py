"""One clock, one timestamp format: ISO-8601 UTC, second precision."""

from datetime import datetime, timezone


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
