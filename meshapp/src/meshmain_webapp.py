#!/usr/bin/env python3
"""
meshmain_webapp.py - browser version of Flamingo MeshApp.

A small web server owns the radio connection (exactly like meshmain.py /
meshmain_tli.py do) and any number of browser tabs can watch and use it at
the same time over a websocket.  utils.py / default_config.py are reused
unchanged, so config (~/.flamingo_meshapp/) and the node database are shared
with the GUI and terminal versions.  PySide6 and Textual are NOT needed.

The browser front end lives in web/ (index.html plus static/app.js and
static/style.css); tunables and deployment defaults live in
meshmain_webapp_config.py.

    pip install aiohttp meshtastic pypubsub emoji pyserial pyyaml deepdiff
    python meshmain_webapp.py                 # then open http://127.0.0.1:8080
    python meshmain_webapp.py --open          # ... and open the browser for you

Options:
    --host 127.0.0.1   interface to listen on (see the warning below)
    --port 8080
    --token SECRET     require ?token=SECRET the first time the page is opened
                       (it is then remembered in a cookie).  Use this whenever
                       you listen on anything other than localhost.

WARNING: whoever can open the page can send messages through your radio.
There is no HTTPS and no user login; keep it on localhost, or put it behind
something you trust (SSH tunnel, VPN, reverse proxy with auth).
"""

import sys
import types

# utils.py does "from pyside_imports import *" (PySide6/Qt) but never uses it.
if 'pyside_imports' not in sys.modules:
    sys.modules['pyside_imports'] = types.ModuleType('pyside_imports')

import argparse
import asyncio
import collections
import io
import json
import logging
import os
import secrets
import threading
import time
import webbrowser
from copy import deepcopy
from urllib.parse import urlparse

try:
    import emoji
    import yaml
    import meshtastic.mesh_interface
    import meshtastic.serial_interface
    from pubsub import pub
    from google.protobuf.json_format import MessageToDict
    from aiohttp import web, WSMsgType
    try:
        from meshtastic.protobuf import mesh_pb2, portnums_pb2
    except ImportError:   # older meshtastic releases
        from meshtastic import mesh_pb2, portnums_pb2
except ImportError as _e:  # pragma: no cover
    print(f"Missing dependency: {_e}.\n"
          "Install with:  pip install aiohttp meshtastic pypubsub emoji pyserial pyyaml deepdiff")
    sys.exit(1)

from utils import (MeshAppContext, convertNodeId, isBroadcastId, filterColorCode, listSerialPorts,
                   getTemporaryFilename, getNodeLongShortNames, logNodeMessage, outputLogMessage,
                   outputStackTrace, outputStatusMessageMainWindow)
from meshmain_webapp_config import (BuildNumber, MAX_MESSAGE_BYTES, DEFAULT_HOST, DEFAULT_PORT,
                                    INDEX_FILE, STATIC_DIR, WS_HEARTBEAT_SECONDS, LOG_BUFFER_LINES,
                                    IDLE_TICK_SECONDS, NODE_UPDATE_TICK_SECONDS, PORT_SCAN_TICK_SECONDS,
                                    ORPHAN_ACK_LIMIT, ORPHAN_ACK_TRIM, AUTO_CONNECT_RETRY_SECONDS,
                                    BROWSER_OPEN_DELAY_SECONDS,
                                    TRACE_RESULT_LIMIT, TRACE_TIMEOUT_MAX, TRACE_TIMEOUT_PER_NODE,
                                    TRACE_HOP_LIMIT_MAX, AUTO_TAPBACK_EMOJI, AUTO_TAPBACK_CHANNEL_COUNT,
                                    CONFIG_KEYS)


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def clipToBytes(text, limit=MAX_MESSAGE_BYTES):
    data = text.encode('utf-8')
    if len(data) <= limit:
        return text
    return data[:limit].decode('utf-8', errors='ignore')


def nodeLabel(nodeId):
    node = MeshAppContext.getNodeById(nodeId)
    if node is not None and node.longName:
        return node.longName
    return str(nodeId)


# ----------------------------------------------------------------------------
# logging (same structure as the GUI; the System Log tab is fed by a handler)
# ----------------------------------------------------------------------------

class MeshappStream(io.IOBase):
    """Receives the device debug output; writes it to a file and (optionally) the Device Log."""

    def __init__(self, filestream):
        self.filestream = filestream

    def read(self, size=-1):
        return "data"

    def write(self, b):
        orgLen = len(b)
        b = filterColorCode(b)
        if self.filestream.closed:
            return orgLen
        self.filestream.write(b)
        self.filestream.flush()
        if MeshAppContext.deviceLogEchoEnabled:
            app = MeshAppContext.mainWindow
            if app is not None:
                app.addAction([app.writeDeviceLog, b.rstrip()])
        return orgLen

    def close(self):
        self.filestream.close()


class MeshappLoggerFileHandler(logging.FileHandler):
    def emit(self, record):
        try:
            logging.FileHandler.emit(self, record)
        except Exception as e:
            print("ERROR: Unexpected Error writing to MeshApp log file, exiting application, error: %s/%s " % (sys.exc_info()[0], e))
            os._exit(-1)


class MeshappLoggerHandler(logging.Handler):
    """Sends log records to the browser's System Log."""

    def emit(self, record):
        verbosity = getattr(MeshAppContext.defaultLogger, 'verbosity', None)
        if (record.levelno == logging.INFO and verbosity is not None
                and verbosity > MeshAppContext.defaultVerbosity):
            return
        try:
            msg = self.format(record)
            app = MeshAppContext.mainWindow
            if app is None:
                print(msg)
            else:
                app.addAction([app.writeSysLog, msg, record.levelno])
        except Exception:
            self.handleError(record)


