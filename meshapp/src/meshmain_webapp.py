#!/usr/bin/env python3
"""
meshmain_webapp.py - browser version of Flamingo MeshApp.

A small web server owns the radio connection (exactly like meshmain.py /
meshmain_tli.py do) and any number of browser tabs can watch and use it at
the same time over a websocket.  utils.py / default_config.py are reused
unchanged, so config (~/.flamingo_meshapp/) and the node database are shared
with the GUI and terminal versions.  PySide6 and Textual are NOT needed.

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

BuildNumber = "2.2-web"
MAX_MESSAGE_BYTES = 200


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
        self.sysLog = collections.deque(maxlen=1000)
        self.devLog = collections.deque(maxlen=1000)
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
        self.autoTapbackMessage = emoji.emojize(':thumbs_up:')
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
            await asyncio.sleep(0.25)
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
                if len(self.orphanAcks) > 500:
                    for key in list(self.orphanAcks)[:250]:
                        self.orphanAcks.pop(key, None)
            except Exception as e:
                outputLogMessage(f"ERROR: idle task error {e}", level=logging.ERROR)

    async def nodesTask(self):
        while True:
            await asyncio.sleep(1.0)
            if self.nodesDirty and self.clients:
                self.nodesDirty = False
                self.emit({"t": "nodes", "nodes": self.nodesJson()})

    async def portScanTask(self):
        while True:
            await asyncio.sleep(1.0)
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
        self.nextAutoConnectTime = time.time() + 5   # don't hammer a failing port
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
        del self.traceResults[100:]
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

    TRACE_TIMEOUT_MAX = 60   # seconds

    def startTraceRoute(self, node):
        """
        Same request meshtastic's sendTraceRoute() sends, but without its blocking wait and print():
        the library lets us pass our own onResponse callback to sendData, so the reply comes to us
        as data and we can show it in the page.
        """
        iface = self.serialInterface
        # utils asks for 18, but the protocol maximum is 7 hops
        hopLimit = min(MeshAppContext.getMaxHopLimitForTraceRoute(), 7)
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
        # meshtastic's own wait is 20 s per known node (up to hop limit + 1 nodes), which comes to
        # minutes on a real mesh; a reply that is going to arrive does so well within a minute.
        nodesFactor = (len(iface.nodes) - 1) if getattr(iface, "nodes", None) else (hopLimit + 1)
        timeout = min(20 * max(1, min(nodesFactor, hopLimit + 1)), self.TRACE_TIMEOUT_MAX)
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
    CONFIG_KEYS = {"AutoConnect": ("General:AutoConnect", bool), "UseEnterToSend": ("General:UseEnterToSend", bool),
                   "EnableSounds": ("General:EnableSounds", bool),
                   "EnableDeviceLogEcho": ("General:EnableDeviceLogEcho", bool),
                   "AutoTapback": ("General:AutoTapback", bool), "AutoTapbackKeyword": ("General:AutoTapbackKeyword", str),
                   "AutoTapbackChannel": ("General:AutoTapbackChannel", int), "LogDirectory": ("General:LogDirectory", str),
                   "UseDarkStyle": ("GUI:UseDarkStyle", bool)}

    def setConfig(self, key, value):
        if key not in self.CONFIG_KEYS:
            return
        option, kind = self.CONFIG_KEYS[key]
        try:
            value = kind(value)
        except (TypeError, ValueError):
            return
        if key == "AutoTapbackKeyword" and not value:
            return   # an empty keyword is not saved (same as the GUI)
        if key == "AutoTapbackChannel" and value not in range(8):
            return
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

    def authorised(request):
        if not token:
            return True
        return (request.query.get("token") == token or request.cookies.get("meshapp_token") == token)

    async def index(request):
        if not authorised(request):
            return web.Response(status=401, text="Unauthorised: open the page with ?token=...")
        resp = web.Response(text=INDEX_HTML, content_type="text/html")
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
        ws = web.WebSocketResponse(heartbeat=20)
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
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    parser = argparse.ArgumentParser(description="Flamingo MeshApp in your browser")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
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
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    web.run_app(makeApp(core, args.token), host=args.host, port=args.port, print=None)


# ----------------------------------------------------------------------------
# the single page front end
# ----------------------------------------------------------------------------

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Flamingo MeshApp</title>
<style>
:root{--bg:#f4f5f7;--panel:#fff;--text:#1d2129;--muted:#6b7280;--border:#d9dde3;--accent:#2563eb;--accent-text:#fff;
--ok:#15803d;--err:#dc2626;--warn:#b45309;--sel:#dbeafe;--hover:#eef1f5;--out:#1d4ed8}
[data-theme=dark]{--bg:#12151a;--panel:#1b1f27;--text:#e5e7eb;--muted:#9aa3b2;--border:#2e3440;--accent:#60a5fa;--accent-text:#0b1220;
--ok:#4ade80;--err:#f87171;--warn:#fbbf24;--sel:#1e3a5f;--hover:#252b36;--out:#67e8f9}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text);display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:16px;padding:0 16px;background:var(--panel);border-bottom:1px solid var(--border);height:48px;flex:none}
header h1{font-size:16px;margin:0;white-space:nowrap}
nav{display:flex;gap:2px;height:100%}
nav button{border:0;background:none;color:var(--muted);padding:0 14px;font:inherit;cursor:pointer;border-bottom:2px solid transparent;position:relative}
nav button.active{color:var(--text);border-bottom-color:var(--accent)}
nav .badge{margin-left:6px}
.pill{margin-left:auto;display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);white-space:nowrap}
.dot{width:10px;height:10px;border-radius:50%;background:var(--err)}
.dot.on{background:var(--ok)}.dot.busy{background:var(--warn)}
#banner{display:none;background:var(--err);color:#fff;padding:6px 16px;text-align:center;flex:none}
main{flex:1;min-height:0;display:flex}
section{display:none;flex:1;min-width:0;flex-direction:column}
section.active{display:flex}
button,select,input,textarea{font:inherit;color:var(--text)}
button.btn{background:var(--panel);border:1px solid var(--border);border-radius:6px;padding:5px 12px;cursor:pointer}
button.btn:hover:not(:disabled){background:var(--hover)}
button.btn.primary{background:var(--accent);color:var(--accent-text);border-color:var(--accent)}
button:disabled{opacity:.5;cursor:default}
input[type=text],select,textarea{background:var(--panel);border:1px solid var(--border);border-radius:6px;padding:5px 8px}
.toolbar{display:flex;align-items:center;gap:10px;padding:10px 16px;flex-wrap:wrap;background:var(--panel);border-bottom:1px solid var(--border)}
.toolbar label{display:flex;align-items:center;gap:6px}
.spacer{flex:1}
.badge{background:var(--accent);color:var(--accent-text);border-radius:9px;padding:0 6px;font-size:11px;font-weight:600}
/* home */
.tabs{display:flex;gap:2px;padding:0 16px;border-bottom:1px solid var(--border);background:var(--panel)}
.tabs button{border:0;background:none;padding:8px 14px;cursor:pointer;color:var(--muted);border-bottom:2px solid transparent;font:inherit}
.tabs button.active{color:var(--text);border-bottom-color:var(--accent)}
.log{flex:1;min-height:0;overflow:auto;margin:0;padding:10px 16px;font:12px/1.5 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap;word-break:break-word;background:var(--panel)}
.log .error{color:var(--err);font-weight:600}.log .warn{color:var(--warn);font-weight:600}
/* messages */
#msgLayout{flex:1;min-height:0;display:flex}
#sidebar{width:230px;flex:none;background:var(--panel);border-right:1px solid var(--border);display:flex;flex-direction:column;overflow:auto}
#sidebar h3{margin:14px 14px 4px;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.conv{display:flex;align-items:center;justify-content:space-between;padding:7px 14px;cursor:pointer;gap:8px}
.conv span.n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.conv:hover{background:var(--hover)}.conv.active{background:var(--sel)}
#newdm{margin-top:auto;padding:12px;border-top:1px solid var(--border);display:flex;flex-direction:column;gap:6px}
#chat{flex:1;min-width:0;display:flex;flex-direction:column}
#chatTitle{padding:10px 16px;font-weight:600;border-bottom:1px solid var(--border);background:var(--panel)}
#msgs{flex:1;min-height:0;overflow:auto;padding:8px 0}
.msg{display:flex;gap:10px;padding:3px 16px;cursor:pointer;align-items:baseline}
.msg:hover{background:var(--hover)}.msg.sel{background:var(--sel)}
.msg.reply{border-left:3px solid var(--border);padding-left:12px}
.msg .st{width:78px;flex:none;font-size:11px;text-align:right;color:var(--muted)}
.msg .st.ok{color:var(--ok)}.msg .st.error{color:var(--err)}.msg .st.wait{color:var(--warn)}
.msg .time{font-size:11px;color:var(--muted);flex:none}
.msg .who{font-weight:600;white-space:nowrap}
.msg .txt{white-space:pre-wrap;word-break:break-word;min-width:0}
#composer{border-top:1px solid var(--border);background:var(--panel);padding:10px 16px;display:flex;flex-direction:column;gap:8px;position:relative}
#replybar{display:none;align-items:center;gap:8px;background:var(--sel);border-radius:6px;padding:4px 10px;font-size:13px}
#replybar span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#replybar button{border:0;background:none;cursor:pointer;font-size:16px;color:var(--muted)}
#msgInput{width:100%;resize:none;height:64px}
#composer .row{display:flex;gap:8px;align-items:center}
#count{font-size:12px;color:var(--muted)}#count.over{color:var(--err);font-weight:600}
#picker{display:none;position:absolute;bottom:100%;left:16px;width:340px;max-width:calc(100% - 32px);background:var(--panel);border:1px solid var(--border);border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.25);padding:8px;z-index:5}
#picker input{width:100%;margin-bottom:6px}
#pickerGrid{display:grid;grid-template-columns:repeat(8,1fr);gap:2px;max-height:210px;overflow:auto}
#pickerGrid button{border:0;background:none;font-size:20px;padding:3px;cursor:pointer;border-radius:4px}
#pickerGrid button:hover{background:var(--hover)}
#pickerTitle{font-size:12px;color:var(--muted);margin-bottom:4px}
/* nodes */
#nodeList{flex:1;min-height:0;overflow:auto;padding:8px 16px 16px}
details{margin-left:18px}
#nodeList>details{margin-left:0;background:var(--panel);border:1px solid var(--border);border-radius:6px;margin-bottom:6px;padding:4px 10px}
summary{cursor:pointer;padding:3px 0;display:flex;align-items:center;gap:8px}
summary::before{content:"\25B8";color:var(--muted);width:1em}
details[open]>summary::before{content:"\25BE"}
summary .acts{margin-left:auto;display:flex;gap:6px}
summary .acts button{padding:1px 8px;font-size:12px}
.leaf{margin-left:36px;padding:1px 0;color:var(--muted);font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
.local{font-size:11px;color:var(--accent)}
/* trace routes */
#traceList{flex:1;min-height:0;overflow:auto;padding:12px 16px;display:flex;flex-direction:column;gap:12px}
.trace{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:10px 14px}
.trace h4{margin:0 0 8px;display:flex;gap:10px;align-items:baseline}.trace h4 .time{font-weight:400;color:var(--muted);font-size:12px}
.trace .cols{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media (max-width:700px){.trace .cols{grid-template-columns:1fr}}
.trace .col b{display:block;margin-bottom:4px}
.hop{padding:2px 0 2px 12px;border-left:2px solid var(--accent);margin-left:4px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
.hop+.hop::before{content:"\2193";display:block;margin-left:-14px;color:var(--muted)}
.trace .err{color:var(--err)}
.empty{color:var(--muted);text-align:center;margin-top:30px}
/* settings */
#settingsBody{padding:16px;display:flex;flex-direction:column;gap:14px;max-width:720px;overflow:auto}
fieldset{border:1px solid var(--border);border-radius:8px;background:var(--panel);display:flex;flex-direction:column;gap:10px;padding:12px 16px}
fieldset legend{padding:0 6px;color:var(--muted);font-size:12px}
fieldset label{display:flex;align-items:center;gap:8px}
.hint{color:var(--muted);font-size:12px}
#status{flex:none;padding:5px 16px;border-top:1px solid var(--border);background:var(--panel);font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-height:28px}
#status.error{color:var(--err);font-weight:600}
@media (max-width:700px){#sidebar{width:130px}.msg .time{display:none}.msg .st{width:56px}}
</style>
</head>
<body>
<header>
  <h1>Flamingo MeshApp</h1>
  <nav id="nav"></nav>
  <div class="pill"><span class="dot" id="dot"></span><span id="pillText">connecting to server...</span></div>
</header>
<div id="banner">Lost contact with the MeshApp server - retrying...</div>
<main>
  <section id="tab-home">
    <div class="toolbar">
      <button class="btn" id="btnClear" title="Clears currently exposed log window">Clear</button>
      <button class="btn primary" id="btnConnect" title="Connect to currently selected COM port. Only enabled if autoconnect is turned off.">Connect</button>
      <select id="portSel" title="Detected COM Ports"></select>
      <button class="btn" id="btnClose" title="Close the connected interface.">Close Interface</button>
    </div>
    <div class="tabs" id="logTabs"></div>
    <pre class="log" id="logView"></pre>
  </section>
  <section id="tab-messages">
    <div id="msgLayout">
      <div id="sidebar">
        <h3>Channels</h3><div id="chList"></div>
        <h3>Direct messages</h3><div id="dmList"></div>
        <div id="newdm">
          <select id="dmSel" title="Node choice"></select>
          <button class="btn" id="btnAddDm" title="Add DM tab for selected node if one is not already available">Add DM</button>
        </div>
      </div>
      <div id="chat">
        <div id="chatTitle"></div>
        <div id="msgs"></div>
        <div id="composer">
          <div id="picker"><div id="pickerTitle"></div><input type="text" id="pickerSearch" placeholder="search emoji: thumbs, heart, smile ..."><div id="pickerGrid"></div></div>
          <div id="replybar"><span id="replyText"></span><button id="replyCancel" title="Cancel reply (Esc)">&times;</button></div>
          <textarea id="msgInput" placeholder="Message..."></textarea>
          <div class="row">
            <button class="btn primary" id="btnSend" title="Send message to the open conversation. If a message is selected, it will be a reply.">Send</button>
            <button class="btn" id="btnClearMsg" title="Clear send message">Clear</button>
            <button class="btn" id="btnEmoji" title="Add an emoji to the send message">&#128512; Emoji</button>
            <button class="btn" id="btnTapback" title="Tapback - sends a single emoji to the open conversation. If a message is selected, then it will be a reply.">&#128077; Tapback</button>
            <span class="spacer"></span><span id="count">0/200</span>
          </div>
        </div>
      </div>
    </div>
  </section>
  <section id="tab-nodes">
    <div class="toolbar">
      <button class="btn" id="btnOpen">Open One Level</button>
      <button class="btn" id="btnCloseAll">Close All</button>
      <label>Filter <input type="text" id="nodeFilter" title="Filter node long names by regular expression" placeholder="regex"></label>
      <label>Sort By <select id="nodeSort"><option>shortName</option><option>longName</option><option>lastUpdate</option><option>batteryLevel</option><option>hops</option></select></label>
      <label title="Hide nodes that have not been contacted in the last 24 hours"><input type="checkbox" id="hideOld"> Hide old nodes</label>
    </div>
    <div id="nodeList"></div>
  </section>
  <section id="tab-traces">
    <div class="toolbar">
      <label>Node <select id="traceSel" title="Node to trace a route to"></select></label>
      <button class="btn primary" id="btnTrace" title="Send a trace route request to the selected node">Trace Route</button>
      <button class="btn" id="btnTraceCancel" title="Stop waiting for the active trace route">Cancel Active Trace</button>
      <span id="traceWait" class="hint"></span>
      <span class="spacer"></span>
      <button class="btn" id="btnTraceClear">Clear results</button>
    </div>
    <div id="traceList"></div>
  </section>
  <section id="tab-settings">
    <div id="settingsBody">
      <fieldset><legend>General</legend>
        <label title="Autoconnect if only one serial port is detected"><input type="checkbox" data-cfg="AutoConnect"> Autoconnect to serial port</label>
        <label title="Enable echo of device debug output to the Device Log - warning - adversely affects performance!"><input type="checkbox" data-cfg="EnableDeviceLogEcho"> Enable Device Log Echo</label>
        <label title="If checked, ENTER sends the message (Shift+Enter adds a new line). Otherwise Ctrl+Enter sends."><input type="checkbox" data-cfg="UseEnterToSend"> Enable ENTER to Send Message</label>
        <label title="If checked, a short sound plays on new messages and connection changes."><input type="checkbox" data-cfg="EnableSounds"> Enable sound notifications</label>
        <label>Log directory <input type="text" id="logDir" size="40" placeholder="empty = system temp (on the server)"></label>
        <span class="hint">Log directory is on the machine running the server and takes effect on restart. Press Enter to save.</span>
      </fieldset>
      <fieldset><legend>Auto response</legend>
        <label title="Enable channel monitoring for auto response"><input type="checkbox" data-cfg="AutoTapback"> Enable Auto Response</label>
        <label>Channel <select id="tbChannel" title="Channel to monitor for auto response"></select></label>
        <label>Keyword <input type="text" id="tbKeyword" title="Keyword (not case sensitive) that triggers auto response, must be first word in message."></label>
      </fieldset>
      <fieldset><legend>Display</legend>
        <label title="Dark or light colour theme"><input type="checkbox" data-cfg="UseDarkStyle"> Use Dark Style</label>
      </fieldset>
      <div><button class="btn primary" id="btnSaveCfg">Save Config</button> <span class="hint" id="cfgPath"></span></div>
    </div>
  </section>
</main>
<div id="status"></div>
<script>
"use strict";
const $ = s => document.querySelector(s);
function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v === true) e.setAttribute(k, "");
    else if (v !== false && v != null) e.setAttribute(k, v);
  }
  for (const c of kids.flat(Infinity)) { if (c == null || c === false) continue; e.append(c.nodeType ? c : document.createTextNode(c)); }
  return e;
}
const S = {conn: {ports: []}, traces: [], pages: new Map(), nodes: [], config: {}, logs: {sys: [], dev: []}, status: {text: "", error: false}, build: ""};
const ui = {tab: "home", logTab: "sys", page: "ch0", sel: {}, unread: {}, port: null, openKeys: new Set(), pickerMode: null, emojis: null, unreadTraces: 0, awaitingTrace: false};
let ws = null, retry = 500, sawSnapshot = false;
const MAX = 200;

/* ---------- websocket ---------- */
function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws${location.search}`);
  ws.onopen = () => { retry = 500; $("#banner").style.display = "none"; };
  ws.onclose = () => { $("#banner").style.display = "block"; setTimeout(connectWs, retry); retry = Math.min(retry * 2, 8000); };
  ws.onmessage = ev => handle(JSON.parse(ev.data));
}
function send(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }

function handle(m) {
  switch (m.t) {
    case "snapshot":
      S.build = m.build; setConn(m.conn); S.nodes = m.nodes; S.config = m.config; S.status = m.status;
      S.logs = m.logs; S.traces = m.traces || []; S.pages = new Map(m.pages.map(p => [p.key, p]));
      if (!S.pages.has(ui.page)) ui.page = "ch0";
      sawSnapshot = true; renderAll(); break;
    case "conn": setConn(m); renderConn(); renderSidebar(); renderNodes(); renderTraces(); break;
    case "trace": S.traces.unshift(m.result); S.traces.length = Math.min(S.traces.length, 100);
      if (ui.awaitingTrace) { ui.awaitingTrace = false; showTab("traces"); } else if (ui.tab !== "traces") { ui.unreadTraces++; renderNav(); } else renderTraces(); break;
    case "traces": S.traces = m.traces; renderTraces(); break;
    case "config": S.config = m.config; applyTheme(); renderSettings(); renderConn(); break;
    case "status": S.status = m; renderStatus(); break;
    case "log": addLog(m); break;
    case "logclear": S.logs[m.which] = []; renderLog(); break;
    case "nodes": S.nodes = m.nodes; renderNodes(); renderSidebar(); renderTraces(); break;
    case "page": S.pages.set(m.page.key, m.page); if (m.page.key === ui.page) renderMessages(); renderSidebar(); break;
    case "pagename": { const p = S.pages.get(m.key); if (p) { p.name = m.name; renderSidebar(); renderChatTitle(); } break; }
    case "msg": addMsg(m.page, m.msg); break;
    case "msgstatus": { const p = S.pages.get(m.page); const x = p && p.messages.find(q => q.id === m.id);
      if (x) { x.status = m.status; x.statusColor = m.color; if (m.page === ui.page) renderMessages(); } break; }
    case "openpage": S.pages.has(m.key) ? openPage(m.key, true) : setTimeout(() => openPage(m.key, true), 150); break;
    case "sent": if (m.ok) { ui.sel[m.page] = null; renderReplyBar(); } break;
    case "sound": beep(m.kind); break;
  }
}

/* ---------- helpers ---------- */
function setConn(c) { S.conn = c; ui.traceT0 = c.trace ? Date.now() - c.trace.elapsed * 1000 : null; }
function traceWaitText() {
  const c = S.conn; if (!c.activeTraceRoute) return "";
  const an = S.nodes.find(n => n.id === c.activeTraceRoute), name = an ? an.displayName : c.activeTraceRoute;
  const secs = c.trace && ui.traceT0 ? Math.min(Math.round((Date.now() - ui.traceT0) / 1000), c.trace.timeout) : 0;
  return `Waiting for trace route reply from ${name} ... ${secs}s of ${c.trace ? c.trace.timeout : "?"}s`;
}
setInterval(() => { if (ui.tab === "traces" && S.conn.activeTraceRoute) $("#traceWait").textContent = traceWaitText(); }, 1000);
function fmtTime(ts) { const d = new Date(ts * 1000); return d.toTimeString().slice(0, 5); }
function colorFor(m) {
  if (m.type === "out") return "var(--out)";
  let x = 0; const s = String(m.nodeId); for (let i = 0; i < s.length; i++) x = (x * 31 + s.charCodeAt(i)) >>> 0;
  const dark = document.documentElement.dataset.theme === "dark";
  return `hsl(${(x * 47) % 360} 55% ${dark ? 70 : 34}%)`;
}
let actx = null;
function beep(kind) {
  if (!S.config.EnableSounds) return;
  const seq = {message: [880], connect: [660, 880], disconnect: [880, 660]}[kind] || [880];
  try { actx = actx || new AudioContext(); let t = actx.currentTime;
    for (const f of seq) { const o = actx.createOscillator(), g = actx.createGain(); o.frequency.value = f; g.gain.value = 0.05;
      o.connect(g); g.connect(actx.destination); o.start(t); o.stop(t + 0.12); t += 0.14; } } catch (e) {}
}
function applyTheme() {
  const dark = S.config.UseDarkStyle !== undefined ? S.config.UseDarkStyle : matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
}
function byteLen(s) { return new TextEncoder().encode(s).length; }

/* ---------- rendering ---------- */
function renderAll() { applyTheme(); renderNav(); renderConn(); renderLog(); renderSidebar(); renderChatTitle(); renderMessages();
  renderNodes(); renderTraces(); renderSettings(); renderStatus(); showTab(ui.tab); }

function renderNav() {
  const nav = $("#nav"); nav.replaceChildren();
  for (const [id, label] of [["home", "Home"], ["messages", "Messages"], ["nodes", "Nodes"], ["traces", "Trace Routes"], ["settings", "Settings"]]) {
    const unread = id === "messages" ? Object.values(ui.unread).reduce((a, b) => a + b, 0) : id === "traces" ? ui.unreadTraces : 0;
    nav.append(h("button", {class: ui.tab === id ? "active" : "", onclick: () => showTab(id)}, label,
      unread ? h("span", {class: "badge"}, unread) : null));
  }
  const total = Object.values(ui.unread).reduce((a, b) => a + b, 0);
  document.title = (total ? `(${total}) ` : "") + "Flamingo MeshApp";
}
function showTab(id) {
  ui.tab = id;
  document.querySelectorAll("main > section").forEach(s => s.classList.toggle("active", s.id === "tab-" + id));
  if (id === "messages") { ui.unread[ui.page] = 0; renderSidebar(); renderMessages(true); $("#msgInput").focus(); }
  if (id === "nodes") renderNodes();
  if (id === "traces") { ui.unreadTraces = 0; renderTraces(); }
  renderNav();
}

function renderConn() {
  const c = S.conn;
  $("#dot").className = "dot" + (c.connected ? " on" : c.connecting ? " busy" : "");
  $("#pillText").textContent = c.connected ? `Connected: ${c.localName || ""}` : c.connecting ? "Connecting..." : "Not connected";
  const sel = $("#portSel"), ports = c.ports || [];
  if (JSON.stringify([...sel.options].map(o => o.value)) !== JSON.stringify(ports)) {
    sel.replaceChildren(...ports.map(p => h("option", {value: p}, p)));
    if (ui.port && ports.includes(ui.port)) sel.value = ui.port; else ui.port = sel.value || null;
  }
  sel.disabled = c.connected || c.connecting;
  $("#btnConnect").disabled = c.connected || c.connecting || c.hasInterface || !!S.config.AutoConnect || !ports.length;
  $("#btnClose").disabled = !(c.connected || c.hasInterface);
  $("#btnSend").disabled = !c.connected;
}

function renderStatus() { const s = $("#status"); s.textContent = S.status.text || ""; s.className = S.status.error ? "error" : ""; }

function addLog(m) { const arr = S.logs[m.which]; arr.push({text: m.text, level: m.level}); if (arr.length > 1000) arr.shift();
  if (m.which === ui.logTab) { const v = $("#logView"); const stick = v.scrollHeight - v.scrollTop - v.clientHeight < 40;
    v.append(h("div", {class: m.level}, m.text)); if (stick) v.scrollTop = v.scrollHeight; } }
function renderLog() {
  const tabs = $("#logTabs"); tabs.replaceChildren(
    ...[["sys", "System Log"], ["dev", "Device Log"]].map(([k, l]) =>
      h("button", {class: ui.logTab === k ? "active" : "", onclick: () => { ui.logTab = k; renderLog(); }}, l)));
  const v = $("#logView"); v.replaceChildren(...S.logs[ui.logTab].map(e => h("div", {class: e.level}, e.text))); v.scrollTop = v.scrollHeight;
}

function renderSidebar() {
  const mk = p => h("div", {class: "conv" + (p.key === ui.page ? " active" : ""), onclick: () => openPage(p.key)},
    h("span", {class: "n"}, p.name), ui.unread[p.key] ? h("span", {class: "badge"}, ui.unread[p.key]) : null);
  const pages = [...S.pages.values()];
  $("#chList").replaceChildren(...pages.filter(p => p.kind === "channel").map(mk));
  $("#dmList").replaceChildren(...pages.filter(p => p.kind === "dm").map(mk));
  const have = new Set(pages.filter(p => p.kind === "dm").map(p => p.nodeId));
  const cands = S.nodes.filter(n => !n.isLocal && n.longName && !have.has(n.id)).sort((a, b) => a.longName < b.longName ? -1 : 1);
  const sel = $("#dmSel"), prev = sel.value;
  const sig = JSON.stringify(cands.map(n => n.id));
  if (sel.dataset.sig !== sig) { sel.dataset.sig = sig;
    sel.replaceChildren(h("option", {value: ""}, cands.length ? "Select node..." : "No nodes"), ...cands.map(n => h("option", {value: n.id}, n.longName)));
    sel.value = cands.some(n => String(n.id) === prev) ? prev : ""; }
  renderNav();
}
function openPage(key, switchTab) {
  if (!S.pages.has(key)) return;
  ui.page = key; ui.unread[key] = 0;
  if (switchTab) showTab("messages");
  renderSidebar(); renderChatTitle(); renderMessages(true); renderReplyBar();
}
function renderChatTitle() { const p = S.pages.get(ui.page); $("#chatTitle").textContent = p ? (p.kind === "dm" ? "Direct message: " : "Channel: ") + p.name : ""; }

function addMsg(key, msg) {
  const p = S.pages.get(key); if (!p) return;
  p.messages.push(msg);
  const watching = key === ui.page && ui.tab === "messages" && !document.hidden;
  if (key === ui.page) renderMessages();
  if (msg.type === "in" && !watching) { ui.unread[key] = (ui.unread[key] || 0) + 1; renderSidebar(); }
}
function renderMessages(forceBottom) {
  const box = $("#msgs"), page = S.pages.get(ui.page);
  const stick = forceBottom || box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  box.replaceChildren(); if (!page) return;
  const ids = new Set(page.messages.map(m => m.id)), kids = new Map(), roots = [];
  for (const m of page.messages) { if (m.parent != null && ids.has(m.parent)) { if (!kids.has(m.parent)) kids.set(m.parent, []); kids.get(m.parent).push(m); } else roots.push(m); }
  const walk = (m, d) => { box.append(msgRow(m, d)); (kids.get(m.id) || []).forEach(c => walk(c, d + 1)); };
  roots.forEach(m => walk(m, 0));
  if (stick) box.scrollTop = box.scrollHeight;
}
function msgRow(m, depth) {
  return h("div", {class: "msg" + (ui.sel[ui.page] === m.id ? " sel" : "") + (depth ? " reply" : ""), style: `margin-left:${depth * 24}px`, onclick: () => toggleSel(m.id)},
    h("span", {class: "st " + (m.statusColor || "")}, m.status || ""), h("span", {class: "time"}, fmtTime(m.ts)),
    h("span", {class: "who", style: `color:${colorFor(m)}`}, `${m.short}/${m.long}:`), h("span", {class: "txt"}, m.text));
}
function toggleSel(id) { ui.sel[ui.page] = ui.sel[ui.page] === id ? null : id; renderMessages(); renderReplyBar(); }
function renderReplyBar() {
  const p = S.pages.get(ui.page), id = ui.sel[ui.page], m = p && p.messages.find(x => x.id === id);
  $("#replybar").style.display = m ? "flex" : "none";
  if (m) $("#replyText").textContent = `Replying to ${m.short}/${m.long}: ${m.text}`;
}

/* ---------- composer ---------- */
function sendCurrent(text, keep) {
  text = text === undefined ? $("#msgInput").value : text;
  if (!text.trim()) return;
  send({cmd: "send", page: ui.page, text, replyTo: ui.sel[ui.page] ?? null});
  if (!keep) { $("#msgInput").value = ""; updateCount(); }
}
function updateCount() { const n = byteLen($("#msgInput").value), c = $("#count"); c.textContent = `${n}/${MAX}`; c.className = n > MAX ? "over" : "";
  if (n > MAX) { S.status = {text: `Send text byte count exceeded. The message will be clipped to ${MAX} bytes.`, error: true}; renderStatus(); } }
async function openPicker(mode) {
  const pk = $("#picker");
  if (ui.pickerMode === mode && pk.style.display === "block") return closePicker();
  ui.pickerMode = mode; pk.style.display = "block";
  $("#pickerTitle").textContent = mode === "tapback" ? "Tapback (sent immediately; a reply if a message is selected)" : "Insert emoji";
  $("#pickerSearch").value = ""; $("#pickerSearch").focus();
  if (!ui.emojis) { try { ui.emojis = await (await fetch("/api/emojis" + location.search)).json(); } catch (e) { ui.emojis = []; } }
  fillPicker("");
}
function closePicker() { $("#picker").style.display = "none"; ui.pickerMode = null; $("#msgInput").focus(); }
function fillPicker(q) {
  const quick = ["thumbs up", "thumbs down", "red heart", "face with tears of joy", "face with open mouth", "crying face", "folded hands",
    "party popper", "waving hand", "check mark button", "cross mark", "double exclamation mark", "red question mark", "fire"];
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  let list;
  if (words.length) list = ui.emojis.filter(e => words.every(w => e[1].includes(w)));
  else { const first = quick.map(n => ui.emojis.find(e => e[1].startsWith(n + " ") || e[1] === n)).filter(Boolean);
    list = first.concat(ui.emojis.filter(e => !first.includes(e))); }
  $("#pickerGrid").replaceChildren(...list.slice(0, 240).map(e => h("button", {title: e[1].split(" ").slice(0, 4).join(" "), onclick: () => pickEmoji(e[0])}, e[0])));
}
function pickEmoji(ch) {
  const mode = ui.pickerMode; closePicker();
  if (mode === "tapback") sendCurrent(ch, true);
  else { const t = $("#msgInput"), a = t.selectionStart, b = t.selectionEnd; t.setRangeText(ch, a, b, "end"); t.focus(); updateCount(); }
}

/* ---------- nodes ---------- */
function nodeHeader(n) { return n.displayName === String(n.id) ? n.displayName : `${n.shortName} ${n.id} ${n.displayName}`; }
function labelOf(x) { while (Array.isArray(x) && x.length) x = x[0]; return String(x); }
function descTree(items, path) {
  const out = [];
  for (const d of items) {
    if (!Array.isArray(d)) out.push(h("div", {class: "leaf"}, String(d)));
    else if (d.length <= 1) out.push(h("div", {class: "leaf"}, labelOf(d)));
    else { const key = path + "/" + labelOf(d[0]);
      out.push(h("details", {"data-key": key, open: ui.openKeys.has(key), ontoggle: e => toggleKey(e, key)}, h("summary", {}, labelOf(d[0])), descTree(d.slice(1), key))); }
  }
  return out;
}
function toggleKey(e, key) { e.stopPropagation(); e.target.open ? ui.openKeys.add(key) : ui.openKeys.delete(key); }
function renderNodes() {
  if (ui.tab !== "nodes") return;
  const box = $("#nodeList"), top = box.scrollTop;
  let list = S.nodes.slice(); const f = $("#nodeFilter").value;
  if (f) { try { const re = new RegExp("^(?:" + f + ")"); list = list.filter(n => re.test(n.longName)); } catch (e) {} }
  if ($("#hideOld").checked) { const cut = Date.now() / 1000 - 86400; list = list.filter(n => n.lastUpdate >= cut); }
  const k = $("#nodeSort").value; list.sort((a, b) => a[k] < b[k] ? -1 : a[k] > b[k] ? 1 : 0);
  box.replaceChildren(...list.map(n => {
    const key = "node" + n.id, c = S.conn;
    const acts = n.isLocal ? [h("span", {class: "local"}, "connected node")] : [
      c.activeTraceRoute ? h("button", {class: "btn", title: "Stop waiting for the active trace route", onclick: ev => nodeAct(ev, "cancel", n)}, "Cancel trace")
        : h("button", {class: "btn", onclick: ev => nodeAct(ev, "trace", n)}, "Trace Route"),
      h("button", {class: "btn", onclick: ev => nodeAct(ev, "telemetry", n)}, "Request telemetry"),
      h("button", {class: "btn", onclick: ev => nodeAct(ev, "dm", n)}, "DM")];
    return h("details", {"data-key": key, open: ui.openKeys.has(key), ontoggle: e => toggleKey(e, key)},
      h("summary", {}, nodeHeader(n), h("span", {class: "acts"}, acts)), descTree(n.desc, key));
  }));
  box.scrollTop = top;
}
function nodeAct(ev, action, n) { ev.preventDefault(); ev.stopPropagation(); if (action === "trace") ui.awaitingTrace = true; send({cmd: "nodeAction", action, nodeId: n.id}); }
function expandOne(det) {
  if (!det.open) { if (det.children.length > 1) det.open = true; return; }
  [...det.children].filter(c => c.tagName === "DETAILS").forEach(expandOne);
}

/* ---------- trace routes ---------- */
function renderTraces() {
  if (ui.tab !== "traces") return;
  const c = S.conn, sel = $("#traceSel"), prev = sel.value;
  const cands = S.nodes.filter(n => !n.isLocal).sort((a, b) => a.displayName < b.displayName ? -1 : 1);
  const sig = JSON.stringify(cands.map(n => n.id));
  if (sel.dataset.sig !== sig) { sel.dataset.sig = sig;
    sel.replaceChildren(h("option", {value: ""}, cands.length ? "Select node..." : "No nodes"), ...cands.map(n => h("option", {value: n.id}, n.displayName)));
    sel.value = cands.some(n => String(n.id) === prev) ? prev : ""; }
  const active = c.activeTraceRoute, an = active && S.nodes.find(n => n.id === active);
  $("#btnTrace").disabled = !c.connected || !!active;
  $("#btnTraceCancel").disabled = !active;
  $("#traceWait").textContent = traceWaitText();
  const box = $("#traceList");
  if (!S.traces.length) { box.replaceChildren(h("div", {class: "empty"}, "No trace routes yet. Pick a node above, or use the Trace Route button on the Nodes tab.")); return; }
  const col = (title, p) => h("div", {class: "col"}, h("b", {}, p ? p.header : title), p ? p.nodes.map(n => h("div", {class: "hop"}, n)) : h("span", {class: "hint"}, "no data"));
  box.replaceChildren(...S.traces.map(t => h("div", {class: "trace"},
    h("h4", {}, `Trace route to ${t.nodeName}`, h("span", {class: "time"}, t.when)),
    t.error ? h("div", {class: "err"}, `No result: ${t.error}`) : h("div", {class: "cols"}, col("Forward", t.forward), col("Backward", t.backward)))));
}

/* ---------- settings ---------- */
function renderSettings() {
  const c = S.config;
  document.querySelectorAll("[data-cfg]").forEach(i => { i.checked = !!c[i.dataset.cfg]; });
  const set = (el, v) => { if (document.activeElement !== el) el.value = v; };
  set($("#logDir"), c.LogDirectory || ""); set($("#tbKeyword"), c.AutoTapbackKeyword || "");
  const sel = $("#tbChannel"); if (!sel.options.length) for (let i = 0; i < 8; i++) sel.append(h("option", {value: i}, i));
  sel.value = c.AutoTapbackChannel ?? 0; $("#cfgPath").textContent = c.ConfigPath || "";
}

/* ---------- wiring ---------- */
$("#btnConnect").onclick = () => send({cmd: "connect", port: $("#portSel").value});
$("#portSel").onchange = e => ui.port = e.target.value;
$("#btnClose").onclick = () => send({cmd: "close"});
$("#btnClear").onclick = () => send({cmd: "clearLog", which: ui.logTab});
$("#btnSend").onclick = () => sendCurrent();
$("#btnClearMsg").onclick = () => { $("#msgInput").value = ""; updateCount(); };
$("#btnEmoji").onclick = () => openPicker("emoji");
$("#btnTapback").onclick = () => openPicker("tapback");
$("#replyCancel").onclick = () => { ui.sel[ui.page] = null; renderMessages(); renderReplyBar(); };
$("#pickerSearch").oninput = e => fillPicker(e.target.value);
$("#pickerSearch").onkeydown = e => { if (e.key === "Enter") { const b = $("#pickerGrid button"); if (b) b.click(); } };
$("#btnAddDm").onclick = () => { const v = $("#dmSel").value; if (v) send({cmd: "addDm", nodeId: Number(v)}); };
$("#msgInput").oninput = updateCount;
$("#msgInput").onkeydown = e => {
  if (e.key !== "Enter" || e.isComposing) return;
  const enterSends = !!S.config.UseEnterToSend;
  if (enterSends ? !e.shiftKey : (e.ctrlKey || e.metaKey)) { e.preventDefault(); sendCurrent(); }
};
$("#btnOpen").onclick = () => document.querySelectorAll("#nodeList > details").forEach(expandOne);
$("#btnCloseAll").onclick = () => { ui.openKeys.clear(); document.querySelectorAll("#nodeList details").forEach(d => d.open = false); };
["#nodeFilter", "#nodeSort", "#hideOld"].forEach(s => { $(s).oninput = renderNodes; $(s).onchange = renderNodes; });
document.querySelectorAll("[data-cfg]").forEach(i => i.onchange = () => send({cmd: "config", key: i.dataset.cfg, value: i.checked}));
$("#tbChannel").onchange = e => send({cmd: "config", key: "AutoTapbackChannel", value: Number(e.target.value)});
$("#tbKeyword").oninput = e => send({cmd: "config", key: "AutoTapbackKeyword", value: e.target.value});
$("#logDir").onkeydown = e => { if (e.key === "Enter") send({cmd: "config", key: "LogDirectory", value: e.target.value}); };
$("#btnTrace").onclick = () => { const v = $("#traceSel").value; if (v) { ui.awaitingTrace = false; send({cmd: "nodeAction", action: "trace", nodeId: Number(v)}); } };
$("#btnTraceCancel").onclick = () => { if (S.conn.activeTraceRoute) send({cmd: "nodeAction", action: "cancel", nodeId: S.conn.activeTraceRoute}); };
$("#btnTraceClear").onclick = () => send({cmd: "clearTraces"});
$("#btnSaveCfg").onclick = () => send({cmd: "saveConfig"});
document.addEventListener("keydown", e => {
  if (e.key === "Escape") { if ($("#picker").style.display === "block") closePicker(); else if (ui.sel[ui.page] != null) { ui.sel[ui.page] = null; renderMessages(); renderReplyBar(); } }
});
document.addEventListener("click", e => { if ($("#picker").style.display === "block" && !e.target.closest("#picker") && !e.target.closest("#btnEmoji") && !e.target.closest("#btnTapback")) closePicker(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && ui.tab === "messages") { ui.unread[ui.page] = 0; renderSidebar(); } });
applyTheme(); renderNav(); showTab("home"); connectWs();
</script>
</body>
</html>
"""

if __name__ == '__main__':
    main()
