# Flamingo MeshApp source

This directory contains three front ends for the same Meshtastic radio client:

| App | Module | Toolkit | Typical use |
| --- | --- | --- | --- |
| Desktop GUI | `meshmain.py` | PySide6 / Qt | Normal use on the Incident Command laptop |
| Terminal UI | `meshmain_tli.py` | Textual | Low-resource machines and SSH sessions |
| Web UI | `meshmain_webapp.py` | aiohttp + browser | Viewing and using MeshApp from a browser |

All three share the same radio, configuration, node database, message handling,
and logging code. They differ only in how they present and collect user input.

Only one MeshApp process can hold a given radio's serial port at a time. Do not
run two front ends against the same radio simultaneously. The web server owns
the serial connection itself, so multiple browser tabs can connect to the same
web server safely.

## Shared architecture

```text
Meshtastic radio
      │ USB serial
      ▼
meshmain.py / meshmain_tli.py / meshmain_webapp.py
      │
      ├── utils.py          radio state, node database, config, logging helpers
      └── default_config.py default meshapp_config.yml contents
```

### Shared modules

| File | Purpose |
| --- | --- |
| `utils.py` | `MeshAppContext`, node model, config load/save, message logging, serial-port helpers, and shared radio utilities |
| `default_config.py` | Default YAML configuration used when settings are missing |
| `meshapp_config.example.yml` | Sample configuration to copy to `~/.flamingo_meshapp/meshapp_config.yml` |
| `pyside_imports.py` | PySide6 compatibility imports used by `utils.py`; the terminal and web apps install an empty stub before importing `utils` so Qt is not required |
| `meshapp.ui` | Qt Designer definition of the desktop window |
| `meshapp.py` | Generated Qt UI module imported by `meshmain.py` |
| `customTreeWidget.py` | Custom tree widget used by the desktop GUI |
| `dark.stylesheet` | Dark theme for the desktop GUI |
| `default.stylesheet` | Light theme for the desktop GUI |

The terminal and web apps reuse `utils.py` and `default_config.py` unchanged.
That is why config, logs, and the node database are shared between all three
apps.

## 1. PySide6 desktop GUI

`meshmain.py` is the original, full-featured MeshApp client.

```bash
cd meshapp/src
python meshmain.py
```

Requirements:

- `PySide6`
- `qextrawidgets`
- The packages in [`../requirements.txt`](../requirements.txt)
- `qtawesome` and `emoji_data_python` if they are not already available

### Main tabs

| Tab | Contents |
| --- | --- |
| Home | Serial-port selection, connect/close, connection status, System Log, Device Log |
| Messages | One tab per channel plus direct-message tabs; replies, tapbacks, emoji picker, delivery status |
| Nodes | Node list with filter/sort, expandable details, trace route, telemetry, and DM actions |
| Settings | General, auto-response, and GUI display settings |

The GUI exposes the complete settings screen, including font scaling, font DPI,
and widget scaling. It is the reference implementation for the other front ends.

### GUI source notes

Edit `meshapp.ui` with Qt Designer and regenerate `meshapp.py` if the window
layout changes. Theme files are selected at startup from the
`GUI:UseDarkStyle` setting.

## 2. Textual terminal UI

`meshmain_tli.py` provides the same core features in a terminal.

```bash
cd meshapp/src
python meshmain_tli.py
```

Requirements:

- `textual`
- The packages in [`../requirements.txt`](../requirements.txt)

PySide6 is not required. The module installs an empty `pyside_imports` stub
before importing `utils.py`, because `utils.py` imports PySide6 symbols that it
never actually uses.

### Screens

| Screen | Contents |
| --- | --- |
| Home (`F1`) | Serial port, connect/close, System Log, Device Log |
| Messages (`F2`) | Channel and DM tabs, replies, tapbacks, emoji picker, delivery status |
| Nodes (`F3`) | Filterable node tree, trace route, telemetry, open DM |
| Settings (`F4`) | Shared configuration options |

### Keys

| Key | Action |
| --- | --- |
| `F1` / `F2` / `F3` / `F4` | Switch screen |
| `Ctrl+S` | Send message |
| `Ctrl+E` | Emoji picker |
| `Ctrl+T` | Tapback picker |
| `F5` / `F6` | Previous / next message tab |
| `Enter` | Select a message to reply to in the message list |
| `Esc` | Clear the current message selection |
| `m` | Open node actions in the node tree |
| `Ctrl+Q` | Quit |

## 3. Web UI

`meshmain_webapp.py` runs the MeshApp core in an aiohttp server and exposes it
to one or more browsers over HTTP and WebSocket.

```bash
cd meshapp/src
python meshmain_webapp.py
```

Then open <http://127.0.0.1:8080/>.

### Options

```text
--host 127.0.0.1   Interface to listen on
--port 8080        Port to listen on
--token SECRET     Require this token the first time the page is opened
--open             Open the browser automatically
```

If `--host` is not a loopback address and no token is supplied, the server
generates a random token and prints it in the URL. The token is remembered in a
cookie after the first successful page load.

### How it works

1. The aiohttp server owns the radio connection and all application state.
2. A browser loads `web/index.html`, `web/static/style.css`, and
   `web/static/app.js`.