def configureLogging():
    logdir = MeshAppContext.getConfigOption('General:LogDirectory', default='')
    if logdir and not os.path.isdir(logdir):
        print(f"WARNING: log directory {logdir!r} does not exist, using the system temp directory")
        logdir = ''
    if logdir != '':
        logfile = getTemporaryFilename('meshappLog_', dir=logdir)
    else:
        logfile = getTemporaryFilename('meshappLog_', useOsTempDir=True)
    MeshAppContext.logfile = logfile

    topLogger = logging.getLogger('meshapp')
    topLogger.propagate = False
    topLogger.setLevel(logging.DEBUG)
    myhandler = MeshappLoggerHandler()
    myhandler.setLevel(logging.INFO)
    topLogger.addHandler(myhandler)
    fh = MeshappLoggerFileHandler(logfile, mode='w', encoding='utf-8')
    fh.setLevel(logging.DEBUG)
    topLogger.addHandler(fh)
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s',
                                  datefmt="%Y-%m-%d %H:%M:%S %z")
    fh.setFormatter(formatter)
    MeshAppContext.defaultLogger = topLogger
    logging.captureWarnings(True)

    MeshAppContext.messageLogger = logging.getLogger('nodeMessages')
    MeshAppContext.messageLogger.setLevel(logging.DEBUG)
    MeshAppContext.messageLogger.propagate = False
    if logdir != '':
        logfile = getTemporaryFilename('meshappNodeMessages_', dir=logdir)
    else:
        logfile = getTemporaryFilename('meshappNodeMessages_', useOsTempDir=True)
    fh = MeshappLoggerFileHandler(logfile, mode='w', encoding='utf-8')
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(formatter)
    MeshAppContext.messageLogger.addHandler(fh)
    MeshAppContext.messageLogFile = logfile
    return logfile


# ----------------------------------------------------------------------------
# pubsub callbacks (called from the meshtastic reader thread)
# ----------------------------------------------------------------------------

def onReceive(packet, interface):  # called when a packet arrives
    outputLogMessage(f"Received Mesh packet: {packet}")
    MeshAppContext.mainWindow.addAction([MeshAppContext.mainWindow.handleOnReceive, packet])


def onConnectionEstablished(interface, topic=pub.AUTO_TOPIC):
    MeshAppContext.mainWindow.addAction([MeshAppContext.mainWindow.handleOnConnectionEstablished, interface])


def onConnectionLost(interface, topic=pub.AUTO_TOPIC):
    MeshAppContext.mainWindow.addAction([MeshAppContext.mainWindow.handleOnConnectionLost])


# ----------------------------------------------------------------------------
# messages
# ----------------------------------------------------------------------------

class Msg(object):
    def __init__(self, id, messageType, text):
        self.id = id
        self.type = messageType      # "in" / "out"
        self.text = text
        self.nodeId = None
        self.parent = None           # parent Msg for replies / tapbacks
        self.page = None
        self.packetId = None         # out: id of sent packet; in: id of received packet (reply target)
        self.toId = 0                # non-zero: DM to this node
        self.ignoreAck = False
        self.status = ""
        self.statusColor = ""
        self.ts = time.time()

    def toJson(self):
        if self.type == "out":
            shortName = MeshAppContext.localNodeShortName or 'n/a'
            longName = MeshAppContext.localNodeLongName or 'n/a'
        else:
            longName, shortName = getNodeLongShortNames(self.nodeId)
        return {"id": self.id, "type": self.type, "nodeId": self.nodeId, "short": shortName,
                "long": longName, "text": self.text, "parent": self.parent.id if self.parent else None,
                "status": self.status, "statusColor": self.statusColor, "ts": self.ts}


class Page(object):
    """All messages of one channel or one direct-message conversation."""

    def __init__(self, key, name, kind, nodeId=None, channel=None):
        self.key = key        # "ch0", "ch1", "dm123456"
        self.name = name
        self.kind = kind      # "channel" / "dm"
        self.nodeId = nodeId
        self.channel = channel
        self.messages = []
        self.byId = {}
        self.nextId = 0

    def toJson(self, withMessages=True):
        return {"key": self.key, "name": self.name, "kind": self.kind, "nodeId": self.nodeId,
                "channel": self.channel,
                "messages": [m.toJson() for m in self.messages] if withMessages else []}


class StatusBarAdapter(object):
    """Gives utils.statusMessageCommon the QStatusBar-like API it expects."""

    def __init__(self, app):
        self.app = app
        self.isError = False

    def setStyleSheet(self, style):
        self.isError = 'red' in style

    def showMessage(self, msg):
        self.app.lastStatus = {"text": msg, "error": self.isError}
        self.app.emit({"t": "status", **self.app.lastStatus})

    def clearMessage(self):
        self.showMessage("")


# ----------------------------------------------------------------------------
# the application core (all state lives on the event loop thread)
# ----------------------------------------------------------------------------

