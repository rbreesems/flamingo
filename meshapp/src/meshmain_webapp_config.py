"""Configuration for the MeshApp browser front end (meshmain_webapp.py).

Keep deployable settings and tuning values here so meshmain_webapp.py stays
focused on application behaviour.  Static web assets live in web/.
"""

import os

# --------------------------------------------------------------------------- #
# build / application
# --------------------------------------------------------------------------- #

BuildNumber = "2.2-web"
MAX_MESSAGE_BYTES = 200

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080

# --------------------------------------------------------------------------- #
# web assets
# --------------------------------------------------------------------------- #

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
INDEX_FILE = os.path.join(WEB_DIR, "index.html")
STATIC_DIR = os.path.join(WEB_DIR, "static")

# --------------------------------------------------------------------------- #
# server / background tasks
# --------------------------------------------------------------------------- #

WS_HEARTBEAT_SECONDS = 20
LOG_BUFFER_LINES = 1000
IDLE_TICK_SECONDS = 0.25
NODE_UPDATE_TICK_SECONDS = 1.0
PORT_SCAN_TICK_SECONDS = 1.0
ORPHAN_ACK_LIMIT = 500
ORPHAN_ACK_TRIM = 250
AUTO_CONNECT_RETRY_SECONDS = 5
BROWSER_OPEN_DELAY_SECONDS = 1.0

# --------------------------------------------------------------------------- #
# trace routes
# --------------------------------------------------------------------------- #

TRACE_RESULT_LIMIT = 100
TRACE_TIMEOUT_MAX = 60
TRACE_TIMEOUT_PER_NODE = 20
TRACE_HOP_LIMIT_MAX = 7

# --------------------------------------------------------------------------- #
# messages / auto response
# --------------------------------------------------------------------------- #

AUTO_TAPBACK_EMOJI = ":thumbs_up:"
AUTO_TAPBACK_CHANNEL_COUNT = 8

# Keys accepted from the browser's Settings tab: browser key -> (config path, type)
CONFIG_KEYS = {
    "AutoConnect": ("General:AutoConnect", bool),
    "UseEnterToSend": ("General:UseEnterToSend", bool),
    "EnableSounds": ("General:EnableSounds", bool),
    "EnableDeviceLogEcho": ("General:EnableDeviceLogEcho", bool),
    "AutoTapback": ("General:AutoTapback", bool),
    "AutoTapbackKeyword": ("General:AutoTapbackKeyword", str),
    "AutoTapbackChannel": ("General:AutoTapbackChannel", int),
    "LogDirectory": ("General:LogDirectory", str),
    "UseDarkStyle": ("GUI:UseDarkStyle", bool),
    "LogoUrl": ("GUI:LogoUrl", str),
}