3. The browser opens `/ws`; the server sends a full snapshot, then incremental
   events as radio traffic arrives.
4. Browser commands travel back over the same WebSocket.

Unlike the GUI and terminal app, the browser is only a screen: closing a tab
does not disconnect the radio.

### Web files

| File | Purpose |
| --- | --- |
| `meshmain_webapp_config.py` | Defaults, asset paths, timing values, trace limits, and the browser settings mapping |
| `web/index.html` | Page markup |
| `web/static/app.js` | Browser state, WebSocket handling, rendering, composer, emoji picker, and settings UI |
| `web/static/style.css` | Dark/light theme and layout |
| `web/static/hcru_logo.png` | Default logo shown beside the web app title |

`index.html` is read when the server starts, so restart the web app after
editing it. The static JavaScript, CSS, and images are served directly from
`web/static/` through the `/static/` route.

The logo comes from the `GUI:LogoUrl` setting (also editable in Settings →
Display). Set it to a URL or a path served by the web app, such as
`/static/your_logo.png` for an image placed in `web/static/`; an empty value
hides the logo. If the configured image cannot be loaded, the logo is hidden
rather than showing a broken-image icon.

### HTTP and WebSocket routes

| Route | Purpose |
| --- | --- |
| `GET /` | Main page; requires the token when one is configured |
| `GET /ws` | WebSocket for snapshots, events, and commands |
| `GET /api/emojis` | Emoji catalogue used by the browser picker |
| `GET /static/...` | JavaScript, CSS, and image assets |

WebSocket commands include `connect`, `close`, `send`, `addDm`, `nodeAction`,
`config`, `saveConfig`, `clearLog`, and `clearTraces`. Events include
`snapshot`, `conn`, `nodes`, `page`, `pagename`, `msg`, `msgstatus`, `status`,
`log`, `logclear`, `trace`, `traces`, `config`, `sound`, `sent`, and
`openpage`.

### Web security

There is no HTTPS and no user login. Anyone who can open the page can send
messages through the radio.

- Keep the default `127.0.0.1` binding unless you trust the network.
- Prefer an SSH tunnel, VPN, or authenticated reverse proxy for remote access.
- Use `--token` whenever the server listens on a non-loopback interface.
- Do not expose the port directly to the public internet.

## Configuration and data

All front ends use the same files in the user's home directory:

```text
~/.flamingo_meshapp/meshapp_config.yml    Application settings
~/.flamingo_meshapp/meshapp_nodedb.yml   Known-node database
```

The directory is created automatically. Missing values are filled from
`default_config.py` when the configuration loads, so older config files keep
working as new settings are added. A commented sample is provided in
`src/meshapp_config.example.yml` as a starting point.

Common settings include:

| Setting | Default | Notes |
| --- | --- | --- |
| `General:AutoConnect` | `true` | Connect automatically when exactly one serial port is present |
| `General:LogDirectory` | empty | Log directory on the machine running MeshApp; takes effect on restart |
| `General:EnableDeviceLogEcho` | `false` | Echo radio debug output to the Device Log; can affect performance |
| `General:AutoTapback` | `false` | Enable keyword-triggered automatic replies |
| `General:AutoTapbackKeyword` | `response` | First word that triggers the automatic reply |
| `General:AutoTapbackChannel` | `0` | Channel monitored for automatic replies |
| `General:UseEnterToSend` | `false` | Make `Enter` send instead of inserting a newline |
| `General:EnableSounds` | `true` | Connection and message notification sounds |
| `GUI:UseDarkStyle` | `false` | Dark theme |
| `GUI:LogoUrl` | `/static/hcru_logo.png` | Web app logo beside the title; URL or path served by the web app, empty hides it |
| `GUI:EnableFontScaling` | `false` | GUI font scaling |
| `GUI:FontDpi` | `96` | GUI font DPI |
| `GUI:WidgetScale` | `1.0` | GUI widget scale |

The GUI can edit every setting. The terminal and web apps expose the shared
General and display settings that apply to them. Delete `meshapp_nodedb.yml`
while MeshApp is not running to start with a fresh node database.

## Logging

Each front end writes the same three log types:

| File | Contents |
| --- | --- |
| `meshappLog_*.txt` | Everything shown in the System Log |
| `<port>_debug_*.txt` | Raw debug output from the radio |
| `meshappNodeMessages_*.txt` | Text messages only, suitable for incident records |

Files go to `General:LogDirectory`, or to the system temporary directory if the
setting is empty or unavailable.

## Development notes

Install shared and front-end dependencies from the `meshapp` directory:

```bash
cd meshapp
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m pip install textual aiohttp
```

Run entry points from this `src` directory:

```bash
python meshmain.py
python meshmain_tli.py
python meshmain_webapp.py
```

There is no automated test suite in this directory. A syntax check is still
useful after edits:

```bash
python -m py_compile meshmain.py meshmain_tli.py meshmain_webapp.py meshmain_webapp_config.py
```

When changing behaviour, keep the browser implementation in step with the GUI
and terminal clients. The three apps intentionally share configuration keys,
message status strings, and logging behaviour.

## See also

- [MeshApp user guide](../README.md) - installation, running, settings, and
  troubleshooting
- [Flamingo project README](../../README.md) - hardware, firmware, radio setup,
  and deployment background