class MeshWebApp(object):

    def __init__(self):
        self.loop = None
        self.mainThread = None
        self.pendingActions = []
        self.clients = set()
        self.systemDefaultColorName = "white"   # used by utils.statusMessageCommon
        self.statusbar = StatusBarAdapter(self)
        self.lastStatus = {"text": "", "error": False}
        self.sysLog = collections.deque(maxlen=LOG_BUFFER_LINES)
        self.devLog = collections.deque(maxlen=LOG_BUFFER_LINES)
        self.serialPorts = None
        self.activeTraceRoute = None   # always None: utils.py must not parse replies, we capture them ourselves
        self.pendingTrace = None       # {'token', 'node', 'packetId', 'timer'} while waiting for a reply
        self.traceToken = 0
        self.debugStream = None
        self.serialInterface = None
        self.uiConnected = False
        self.connecting = False
        self.scanInProgress = False
        self.nextAutoConnectTime = 0
        self.nodesDirty = True
        self.autoTapbackMessage = emoji.emojize(AUTO_TAPBACK_EMOJI)
        self.pages = {}
        self.waitingForAck = {}
        self.orphanAcks = {}
        self.messagesByPacketId = {}
        self.cleanedUp = False
        self.tasks = []
        self.traceResults = []   # newest first, shown on the Trace Routes tab
        self.nextTraceId = 0
        self.ensureChannelPage(0)
        pub.subscribe(onReceive, "meshtastic.receive")
        pub.subscribe(onConnectionEstablished, "meshtastic.connection.established")
        pub.subscribe(onConnectionLost, "meshtastic.connection.lost")

    # ------------------------------------------------------------ plumbing
    def start(self):
        self.loop = asyncio.get_running_loop()
        self.mainThread = threading.current_thread()
        pending, self.pendingActions = self.pendingActions, []
        for item in pending:
            self._runAction(item)
        self.tasks = [asyncio.ensure_future(self.idleTask()), asyncio.ensure_future(self.portScanTask()),
                      asyncio.ensure_future(self.nodesTask())]
        self.printWelcome()

    def addAction(self, item):
        """Thread safe: run [callable, *args] on the event loop thread."""
        if self.loop is None:
            self.pendingActions.append(item)
        elif threading.current_thread() is self.mainThread:
            self._runAction(item)
        else:
            self.loop.call_soon_threadsafe(self._runAction, item)

    def _runAction(self, item):
        if callable(item[0]):
            try:
                item[0](*item[1:])
            except Exception as e:
                outputLogMessage("ERROR: Error calling action, method: %s, error: %s/%s " % (
                    item[0], sys.exc_info()[0], e), level=logging.ERROR)
                outputStackTrace(sys.exc_info()[2])

    def emit(self, obj):
        """Send an event to every connected browser."""
        if not self.clients or self.loop is None:
            return
        text = json.dumps(obj, default=str)
        for ws in list(self.clients):
            asyncio.ensure_future(self._send(ws, text))

    async def _send(self, ws, text):
        try:
            await ws.send_str(text)
        except Exception:
            self.clients.discard(ws)

    def sendTo(self, ws, obj):
        asyncio.ensure_future(self._send(ws, json.dumps(obj, default=str)))

    def isTabExposed(self, name):   # used by utils only when mainTab=True
        return True

    # ------------------------------------------------------------- logs
    def writeSysLog(self, msg, level=logging.INFO):
        kind = "error" if level >= logging.ERROR else "warn" if level >= logging.WARNING else "info"
        entry = {"text": msg, "level": kind}
        self.sysLog.append(entry)
        self.emit({"t": "log", "which": "sys", **entry})

    def writeDeviceLog(self, msg):
        entry = {"text": msg, "level": "info"}
        self.devLog.append(entry)
        self.emit({"t": "log", "which": "dev", **entry})

    def printWelcome(self):
        outputLogMessage(f"Welcome to Meshapp (web), Build {BuildNumber}- logfile is {MeshAppContext.logfile}, "
                         f"Message-only log is {MeshAppContext.messageLogFile}")

    # ------------------------------------------------------------ snapshots
    def connJson(self):
        return {"connected": self.uiConnected, "connecting": self.connecting,
                "hasInterface": self.serialInterface is not None, "ports": self.serialPorts or [],
                "localName": MeshAppContext.localNodeLongName, "localId": MeshAppContext.localNodeId,
                "activeTraceRoute": self.pendingTrace["node"].id if self.pendingTrace else None,
                "trace": ({"elapsed": time.monotonic() - self.pendingTrace["started"],
                           "timeout": self.pendingTrace["timeout"]} if self.pendingTrace else None)}

    def configJson(self):
        g = MeshAppContext.getConfigOption
        return {"AutoConnect": bool(g('General:AutoConnect', default=False)),
                "UseEnterToSend": bool(g('General:UseEnterToSend', default=False)),
                "EnableSounds": bool(g('General:EnableSounds', default=False)),
                "EnableDeviceLogEcho": bool(g('General:EnableDeviceLogEcho', default=False)),
                "AutoTapback": bool(g('General:AutoTapback', default=False)),
                "AutoTapbackKeyword": str(g('General:AutoTapbackKeyword', default='response')),
                "AutoTapbackChannel": g('General:AutoTapbackChannel', default=0),
                "LogDirectory": str(g('General:LogDirectory', default='') or ''),
                "UseDarkStyle": bool(g('GUI:UseDarkStyle', default=False)),
                "LogoUrl": str(g('GUI:LogoUrl', default='') or '').strip(),
                "ConfigPath": MeshAppContext.getConfigFilePath()}

    @staticmethod
    def pathJson(path):
        """utils stores a path as [header, [node, node, ...]] (or "" when there was no data)."""
        if isinstance(path, (list, tuple)) and len(path) >= 2:
            return {"header": str(path[0]), "nodes": [str(n) for n in path[1]]}
        return None

    def safeDescription(self, node):
        """Node.description() raises for a trace route with missing direction data; don't lose the node."""
        try:
            return node.description()
        except Exception:
            desc = []
            for attr in sorted(vars(node).keys()):
                if attr != 'traceRoutes':
                    desc.append([f"{attr} : {getattr(node, attr)}"])
            for ts, pair in node.traceRoutes:
                items = [[f"Traceroute {ts} "]]
                for path, label in zip(pair, ("Forward", "Backward")):
                    p = self.pathJson(path)
                    items.append([[p["header"]]] + [[n] for n in p["nodes"]] if p else [[f"{label}: no data"]])
                desc.append(items)
            return desc

    def nodesJson(self):
        out = []
        for node in MeshAppContext.nodeDb.values():
            desc = self.safeDescription(node)
            out.append({"id": node.id, "shortName": node.shortName, "longName": node.longName,
                        "displayName": node.getDisplayName(), "lastUpdate": node.lastUpdate,
                        "batteryLevel": node.batteryLevel, "hops": node.hops, "desc": desc,
                        "isLocal": node.id == MeshAppContext.localNodeId})
        return out

    def snapshot(self):
        return {"t": "snapshot", "build": BuildNumber, "conn": self.connJson(),
                "pages": [p.toJson() for p in self.pages.values()], "nodes": self.nodesJson(),
                "config": self.configJson(), "status": self.lastStatus, "traces": self.traceResults,
                "logs": {"sys": list(self.sysLog), "dev": list(self.devLog)}}

    # ----------------------------------------------------- background tasks
    async def idleTask(self):
        """Orphan acks: an ack may arrive before we are ready to handle it."""
        while True:
            await asyncio.sleep(IDLE_TICK_SECONDS)
            try:
                if self.orphanAcks and self.waitingForAck:
                    found = None
                    for requestId, aDict in self.orphanAcks.items():
                        if requestId in self.waitingForAck:
                            self.handleMessageAck(requestId, aDict['errorReason'], aDict['fromId'])
                            found = requestId
                            break
                    if found:
                        self.orphanAcks.pop(found)
                if len(self.orphanAcks) > ORPHAN_ACK_LIMIT:
                    for key in list(self.orphanAcks)[:ORPHAN_ACK_TRIM]:
                        self.orphanAcks.pop(key, None)
            except Exception as e:
                outputLogMessage(f"ERROR: idle task error {e}", level=logging.ERROR)

    async def nodesTask(self):
        while True:
            await asyncio.sleep(NODE_UPDATE_TICK_SECONDS)
            if self.nodesDirty and self.clients:
                self.nodesDirty = False
                self.emit({"t": "nodes", "nodes": self.nodesJson()})

    async def portScanTask(self):
        while True:
            await asyncio.sleep(PORT_SCAN_TICK_SECONDS)
            if MeshAppContext.isMeshConnected or self.connecting:
                continue
            try:
                ports = await self.loop.run_in_executor(None, listSerialPorts)
                names = sorted(p['device'] for p in ports)
            except Exception:
                names = []
            self.portsScanned(names)

    def portsScanned(self, names):
        if MeshAppContext.isMeshConnected or self.connecting:
            return
        if names:
            if self.serialPorts != names:
                outputStatusMessageMainWindow("Found connected serial ports")
                self.serialPorts = names
                self.emit({"t": "conn", **self.connJson()})
            if (len(names) == 1 and MeshAppContext.getConfigOption('General:AutoConnect', default=False)
                    and time.time() >= self.nextAutoConnectTime and self.serialInterface is None):
                self.startConnect(names[0])
        elif self.serialPorts != []:
            outputStatusMessageMainWindow("No serial ports connected")
            self.serialPorts = []
            self.emit({"t": "conn", **self.connJson()})

    # ------------------------------------------------------------ connection
    def startConnect(self, comPort):
        if self.connecting or self.serialInterface is not None:
            return
        self.connecting = True
        self.emit({"t": "conn", **self.connJson()})
        outputStatusMessageMainWindow(f"Connecting to {comPort} ...")
        threading.Thread(target=self._connectThread, args=(comPort,), daemon=True).start()

    def _connectThread(self, comPort):
        """Worker thread: opening the interface blocks until the radio answers."""
        debugStream = None
        logdir = MeshAppContext.getConfigOption('General:LogDirectory', default='')
        try:
            base = f"{os.path.basename(comPort)}_debug_"
            if logdir != '' and os.path.isdir(logdir):
                debugFile = getTemporaryFilename(base, dir=logdir)
            else:
                debugFile = getTemporaryFilename(base, useOsTempDir=True)
            debugStream = MeshappStream(open(debugFile, "w", encoding="utf-8"))
        except Exception:
            debugStream = None
        try:
            interface = meshtastic.serial_interface.SerialInterface(devPath=comPort, debugOut=debugStream)
        except Exception as e:
            self.addAction([self._connectFailed, comPort, e, debugStream])
            return
        self.addAction([self._connectDone, interface, debugStream])

    def _connectDone(self, interface, debugStream):
        self.connecting = False
        if self.serialInterface is None:
            self.serialInterface = interface
        self.debugStream = debugStream
        MeshAppContext.isMeshConnected = True
        self.emit({"t": "conn", **self.connJson()})

    def _connectFailed(self, comPort, error, debugStream):
        self.connecting = False
        self.nextAutoConnectTime = time.time() + AUTO_CONNECT_RETRY_SECONDS   # don't hammer a failing port
        if debugStream is not None:
            try:
                debugStream.close()
            except Exception:
                pass
        outputLogMessage(f"ERROR: error in connecting serial device {comPort}: {type(error)}/{error}",
                         level=logging.ERROR, echoStatus=True)
        self.emit({"t": "conn", **self.connJson()})

    def doCloseConnection(self):
        if self.serialInterface:
            try:
                if self.debugStream:
                    self.debugStream.close()
                    self.debugStream = None
                self.serialInterface.close()
                self.serialInterface = None
                MeshAppContext.isMeshConnected = False
            except Exception as e:
                outputLogMessage(f"ERROR: error while disconnecting interface {sys.exc_info()[0]}/{e}",
                                 level=logging.ERROR, echoStatus=True)
            self.setConnectedState(False)

    def handleOnConnectionEstablished(self, interface=None):
        if self.serialInterface is None and interface is not None:
            self.serialInterface = interface
        if self.serialInterface is None:
            outputLogMessage("ERROR: unable to connect to device. Try re-connecting or power cycling the attached device.",
                             level=logging.ERROR, echoStatus=True)
            return
        try:
            shortName = self.serialInterface.getShortName()
            longName = self.serialInterface.getLongName()
        except Exception:
            shortName = longName = "?"
        self.addChannels()
        outputLogMessage(f"Connected to meshtastic device: {shortName}/{longName}", echoStatus=True)
        MeshAppContext.addLocalNodeToDb()
        self.setConnectedState(True)
        self.sound("connect")

    def handleOnConnectionLost(self):
        outputLogMessage("Disconnected from meshtastic device", echoStatus=True)
        MeshAppContext.isMeshConnected = False
        if self.pendingTrace is not None:
            self.traceFailed(self.pendingTrace["node"], "Connection lost")
        self.setConnectedState(False)
        self.sound("disconnect")
        self.serialInterface = None
        if self.debugStream is not None:
            try:
                self.debugStream.close()
            except Exception:
                pass
            self.debugStream = None

    def setConnectedState(self, connected):
        MeshAppContext.isMeshConnected = connected
        self.uiConnected = connected
        self.nodesDirty = True
        self.emit({"t": "conn", **self.connJson()})

    def sound(self, kind):
        if MeshAppContext.getConfigOption('General:EnableSounds', default=False):
            self.emit({"t": "sound", "kind": kind})

    # --------------------------------------------------------------- packets
    def handleOnReceive(self, packet):
        # Each stage is independent: a problem updating the node database must never stop
        # a text message from being displayed.
        for stage in (MeshAppContext.updateNodeDbFromPacket, MeshAppContext.handleAckPacket, self.handleMessage):
            try:
                stage(packet)
            except Exception as e:
                outputLogMessage(f"ERROR: unexpected error in {getattr(stage, '__name__', stage)}: {sys.exc_info()[0]}/{e}",
                                 level=logging.ERROR)
                outputStackTrace(sys.exc_info()[2])
        self.nodesDirty = True

    def recordTrace(self, node, forward=None, backward=None, when=None, error=None):
        self.nextTraceId += 1
        result = {"id": self.nextTraceId, "ts": time.time(), "when": when or time.strftime("%H:%M:%S %m-%d-%Y"),
                  "nodeId": node.id, "nodeName": node.getDisplayName(), "forward": forward,
                  "backward": backward, "error": error}
        self.traceResults.insert(0, result)
        del self.traceResults[TRACE_RESULT_LIMIT:]
        self.emit({"t": "trace", "result": result})

    # ---------------------------------------------------------------- trace route
    def nodeName(self, num):
        node = MeshAppContext.getNodeById(num)
        if node is not None and node.longName:
            return node.longName
        return f"!{num:08x}"

    def clearPendingTrace(self, removeHandler=True):
        pending, self.pendingTrace = self.pendingTrace, None
        if pending is not None:
            pending["timer"].cancel()
            iface = self.serialInterface
            if removeHandler and iface is not None:
                iface.responseHandlers.pop(pending["packetId"], None)
        return pending

    def startTraceRoute(self, node):
        """
        Same request meshtastic's sendTraceRoute() sends, but without its blocking wait and print():
        the library lets us pass our own onResponse callback to sendData, so the reply comes to us
        as data and we can show it in the page.
        """
        iface = self.serialInterface
        # utils asks for 18, but the protocol maximum is 7 hops
        hopLimit = min(MeshAppContext.getMaxHopLimitForTraceRoute(), TRACE_HOP_LIMIT_MAX)
        self.traceToken += 1
        token = self.traceToken

        def onResponse(p):   # meshtastic reader thread
            self.addAction([self.traceResponse, token, p])
        try:
            packet = iface.sendData(mesh_pb2.RouteDiscovery(), destinationId=node.id,
                                    portNum=portnums_pb2.PortNum.TRACEROUTE_APP, wantResponse=True,
                                    onResponse=onResponse, channelIndex=0, hopLimit=hopLimit)
        except Exception as e:
            self.traceFailed(node, e)
            return
        # meshtastic's own wait is TRACE_TIMEOUT_PER_NODE seconds per known node (up to hop limit + 1
        # nodes), which comes to minutes on a real mesh; a reply that is going to arrive does so well
        # within TRACE_TIMEOUT_MAX seconds.
        nodesFactor = (len(iface.nodes) - 1) if getattr(iface, "nodes", None) else (hopLimit + 1)
        timeout = min(TRACE_TIMEOUT_PER_NODE * max(1, min(nodesFactor, hopLimit + 1)), TRACE_TIMEOUT_MAX)
        self.pendingTrace = {"token": token, "node": node, "packetId": packet.id, "started": time.monotonic(),
                             "timeout": timeout, "timer": self.loop.call_later(timeout, self.traceTimeout, token)}
        outputLogMessage(f"Trace route request {packet.id} sent to {node.longName} (hop limit {hopLimit}), "
                         f"waiting up to {timeout} s for the reply")
        self.emit({"t": "conn", **self.connJson()})

    def cancelTrace(self):
        pending = self.clearPendingTrace()
        self.emit({"t": "conn", **self.connJson()})
        if pending is not None:
            outputStatusMessageMainWindow(f"Trace Route to {pending['node'].getDisplayName()} canceled")

    def traceTimeout(self, token):
        if self.pendingTrace is not None and self.pendingTrace["token"] == token:
            self.traceFailed(self.pendingTrace["node"], "Timed out waiting for trace route reply")

    def traceFailed(self, node, error):
        self.clearPendingTrace()
        self.recordTrace(node, error=str(error))
        self.emit({"t": "conn", **self.connJson()})
        outputLogMessage(f"ERROR: Traceroute error for node {node.longName}, {error}", level=logging.ERROR, echoStatus=True)

    def traceResponse(self, token, p):
        """The reply (or a NAK) to our trace route request.  Runs on the event loop thread."""
        if self.pendingTrace is None or self.pendingTrace["token"] != token:
            return   # cancelled or timed out meanwhile
        node = self.pendingTrace["node"]
        decoded = p.get("decoded", {})
        outputLogMessage(f"Trace route reply received from {node.longName} after "
                         f"{time.monotonic() - self.pendingTrace['started']:.1f} s ({decoded.get('portnum')})")
        if decoded.get("portnum") == "ROUTING_APP":
            error = decoded.get("routing", {}).get("errorReason", "NONE")
            self.traceFailed(node, f"Traceroute failed: {error}" if error != "NONE" else "no route data returned")
            return
        try:
            rd = mesh_pb2.RouteDiscovery()
            rd.ParseFromString(decoded["payload"])
            d = MessageToDict(rd)
            forward, backward = self.describeRoute(p, d)
        except Exception as e:
            self.traceFailed(node, f"unable to read trace route reply: {e}")
            return
        self.clearPendingTrace(removeHandler=False)
        when = time.strftime("%H:%M:%S %m-%d-%Y")
        # keep the node's own history (Nodes tab details), in the format utils.Node.description() expects
        node.traceRoutes.insert(0, [when, [[forward["header"], forward["nodes"]],
                                           [backward["header"], backward["nodes"]] if backward else ["Backward (no data)", []]]])
        self.nodesDirty = True
        self.recordTrace(node, forward=forward, backward=backward, when=when)
        self.emit({"t": "conn", **self.connJson()})
        outputLogMessage(f"Trace Route to {node.longName} complete.", echoStatus=True)

    def describeRoute(self, p, d):
        """Turn the RouteDiscovery reply into display lines (same rules as meshtastic's own printout)."""
        UNK_SNR = -128   # value representing unknown SNR

        def snrText(values, idx, valid):
            return "?" if not valid or values[idx] == UNK_SNR else f"{values[idx] / 4}"

        route = d.get("route", [])
        snrTowards = d.get("snrTowards", [])
        validTowards = len(snrTowards) == len(route) + 1
        nodes = [self.nodeName(p["to"])]   # response destination = us
        for idx, num in enumerate(route):
            nodes.append(f"{self.nodeName(num)} ({snrText(snrTowards, idx, validTowards)}dB)")
        nodes.append(f"{self.nodeName(p['from'])} ({snrText(snrTowards, len(route), validTowards)}dB)")
        forward = {"header": f"Forward ({len(route)} hops)", "nodes": nodes}

        routeBack = d.get("routeBack", [])
        snrBack = d.get("snrBack", [])
        backward = None
        # only valid if hopStart is set and there is an SNR entry for the origin
        if "hopStart" in p and len(snrBack) == len(routeBack) + 1:
            nodes = [self.nodeName(p["from"])]
            for idx, num in enumerate(routeBack):
                nodes.append(f"{self.nodeName(num)} ({snrText(snrBack, idx, True)}dB)")
            nodes.append(f"{self.nodeName(p['to'])} ({snrText(snrBack, len(routeBack), True)}dB)")
            backward = {"header": f"Backward ({len(routeBack)} hops)", "nodes": nodes}
        return forward, backward

    def handleMessage(self, packet):
        decoded = packet.get('decoded', None)
        if decoded is None:
            return
        fromId = packet.get('from', None)
        toId = packet.get('to', None)
        portnum = decoded.get('portnum', None)
        if portnum not in ('TEXT_MESSAGE_APP', 'TEXT_MESSAGE_COMPRESSED_APP'):
            return
        payload = decoded.get('payload', None)
        if isinstance(payload, str):
            payload = payload.encode('utf-8')
        if not payload and decoded.get('text'):
            payload = str(decoded.get('text')).encode('utf-8')
        replyId = decoded.get('replyId', None)
        hopStart = packet.get('hopStart', 0) or 0
        hopLimit = packet.get('hopLimit', 0) or 0
        packetId = packet.get('id', None)
        node = MeshAppContext.getNodeById(fromId)
        if node:
            node.hops = hopStart - hopLimit
        if toId is None or fromId is None or not payload:
            outputLogMessage(f"Text packet ignored (missing from/to/payload): from={fromId} to={toId} portnum={portnum}")
            return
        if not isBroadcastId(toId):
            if convertNodeId(toId) == MeshAppContext.localNodeId:
                outputLogMessage(f"Text message: direct message from {fromId}")
                self.displayDirectMessage(payload, fromId, replyId, packetId)
            else:
                outputLogMessage(f"Text message ignored: addressed to node {toId}, this node is {MeshAppContext.localNodeId}")
        else:
            channel = packet.get('channel', 0)
            outputLogMessage(f"Text message: channel {channel} from {fromId}")
            self.displayChannelMessage(payload, fromId, channel, replyId, packetId)

    def displayDirectMessage(self, payload, remoteId, replyId, packetId):
        remoteId = convertNodeId(remoteId)
        page = self.ensureDirectMessagePage(remoteId)
        longName, _ = getNodeLongShortNames(remoteId)
        text = payload.decode("utf-8", errors="replace")
        logNodeMessage(f"DM FROM:{longName}, TO: {MeshAppContext.localNodeLongName} >> {text}")
        self.displayMessage(page, "in", text, remoteId, packetId=packetId, replyId=replyId)

    def displayChannelMessage(self, payload, fromId, channel, replyId, packetId):
        longName, _ = getNodeLongShortNames(fromId)
        text = payload.decode("utf-8", errors="replace")
        page = self.ensureChannelPage(channel)
        msg = self.displayMessage(page, "in", text, fromId, packetId=packetId, replyId=replyId)
        logNodeMessage(f"Channel {page.name} FROM:{longName} >> {text}")
        if (msg is not None and MeshAppContext.getConfigOption('General:AutoTapback', default=False)
                and MeshAppContext.getConfigOption('General:AutoTapbackChannel', default=0) == channel):
            keyword = MeshAppContext.getConfigOption('General:AutoTapbackKeyword', default='')
            words = text.split()
            if (isinstance(keyword, str) and keyword and words and words[0].lower() == keyword.lower()
                    and convertNodeId(fromId) != MeshAppContext.localNodeId):
                # answer on the channel the keyword arrived on, as a reply to that message
                self.sendTextToPage(page, self.autoTapbackMessage, replyMsg=msg)

    def displayMessage(self, page, messageType, text, fromId, packetId=None, wantAck=True,
                       replyId=None, replyMsg=None):
        if messageType == "in":
            self.sound("message")
            nodeId = fromId
        else:
            nodeId = MeshAppContext.localNodeId
        page.nextId += 1
        msg = Msg(page.nextId, messageType, text)
        msg.nodeId = nodeId
        msg.packetId = packetId

        target = replyMsg
        if target is None and replyId:
            target = self.messagesByPacketId.get(replyId, None)
        if messageType == "out" and wantAck:
            if not (packetId and packetId in self.orphanAcks):
                msg.status = "Ack Wait"
                msg.statusColor = "wait"
        if target is not None:
            # a reply or tapback is shown under the message it answers, on that message's page
            msg.parent = target
            page = target.page or page
        msg.page = page
        page.messages.append(msg)
        page.byId[msg.id] = msg
        if packetId is not None:
            self.messagesByPacketId[packetId] = msg
        if messageType == "in" and target is None:
            longName, shortName = getNodeLongShortNames(fromId)
            outputStatusMessageMainWindow(f"{page.name}: IN ({shortName}/{longName}): {text}")
        self.emit({"t": "msg", "page": page.key, "msg": msg.toJson()})
        return msg

    def handleMessageAck(self, requestId, errorReason, fromId):
        msg = self.waitingForAck.get(requestId, None)
        if msg is None:
            # the ack can come back before we are ready to handle it
            self.orphanAcks[requestId] = {'errorReason': errorReason, 'fromId': fromId}
            return
        if msg.ignoreAck:
            self.waitingForAck.pop(requestId, None)
            return
        color = "ok"
        if errorReason == 'NONE':
            statusText = "Delivered"
            if not (msg.toId and msg.toId != fromId):
                # a DM acked by another node only means "relayed"; keep waiting for the real ack
                msg.ignoreAck = True
        elif errorReason == 'MAX_RETRANSMIT':
            statusText, color = "Max Xmit", "error"
            msg.ignoreAck = True
        elif errorReason == 'NO_CHANNEL':
            statusText, color = "NoChannel", "error"
            msg.ignoreAck = True
        else:
            statusText, color = f"{errorReason}", "error"
            msg.ignoreAck = True
        self.waitingForAck.pop(requestId, None)
        msg.status = statusText
        msg.statusColor = color
        self.emit({"t": "msgstatus", "page": msg.page.key, "id": msg.id, "status": statusText, "color": color})

    # -------------------------------------------------------- pages / channels
    def ensureChannelPage(self, channel):
        key = f"ch{channel}"
        page = self.pages.get(key)
        if page is None:
            page = Page(key, f"Ch.{channel}", "channel", channel=channel)
            self.pages[key] = page
            self.emit({"t": "page", "page": page.toJson(False)})
        return page

    def setChannelName(self, name, channel):
        page = self.ensureChannelPage(channel)
        if page.name != name:
            page.name = name
            self.emit({"t": "pagename", "key": page.key, "name": name})

    def ensureDirectMessagePage(self, remoteId):
        key = f"dm{remoteId}"
        page = self.pages.get(key)
        if page is None:
            page = Page(key, nodeLabel(remoteId), "dm", nodeId=remoteId)
            self.pages[key] = page
            self.emit({"t": "page", "page": page.toJson(False)})
        return page

    def addChannels(self):
        """Called on connection: one page per configured channel."""
        myNode = self.serialInterface.localNode
        if not myNode.channels:
            return
        for index, c in enumerate(myNode.channels):
            name = f"Ch.{index}"
            hasName = bool(c.settings and c.settings.name)
            if hasName:
                name = f"Ch.{index} {c.settings.name}"
            if hasName or index == 0 or getattr(c, 'role', 0) != 0:
                self.setChannelName(name, index)

    # --- called by utils.py ---
    def updateNodesTab(self):
        self.nodesDirty = True

    def updateDmTabsComboBox(self):
        self.nodesDirty = True

    def regenerateMessages(self, changedNodeId):
        """Some node name changed: refresh the names shown in messages and DM tab labels."""
        changedNodeId = convertNodeId(changedNodeId)
        for page in self.pages.values():
            if page.kind == "dm" and page.nodeId == changedNodeId and page.name != nodeLabel(changedNodeId):
                page.name = nodeLabel(changedNodeId)
                self.emit({"t": "pagename", "key": page.key, "name": page.name})
            if any(m.type == "in" and m.nodeId == changedNodeId for m in page.messages):
                self.emit({"t": "page", "page": page.toJson(True)})

    # ----------------------------------------------------------------- sending
    def sendTextToPage(self, page, text, replyMsg=None):
        """Returns True if sent.  Problems are reported on the status bar."""
        if not text.strip():
            outputStatusMessageMainWindow("Nothing to send")
            return False
        iface = self.serialInterface
        if iface is None or not MeshAppContext.isMeshConnected:
            outputStatusMessageMainWindow("Not connected - unable to send message", level=logging.ERROR)
            return False
        text = clipToBytes(text)
        kwargs = {'wantAck': True, 'wantResponse': False}
        if replyMsg is not None and replyMsg.packetId:
            kwargs['replyId'] = replyMsg.packetId
        try:
            if page.kind == 'dm':
                node = MeshAppContext.getNodeById(page.nodeId)
                if node is None:
                    outputLogMessage(f"ERROR: node {page.name} cannot be found, unable to send message.",
                                     level=logging.ERROR, echoStatus=True)
                    return False
                packet = iface.sendText(text, node.id, **kwargs)
            else:
                packet = iface.sendText(text, '^all', channelIndex=page.channel, **kwargs)
        except Exception as e:
            outputLogMessage(f"ERROR: unable to send message: {sys.exc_info()[0]}/{e}",
                             level=logging.ERROR, echoStatus=True)
            return False
        msg = self.displayMessage(page, "out", text, MeshAppContext.localNodeId, packetId=packet.id,
                                  wantAck=True, replyMsg=replyMsg)
        msg.packetId = packet.id
        if page.kind == 'dm':
            msg.toId = page.nodeId
            outputLogMessage(f"Packet waiting for ack: {packet.id} to node {page.nodeId}")
            logNodeMessage(f"DM FROM: {MeshAppContext.localNodeLongName}, TO:{page.name} >> {text}")
        else:
            outputLogMessage(f"Packet waiting for ack: {packet.id}")
            logNodeMessage(f"Channel {page.name} FROM:{MeshAppContext.localNodeLongName} >> {text}")
        self.waitingForAck[packet.id] = msg
        return True

    # -------------------------------------------------------------- node actions
    def doRequestTelemetry(self, node):   # worker thread
        try:
            self.serialInterface.sendTelemetry(destinationId=node.id, wantResponse=True, channelIndex=0,
                                               telemetryType="device_metrics")
        except Exception as e:
            outputLogMessage(f"ERROR: Telemetry request error for node {node.longName}, {str(e)}",
                             level=logging.ERROR, echoStatus=True)

    def nodeAction(self, ws, action, nodeId):
        node = MeshAppContext.getNodeById(nodeId)
        if node is None:
            return
        name = node.getDisplayName()
        if action == "dm":
            page = self.ensureDirectMessagePage(node.id)
            self.sendTo(ws, {"t": "openpage", "key": page.key})
            return
        if node.id == MeshAppContext.localNodeId:
            outputStatusMessageMainWindow(f"No menu action items for connected node: {name}")
            return
        if action == "cancel":
            self.cancelTrace()
            return
        if self.serialInterface is None:
            outputStatusMessageMainWindow("Not connected", level=logging.ERROR)
            return
        if action == "trace":
            if self.pendingTrace:
                outputStatusMessageMainWindow("Traceroute not available, still waiting on last traceroute. Cancel to start new one.")
                return
            outputStatusMessageMainWindow(f"Sending Trace Route to {name}")
            self.startTraceRoute(node)
        elif action == "telemetry":
            outputStatusMessageMainWindow(f"Requesting telemetry from {name}")
            threading.Thread(target=self.doRequestTelemetry, args=[node], daemon=True).start()

    # ------------------------------------------------------------------ settings
    def setConfig(self, key, value):
        if key not in CONFIG_KEYS:
            return
        option, kind = CONFIG_KEYS[key]
        try:
            value = kind(value)
        except (TypeError, ValueError):
            return
        if key == "AutoTapbackKeyword" and not value:
            return   # an empty keyword is not saved (same as the GUI)
        if key == "AutoTapbackChannel" and value not in range(AUTO_TAPBACK_CHANNEL_COUNT):
            return
        if key == "LogoUrl":
            value = value.strip()
        if key == "LogDirectory":
            value = value.strip()
            if value and not os.path.isdir(value):
                outputStatusMessageMainWindow(f"Not a directory: {value}", level=logging.ERROR)
                self.emit({"t": "config", "config": self.configJson()})
                return
            outputStatusMessageMainWindow("Log directory saved (takes effect on restart)")
        MeshAppContext.setConfigOption(option, value)
        if key == "EnableDeviceLogEcho":
            MeshAppContext.deviceLogEchoEnabled = value
        self.emit({"t": "config", "config": self.configJson()})
        if key == "AutoConnect":
            self.emit({"t": "conn", **self.connJson()})

    def saveConfig(self):
        path = MeshAppContext.getConfigFilePath()
        try:
            with open(path, 'w') as f:
                yaml.safe_dump(MeshAppContext.configData, f)
            MeshAppContext.configDataOrg = deepcopy(MeshAppContext.configData)
            outputStatusMessageMainWindow(f"Configuration saved to {path}")
        except Exception as e:
            outputStatusMessageMainWindow(f"ERROR: unable to write {path}: {e}", level=logging.ERROR)

    # ------------------------------------------------------------ browser commands
    def handleCommand(self, ws, data):
        cmd = data.get("cmd")
        try:
            if cmd == "connect":
                port = data.get("port")
                if isinstance(port, str) and port:
                    self.startConnect(port)
                else:
                    outputStatusMessageMainWindow("No serial port selected", level=logging.ERROR)
            elif cmd == "close":
                self.doCloseConnection()
            elif cmd == "send":
                page = self.pages.get(data.get("page"))
                if page is None:
                    return
                reply = page.byId.get(data.get("replyTo")) if data.get("replyTo") is not None else None
                ok = self.sendTextToPage(page, str(data.get("text", "")), replyMsg=reply)
                self.sendTo(ws, {"t": "sent", "ok": ok, "page": page.key})
            elif cmd == "addDm":
                node = MeshAppContext.getNodeById(data.get("nodeId"))
                if node is not None:
                    page = self.ensureDirectMessagePage(node.id)
                    self.sendTo(ws, {"t": "openpage", "key": page.key})
            elif cmd == "nodeAction":
                self.nodeAction(ws, data.get("action"), data.get("nodeId"))
            elif cmd == "config":
                self.setConfig(data.get("key"), data.get("value"))
            elif cmd == "clearTraces":
                self.traceResults.clear()
                self.emit({"t": "traces", "traces": []})
            elif cmd == "saveConfig":
                self.saveConfig()
            elif cmd == "clearLog":
                if data.get("which") == "dev":
                    self.devLog.clear()
                else:
                    self.sysLog.clear()
                self.emit({"t": "logclear", "which": "dev" if data.get("which") == "dev" else "sys"})
                if data.get("which") != "dev":
                    self.printWelcome()
        except Exception as e:
            outputLogMessage(f"ERROR: unexpected error handling {cmd}: {sys.exc_info()[0]}/{e}",
                             level=logging.ERROR, echoStatus=True)
            outputStackTrace(sys.exc_info()[2])

    # ---------------------------------------------------------------- shutdown
    def cleanup(self):
        """What closeEvent does in the GUI, plus closing the radio interface."""
        if self.cleanedUp:
            return
        self.cleanedUp = True
        iface = self.serialInterface
        if iface is not None:
            try:
                iface.close()
            except Exception:
                pass
            self.serialInterface = None
        if self.debugStream is not None:
            try:
                self.debugStream.close()
            except Exception:
                pass
        MeshAppContext.saveConfigFile()
        MeshAppContext.saveNodeDb()


