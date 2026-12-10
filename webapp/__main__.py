"""``python3 -m webapp`` -- the service entry point.

Reads ``PORT`` (Railway sets it) and the ``AVAIL_*`` knobs, serves until
SIGTERM, and shuts down cleanly so a redeploy does not wait on a handler.
"""

from __future__ import annotations

import signal
import sys
import threading

from .server import App, make_server


def main(argv=None):
    app = App()
    settings = app.settings
    server = make_server(app)

    def shutdown(signum, frame):  # noqa: ARG001 - signal signature
        print(f"webapp: {signal.Signals(signum).name} received, shutting down",
              file=sys.stderr)
        # shutdown() blocks until serve_forever() returns, so it cannot run in
        # the thread that is inside serve_forever().
        threading.Thread(target=server.shutdown, daemon=True).start()

    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), shutdown)

    print(f"webapp: availability {settings.port} on {settings.host} "
          f"(burst {settings.capacity}, refill {settings.refill_per_min}/min, "
          f"{settings.max_concurrent_checks} concurrent checks)", file=sys.stderr)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
