"""
OBS and VEX Tournament Manager synchronization logic.
"""

import logging
import threading
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from obsws_python import EventClient, ReqClient
from vex_tm_bridge import get_bridge_engine
from vex_tm_bridge.base import (
    BridgeEngine,
    Fieldset,
    FieldsetAudienceDisplay,
    FieldsetOverview,
    FieldsetState,
)

try:
    from .api_host import SharedBridgeAPI
    from .config import Config
except ImportError:
    # When running as PyInstaller executable, use absolute imports
    from vex_tm_obs_sync.api_host import SharedBridgeAPI
    from vex_tm_obs_sync.config import Config

logger = logging.getLogger(__name__)

# How often to check that OBS and Tournament Manager are still usable.
HEALTH_INTERVAL_SECONDS = 3.0
# How often to read the visible Match Field Set controls directly.
PANEL_POLL_SECONDS = 0.5
# Wait after a failed reconnect before trying again.
RECONNECT_BACKOFF_SECONDS = 5.0
# A UI or WebSocket call that takes longer than this is treated as a dead session.
CALL_TIMEOUT_SECONDS = 2.0
# How long a requested audience display may take to show up as checked.
DISPLAY_CONFIRM_SECONDS = 0.5

# Child controls cached by vex-tm-bridge. Schedule regeneration keeps the
# Match Field Set window but replaces these handles.
_CACHED_CONTROL_ATTRS = (
    "_field_select",
    "_match_timer_control",
    "_match_state_control",
    "_match_on_field_control",
    "_saved_match_results_control",
    "_play_sounds_checkbox",
    "_show_results_automatically_checkbox",
    "_end_early_button",
)

_FIELD_DISPLAYS = {
    FieldsetAudienceDisplay.Intro.name,
    FieldsetAudienceDisplay.InMatch.name,
}

# Win32 messages. SendMessageTimeout returns (succeeded, message_result).
_BM_GETCHECK = 0x00F0
_BST_CHECKED = 1
_CB_GETCOUNT = 0x0146
_CB_GETCURSEL = 0x0147
_CB_ERR = 0xFFFFFFFF
_SMTO_ABORTIFHUNG = 0x0002


class VisibleFieldsetPanel(NamedTuple):
    """Audience display and field read from the visible Match Field Set controls."""

    display_name: str
    field_id: Optional[int]
    button_hwnds: Dict[FieldsetAudienceDisplay, int]
    combo_hwnd: Optional[int]


def _message_result(hwnd: int, message: int) -> Optional[int]:
    """Send a message that gives up if Tournament Manager is not pumping."""
    import win32gui

    try:
        result = win32gui.SendMessageTimeout(
            hwnd, message, 0, 0, _SMTO_ABORTIFHUNG, 200
        )
    except Exception:
        return None
    if not isinstance(result, tuple) or len(result) < 2 or not result[0]:
        return None
    return int(result[1])


def _selected_combo_index(hwnd: int) -> Optional[int]:
    """Return the selected row, or None when the combo has no selection.

    An empty combo, such as Display Options with no items, answers the
    selection query with CB_ERR. That is not a field id.
    """
    count = _message_result(hwnd, _CB_GETCOUNT)
    index = _message_result(hwnd, _CB_GETCURSEL)
    if count is None or index is None or count <= 0:
        return None
    if 0 <= index < count:
        return index
    return None


