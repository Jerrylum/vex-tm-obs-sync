# VEX Tournament Manager OBS Sync

A Python application that synchronizes OBS scenes with VEX Tournament Manager audience display modes. This tool enables seamless integration between your streaming setup and tournament management, automatically switching between displays as scenes change.

> [!CAUTION]
> This software accesses Tournament Manager through UI automation instead of the official TM Public API (Local TM API). While this software respects the spirit of the TM Public API guidelines, as an Event Partner, please consult your Program Support Manager before the use of this software at an Event.

## Features

- **Bidirectional Sync**: Synchronize OBS scene changes to VEX TM audience display and vice versa
- **Configurable Mappings**: Define custom mappings between OBS scenes and TM display modes via YAML
- **Multiple Usage Modes**: Run from source, as standalone executable, or via command line
- **Real-time Updates**: Instant synchronization with minimal latency
- **Automatic Reconnect**: Rebuilds the OBS and Tournament Manager sessions when a connection goes stale, including after a long run or a match schedule regeneration, without restarting the program
- **Shared Bridge API**: Serves the vex-tm-bridge HTTP API from this process, on the same Tournament Manager session, so another program can read live status
- **Robust Error Handling**: Graceful handling of connection issues and configuration errors
- **Free Software**: This software is a free software, you have the freedom to build your own version without the need to ask for an API key or any other permission.

![VEX Tournament Manager OBS Sync Terminal Screenshot](./docs/vex-tm-obs-sync-demo.png)

## Requirements

- Python 3.11 or higher (for development)
- Windows OS (required for VEX Tournament Manager Bridge)
- OBS Studio with WebSocket server enabled
- VEX Tournament Manager running and accessible
- Network access between all components

## Installation & Usage

### Method 1: Standalone Executable

1. **Download the latest release** from the releases page
2. **Edit `settings.yml` file** in the same directory as the executable
3. **Double-click** `vex-tm-obs-sync.exe` to run

### Method 2: Development

1. **Clone the repository:**

   ```bash
   git clone https://github.com/yourusername/vex-tm-obs-sync.git
   cd vex-tm-obs-sync
   ```

2. **Install uv package manager:**

   ```powershell
   powershell -c "(irm https://astral.sh/uv/install.ps1) | iex"
   ```

3. **Install dependencies:**

   ```bash
   uv sync
   ```

4. **Configure the application:**

   - Edit `settings.yml` to match your setup
   - Configure OBS WebSocket settings and VEX TM connection

5. **Run the application:**
   ```bash
   uv run vex-tm-obs-sync
   # or
   uv run python -m vex_tm_obs_sync
   ```

### Method 3: Command Line with Custom Config

```bash
# With development setup
uv run vex-tm-obs-sync --config /path/to/custom-settings.yml

# With standalone executable
vex-tm-obs-sync.exe --config /path/to/custom-settings.yml
```

## Configuration

Edit `settings.yml` file with the following structure:

```yaml
# OBS WebSocket connection settings
obs:
  host: "localhost" # OBS WebSocket host
  port: 4455 # OBS WebSocket port
  password: null # OBS WebSocket password (if set)

# VEX Tournament Manager settings
vex_tm:
  host: "localhost" # VEX TM host IP address
  competition: "V5RC" # Competition type: V5RC or VIQRC
  fieldset_title: "Match Field Set #1" # Name of the fieldset to control

# Field scene mappings for field-specific camera views
# These scenes correspond to specific fields and automatically switch
# between "Intro" and "In-Match" displays based on match state
field_scene_mappings:
  - obs_scene: "Field 0"
  - obs_scene: "Field 1"
  - obs_scene: "Field 2"

# Other scene mappings between OBS and VEX TM audience display
# Direct one-to-one mappings for non-field scenes
other_scene_mappings:
  - obs_scene: "Logo"
    tm_display: "LOGO"
  - obs_scene: "Overview & Match Result"
    tm_display: "RESULTS"
  - obs_scene: "Rankings"
    tm_display: "RANKINGS"
  - obs_scene: "Skills Rankings"
    tm_display: "SC_RANKINGS"

# Sync direction settings
sync_tm_to_obs: true # Sync TM changes to OBS
sync_obs_to_tm: true # Sync OBS changes to TM

# Shared vex-tm-bridge HTTP API
bridge_api:
  enabled: true # Set false to keep the API off
  host: "0.0.0.0" # Listen on every interface
  port: 8000 # Same default as `python -m vex_tm_bridge`
```

### Field-Based Scene Management

The application supports two types of scene mappings:

**Field Scenes**: Automatically switch between displays based on match state and field

- When switching to a field scene in OBS, TM display changes to "INTRO" (if no match) or "IN_MATCH" (if match running)
- When TM switches to "INTRO" or "IN_MATCH", OBS switches to the current field's scene (based on TM's current field ID)
- Changing the field in Tournament Manager while the audience display stays on "INTRO" or "IN_MATCH" also switches OBS to that field's scene
- Field scenes are indexed starting from 0 (Field 0 = TM Field ID 0, Field 1 = TM Field ID 1, etc.)

**Other Scenes**: Direct one-to-one mappings

- Each scene maps directly to a specific TM audience display mode
- Bidirectional sync: changing OBS scene updates TM display, and vice versa

### Valid VEX TM Audience Display Modes

- `BLANK` - Blank screen
- `LOGO` - Event logo display
- `INTRO` - Pre-match introduction
- `IN_MATCH` - During match play
- `RESULTS` - Post-match results
- `SCHEDULE` - Match schedule
- `RANKINGS` - Team rankings display
- `SC_RANKINGS` - Skills rankings display
- `ALLIANCE_SELECTION` - Alliance selection (V5RC only)
- `BRACKET` - Elimination bracket (V5RC only)
- `AWARD` - Award slides
- `INSPECTION` - Robot inspection

