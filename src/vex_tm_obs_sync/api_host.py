"""
Serve the vex-tm-bridge HTTP API from this process.

The API is the same server `python -m vex_tm_bridge` starts. It follows the
bridge engine the sync already owns, so another program can read Tournament
Manager status without opening a second UI-automation session.
"""

import logging
import threading
import time
from typing import Optional

import uvicorn
from vex_tm_bridge import get_bridge_engine
from vex_tm_bridge.base import BridgeEngine, Competition
from vex_tm_bridge.web import APIServer, create_app

logger = logging.getLogger(__name__)


class SharedBridgeAPI:
    """HTTP server bound to whichever bridge engine the sync is using."""

    def __init__(
        self,
        tm_host: str,
        competition: Competition,
        bind_host: str,
        bind_port: int,
    ) -> None:
        self.tm_host = tm_host
        self.bind_host = bind_host
        self.bind_port = bind_port
        # Never started. While the sync has no live session, fieldset routes hit
        # this engine and report that the bridge is not running.
        self._idle_engine = get_bridge_engine(competition, low_cpu_usage=True)
        self._api: APIServer = create_app(tm_host, self._idle_engine)
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Listen until stop() is called. A bind failure does not stop the sync."""
        config = uvicorn.Config(
            self._api.app,
            host=self.bind_host,
            port=self.bind_port,
            log_level="warning",
            access_log=False,
            loop="asyncio",
            http="h11",
            ws="none",
        )
        server = uvicorn.Server(config)
        self._server = server
        thread = threading.Thread(target=server.run, name="BridgeAPI", daemon=True)
        self._thread = thread
        thread.start()

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if server.started:
                logger.info(
                    "Sharing VEX TM bridge API at http://%s:%s/docs",
                    self.bind_host,
                    self.bind_port,
                )
                return
            if not thread.is_alive():
                break
            time.sleep(0.05)

        logger.error(
            "VEX TM bridge API did not start on %s:%s",
            self.bind_host,
            self.bind_port,
        )

    def use_engine(self, engine: Optional[BridgeEngine]) -> None:
        """Point API routes at the sync's current engine.

        Cached fieldsets belong to the previous engine. Drop them so the next
        request, and any open event stream, reads the session that is live now.
        """
        api = self._api
        if engine is None:
            api.engine = self._idle_engine
            api.fieldsets = {}
            return

        api.engine = engine
        api.competition = engine.competition
        api.web_server = engine.get_web_server(self.tm_host)
        logger.info("Bridge API is serving the current Tournament Manager session")
        # _get_fieldset() replaces the queue list the first time it sees a title.
        # Open event streams keep their queues and only the fieldset changes.
        active_titles = [
            title for title, queues in list(api.sse_connections.items()) if queues
        ]
        api.fieldsets = {}
        for title in active_titles:
            try:
                fieldset = engine.get_fieldset(title)
                api.fieldsets[title] = fieldset

                def on_overview_updated(
                    _fieldset: object,
                    overview: object,
                    fieldset_title: str = title,
                ) -> None:
                    api._broadcast_update(fieldset_title, overview)

                fieldset.overview_updated_event.add_listener(on_overview_updated)
            except Exception as error:
                logger.warning(
                    "Bridge API could not follow fieldset %s: %s", title, error
                )

    def serves(self, engine: Optional[BridgeEngine]) -> bool:
        """True when routes are currently bound to this engine instance."""
        return self._api.engine is engine

    def stop(self) -> None:
        """Stop the HTTP server without stopping the bridge engine.

        APIServer.stop() joins the monitor thread. That join can block inside
        SendMessage, and the sync already decides when the engine is released.
        """
        server = self._server
        thread = self._thread
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(2.0)
