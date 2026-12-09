"""Container healthcheck: ``GET /healthz`` on the local port.

Kept as a module rather than a ``python -c`` one-liner in the Dockerfile so it
can be read, tested and run without shell quoting. It deliberately bypasses any
proxy environment variables: localhost is never behind one.
"""

from __future__ import annotations

import os
import sys
import urllib.request


def main():
    port = os.environ.get("PORT") or "8080"
    url = f"http://127.0.0.1:{port}/healthz"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=4) as response:
            if response.status == 200:
                return 0
            print(f"healthcheck: /healthz answered {response.status}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - any failure is an unhealthy container
        print(f"healthcheck: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