## Setup Instructions

### OBS Studio Setup

1. **Enable WebSocket Server:**

   - Go to `Tools` → `WebSocket Server Settings`
   - Check "Enable WebSocket server"
   - Set port to `4455` (default)
   - Set password if desired (update config accordingly)

2. **Create Scenes:**
   - Create scenes that match your `settings.yml` configuration
   - Scene names are case-sensitive

### VEX Tournament Manager Setup

1. **Open Tournament Manager** on the specified host
2. **Open Match Field Set:** Go to `Match` → `Match Field Set` and open your fieldset dialog at least once
3. **Network Access:** Ensure the VEX TM host is accessible from the sync application

## Connection Recovery

The program keeps one OBS WebSocket session and one Tournament Manager UI session for as long as they stay healthy. It checks both about every 3 seconds, and it also checks the result of each switch.

About twice a second it also reads the **visible** Match Field Set radios and field selector directly. After a schedule regeneration the previous buttons often still exist, hidden, and the bridge keeps reporting those. The visible control is the one on the panel you are clicking. When that selection differs from the last scene sent to OBS, OBS follows it, and the bridge is pointed at the new controls. This recovery does not click Tournament Manager back to the old display.

It opens fresh sessions when any of these happen:

- The OBS event connection closes, or OBS stops answering (OBS was restarted, the computer slept, or the socket dropped).
- The Tournament Manager monitor thread stops.
- Tournament Manager rebuilds the Match Field Set window. Regenerating the match schedule often does this: the dialog stays open, but the buttons and field selector behind it are new. Clicks on the old controls then do nothing.
- A requested audience display does not actually become the selected display.

While it reconnects, the console shows `Reconnecting to OBS and VEX TM` with the reason, then `Reconnected to OBS and VEX TM`. Switching continues after that. You do not need to close and reopen the executable.

If Tournament Manager or OBS is still unavailable, the program waits 5 seconds and tries again. Leave the Match Field Set dialog open. A call into Tournament Manager that never returns is abandoned after a few seconds so the process itself does not freeze.

## Shared Bridge API

While this program is running it serves the [vex-tm-bridge](https://github.com/Jerrylum/vex-tm-bridge) HTTP API on `bridge_api.host` and `bridge_api.port` (by default `0.0.0.0:8000`). The server uses the same Tournament Manager session as the OBS sync. Another program should call this API instead of starting `python -m vex_tm_bridge` on its own, which would open a second UI-automation session against the same Match Field Set window.

Interactive docs are at `http://127.0.0.1:8000/docs` on this computer. From another computer, use this computer's LAN address and the same port. Windows may ask to allow the program through the firewall the first time it listens.

Live fieldset status for the configured Match Field Set:

```http
GET http://127.0.0.1:8000/api/fieldset/Match%20Field%20Set%20%231
```

```json
{
  "audience_display": "LOGO",
  "match_timer_content": "0:00",
  "match_time": 0,
  "prestart_time": 0,
  "match_state": "DISABLED",
  "current_field_id": 0,
  "match_on_field": null,
  "saved_match_results": null,
  "autonomous_bonus": "NONE",
  "play_sounds": true,
  "show_results_automatically": true,
  "active_match": "NO ACTIVE MATCH"
}
```

Replace the fieldset title in the path with the `fieldset_title` from `settings.yml`. A title with spaces or `#` must be URL-encoded.

To follow changes as they happen, open the server-sent events stream:

```http
GET http://127.0.0.1:8000/api/fieldset/Match%20Field%20Set%20%231/events
```

Each `overview` event has the same JSON object. The stream sends `keepalive` when nothing has changed.

The same routes as the standalone bridge server are available, including teams, matches, rankings, and the fieldset actions. Those action routes change Tournament Manager, just as they do when the bridge server runs by itself. While this program is reconnecting, fieldset routes respond with an error until the new session is ready. `GET /health` stays available the whole time.

Set `bridge_api.enabled` to `false` to leave the port closed.

## Command Line Options

```bash
vex-tm-obs-sync [OPTIONS]

Options:
  -c, --config PATH    Path to configuration file (default: settings.yml)
  --debug             Enable debug logging
  --version           Show version information
  --help              Show help message
```

## Building the Executable

### Local Build

```bash
# Install development dependencies
uv sync --dev

# Build the executable
uv run pyinstaller --onefile --name vex-tm-obs-sync src/vex_tm_obs_sync/main.py
```

The executable will be created in the `dist/` directory.

### GitHub Actions Build

The project includes GitHub Actions workflows for automated building:

- **Development builds** on every push to main
- **Release builds** when creating a new tag

## Troubleshooting

### Common Issues

1. **"Settings file not found"**

   - Ensure `settings.yml` exists in the same directory as the executable
   - Or specify a custom path with `--config`

2. **"Failed to connect to OBS"**

   - Verify OBS WebSocket server is enabled
   - Check host/port/password settings
   - Ensure OBS is running

3. **"Failed to connect to VEX TM"**

   - Verify VEX Tournament Manager is running
   - Check host IP address setting
   - Ensure Match Field Set dialog has been opened at least once

4. **"No mapping found for scene/display"**
   - Check scene names match exactly (case-sensitive)
   - Verify mappings in `settings.yml`

5. **Switching stops until the program is restarted**

   - Current builds reconnect on their own. Look for `Reconnecting to OBS and VEX TM` followed by `Reconnected to OBS and VEX TM`.
   - If it keeps failing, confirm OBS and the Match Field Set dialog are still open, then check the reason printed with the reconnect message.
   - An older executable does not do this. Rebuild or download a build that includes connection recovery.
