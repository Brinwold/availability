"""The HTTP consumer of the availability engine.

``python3 -m webapp`` starts it. The only engine entry point used is
``availability.check_name`` -- this package owns transport, limits and
presentation, never a verdict rule.
"""

from .server import App, Handler, Server, Settings, make_server

__all__ = ["App", "Handler", "Server", "Settings", "make_server"]
__version__ = "1.0.0"