# ----------------------------------------------------------------------------
# HTTP / websocket layer
# ----------------------------------------------------------------------------

def emojiCatalog():
    """[[char, name], ...] of fully qualified emoji without skin-tone variants."""
    items = []
    for char, data in emoji.EMOJI_DATA.items():
        if data.get('status') != emoji.STATUS['fully_qualified']:
            continue
        name = data.get('en', '').strip(':').replace('_', ' ')
        if 'skin tone' in name:
            continue
        aliases = ' '.join(a.strip(':').replace('_', ' ') for a in data.get('alias', []))
        items.append([char, f"{name} {aliases}".strip()])
    return items


def makeApp(core, token):
    cache = {}
    with open(INDEX_FILE, encoding="utf-8") as f:
        indexHtml = f.read()

    def authorised(request):
        if not token:
            return True
        return (request.query.get("token") == token or request.cookies.get("meshapp_token") == token)

    async def index(request):
        if not authorised(request):
            return web.Response(status=401, text="Unauthorised: open the page with ?token=...")
        resp = web.Response(text=indexHtml, content_type="text/html")
        if token:
            resp.set_cookie("meshapp_token", token, httponly=True, samesite="Strict")
        return resp

    async def emojis(request):
        if not authorised(request):
            raise web.HTTPUnauthorized()
        if "emoji" not in cache:
            cache["emoji"] = emojiCatalog()
        return web.json_response(cache["emoji"])

    async def websocket(request):
        if not authorised(request):
            raise web.HTTPUnauthorized()
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            raise web.HTTPForbidden(text="cross-origin websocket refused")
        ws = web.WebSocketResponse(heartbeat=WS_HEARTBEAT_SECONDS)
        await ws.prepare(request)
        core.clients.add(ws)
        await ws.send_str(json.dumps(core.snapshot(), default=str))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        core.handleCommand(ws, data)
        finally:
            core.clients.discard(ws)
        return ws

    async def on_startup(app):
        core.start()

    async def on_cleanup(app):
        for t in core.tasks:
            t.cancel()
        core.cleanup()

    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/ws", websocket), web.get("/api/emojis", emojis)])
    app.router.add_static("/static/", STATIC_DIR)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    parser = argparse.ArgumentParser(description="Flamingo MeshApp in your browser")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token", default=None, help="require this token to open the page")
    parser.add_argument("--open", action="store_true", help="open the page in your browser")
    args = parser.parse_args()

    MeshAppContext.loadConfigFile()
    MeshAppContext.loadNodeDb()
    MeshAppContext.disableEventProcessingFlag = True   # no Qt event loop to pump
    configureLogging()
    core = MeshWebApp()
    MeshAppContext.mainWindow = core
    if args.host not in ("127.0.0.1", "localhost", "::1") and not args.token:
        args.token = secrets.token_urlsafe(12)
        print(f"Listening on {args.host}: generated an access token for you.")
    url = f"http://{args.host if args.host not in ('0.0.0.0', '::') else '127.0.0.1'}:{args.port}/"
    if args.token:
        url += f"?token={args.token}"
    print(f"MeshApp web UI: {url}")
    if args.open:
        threading.Timer(BROWSER_OPEN_DELAY_SECONDS, lambda: webbrowser.open(url)).start()
    web.run_app(makeApp(core, args.token), host=args.host, port=args.port, print=None)


if __name__ == '__main__':
    main()