def read_visible_fieldset_panel(
    title: str, competition: Any
) -> Optional[VisibleFieldsetPanel]:
    """Read the checked audience display from visible controls only.

    Regenerating the match schedule can leave the previous buttons alive but
    hidden. Those hidden windows still answer check-state queries, so the
    bridge keeps reporting the old display. The visible control is the one
    the operator is actually clicking.
    """
    import win32gui

    parent = win32gui.FindWindow(None, title)
    if not parent:
        return None

    displays = {
        display.ui_name: display
        for display in FieldsetAudienceDisplay
        if display.available_for(competition)
    }
    visible_buttons: Dict[str, List[int]] = {ui_name: [] for ui_name in displays}
    # Child order. The field selector is the combo after the Field button.
    # A later combo belongs to Display Options and has no items.
    ordered_controls: List[Tuple[str, int]] = []

    def visit(hwnd: int, _: Any) -> bool:
        try:
            class_name = win32gui.GetClassName(hwnd)
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if class_name == "Button":
                text = win32gui.GetWindowText(hwnd).replace("&", "")
                if text == "Field":
                    ordered_controls.append(("field", hwnd))
                if text in visible_buttons:
                    visible_buttons[text].append(hwnd)
            elif class_name == "ComboBox":
                ordered_controls.append(("combo", hwnd))
        except Exception:
            return True
        return True

    try:
        win32gui.EnumChildWindows(parent, visit, None)
    except Exception:
        return None

    checked: Optional[FieldsetAudienceDisplay] = None
    button_hwnds: Dict[FieldsetAudienceDisplay, int] = {}
    for ui_name, display in displays.items():
        hwnds = visible_buttons.get(ui_name) or []
        if not hwnds:
            continue
        chosen = hwnds[-1]
        for hwnd in hwnds:
            if _message_result(hwnd, _BM_GETCHECK) == _BST_CHECKED:
                chosen = hwnd
                checked = display
                break
        button_hwnds[display] = chosen

    if checked is None:
        return None

    combo_hwnd: Optional[int] = None
    after_field_button = False
    for kind, hwnd in ordered_controls:
        if kind == "field":
            after_field_button = True
            continue
        if kind == "combo" and after_field_button:
            combo_hwnd = hwnd
            break
    if combo_hwnd is None:
        for kind, hwnd in ordered_controls:
            if kind == "combo" and _selected_combo_index(hwnd) is not None:
                combo_hwnd = hwnd
                break
    field_id = _selected_combo_index(combo_hwnd) if combo_hwnd is not None else None

    return VisibleFieldsetPanel(checked.name, field_id, button_hwnds, combo_hwnd)


