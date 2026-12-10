"""One clock, one timestamp format: ISO-8601 UTC, second precision."""

from datetime import datetime, timezone


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso(epoch):
    """Render an epoch timestamp in the one format this tool emits."""
    return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