class OBSTMSync:
    """Main synchronization class for OBS and VEX Tournament Manager."""

    def __init__(self, config: Config) -> None:
        """Initialize the sync application."""
        self.config = config
        self.obs_client: Optional[ReqClient] = None
        self.obs_event_client: Optional[EventClient] = None
        self.bridge_engine: Optional[BridgeEngine] = None
        self.fieldset: Optional[Fieldset] = None
        self.running = False

        # Create mapping dictionaries for quick lookups
        self.field_scenes: List[str] = [
            mapping.obs_scene for mapping in config.field_scene_mappings
        ]
        self.obs_to_tm: Dict[str, str] = {
            mapping.obs_scene: mapping.tm_display
            for mapping in config.other_scene_mappings
        }
        self.tm_to_obs: Dict[str, str] = {
            mapping.tm_display: mapping.obs_scene
            for mapping in config.other_scene_mappings
        }

        # Keep track of last known states to avoid infinite loops.
        # Field id is part of the TM signature: Intro/In-Match stay on the same
        # display when the operator changes fields or regenerates the schedule.
        self.last_obs_scene: Optional[str] = None
        self.last_tm_display: Optional[str] = None
        self.last_tm_field_id: Optional[int] = None
        self._sync_lock = threading.Lock()

        self._events_enabled = False
        self._connection_generation = 0
        self._needs_reconnect = False
        self._unhealthy_reason: Optional[str] = None
        self._next_health_check = 0.0
        self._reconnect_thread: Optional[threading.Thread] = None
        self._attempt_reason = "startup"
        self._pending_ready = False
        self._pending_error: Optional[BaseException] = None
        self._next_panel_poll = 0.0
        # Ignore the visible panel while an OBS-driven click is landing.
        self._ignore_panel_until = 0.0
        self._bridge_api: Optional[SharedBridgeAPI] = None
        if config.bridge_api.enabled:
            self._bridge_api = SharedBridgeAPI(
                tm_host=config.vex_tm.host,
                competition=config.vex_tm.competition,
                bind_host=config.bridge_api.host,
                bind_port=config.bridge_api.port,
            )

        logger.info("OBSTMSync initialized")
        logger.debug(f"Field scenes: {self.field_scenes}")
        logger.debug(f"OBS->TM mappings: {self.obs_to_tm}")
        logger.debug(f"TM->OBS mappings: {self.tm_to_obs}")

    def _build_obs(
        self, generation: int
    ) -> Tuple[ReqClient, EventClient, Optional[str]]:
        """Open a new OBS WebSocket session and return it without publishing it."""
        logger.info(
            f"Connecting to OBS at {self.config.obs.host}:{self.config.obs.port}"
        )
        obs_client = ReqClient(
            host=self.config.obs.host,
            port=self.config.obs.port,
            password=self.config.obs.password,
        )
        obs_event_client = EventClient(
            host=self.config.obs.host,
            port=self.config.obs.port,
            password=self.config.obs.password,
        )

        version_info = obs_client.get_version()
        logger.info(
            f"Connected to OBS {version_info.obs_version} (WebSocket {version_info.obs_web_socket_version})"
        )  # type: ignore

        current_scene = obs_client.get_current_program_scene()
        scene_name: Optional[str] = current_scene.scene_name  # type: ignore
        logger.info(f"Current OBS scene: {scene_name}")

        if self.config.sync_obs_to_tm:

            def on_current_program_scene_changed(event_data: Any) -> None:
                # Drop events from a socket that belongs to an older session.
                if generation != self._connection_generation:
                    return
                self._on_obs_scene_changed(event_data)

            obs_event_client.callback.register(on_current_program_scene_changed)
            logger.info("Registered OBS scene change handler")

        return obs_client, obs_event_client, scene_name

    def _build_tm(self) -> Tuple[BridgeEngine, Fieldset, str, Optional[int]]:
        """Open a new bridge session and return it without publishing it."""
        logger.info(f"Connecting to VEX TM at {self.config.vex_tm.host}")
        engine = get_bridge_engine(self.config.vex_tm.competition, low_cpu_usage=True)
        engine.start()

        logger.info(f"Getting fieldset: {self.config.vex_tm.fieldset_title}")
        fieldset = engine.get_fieldset(self.config.vex_tm.fieldset_title)

        overview = fieldset.get_overview()
        display_name = overview.audience_display.name
        field_id = overview.current_field_id
        logger.info(f"Current TM audience display: {display_name}")

        if self.config.sync_tm_to_obs:
            fieldset.overview_updated_event.on(self._on_tm_overview_updated)
            logger.info("Registered TM overview update handler")

        return engine, fieldset, display_name, field_id

    def _display_for_obs_scene(
        self, fieldset: Fieldset, scene_name: str
    ) -> Optional[str]:
        """Return the TM display a scene should select, or None when it is unmapped."""
        if scene_name in self.field_scenes:
            match_state = fieldset.get_match_state()
            if match_state == FieldsetState.Disabled:
                return FieldsetAudienceDisplay.Intro.name
            return FieldsetAudienceDisplay.InMatch.name
        return self.obs_to_tm.get(scene_name)

    def _scene_for_tm(
        self, display_name: str, field_id: Optional[int]
    ) -> Optional[str]:
        """Return the OBS scene a TM display should select, or None when unmapped."""
        if display_name in _FIELD_DISPLAYS:
            if field_id is not None and 0 <= field_id < len(self.field_scenes):
                return self.field_scenes[field_id]
            logger.warning(
                f"Invalid or missing field ID: {field_id}, cannot map to field scene"
            )
            return None
        scene_name = self.tm_to_obs.get(display_name)
        if scene_name is None:
            logger.debug(f"No mapping found for TM audience display: {display_name}")
        return scene_name

    def _same_tm_state(self, display_name: str, field_id: Optional[int]) -> bool:
        """True when this overview would not change the OBS scene."""
        if display_name != self.last_tm_display:
            return False
        if display_name in _FIELD_DISPLAYS and field_id != self.last_tm_field_id:
            return False
        return True

    def _push_tm_display(
        self, fieldset: Fieldset, tm_display_name: str
    ) -> Optional[int]:
        """Select a TM audience display and require the UI to reflect it.

        A stale control handle accepts the click and leaves the previous display
        checked. Reading it back is what distinguishes that from a real switch.
        """
        display = FieldsetAudienceDisplay.by_name(tm_display_name)
        self._ignore_panel_until = time.monotonic() + DISPLAY_CONFIRM_SECONDS + 0.4
        fieldset.set_audience_display(display)

        deadline = time.monotonic() + DISPLAY_CONFIRM_SECONDS
        actual_name = ""
        while True:
            try:
                actual_name = fieldset.get_audience_display().name
            except ValueError:
                # No radio is checked while Tournament Manager is applying the click.
                actual_name = ""
            if actual_name == tm_display_name or time.monotonic() >= deadline:
                break
            time.sleep(0.05)

        if actual_name != tm_display_name:
            raise RuntimeError(
                f"TM audience display is {actual_name or 'unset'} after requesting {tm_display_name}"
            )
        try:
            return fieldset.get_current_field_id()
        except Exception as error:
            logger.debug(f"Could not read field id after display change: {error}")
            return None

    def _align_clients(
        self,
        obs_client: ReqClient,
        fieldset: Fieldset,
        scene: Optional[str],
        display: str,
        field_id: Optional[int],
    ) -> Tuple[Optional[str], str, Optional[int]]:
        """Make OBS and TM agree once, using the same direction rules as startup."""
        if self.config.sync_obs_to_tm and scene:
            target = self._display_for_obs_scene(fieldset, scene)
            if target is not None and target != display:
                if scene in self.field_scenes:
                    logger.info(
                        f"Initial sync: Field scene '{scene}' -> TM display '{target}'"
                    )
                else:
                    logger.info(
                        f"Initial sync: OBS scene '{scene}' -> TM display '{target}'"
                    )
                field_id = self._push_tm_display(fieldset, target)
                display = target
            return scene, display, field_id

        if self.config.sync_tm_to_obs and display:
            target_scene = self._scene_for_tm(display, field_id)
            if target_scene is not None and target_scene != scene:
                if display in _FIELD_DISPLAYS:
                    logger.info(
                        f"Initial sync: TM display '{display}' -> Field scene '{target_scene}' (field {field_id})"
                    )
                else:
                    logger.info(
                        f"Initial sync: TM display '{display}' -> OBS scene '{target_scene}'"
                    )
                obs_client.set_current_program_scene(target_scene)
                scene = target_scene
        return scene, display, field_id

    def _on_obs_scene_changed(self, event_data: Any) -> None:
        """Handle OBS scene change events."""
        if not self._events_enabled or not self.config.sync_obs_to_tm:
            return

        logger.debug(f"OBS scene changed event: {event_data}")

        scene_name: Optional[str] = None
        if hasattr(event_data, "scene_name"):
            scene_name = event_data.scene_name

        if not scene_name:
            logger.warning(f"Could not extract scene name from OBS event: {event_data}")
            return

        logger.debug(f"OBS scene changed to: {scene_name}")

        with self._sync_lock:
            if scene_name == self.last_obs_scene:
                return
            generation = self._connection_generation
            fieldset = self.fieldset

        if fieldset is None:
            self._mark_unhealthy("Fieldset is not connected")
            return

        if scene_name not in self.field_scenes and scene_name not in self.obs_to_tm:
            logger.debug(f"No mapping found for OBS scene: {scene_name}")
            with self._sync_lock:
                if generation == self._connection_generation:
                    self.last_obs_scene = scene_name
            return

        try:
            tm_display_name = self._display_for_obs_scene(fieldset, scene_name)
            field_id = fieldset.get_current_field_id()
        except Exception as e:
            logger.error(f"Failed to read VEX TM before switching display: {e}")
            self._mark_unhealthy(str(e))
            return

        if tm_display_name is None:
            with self._sync_lock:
                if generation == self._connection_generation:
                    self.last_obs_scene = scene_name
            return

        # Record the intended state before the click so the overview echo
        # caused by that click does not switch OBS again.
        with self._sync_lock:
            if generation != self._connection_generation:
                return
            self.last_obs_scene = scene_name
            self.last_tm_display = tm_display_name
            self.last_tm_field_id = field_id

        if scene_name in self.field_scenes:
            logger.info(
                f"Syncing field scene '{scene_name}' -> TM display '{tm_display_name}'"
            )
        else:
            logger.info(
                f"Syncing OBS scene '{scene_name}' -> TM display '{tm_display_name}'"
            )

        try:
            confirmed_field_id = self._push_tm_display(fieldset, tm_display_name)
        except Exception as e:
            logger.error(f"Failed to update TM audience display: {e}")
            self._mark_unhealthy(str(e))
            with self._sync_lock:
                if (
                    generation == self._connection_generation
                    and self.last_obs_scene == scene_name
                ):
                    self.last_obs_scene = None
                    self.last_tm_display = None
            return

        with self._sync_lock:
            if generation != self._connection_generation:
                return
            self.last_tm_display = tm_display_name
            self.last_tm_field_id = confirmed_field_id
        logger.info(f"Successfully updated TM audience display to: {tm_display_name}")

    def _on_tm_overview_updated(
        self, fieldset: Fieldset, overview: FieldsetOverview
    ) -> None:
        """Handle VEX TM overview update events."""
        if not self._events_enabled or not self.config.sync_tm_to_obs:
            return
        if fieldset is not self.fieldset:
            return

        self._sync_tm_selection(
            overview.audience_display.name, overview.current_field_id
        )

    def _sync_tm_selection(self, display_name: str, field_id: Optional[int]) -> None:
        """Move OBS to the scene for a Tournament Manager display."""
        logger.debug(
            f"TM audience display changed to: {display_name} (field {field_id})"
        )

        with self._sync_lock:
            if self._same_tm_state(display_name, field_id):
                return
            generation = self._connection_generation
            obs_client = self.obs_client

        obs_scene = self._scene_for_tm(display_name, field_id)
        if obs_scene is None:
            with self._sync_lock:
                if generation == self._connection_generation:
                    self.last_tm_display = display_name
                    self.last_tm_field_id = field_id
            return

        if obs_client is None:
            self._mark_unhealthy("OBS client is not connected")
            return

        with self._sync_lock:
            if generation != self._connection_generation:
                return
            previous_scene = self.last_obs_scene
            self.last_obs_scene = obs_scene
            self.last_tm_display = display_name
            self.last_tm_field_id = field_id

        if previous_scene == obs_scene:
            return

        if display_name in _FIELD_DISPLAYS:
            logger.info(
                f"Syncing TM display '{display_name}' -> Field scene '{obs_scene}' (field {field_id})"
            )
        else:
            logger.info(
                f"Syncing TM display '{display_name}' -> OBS scene '{obs_scene}'"
            )

        try:
            obs_client.set_current_program_scene(obs_scene)
        except Exception as e:
            logger.error(f"Failed to update OBS scene: {e}")
            self._mark_unhealthy(str(e))
            with self._sync_lock:
                if (
                    generation == self._connection_generation
                    and self.last_obs_scene == obs_scene
                ):
                    self.last_obs_scene = previous_scene
                    self.last_tm_display = None
            return

        logger.info(f"Successfully updated OBS scene to: {obs_scene}")

    def _poll_match_field_panel(self) -> None:
        """Follow the visible Match Field Set selection and attach to those controls."""
        if not self._events_enabled or self.fieldset is None:
            return
        if time.monotonic() < self._ignore_panel_until:
            return
        try:
            panel = read_visible_fieldset_panel(
                self.config.vex_tm.fieldset_title, self.config.vex_tm.competition
            )
        except Exception as error:
            logger.debug(f"Could not read the visible Match Field Set panel: {error}")
            return
        if panel is None:
            return

        if self._rebind_visible_controls(panel):
            logger.info(
                "Match Field Set controls were rebuilt; watching the visible ones"
            )
        if self.config.sync_tm_to_obs:
            field_id = panel.field_id
            if field_id is None and panel.display_name in _FIELD_DISPLAYS:
                field_id = self.last_tm_field_id
            self._sync_tm_selection(panel.display_name, field_id)

    def _rebind_visible_controls(self, panel: VisibleFieldsetPanel) -> bool:
        """Point the bridge at the visible controls when it still holds hidden ones."""
        fieldset = self.fieldset
        if fieldset is None:
            return False
        buttons = getattr(fieldset, "_audience_display_buttons", None)
        if not isinstance(buttons, dict):
            return False

        from pywinauto.controls.win32_controls import ButtonWrapper, ComboBoxWrapper

        changed = False
        updated = dict(buttons)
        for display, hwnd in panel.button_hwnds.items():
            current = updated.get(display)
            if getattr(current, "handle", None) == hwnd:
                continue
            try:
                updated[display] = ButtonWrapper(hwnd)
            except Exception as error:
                logger.debug(f"Could not attach to TM button {display}: {error}")
                continue
            changed = True
        if changed:
            fieldset._audience_display_buttons = updated

        if panel.combo_hwnd is not None:
            current_combo = getattr(fieldset, "_field_select", None)
            if getattr(current_combo, "handle", None) != panel.combo_hwnd:
                try:
                    fieldset._field_select = ComboBoxWrapper(panel.combo_hwnd)
                    changed = True
                except Exception as error:
                    logger.debug(f"Could not attach to the TM field selector: {error}")
        return changed

    def _mark_unhealthy(self, reason: str) -> None:
        """Ask the supervisor loop to rebuild both connections."""
        logger.warning(f"Connection will be restarted: {reason}")
        self._unhealthy_reason = reason
        self._needs_reconnect = True

    def _monitor_alive(self) -> bool:
        """False when the bridge monitor thread has exited and will not be restarted.

        vex-tm-bridge keeps that thread private. start() does nothing while the
        engine is already marked running, so a dead monitor stays dead until a
        new engine is created.
        """
        engine = self.bridge_engine
        if engine is None:
            return False
        threads = getattr(engine, "_threads", None)
        if not isinstance(threads, dict):
            return True
        if not threads:
            return False
        return any(
            getattr(thread, "is_alive", lambda: False)() for thread in threads.values()
        )

    def _obs_event_stream_open(self) -> bool:
        """False when the OBS event socket has closed without the request socket."""
        client = self.obs_event_client
        if client is None:
            return False
        # obsws-python exits its listener thread when the event socket closes
        # and does not open a new one.
        worker = getattr(client, "worker", None)
        if worker is not None and hasattr(worker, "is_alive") and not worker.is_alive():
            return False
        base_client = getattr(client, "base_client", None)
        websocket = (
            getattr(base_client, "ws", None) if base_client is not None else None
        )
        if websocket is None:
            websocket = getattr(client, "ws", None)
        if websocket is None:
            return True
        connected = getattr(websocket, "connected", None)
        if connected is None:
            return True
        try:
            return bool(connected() if callable(connected) else connected)
        except Exception:
            return False

    def _stale_control_handle(self) -> Optional[str]:
        """Return a reason when a cached Tournament Manager control no longer exists."""
        fieldset = self.fieldset
        if fieldset is None:
            return "Fieldset is not connected"
        try:
            import win32gui
        except ImportError:
            return None

        controls: List[Any] = []
        buttons = getattr(fieldset, "_audience_display_buttons", None)
        if isinstance(buttons, dict):
            controls.extend(buttons.values())
        for attr in _CACHED_CONTROL_ATTRS:
            control = getattr(fieldset, attr, None)
            if control is not None:
                controls.append(control)

        for control in controls:
            handle = getattr(control, "handle", None)
            if (
                isinstance(handle, int)
                and handle != 0
                and not win32gui.IsWindow(handle)
            ):
                return "Tournament Manager rebuilt the Match Field Set window"

        return None

    def _probe_obs(self) -> None:
        client = self.obs_client
        if client is None:
            raise RuntimeError("OBS client is not connected")
        client.get_current_program_scene()

    def _probe_tm(self) -> None:
        fieldset = self.fieldset
        if fieldset is None:
            raise RuntimeError("Fieldset is not connected")
        try:
            fieldset.get_audience_display()
        except ValueError:
            # The checked button can be empty for a moment while a display changes.
            time.sleep(0.2)
            fieldset.get_audience_display()

    def _call_with_timeout(self, fn: Any, timeout: float) -> Optional[str]:
        """Run fn. Return None on success, or an error string on failure or timeout."""
        outcome: Dict[str, Any] = {}

        def run() -> None:
            try:
                fn()
            except Exception as error:
                outcome["error"] = error
            finally:
                outcome["done"] = True

        thread = threading.Thread(target=run, name="HealthProbe", daemon=True)
        thread.start()
        thread.join(timeout)
        if not outcome.get("done"):
            return "timed out"
        error = outcome.get("error")
        if error is not None:
            return str(error)
        return None

    def _health_problem(self) -> Optional[str]:
        """Return why the current sessions should be replaced, or None."""
        try:
            if not self._monitor_alive():
                return "VEX TM monitor thread is not running"
            if not self._obs_event_stream_open():
                return "OBS event connection is closed"
            stale = self._stale_control_handle()
            if stale:
                return stale
            obs_error = self._call_with_timeout(self._probe_obs, CALL_TIMEOUT_SECONDS)
            if obs_error:
                return f"OBS health check failed: {obs_error}"
            tm_error = self._call_with_timeout(self._probe_tm, CALL_TIMEOUT_SECONDS)
            if tm_error:
                return f"VEX TM health check failed: {tm_error}"
        except Exception as error:
            return f"health check failed: {error}"
        return None

    def _close_obs_async(
        self, obs_client: Optional[ReqClient], event_client: Optional[EventClient]
    ) -> None:
        """Close OBS sockets without waiting for a wedged disconnect."""
        if obs_client is None and event_client is None:
            return

        def close() -> None:
            for client in (event_client, obs_client):
                if client is None:
                    continue
                try:
                    client.disconnect()
                except Exception as error:
                    logger.debug(f"Error disconnecting from OBS: {error}")

        threading.Thread(target=close, name="OBSDisconnect", daemon=True).start()

    def _release_engine(
        self,
        engine: Optional[BridgeEngine],
        fieldset: Optional[Fieldset],
        force_abandon: bool,
    ) -> None:
        """Stop a bridge engine, or leave it behind if its monitor is wedged.

        stop() joins the monitor thread. That thread can be blocked forever inside
        SendMessage while Tournament Manager is not pumping its window, and joining
        it would freeze this process the same way restarting the exe used to.
        """
        if fieldset is not None:
            try:
                fieldset.overview_updated_event.remove_listener(
                    self._on_tm_overview_updated
                )
            except Exception as error:
                logger.debug(f"Could not remove TM listener: {error}")

        if engine is None or force_abandon:
            return

        def halt() -> None:
            try:
                engine.stop()
            except Exception as error:
                logger.debug(f"Error stopping VEX TM bridge: {error}")

        stopper = threading.Thread(target=halt, name="TMBridgeStop", daemon=True)
        stopper.start()
        stopper.join(1.0)
        if stopper.is_alive():
            logger.warning(
                "VEX TM bridge did not stop; leaving its monitor thread behind"
            )

    def _publish_bridge_engine(
        self, engine: Optional[BridgeEngine], generation: int
    ) -> None:
        """Point the shared API at this session, unless a newer one replaced it."""
        api = self._bridge_api
        if api is None:
            return
        try:
            with self._sync_lock:
                if (
                    generation != self._connection_generation
                    or self.bridge_engine is not engine
                ):
                    return
            api.use_engine(engine)
            with self._sync_lock:
                stale = (
                    generation != self._connection_generation
                    or self.bridge_engine is not engine
                )
            if stale and api.serves(engine):
                api.use_engine(None)
        except Exception as error:
            logger.warning(
                f"Bridge API did not follow the Tournament Manager session: {error}"
            )

    def _start_reconnect(self, reason: str) -> None:
        """Detach the current sessions and build new ones on a background thread."""
        if reason == "startup":
            logger.info("Connecting to OBS and VEX TM")
        else:
            logger.warning(f"Reconnecting to OBS and VEX TM: {reason}")

        self._events_enabled = False
        self._needs_reconnect = False
        self._attempt_reason = reason

        with self._sync_lock:
            self._connection_generation += 1
            generation = self._connection_generation
            self._pending_ready = False
            self._pending_error = None
            engine = self.bridge_engine
            fieldset = self.fieldset
            obs_client = self.obs_client
            event_client = self.obs_event_client
            self.bridge_engine = None
            self.fieldset = None
            self.obs_client = None
            self.obs_event_client = None

        # stop() is capped at one second. A monitor blocked in SendMessage is
        # left behind instead of freezing the reconnect.
        self._release_engine(engine, fieldset, force_abandon=False)
        self._close_obs_async(obs_client, event_client)
        self._publish_bridge_engine(None, generation)

        def attempt() -> None:
            new_obs: Optional[ReqClient] = None
            new_events: Optional[EventClient] = None
            new_engine: Optional[BridgeEngine] = None
            new_fieldset: Optional[Fieldset] = None
            try:
                new_obs, new_events, scene = self._build_obs(generation)
                new_engine, new_fieldset, display, field_id = self._build_tm()
                scene, display, field_id = self._align_clients(
                    new_obs, new_fieldset, scene, display, field_id
                )
                with self._sync_lock:
                    if generation != self._connection_generation:
                        superseded = True
                    else:
                        self.obs_client = new_obs
                        self.obs_event_client = new_events
                        self.bridge_engine = new_engine
                        self.fieldset = new_fieldset
                        self.last_obs_scene = scene
                        self.last_tm_display = display
                        self.last_tm_field_id = field_id
                        self._pending_error = None
                        self._pending_ready = True
                        self._events_enabled = True
                        superseded = False
                if superseded:
                    self._release_engine(new_engine, new_fieldset, force_abandon=False)
                    self._close_obs_async(new_obs, new_events)
                else:
                    self._publish_bridge_engine(new_engine, generation)
            except Exception as error:
                logger.error(f"Failed to connect: {error}")
                self._release_engine(new_engine, new_fieldset, force_abandon=False)
                self._close_obs_async(new_obs, new_events)
                with self._sync_lock:
                    if generation == self._connection_generation:
                        self._pending_error = error
                        self._pending_ready = False

        self._reconnect_thread = threading.Thread(
            target=attempt, name="OBSTMReconnect", daemon=True
        )
        self._reconnect_thread.start()

    def _finish_reconnect_attempt(self) -> None:
        """Record the result of the reconnect thread and schedule a retry on failure."""
        with self._sync_lock:
            ready = self._pending_ready
            error = self._pending_error
            self._pending_ready = False
            self._pending_error = None

        if ready and error is None:
            self._needs_reconnect = False
            self._unhealthy_reason = None
            self._next_health_check = time.monotonic() + HEALTH_INTERVAL_SECONDS
            self._next_panel_poll = 0.0
            if self._attempt_reason == "startup":
                logger.info("Synchronization started. Press Ctrl+C to stop.")
            else:
                logger.info("Reconnected to OBS and VEX TM")
            return

        logger.error(f"Reconnect failed: {error or 'connection was replaced'}")
        self._needs_reconnect = False
        self._unhealthy_reason = str(error) if error else "connection was replaced"
        self._events_enabled = False
        self._next_health_check = time.monotonic() + RECONNECT_BACKOFF_SECONDS

    def _service_connection(self) -> None:
        """Start, supervise, and replace the OBS and Tournament Manager sessions."""
        thread = self._reconnect_thread
        if thread is not None:
            if thread.is_alive():
                return
            self._reconnect_thread = None
            self._finish_reconnect_attempt()
            return

        now = time.monotonic()
        if (
            self.obs_client is not None
            and self.fieldset is not None
            and now >= self._next_panel_poll
        ):
            self._next_panel_poll = now + PANEL_POLL_SECONDS
            self._poll_match_field_panel()

        if (
            self.obs_client is not None
            and not self._needs_reconnect
            and now < self._next_health_check
        ):
            return

        if self.obs_client is None or self.fieldset is None:
            if self._unhealthy_reason and now < self._next_health_check:
                return
            self._start_reconnect(self._unhealthy_reason or "startup")
            return

        if self._needs_reconnect:
            self._start_reconnect(self._unhealthy_reason or "a sync call failed")
            return

        problem = self._health_problem()
        if problem is None:
            self._next_health_check = now + HEALTH_INTERVAL_SECONDS
            return
        self._start_reconnect(problem)

    def disconnect(self) -> None:
        """Drop both sessions without waiting on a wedged Tournament Manager call."""
        logger.info("Disconnecting from services...")
        self._events_enabled = False
        with self._sync_lock:
            self._connection_generation += 1
            engine = self.bridge_engine
            fieldset = self.fieldset
            obs_client = self.obs_client
            event_client = self.obs_event_client
            self.bridge_engine = None
            self.fieldset = None
            self.obs_client = None
            self.obs_event_client = None

        generation = self._connection_generation
        self._publish_bridge_engine(None, generation)
        self._release_engine(engine, fieldset, force_abandon=True)
        self._close_obs_async(obs_client, event_client)
        if self._bridge_api is not None:
            self._bridge_api.stop()
        logger.info("Disconnected from OBS and VEX TM")

    def run(self) -> None:
        """Run the synchronization application."""
        logger.info("Starting VEX TM OBS Sync...")
        self.running = True
        if self._bridge_api is not None:
            self._bridge_api.start()

        try:
            while self.running:
                self._service_connection()
                time.sleep(0.1)
        except KeyboardInterrupt:
            logger.info("Received interrupt signal, shutting down...")
        except Exception as e:
            logger.error(f"Application error: {e}", exc_info=True)
            raise
        finally:
            self.running = False
            self.disconnect()
            logger.info("Application shutdown complete")
