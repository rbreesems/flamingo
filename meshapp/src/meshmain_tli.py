#!/usr/bin/env python3
"""
meshmain_tli.py - terminal (text) interface for Flamingo MeshApp.

This is a Textual based counterpart to meshmain.py (the PySide6 GUI).  It keeps
the same behaviour and the same supporting code:

  * utils.py / default_config.py are reused unchanged, so the configuration
    (~/.flamingo_meshapp/meshapp_config.yml) and the node database
    (~/.flamingo_meshapp/meshapp_nodedb.yml) are shared with the GUI.
  * PySide6 is NOT needed.  utils.py does "from pyside_imports import *" but
    never uses anything from it, so an empty stand-in module is installed
    before utils is imported.

Requirements:  textual (tested with 8.x), meshtastic, pypubsub, emoji,
               pyserial, pyyaml, deepdiff

Screens (same as the GUI tabs):
  F1 Home      - serial port, connect/close, system log and device log
  F2 Messages  - one tab per channel plus direct-message tabs, threaded
                 replies, delivery status, emoji + tapback pickers
  F3 Nodes     - node list with filter/sort, expandable details, trace route
                 and telemetry requests
  F4 Settings  - all the options of the GUI settings tab

Keys:
  ctrl+s  send message          ctrl+e  emoji picker      ctrl+t  tapback picker
  F5/F6   previous/next message tab (or click the tabs)
  Enter   (in a message list) select a message to reply to; Esc clears it
  m       (in the node list) node actions: trace route, telemetry, open DM
  ctrl+q  quit
"""

import sys
import types

# utils.py does "from pyside_imports import *" which would drag in PySide6/Qt.
# Nothing from it is used by utils, so give it an empty module instead.
if 'pyside_imports' not in sys.modules:
    sys.modules['pyside_imports'] = types.ModuleType('pyside_imports')

import collections
import functools
import io
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from copy import deepcopy
from operator import attrgetter

try:
    import emoji
    import yaml
    import meshtastic.mesh_interface
    import meshtastic.serial_interface
    from pubsub import pub
    from rich.table import Table
    from rich.text import Text
    from textual import events
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical
    from textual.content import Content
    from textual.message import Message
    from textual.screen import ModalScreen
    from textual.widgets import (Button, Checkbox, DirectoryTree, Footer, Header, Input, Label,
                                 OptionList, RichLog, Select, Static, TabbedContent, TabPane,
                                 TextArea, Tree)
    from textual.widgets.option_list import Option
except ImportError as _e:  # pragma: no cover
    print(f"Missing dependency: {_e}.\n"
          "Install with:  pip install textual meshtastic pypubsub emoji pyserial pyyaml deepdiff")
    sys.exit(1)

from utils import (MeshAppContext, convertNodeId, isBroadcastId, filterColorCode, listSerialPorts,
                   getTemporaryFilename, getHomeDirectory, getLocalUserColor, getNodeLongShortNames,
                   logNodeMessage, outputLogMessage, outputStackTrace,
                   outputStatusMessageMainWindow)

BuildNumber = "2.2-tui"
MAX_MESSAGE_BYTES = 200
STATUS_COLUMN_WIDTH = 12


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------

def guarded(fn):
    """Log (instead of crashing the whole UI) if an event handler raises."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception as e:
            outputLogMessage(f"ERROR: unexpected error in {fn.__name__}: {sys.exc_info()[0]}/{e}",
                             level=logging.ERROR, echoStatus=True)
            outputStackTrace(sys.exc_info()[2])
    return wrapper


def byteCount(text):
    return len(text.encode('utf-8'))


def clipToBytes(text, limit=MAX_MESSAGE_BYTES):
    """Clip text so its UTF-8 encoding is at most limit bytes (on a character boundary)."""
    data = text.encode('utf-8')
    if len(data) <= limit:
        return text
    return data[:limit].decode('utf-8', errors='ignore')


def nodeLabel(nodeId):
    """Display name for a node: its long name, or the numeric id if unknown."""
    node = MeshAppContext.getNodeById(nodeId)
    if node is not None and node.longName:
        return node.longName
    return str(nodeId)


def isDarkStyle():
    return bool(MeshAppContext.getConfigOption('GUI:UseDarkStyle', default=False))


def playSound(app, configKey):
    """
    Terminal replacement for the GUI's QSoundEffect.  Plays the configured sound
    file with a platform tool; if there is no usable file it rings the terminal bell.
    """
    if not MeshAppContext.getConfigOption('General:EnableSounds', default=False):
        return
    path = MeshAppContext.getConfigOption(configKey, default='')
    if not path or not os.path.isfile(path):
        try:
            app.bell()
        except Exception:
            pass
        return

    def _play():
        try:
            if sys.platform.startswith('win'):
                import winsound
                winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_NODEFAULT)
            elif sys.platform == 'darwin':
                subprocess.run(['afplay', path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                for cmd in (['paplay'], ['aplay', '-q'], ['play', '-q']):
                    if shutil.which(cmd[0]):
                        subprocess.run(cmd + [path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        break
        except Exception:
            pass

    threading.Thread(target=_play, daemon=True).start()


# ----------------------------------------------------------------------------
# logging (same structure as the GUI, but the sink is a RichLog widget)
# ----------------------------------------------------------------------------

class StreamToLogger(object):
    """
    Fake file-like object redirecting stderr to the log file.  In a terminal UI
    anything written to the real stderr would corrupt the screen.
    """
    def __init__(self, log_level=logging.INFO):
        self.log_level = log_level
        self.recent = collections.deque(maxlen=200)

    def write(self, buf):
        for line in buf.rstrip().splitlines():
            self.recent.append(line.rstrip())
            outputLogMessage("STDERRR - " + line.rstrip(), level=self.log_level, verbosity=10)
        return

    def flush(self):
        return

    def getvalue(self):
        return 0


class MeshappStream(io.IOBase):
    """Receives the device debug output; writes to a file and (optionally) the Device Log tab."""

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
    """Exit on log file write errors (same as the GUI)."""

    def emit(self, record):
        try:
            logging.FileHandler.emit(self, record)
        except Exception as e:
            s = "ERROR: Unexpected Error writing to MeshApp log file, exiting application,  error: %s/%s " % (sys.exc_info()[0], e)
            print(s, file=sys.__stderr__)
            os._exit(-1)


class MeshappLoggerHandler(logging.Handler):
    """Sends log records to the System Log tab."""

    def emit(self, record):
        verbosity = getattr(MeshAppContext.defaultLogger, 'verbosity', None)
        if (record.levelno == logging.INFO and verbosity is not None
                and verbosity > MeshAppContext.defaultVerbosity):
            return
        try:
            msg = self.format(record)
            app = MeshAppContext.mainWindow
            if app is None:
                MeshMainApp.earlyLog.append((msg, record.levelno))
            elif app.mainThread == threading.current_thread():
                app.writeSysLog(msg, record.levelno)
            else:
                app.addAction([app.writeSysLog, msg, record.levelno])
        except Exception:
            self.handleError(record)


def configureLogging():
    """Configure the log files and logger exactly as the GUI does."""
    logdir = MeshAppContext.getConfigOption('General:LogDirectory', default='')
    if logdir and not os.path.isdir(logdir):
        print(f"WARNING: log directory {logdir!r} does not exist, using the system temp directory",
              file=sys.__stderr__)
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

    sys.stderr = StreamToLogger()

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
# pubsub callbacks (called from the meshtastic reader thread -> queue to UI thread)
# ----------------------------------------------------------------------------

def onReceive(packet, interface):  # called when a packet arrives
    outputLogMessage(f"Received Mesh packet: {packet}")
    MeshAppContext.mainWindow.addAction([MeshAppContext.mainWindow.handleOnReceive, packet])


def onConnectionEstablished(interface, topic=pub.AUTO_TOPIC):  # called when we (re)connect to the radio
    MeshAppContext.mainWindow.addAction([MeshAppContext.mainWindow.handleOnConnectionEstablished, interface])


def onConnectionLost(interface, topic=pub.AUTO_TOPIC):  # called when we lose the radio
    MeshAppContext.mainWindow.addAction([MeshAppContext.mainWindow.handleOnConnectionLost])


# ----------------------------------------------------------------------------
# messages
# ----------------------------------------------------------------------------

class MessageData(object):
    def __init__(self, messageText, id):
        self.id = id
        self.toId = 0  # if non-zero, this is a DM to this id
        self.messageType = "in"
        self.messageText = messageText
        self.nodeId = None
        self.depth = 0            # 0 = top level, n = nested reply depth
        self.parent = None
        self.children = []
        self.page = None          # the MessagePage this message is displayed on
        # for OUT message: packet id of sent message (used for ack matching and replies)
        # for IN message:  packet id of incoming message (used for replies / tapback)
        self.packetId = None
        self.ignoreAck = False    # if True, ignore any other ack packets arriving for this message
        self.status = ""
        self.statusColor = None

    def displayMessageStatus(self, statusText, statusColor=None):
        self.status = statusText
        self.statusColor = "red" if statusColor == "red" else "green"
        if self.page is not None:
            self.page.refreshMessage(self)


class MessageList(OptionList):
    """The message view of one channel / DM tab.  Enter selects a message to reply to."""

    BINDINGS = [Binding("escape", "clear_selection", "Deselect", show=False)]

    def __init__(self, page, **kwargs):
        super().__init__(**kwargs)
        self.page = page
        self.ready = False

    def on_mount(self):
        self.ready = True
        self.page.fullRefresh()

    def action_clear_selection(self):
        self.page.clearSelection()
        self.highlighted = None
        self.app.updateReplyHint()


class MessagePage(object):
    """All messages of one channel or one direct-message conversation."""

    def __init__(self, app, key, name, paneId):
        self.app = app
        self.key = key            # ('ch', channelIndex) or ('dm', nodeId)
        self.name = name          # tab name
        self.paneId = paneId
        self.widget = None        # MessageList
        self.messages = []
        self.byId = {}
        self.roots = []
        self.flat = []            # displayed order, matches the options of the widget
        self.nextMessageId = 0
        self.selectedId = None    # message chosen as reply target

    # -- selection -----------------------------------------------------------
    def getSelectedMessage(self):
        if self.selectedId is None:
            return None
        return self.byId.get(self.selectedId)

    def clearSelection(self):
        old = self.getSelectedMessage()
        self.selectedId = None
        if old is not None:
            self.refreshMessage(old)

    def toggleSelection(self, index):
        if index is None or not (0 <= index < len(self.flat)):
            return
        message = self.flat[index]
        old = self.getSelectedMessage()
        self.selectedId = None if message.id == self.selectedId else message.id
        if old is not None:
            self.refreshMessage(old)
        self.refreshMessage(message)

    # -- bookkeeping -----------------------------------------------------------
    def getNextMessageId(self):
        self.nextMessageId += 1
        return self.nextMessageId

    def renameMessages(self, changedNodeId):
        """Some node name changed: the text is generated at render time, so just redraw."""
        for message in self.messages:
            if message.messageType == "in" and message.nodeId == changedNodeId:
                self.fullRefresh()
                return

    def flatten(self):
        out = []

        def walk(message):
            out.append(message)
            for child in message.children:
                walk(child)
        for root in self.roots:
            walk(root)
        return out

    # -- rendering -------------------------------------------------------------
    def renderMessage(self, m):
        if m.messageType == "out":
            shortName = MeshAppContext.localNodeShortName or 'n/a'
            longName = MeshAppContext.localNodeLongName or 'n/a'
            color = getLocalUserColor()
        else:
            longName, shortName = getNodeLongShortNames(m.nodeId)
            color = MeshAppContext.getNodeColor(m.nodeId)
        selected = (m.id == self.selectedId)

        status = Text(("▶ " if selected else "") + (m.status or ""), no_wrap=True, overflow="ellipsis")
        if m.status == "Ack Wait":
            status.stylize("yellow")
        elif m.status:
            status.stylize(m.statusColor or "green")
        if selected:
            status.stylize("bold")

        body = Text()
        if m.depth:
            body.append("    " * (m.depth - 1) + "↳ ", style="dim")
        body.append(f"{shortName}/{longName}: ", style=f"bold {color}")
        body.append(m.messageText.replace("\r", ""), style="bold" if selected else "")

        grid = Table.grid(padding=(0, 1), expand=True)
        grid.add_column(width=STATUS_COLUMN_WIDTH, no_wrap=True)
        grid.add_column(ratio=1)
        grid.add_row(status, body)
        return grid

    def _makeOption(self, m):
        return Option(self.renderMessage(m), id=f"m{m.id}")

    def _ready(self):
        return self.widget is not None and self.widget.ready

    def fullRefresh(self):
        if not self._ready():
            return
        w = self.widget
        cursorId = None
        if w.highlighted is not None and 0 <= w.highlighted < len(self.flat):
            cursorId = self.flat[w.highlighted].id
        self.flat = self.flatten()
        w.clear_options()
        w.add_options([self._makeOption(m) for m in self.flat])
        if cursorId is not None:
            for i, m in enumerate(self.flat):
                if m.id == cursorId:
                    w.highlighted = i
                    break
        elif self.selectedId is None:
            w.call_after_refresh(w.scroll_end, animate=False)

    def refreshMessage(self, m):
        """Redraw one message in place (status change / selection change)."""
        if not self._ready():
            return
        try:
            index = self.flat.index(m)
        except ValueError:
            self.fullRefresh()
            return
        self.widget.replace_option_prompt_at_index(index, self.renderMessage(m))

    def appendTopLevel(self, m):
        if not self._ready():
            return
        self.flat.append(m)
        self.widget.add_option(self._makeOption(m))
        if self.selectedId is None and self.widget.highlighted is None:
            self.widget.call_after_refresh(self.widget.scroll_end, animate=False)

    # if replyId is not None, then this is a reply or a tapback
    def displayMessage(self, messageType, messageText, fromId, packetId=None, wantAck=True,
                       replyId=None, replyMessage=None):
        app = self.app
        if messageType == "in":
            playSound(app, 'General:MesssageInSound')
        if messageType == "out":
            shortName = MeshAppContext.localNodeShortName
            longName = MeshAppContext.localNodeLongName
            nodeId = MeshAppContext.localNodeId
        else:
            try:
                longName, shortName = getNodeLongShortNames(fromId)
                nodeId = fromId
            except Exception as e:
                outputLogMessage(f"ERROR: Unexpected error {str(e)}", level=logging.ERROR, echoStatus=True)
                return None

        messageData = MessageData(messageText, self.getNextMessageId())
        messageData.messageType = messageType
        messageData.packetId = packetId
        messageData.nodeId = nodeId

        targetMessage = None
        if replyId:
            targetMessage = app.messagesByPacketId.get(replyId, None)
        elif replyMessage:
            targetMessage = replyMessage
            # the message used as reply target is no longer selected
            if targetMessage.page is not None and targetMessage.page.selectedId == targetMessage.id:
                targetMessage.page.selectedId = None

        if messageType == "out" and wantAck:
            if not (packetId and packetId in app.orphanAcks):
                messageData.status = "Ack Wait"
                messageData.statusColor = "yellow"

        if packetId is not None:
            app.messagesByPacketId[packetId] = messageData

        if targetMessage is not None:
            # a reply or a tapback: shown as a child of the message it answers, on that message's page
            page = targetMessage.page or self
            messageData.page = page
            messageData.parent = targetMessage
            messageData.depth = targetMessage.depth + 1
            targetMessage.children.append(messageData)
            page.messages.append(messageData)
            page.byId[messageData.id] = messageData
            page.fullRefresh()
        else:
            messageData.page = self
            self.messages.append(messageData)
            self.byId[messageData.id] = messageData
            self.roots.append(messageData)
            if messageType == "in":
                # display incoming messages on status bar
                outputStatusMessageMainWindow(f"{self.name}: IN ({shortName}/{longName}): {messageText}")
            self.appendTopLevel(messageData)
        return messageData


# ----------------------------------------------------------------------------
# input widgets and modal screens
# ----------------------------------------------------------------------------

class MessageInput(TextArea):
    """Multi-line message editor.  With 'Enter to send' enabled, Enter sends."""

    class SendRequested(Message):
        pass

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter" and MeshAppContext.getConfigOption('General:UseEnterToSend', default=False):
            event.stop()
            event.prevent_default()
            self.post_message(self.SendRequested())


class NodesTree(Tree):
    BINDINGS = [Binding("m", "node_actions", "Node actions")]

    def action_node_actions(self):
        self.app.openNodeActions()


class ChoiceScreen(ModalScreen):
    """A small pop-up menu.  Dismisses with the key of the chosen entry, or None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title, choices):
        super().__init__()
        self.title_text = title
        self.choices = choices  # list of (key, label)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self.title_text, style="bold"))
            yield OptionList(*[Option(Text(label), id=key) for key, label in self.choices])

    def on_option_list_option_selected(self, event):
        event.stop()
        self.dismiss(event.option.id)

    def action_cancel(self):
        self.dismiss(None)


class PromptScreen(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title, value=""):
        super().__init__()
        self.title_text = title
        self.value = value

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self.title_text, style="bold"))
            yield Input(self.value, id="prompt-input")
            yield Label("Enter to accept, Esc to cancel")

    def on_input_submitted(self, event):
        event.stop()
        self.dismiss(event.value)

    def action_cancel(self):
        self.dismiss(None)


class EmojiPickerScreen(ModalScreen):
    """Searchable emoji list.  Dismisses with the emoji, or None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    QUICK = ['thumbs_up', 'thumbs_down', 'red_heart', 'face_with_tears_of_joy', 'face_with_open_mouth',
             'crying_face', 'folded_hands', 'party_popper', 'waving_hand', 'check_mark_button',
             'cross_mark', 'double_exclamation_mark', 'red_question_mark', 'fire']
    _catalog = None

    def __init__(self, title="Emoji"):
        super().__init__()
        self.title_text = title

    @classmethod
    def catalog(cls):
        if cls._catalog is None:
            items = []
            for char, data in emoji.EMOJI_DATA.items():
                if data.get('status') != emoji.STATUS['fully_qualified']:
                    continue
                name = data.get('en', '').strip(':').replace('_', ' ')
                aliases = ' '.join(a.strip(':').replace('_', ' ') for a in data.get('alias', []))
                items.append((char, name, f"{name} {aliases}".lower()))
            quick = []
            for q in cls.QUICK:
                char = emoji.emojize(f":{q}:")
                for item in items:
                    if item[0] == char:
                        quick.append(item)
            cls._catalog = (quick, items)
        return cls._catalog

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog tall"):
            yield Label(Text(self.title_text, style="bold"))
            yield Input(placeholder="search: thumbs, heart, smile ...", id="emoji-search")
            yield OptionList(id="emoji-list")
            yield Label("Enter to choose, Esc to cancel")

    def on_mount(self):
        self.populate("")
        self.query_one("#emoji-search", Input).focus()

    def populate(self, query):
        quick, items = self.catalog()
        olist = self.query_one("#emoji-list", OptionList)
        olist.clear_options()
        words = query.lower().split()
        if words:
            shown = [i for i in items if all(w in i[2] for w in words)
                     and ('skin tone' not in i[1] or 'tone' in query.lower())]
        else:
            quickChars = {q[0] for q in quick}
            shown = quick + [i for i in items if i[0] not in quickChars and 'skin tone' not in i[1]]
        for char, name, _ in shown[:300]:
            olist.add_option(Option(Text(f"{char}  {name}"), id=char))
        if shown:
            olist.highlighted = 0

    def on_input_changed(self, event):
        event.stop()
        self.populate(event.value)

    def on_input_submitted(self, event):
        event.stop()
        olist = self.query_one("#emoji-list", OptionList)
        if olist.highlighted is not None:
            self.dismiss(olist.get_option_at_index(olist.highlighted).id)

    def on_option_list_option_selected(self, event):
        event.stop()
        self.dismiss(event.option.id)

    def on_key(self, event):
        # let up/down move through the list while typing in the search box
        if event.key in ("down", "up"):
            olist = self.query_one("#emoji-list", OptionList)
            if event.key == "down":
                olist.action_cursor_down()
            else:
                olist.action_cursor_up()
            event.stop()

    def action_cancel(self):
        self.dismiss(None)


class DirOnlyTree(DirectoryTree):
    def filter_paths(self, paths):
        return [p for p in paths if p.is_dir() and not p.name.startswith('.')]


class DirPickerScreen(ModalScreen):
    """Directory chooser (replacement for QFileDialog.getExistingDirectory)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, start):
        super().__init__()
        self.start = start
        self.chosen = start

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog tall"):
            yield Label(Text("Select logging directory", style="bold"))
            yield DirOnlyTree(self.start, id="dir-tree")
            yield Static(Text(self.chosen), id="dir-chosen")
            with Horizontal(classes="buttons"):
                yield Button("Select", id="dir-select", variant="primary", compact=True)
                yield Button("Cancel", id="dir-cancel", compact=True)

    def on_directory_tree_directory_selected(self, event):
        event.stop()
        self.chosen = str(event.path)
        self.query_one("#dir-chosen", Static).update(Text(self.chosen))

    def on_button_pressed(self, event):
        event.stop()
        self.dismiss(self.chosen if event.button.id == "dir-select" else None)

    def action_cancel(self):
        self.dismiss(None)


# ----------------------------------------------------------------------------
# the application
# ----------------------------------------------------------------------------

class StatusBarAdapter(object):
    """Gives utils.py's statusMessageCommon the QStatusBar-like API it expects."""

    def __init__(self, widget):
        self.widget = widget
        self.isError = False

    def setStyleSheet(self, style):
        self.isError = 'red' in style

    def showMessage(self, msg):
        self.widget.update(Text(msg, style="bold red" if self.isError else "", no_wrap=True, overflow="ellipsis"))

    def clearMessage(self):
        self.widget.update("")


class MeshMainApp(App):
    """Terminal version of MeshMainWindow."""

    earlyLog = []   # log records emitted before the UI exists

    TITLE = "Flamingo MeshApp"

    BINDINGS = [
        Binding("f1", "show_tab('home')", "Home"),
        Binding("f2", "show_tab('messages')", "Messages"),
        Binding("f3", "show_tab('nodes')", "Nodes"),
        Binding("f4", "show_tab('settings')", "Settings"),
        Binding("ctrl+s", "send_message", "Send", priority=True),
        Binding("ctrl+e", "pick_emoji", "Emoji", priority=True),
        Binding("ctrl+t", "pick_tapback", "Tapback", priority=True),
        Binding("f5", "message_tab(-1)", "Prev chat", show=False),
        Binding("f6", "message_tab(1)", "Next chat", show=False),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    CSS = """
    Screen { layout: vertical; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 0 1; height: 1fr; }
    ContentSwitcher { height: 1fr; }
    Horizontal.toolbar { height: auto; width: 100%; }
    Horizontal.toolbar > * { margin-right: 1; }
    Horizontal.toolbar > Label { padding: 0 1 0 0; }
    Button { min-width: 6; }
    Select { width: 30; }
    Select.narrow { width: 16; }
    Input.compact-input { width: 22; }
    Checkbox { border: none; padding: 0 1 0 0; height: 1; background: transparent; }
    Checkbox:focus { background: $boost; }
    RichLog { height: 1fr; }
    MessageList { height: 1fr; border: none; padding: 0; }
    #input-group { height: auto; }
    #reply-hint { height: 1; color: $text-muted; }
    #send-text { height: 4; }
    #char-count { width: 9; }
    #is-connected { width: 20; }
    #nodes-tree { height: 1fr; }
    #statusbar { height: 1; padding: 0 1; background: $boost; }
    .settings-row { height: auto; margin-bottom: 1; }
    #log-dir { width: 50; }
    #tapback-keyword { width: 24; }
    #tapback-channel { width: 8; }
    ChoiceScreen, PromptScreen, EmojiPickerScreen, DirPickerScreen { align: center middle; }
    .dialog { width: 70%; max-width: 90; height: auto; max-height: 80%; padding: 1 2;
              background: $surface; border: thick $primary; }
    .dialog.tall { height: 80%; }
    .dialog OptionList { height: auto; max-height: 20; }
    .dialog.tall OptionList, .dialog.tall DirectoryTree { height: 1fr; }
    .dialog .buttons { height: auto; }
    """

    nodeTypes = ["ROUTER"]

    def __init__(self):
        super().__init__()
        self.mainThread = threading.current_thread()
        self.baseTitle = "Flamingo MeshApp"
        self.systemDefaultColorName = "white"   # used by utils.statusMessageCommon
        self.statusbar = None                   # StatusBarAdapter, created when mounted
        self.serialPorts = None
        self.maxQueueSize = 1000
        self.actionQueue = queue.Queue(self.maxQueueSize)
        self.activeTraceRoute = None
        self.debugStream = None
        self.serialInterface = None             # value returned by meshtastic.serial_interface.SerialInterface
        self.count = 0
        self.channelToName = {}
        self.nameToChannel = {}
        self.autoTapbackMessage = emoji.emojize(':thumbs_up:')
        self.itemsOpenedLimit = 1000
        self.itemsClosedLimit = 5000
        self.nodeListIsExpanded = False
        self.nodesDirty = True
        self.uiConnected = False
        self.connecting = False
        self.scanInProgress = False
        self.nextAutoConnectTime = 0
        self.sysLogView = None
        self.deviceLogView = None
        self.cleanedUp = False
        self.lastDmOptions = None

        # channelMessagePages are indexed by channel number, directMessagePages by the remote node id.
        # Channel 0 always exists; other pages are added as channels are discovered or DMs opened.
        self.channelMessagePages = {}
        self.directMessagePages = {}
        self.pagesByPane = {}
        self.waitingForAck = {}   # key is packet ID, data is MessageData object
        self.orphanAcks = {}      # for acks not in waitingForAck, value is error reason
        self.messagesByPacketId = {}  # messages keyed by packet ID, used for replies

        pub.subscribe(onReceive, "meshtastic.receive")
        pub.subscribe(onConnectionEstablished, "meshtastic.connection.established")
        pub.subscribe(onConnectionLost, "meshtastic.connection.lost")

    # ------------------------------------------------------------------ layout
    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with TabbedContent(id="main", initial="home"):
            with TabPane("Home", id="home"):
                with Horizontal(classes="toolbar"):
                    yield Button("Clear", id="clear-log", compact=True,
                                 tooltip="Clears currently exposed log window")
                    yield Button("Connect", id="connect", compact=True,
                                 tooltip="Connect to currently selected COM port. Only enabled if autoconnect is turned off.")
                    yield Select([], id="com-port", prompt="Serial port", compact=True,
                                 tooltip="Detected COM Ports")
                    yield Static("", id="is-connected")
                    yield Button("Close Interface", id="close-interface", compact=True, disabled=True,
                                 tooltip="Close the connected interface.")
                with TabbedContent(id="logs"):
                    with TabPane("System Log", id="syslog"):
                        yield RichLog(id="syslog-view", max_lines=5000, wrap=True, markup=False)
                    with TabPane("Device Log", id="devlog"):
                        yield RichLog(id="devlog-view", max_lines=5000, wrap=True, markup=False)
            with TabPane("Messages", id="messages"):
                with TabbedContent(id="msgtabs"):
                    ch0 = MessagePage(self, ('ch', 0), "Ch.0", "ch0")
                    self.channelMessagePages[0] = ch0
                    self.pagesByPane["ch0"] = ch0
                    ch0.widget = MessageList(ch0, id="ch0-list")
                    with TabPane("Ch.0", id="ch0"):
                        yield ch0.widget
                with Vertical(id="input-group"):
                    yield Static("", id="reply-hint")
                    yield MessageInput(id="send-text", soft_wrap=True, show_line_numbers=False,
                                       tab_behavior="focus")
                    with Horizontal(classes="toolbar"):
                        yield Button("Send", id="send", compact=True, disabled=True,
                                     tooltip='Send message to exposed Message tab. Can also use ctrl+s (or "enter" if enabled in Settings). If a message is selected, will be a reply.')
                        yield Button("Clear", id="clear-msg", compact=True, tooltip="Clear send message")
                        yield Button("Emoji", id="emoji", compact=True,
                                     tooltip="Add an emoji to the send message (ctrl+e)")
                        yield Button("Tapback", id="tapback", compact=True,
                                     tooltip="Tapback - sends a single emoji to the current message tab. If message is selected, then will be a reply (ctrl+t)")
                        yield Static("0/200", id="char-count", classes="tip")
                        yield Select([], id="dm-select", prompt="DM node", compact=True,
                                     tooltip="Node choice")
                        yield Button("Add DM", id="add-dm", compact=True,
                                     tooltip="Add DM tab for selected node if one is not already available")
            with TabPane("Nodes", id="nodes"):
                with Horizontal(classes="toolbar"):
                    yield Button("Open One Level", id="nodes-open", compact=True)
                    yield Button("Close All", id="nodes-close", compact=True)
                    yield Button("Actions (m)", id="nodes-actions", compact=True,
                                 tooltip="Trace route / telemetry / open DM for the selected node")
                    yield Label("Filter")
                    yield Input(id="nodes-filter", classes="compact-input", compact=True,
                                tooltip="Filter node long names by regular expression")
                    yield Label("Sort By")
                    yield Select([(v, v) for v in ['shortName', 'longName', 'lastUpdate', 'batteryLevel', 'hops']],
                                 id="nodes-sort", value='shortName', allow_blank=False, compact=True,
                                 classes="narrow")
                    yield Checkbox("Hide old nodes", id="nodes-hide-old",
                                   tooltip="Hide nodes that have not been contacted in the last 24 hours")
                tree = NodesTree("Nodes", id="nodes-tree")
                tree.show_root = False
                yield tree
            with TabPane("Settings", id="settings"):
                with TabbedContent(id="settings-tabs"):
                    with TabPane("General", id="settings-general"):
                        with Horizontal(classes="toolbar settings-row"):
                            yield Button("Load Config", id="config-load", compact=True)
                            yield Button("Save Config", id="config-save", compact=True)
                            yield Button("Save Config as...", id="config-saveas", compact=True)
                        with Horizontal(classes="toolbar settings-row"):
                            yield Button("Browse (Log Dir)", id="browse-logdir", compact=True,
                                         tooltip="Browse to directory to use for log files")
                            yield Input(id="log-dir", compact=True, placeholder="log directory (empty = system temp)")
                        yield Checkbox("Autoconnect to serial port", id="cb-autoconnect",
                                       tooltip="Autoconnect if only one serial port is detected")
                        yield Checkbox("Enable Device Log Echo", id="cb-echo",
                                       tooltip="Enable echo of device debug output to the Device Log tab - warning - adversely affects performance!")
                        yield Checkbox("Enable ENTER to Send Message", id="cb-enter",
                                       tooltip="If checked, then ENTER will send message (otherwise ENTER adds a new line)")
                        with Horizontal(classes="toolbar settings-row"):
                            yield Checkbox("Enable Auto Response", id="cb-autotapback",
                                           tooltip="Enable channel monitoring for auto response")
                            yield Label("Channel")
                            yield Select([(str(i), i) for i in range(8)], id="tapback-channel", value=0,
                                         allow_blank=False, compact=True,
                                         tooltip="Channel to monitor for auto response")
                            yield Label("Keyword")
                            yield Input(id="tapback-keyword", compact=True,
                                        tooltip="Keyword (not case sensitive) that triggers auto response, must be first word in messsage.")
                        yield Checkbox("Enable sound notifications", id="cb-sounds",
                                       tooltip="If checked, then sound notifications are enabled (terminal bell if no sound file/player).")
                    with TabPane("Display", id="settings-gui"):
                        yield Checkbox("Use Dark Style", id="cb-dark", tooltip="Dark or light colour theme")
                        yield Static(Text("Font/widget scaling and DPI only apply to the graphical version; "
                                          "your terminal controls those here. The values in the config file are left untouched."),
                                     classes="tip")
        yield Static("", id="statusbar")
        yield Footer()

    def on_mount(self):
        self.mainThread = threading.current_thread()
        self.statusbar = StatusBarAdapter(self.query_one("#statusbar", Static))
        self.sysLogView = self.query_one("#syslog-view", RichLog)
        self.deviceLogView = self.query_one("#devlog-view", RichLog)
        for msg, level in MeshMainApp.earlyLog:
            self.writeSysLog(msg, level)
        MeshMainApp.earlyLog = []
        self.doOptionInit()
        self.updateConnectionWidgets()
        self.setMyWindowTitle()
        self.updateReplyHint()
        self.set_interval(0.2, self.idleLoop)

    # ------------------------------------------------------------- log windows
    def writeSysLog(self, msg, level=logging.INFO):
        if self.sysLogView is None:
            MeshMainApp.earlyLog.append((msg, level))
            return
        if level >= logging.ERROR:
            self.sysLogView.write(Text(msg, style="bold red"))
        elif level >= logging.WARNING:
            self.sysLogView.write(Text(msg, style="bold dark_orange"))
        else:
            self.sysLogView.write(Text(msg))

    def writeDeviceLog(self, msg):
        if self.deviceLogView is not None:
            self.deviceLogView.write(Text(msg))

    def printWelcome(self):
        outputLogMessage(f"Welcome to Meshapp (terminal), Build {BuildNumber}- logfile is {MeshAppContext.logfile}, "
                         f"Message-only log is {MeshAppContext.messageLogFile}")

    @guarded
    def doClearCurrentLogWindowPushButton(self):
        if self.query_one("#logs", TabbedContent).active == "syslog":
            self.sysLogView.clear()
            self.printWelcome()
        else:
            self.deviceLogView.clear()

    # ----------------------------------------------------- thread -> UI plumbing
    def addAction(self, item):
        """Thread safe: queue [callable, *args] to run on the UI thread."""
        try:
            self.actionQueue.put_nowait(item)
        except queue.Full:
            pass  # never log here: logging from a worker thread comes back through this queue

    def isTabExposed(self, name):
        ids = {"Home": "home", "Messages": "messages", "Nodes": "nodes", "Settings": "settings"}
        return self.query_one("#main", TabbedContent).active == ids.get(name, name)

    def setMyWindowTitle(self):
        if MeshAppContext.isMeshConnected:
            self.sub_title = f"{self.baseTitle} - {MeshAppContext.localNodeLongName}"
        else:
            self.sub_title = f"{self.baseTitle} - disconnected"
        self.title = "Flamingo MeshApp (terminal)"

    # --------------------------------------------------------------- idle loop
    def idleLoop(self):
        """Called every 200ms on the UI thread."""
        if not MeshAppContext.welcomeShown:
            self.printWelcome()
            MeshAppContext.welcomeShown = True

        self.count += 1
        if self.count >= 5:
            self.count = 0
            self.startPortScan()

        for _ in range(200):
            try:
                flist = self.actionQueue.get_nowait()
            except queue.Empty:
                break
            if callable(flist[0]):
                try:
                    flist[0](*flist[1:])  # first item is method, next items are args
                except Exception as e:
                    s = "ERROR: Error calling actionQueue item, method: %s, arguments: %s, error: %s/%s " % (
                        flist[0], flist[1:], sys.exc_info()[0], e)
                    outputLogMessage(s, level=logging.ERROR)

        if len(self.orphanAcks) > 0 and len(self.waitingForAck) > 0:
            foundAck = None
            for requestId, aDict in self.orphanAcks.items():
                if requestId in self.waitingForAck:
                    self.handleMessageAck(requestId, aDict['errorReason'], aDict['fromId'])
                    foundAck = requestId
                    break
            if foundAck:
                self.orphanAcks.pop(foundAck)
        if len(self.orphanAcks) > 500:   # acks nobody waits for; keep this bounded
            for key in list(self.orphanAcks)[:250]:
                self.orphanAcks.pop(key, None)

    # --------------------------------------------------------- serial ports
    def startPortScan(self):
        if MeshAppContext.isMeshConnected or self.connecting or self.scanInProgress:
            return
        self.scanInProgress = True
        threading.Thread(target=self._scanPortsThread, daemon=True).start()

    def _scanPortsThread(self):
        try:
            names = sorted(port['device'] for port in listSerialPorts())
        except Exception:
            names = []
        self.addAction([self._portsScanned, names])

    @guarded
    def _portsScanned(self, names):
        self.scanInProgress = False
        if MeshAppContext.isMeshConnected or self.connecting:
            return
        if names:
            if self.serialPorts != names:
                outputStatusMessageMainWindow("Found connected serial ports")
                self.serialPorts = names
                self.updatePortSelect()
            if (len(names) == 1 and MeshAppContext.getConfigOption('General:AutoConnect', default=False)
                    and time.time() >= self.nextAutoConnectTime and self.serialInterface is None):
                self.startConnect(names[0])
        else:
            if self.serialPorts != []:
                outputStatusMessageMainWindow("No serial ports connected")
                self.serialPorts = []
                self.updatePortSelect()

    def updatePortSelect(self):
        select = self.query_one("#com-port", Select)
        previous = select.value
        ports = self.serialPorts or []
        with self.prevent(Select.Changed):
            select.set_options([(Text(p), p) for p in ports])
            if ports:
                select.value = previous if previous in ports else ports[0]

    # ---------------------------------------------------- connection handling
    @guarded
    def doConnectDevicePushButton(self):
        value = self.query_one("#com-port", Select).value
        if not isinstance(value, str):
            outputStatusMessageMainWindow("No serial port selected", level=logging.ERROR)
            return
        self.startConnect(value)

    def startConnect(self, comPort):
        if self.connecting or self.serialInterface is not None:
            return
        self.connecting = True
        self.updateConnectionWidgets()
        outputStatusMessageMainWindow(f"Connecting to {comPort} ...")
        threading.Thread(target=self._connectThread, args=(comPort,), daemon=True).start()

    def _connectThread(self, comPort):
        """Runs in a worker thread: opening the interface blocks until the radio answers."""
        debugStream = None
        logdir = MeshAppContext.getConfigOption('General:LogDirectory', default='')
        try:
            if logdir != '' and os.path.isdir(logdir):
                debugFile = getTemporaryFilename(f"{os.path.basename(comPort)}_debug_", dir=logdir)
            else:
                debugFile = getTemporaryFilename(f"{os.path.basename(comPort)}_debug_", useOsTempDir=True)
            debugStream = MeshappStream(open(debugFile, "w", encoding="utf-8"))
        except Exception:
            debugStream = None
        try:
            interface = meshtastic.serial_interface.SerialInterface(devPath=comPort, debugOut=debugStream)
        except Exception as e:
            self.addAction([self._connectFailed, comPort, e, debugStream])
            return
        self.addAction([self._connectDone, interface, debugStream])

    @guarded
    def _connectDone(self, interface, debugStream):
        self.connecting = False
        if self.serialInterface is None:
            self.serialInterface = interface
        self.debugStream = debugStream
        MeshAppContext.isMeshConnected = True
        self.updateConnectionWidgets()

    @guarded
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
        self.updateConnectionWidgets()

    @guarded
    def doCloseConnectionDevicePushButton(self):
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

    def handleOnConnectionEstablished(self, interface=None):  # called when we (re)connect to the radio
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
        playSound(self, 'General:ConnectSound')

    def handleOnConnectionLost(self):  # called when we lose the radio
        outputLogMessage("Disconnected from meshtastic device", echoStatus=True)
        MeshAppContext.isMeshConnected = False
        self.setConnectedState(False)
        playSound(self, 'General:DisconnectSound')
        self.serialInterface = None
        if self.debugStream is not None:
            try:
                self.debugStream.close()
            except Exception:
                pass
            self.debugStream = None

    def setConnectedState(self, connected):
        """What the GUI does in doIsConnectedCheckBoxStateChange."""
        MeshAppContext.isMeshConnected = connected
        self.uiConnected = connected
        self.updateConnectionWidgets()
        self.setMyWindowTitle()

    def updateConnectionWidgets(self):
        connected = self.uiConnected
        auto = MeshAppContext.getConfigOption('General:AutoConnect', default=False)
        busy = self.connecting
        hasInterface = self.serialInterface is not None
        self.query_one("#is-connected", Static).update(
            Text("● isConnected", style="bold green") if connected else
            Text("○ connecting..." if busy else "○ not connected", style="bold red" if not busy else "yellow"))
        self.query_one("#connect", Button).disabled = connected or bool(auto) or busy or hasInterface
        self.query_one("#close-interface", Button).disabled = not (connected or hasInterface)
        self.query_one("#com-port", Select).disabled = connected or busy
        self.query_one("#send", Button).disabled = not connected

    # --------------------------------------------------------------- packets
    def handleOnReceive(self, packet):  # called when a packet arrives (already logged by onReceive)
        # Each stage is independent: a problem updating the node database must never stop
        # a text message from being displayed.
        for stage in (MeshAppContext.updateNodeDbFromPacket, MeshAppContext.handleAckPacket, self.handleMessage):
            try:
                stage(packet)
            except Exception as e:
                outputLogMessage(f"ERROR: unexpected error in {getattr(stage, '__name__', stage)}: {sys.exc_info()[0]}/{e}",
                                 level=logging.ERROR, echoStatus=True)
                outputStackTrace(sys.exc_info()[2])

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
                self.displayDirectMessage(payload, fromId, "in", replyId, packetId)
            else:
                outputLogMessage(f"Text message ignored: addressed to node {toId}, this node is {MeshAppContext.localNodeId}")
        else:
            channel = packet.get('channel', 0)
            outputLogMessage(f"Text message: channel {channel} from {fromId}")
            self.displayChannelMessage(payload, fromId, channel, "in", replyId, packetId)

    def displayDirectMessage(self, payload, remoteId, messageType, replyId, packetId):
        remoteId = convertNodeId(remoteId)
        page = self.ensureDirectMessagePage(remoteId)
        longName, _ = getNodeLongShortNames(remoteId)
        messageText = payload.decode("utf-8", errors="replace")
        logNodeMessage(f"DM FROM:{longName}, TO: {MeshAppContext.localNodeLongName} >> {messageText}")
        page.displayMessage(messageType, messageText, remoteId, packetId=packetId, replyId=replyId)

    def displayChannelMessage(self, payload, fromId, channel, messageType, replyId, packetId):
        if messageType == "in":
            longName, _ = getNodeLongShortNames(fromId)
        else:
            longName = MeshAppContext.localNodeLongName
        messageText = payload.decode("utf-8", errors="replace")
        page = self.ensureChannelPage(channel)
        messageData = page.displayMessage(messageType, messageText, fromId, packetId=packetId, replyId=replyId)
        logNodeMessage(f"Channel {page.name} FROM:{longName} >> {messageText}")
        if (messageType == "in" and messageData is not None
                and MeshAppContext.getConfigOption('General:AutoTapback', default=False)
                and MeshAppContext.getConfigOption('General:AutoTapbackChannel', default=0) == channel):
            keyword = MeshAppContext.getConfigOption('General:AutoTapbackKeyword', default='')
            words = messageText.split()
            if (isinstance(keyword, str) and keyword and len(words) > 0 and words[0].lower() == keyword.lower()
                    and convertNodeId(fromId) != MeshAppContext.localNodeId):
                # answer on the channel the keyword arrived on, as a reply to that message
                self.sendTextToPage(page, self.autoTapbackMessage, replyMessage=messageData)

    # -------------------------------------------------------------- acks
    def handleMessageAck(self, requestId, errorReason, fromId):
        messageData = self.waitingForAck.get(requestId, None)
        if messageData is None:
            # save this ack as the ack could come back before we are ready to handle it
            self.orphanAcks[requestId] = {'errorReason': errorReason, 'fromId': fromId}
            return
        if messageData.ignoreAck:
            # this is an extra ack, already been acked, ignore
            self.waitingForAck.pop(requestId, None)
            return

        statusColor = getLocalUserColor()
        if errorReason == 'NONE':
            statusText = "Delivered"
            if not (messageData.toId and messageData.toId != fromId):
                # DM acked by a different node only means "relayed"; wait for the real ack otherwise
                messageData.ignoreAck = True
        elif errorReason == 'MAX_RETRANSMIT':
            statusText = "Max Xmit"
            statusColor = "red"
            messageData.ignoreAck = True
        elif errorReason == 'NO_CHANNEL':
            statusText = "NoChannel"
            statusColor = "red"
            messageData.ignoreAck = True
        else:
            statusText = f"{errorReason} "
            statusColor = "red"
            messageData.ignoreAck = True
        # we got an ack, remove this messageData from the waitingForAck queue
        self.waitingForAck.pop(requestId, None)
        messageData.displayMessageStatus(statusText, statusColor)

    # ----------------------------------------------------- message pages/tabs
    def messageTabs(self):
        return self.query_one("#msgtabs", TabbedContent)

    def addMessagePane(self, page):
        page.widget = MessageList(page, id=f"{page.paneId}-list")
        self.pagesByPane[page.paneId] = page
        self.messageTabs().add_pane(TabPane(Content(page.name), page.widget, id=page.paneId))

    def setPaneLabel(self, page, name):
        page.name = name
        try:
            self.messageTabs().get_tab(page.paneId).label = Content(name)
        except Exception:
            pass

    def ensureChannelPage(self, channel):
        page = self.channelMessagePages.get(channel)
        if page is None:
            name = self.channelToName.get(channel, f"Ch.{channel}")
            page = MessagePage(self, ('ch', channel), name, f"ch{channel}")
            self.channelMessagePages[channel] = page
            self.addMessagePane(page)
        return page

    def setChannelMessageTabName(self, name, channel):
        self.channelToName[channel] = name
        self.nameToChannel[name] = channel
        page = self.ensureChannelPage(channel)
        if page.name != name:
            self.setPaneLabel(page, name)

    def ensureDirectMessagePage(self, remoteId):
        """Adds a DM tab for remoteId if needed (the tab is named after the node's long name)."""
        page = self.directMessagePages.get(remoteId)
        if page is None:
            page = MessagePage(self, ('dm', remoteId), nodeLabel(remoteId), f"dm{remoteId}")
            self.directMessagePages[remoteId] = page
            self.addMessagePane(page)
            self.updateDmTabsComboBox()
        return page

    def addChannels(self):
        """Called on connection: create a tab per configured channel."""
        myNode = self.serialInterface.localNode
        if not myNode.channels:
            return
        for index, c in enumerate(myNode.channels):
            name = f"Ch.{index}"
            hasName = bool(c.settings and c.settings.name)
            if hasName:
                name = f"Ch.{index} {c.settings.name}"
            if hasName or index == 0 or getattr(c, 'role', 0) != 0:
                self.setChannelMessageTabName(name, index)

    def regenerateMessages(self, changedNodeId):
        """Some node name has changed, regenerate all messages (and DM tab label)."""
        changedNodeId = convertNodeId(changedNodeId)
        for page in list(self.channelMessagePages.values()) + list(self.directMessagePages.values()):
            page.renameMessages(changedNodeId)
        page = self.directMessagePages.get(changedNodeId)
        if page is not None and page.name != nodeLabel(changedNodeId):
            self.setPaneLabel(page, nodeLabel(changedNodeId))

    def currentMessagePage(self):
        return self.pagesByPane.get(self.messageTabs().active)

    def updateReplyHint(self):
        hint = self.query_one("#reply-hint", Static)
        page = self.currentMessagePage()
        if page is None:
            hint.update("")
            return
        selected = page.getSelectedMessage()
        where = f"DM to {page.name}" if page.key[0] == 'dm' else f"channel {page.name}"
        if selected is not None:
            longName, shortName = getNodeLongShortNames(selected.nodeId)
            if selected.messageType == "out":
                longName, shortName = MeshAppContext.localNodeLongName, MeshAppContext.localNodeShortName
            text = Text(f"↳ Reply to {shortName}/{longName}: {selected.messageText[:60]}  (Esc in the list to cancel)",
                        style="bold")
        else:
            text = Text(f"To: {where}   (Enter on a message in the list selects it as a reply target)")
        hint.update(text)

    # ----------------------------------------------------- Direct messages
    def updateDmTabsComboBox(self):
        # only update if we are connected
        if not MeshAppContext.isMeshConnected:
            return
        nodes = []
        for nodeInfo in MeshAppContext.nodeDb.values():
            if (nodeInfo.id != MeshAppContext.localNodeId and nodeInfo.longName
                    and nodeInfo.id not in self.directMessagePages):
                nodes.append((nodeInfo.longName, nodeInfo.id))
        nodes.sort()
        if nodes and nodes != self.lastDmOptions:
            self.lastDmOptions = nodes
            select = self.query_one("#dm-select", Select)
            with self.prevent(Select.Changed):
                select.set_options([(Text(name), nid) for name, nid in nodes])
        elif not nodes and self.lastDmOptions:
            self.lastDmOptions = []
            with self.prevent(Select.Changed):
                self.query_one("#dm-select", Select).set_options([])

    @guarded
    def doAddDmTabPushButton(self):
        value = self.query_one("#dm-select", Select).value
        if not isinstance(value, int):
            return
        page = self.ensureDirectMessagePage(value)
        self.lastDmOptions = None
        self.updateDmTabsComboBox()
        self.messageTabs().active = page.paneId

    # ----------------------------------------------------------- sending
    @guarded
    def doSendMessageClicked(self):
        self.doSendMessageCore(self.query_one("#send-text", MessageInput).text)

    def doSendMessageCore(self, msg, clearText=True):
        """Send msg to the exposed message tab (as a reply if a message is selected)."""
        page = self.currentMessagePage()
        if page is None:
            return
        if self.sendTextToPage(page, msg, replyMessage=page.getSelectedMessage()):
            if clearText:
                self.query_one("#send-text", MessageInput).clear()
            self.updateReplyHint()

    def sendTextToPage(self, page, msg, replyMessage=None):
        if not msg.strip():
            outputStatusMessageMainWindow("Nothing to send")
            return False
        iface = self.serialInterface
        if iface is None or not MeshAppContext.isMeshConnected:
            outputStatusMessageMainWindow("Not connected - unable to send message", level=logging.ERROR)
            return False
        msg = clipToBytes(msg)
        wantAck = True
        replyId = replyMessage.packetId if replyMessage is not None else None
        kwargs = {'wantAck': wantAck, 'wantResponse': False}
        if replyId:
            kwargs['replyId'] = replyId
        try:
            if page.key[0] == 'dm':
                node = MeshAppContext.getNodeById(page.key[1])
                if node is None:
                    outputLogMessage(f"ERROR: node {page.name} cannot be found, unable to send message.",
                                     level=logging.ERROR, echoStatus=True)
                    return False
                packet = iface.sendText(msg, node.id, **kwargs)
            else:
                packet = iface.sendText(msg, '^all', channelIndex=page.key[1], **kwargs)
        except Exception as e:
            outputLogMessage(f"ERROR: unable to send message: {sys.exc_info()[0]}/{e}",
                             level=logging.ERROR, echoStatus=True)
            return False

        messageData = page.displayMessage("out", msg, MeshAppContext.localNodeId, packetId=packet.id,
                                          wantAck=wantAck, replyMessage=replyMessage)
        if messageData is None:
            return True
        messageData.packetId = packet.id
        self.messagesByPacketId[packet.id] = messageData
        if page.key[0] == 'dm':
            messageData.toId = page.key[1]
            outputLogMessage(f"Packet waiting for ack: {packet.id} to node {page.key[1]}")
            logNodeMessage(f"DM FROM: {MeshAppContext.localNodeLongName}, TO:{page.name} >> {msg}")
        else:
            outputLogMessage(f"Packet waiting for ack: {packet.id}")
            logNodeMessage(f"Channel {page.name} FROM:{MeshAppContext.localNodeLongName} >> {msg}")
        if wantAck:
            self.waitingForAck[packet.id] = messageData
        return True

    # ------------------------------------------------------------ emoji
    @guarded
    def action_pick_emoji(self):
        if not self.isTabExposed("Messages"):
            return
        self.push_screen(EmojiPickerScreen("Emoji (inserted into the message)"), self._onEmojiPicked)

    def _onEmojiPicked(self, char):
        area = self.query_one("#send-text", MessageInput)
        if char:
            area.insert(char)
        area.focus()

    @guarded
    def action_pick_tapback(self):
        if not self.isTabExposed("Messages"):
            return
        self.push_screen(EmojiPickerScreen("Tapback (sent immediately; a reply if a message is selected)"),
                         self._onTapbackPicked)

    def _onTapbackPicked(self, char):
        if char:
            self.doSendMessageCore(char, clearText=False)

    # -------------------------------------------------------------- Nodes tab
    @guarded
    def updateNodesTab(self):
        self.nodesDirty = True
        if self.isTabExposed("Nodes"):
            self.rebuildNodesTree()

    def updateNodeListOnSortFilterChange(self):
        self.rebuildNodesTree()

    def addDescription(self, parent, description):
        """description is the nested list produced by Node.description()."""
        def labelOf(x):
            while isinstance(x, (list, tuple)) and x:
                x = x[0]
            return Text(str(x))

        for d in description:
            if not isinstance(d, (list, tuple)):
                parent.add_leaf(Text(str(d)))
            elif len(d) <= 1:
                parent.add_leaf(labelOf(d))
            else:
                sub = parent.add(labelOf(d[0]))
                self.addDescription(sub, d[1:])

    @staticmethod
    def _expandedKeys(node, path, out):
        for child in node.children:
            key = path + (str(child.label),)
            if child.is_expanded:
                out.add(key)
            MeshMainApp._expandedKeys(child, key, out)

    @staticmethod
    def _restoreExpanded(node, path, keys):
        for child in node.children:
            key = path + (str(child.label),)
            if key in keys:
                child.expand()
            MeshMainApp._restoreExpanded(child, key, keys)

    @guarded
    def rebuildNodesTree(self):
        tree = self.query_one("#nodes-tree", Tree)
        self.nodesDirty = False
        keys = set()
        self._expandedKeys(tree.root, (), keys)
        cursor = self.getSelectedNode()
        cursorId = cursor.id if cursor else None
        try:
            text = self.query_one("#nodes-filter", Input).value
            sortBy = self.query_one("#nodes-sort", Select).value
            nodeList = MeshAppContext.getNodeList(
                filter=text, sort=sortBy if isinstance(sortBy, str) else None,
                filterOldNodes=self.query_one("#nodes-hide-old", Checkbox).value)
        except Exception as e:
            outputLogMessage("ERROR, unexpected error in updating node view information, error: %s/%s" % (sys.exc_info()[0], e),
                             level=logging.ERROR)
            outputStackTrace(sys.exc_info()[2])
            return
        tree.clear()
        cursorNode = None
        for node in nodeList:
            nodeName = node.getDisplayName()
            if nodeName == str(node.id):
                header = nodeName
            else:
                header = str(node.shortName) + " " + str(node.id) + " " + nodeName
            line = tree.root.add(Text(header), data=node.id)
            if node.id == cursorId:
                cursorNode = line
            try:
                self.addDescription(line, node.description())
            except Exception as e:
                line.add_leaf(Text(f"(unable to show details: {e})"))
        self._restoreExpanded(tree.root, (), keys)
        tree.root.expand()
        if self.nodeListIsExpanded:
            self.doNodeOpenOneLevel()
        if cursorNode is not None:
            tree.call_after_refresh(tree.move_cursor, cursorNode)

    def getSelectedNode(self):
        tree = self.query_one("#nodes-tree", Tree)
        tn = tree.cursor_node
        while tn is not None and tn.parent is not None and tn.parent is not tree.root:
            tn = tn.parent
        if tn is None or tn.data is None:
            return None
        return MeshAppContext.getNodeById(tn.data)

    def expandRecurse(self, parent, itemsTraversed):
        """Expand the first collapsed level below parent (repeat for deeper levels)."""
        if not parent.is_expanded:
            if len(parent.children) != 0:
                parent.expand()
            return itemsTraversed, False
        for child in parent.children:
            itemsTraversed, doAbort = self.expandRecurse(child, itemsTraversed + 1)
            if itemsTraversed > self.itemsOpenedLimit or doAbort:
                return itemsTraversed, True
        return itemsTraversed, False

    def closeRecurse(self, parent, itemsTraversed):
        if parent.is_expanded:
            itemsTraversed += 1
            for child in parent.children:
                if len(child.children) != 0:
                    itemsTraversed, doAbort = self.closeRecurse(child, itemsTraversed)
                    if itemsTraversed > self.itemsClosedLimit or doAbort:
                        return itemsTraversed, True
            parent.collapse()
        return itemsTraversed, False

    @guarded
    def doNodeOpenOneLevel(self):
        tree = self.query_one("#nodes-tree", Tree)
        self.nodeListIsExpanded = True
        abort = False
        for top in list(tree.root.children):
            _, a = self.expandRecurse(top, 0)
            abort = abort or a
        if abort:
            outputStatusMessageMainWindow("Item traversal limit exceeded for 'Open One Level' action, try a smaller range")

    @guarded
    def doNodeCloseAll(self):
        tree = self.query_one("#nodes-tree", Tree)
        abort = False
        for top in list(tree.root.children):
            _, a = self.closeRecurse(top, 0)
            abort = abort or a
        if abort:
            outputStatusMessageMainWindow("Item traversal limit exceeded for 'Close All' action, try a smaller range")
        self.nodeListIsExpanded = False

    @guarded
    def openNodeActions(self):
        """Replacement for the GUI's right-click context menu on the node list."""
        node = self.getSelectedNode()
        if node is None:
            outputStatusMessageMainWindow("Select a node first")
            return
        nodeName = node.getDisplayName()
        if node.id == MeshAppContext.localNodeId:
            outputStatusMessageMainWindow(f"No menu action items for connected node: {nodeName}")
            return
        choices = []
        if not self.activeTraceRoute:
            choices.append(("trace", "Trace Route"))
        else:
            outputStatusMessageMainWindow("Traceroute not available, still waiting on last traceroute. Cancel to start new one.")
            choices.append(("cancel", "Cancel Active Trace Route (will autoclose interface)"))
        choices.append(("telemetry", "Request telemetry"))
        choices.append(("dm", "Open DM tab"))

        def chosen(key):
            if key is not None:
                self.runNodeAction(key, node)
        self.push_screen(ChoiceScreen(f"{node.shortName} {nodeName}", choices), chosen)

    @guarded
    def runNodeAction(self, key, node):
        nodeName = node.getDisplayName()
        if key == "dm":
            page = self.ensureDirectMessagePage(node.id)
            self.showMainTab("messages")
            self.messageTabs().active = page.paneId
            return
        if key == "cancel":
            self.activeTraceRoute = None
            self.doCloseConnectionDevicePushButton()
            outputStatusMessageMainWindow("Trace Route canceled, connection closed to reset (auto-connection will reconnect)")
            return
        if self.serialInterface is None:
            outputStatusMessageMainWindow("Not connected", level=logging.ERROR)
            return
        if key == "trace":
            outputStatusMessageMainWindow(f"Sending Trace Route to {nodeName}")
            threading.Thread(target=self.doTraceRoute, args=[node], daemon=True).start()
            self.activeTraceRoute = node.id
        elif key == "telemetry":
            outputStatusMessageMainWindow(f"Requesting telemetry from {nodeName}")
            threading.Thread(target=self.doRequestTelemetry, args=[node], daemon=True).start()

    def doTraceRoute(self, node):   # runs in a worker thread
        try:
            self.serialInterface.sendTraceRoute(node.id, MeshAppContext.getMaxHopLimitForTraceRoute())
            outputLogMessage(f"Trace Route wait for node {node.longName} is finished. ", echoStatus=True)
        except Exception as e:
            self.activeTraceRoute = None   # allow another attempt after a failure
            outputLogMessage(f"ERROR: Traceroute error for node {node.longName}, {str(e)}",
                             level=logging.ERROR, echoStatus=True)

    def doRequestTelemetry(self, node):   # runs in a worker thread
        try:
            self.serialInterface.sendTelemetry(destinationId=node.id, wantResponse=True, channelIndex=0,
                                               telemetryType="device_metrics")
        except Exception as e:
            outputLogMessage(f"ERROR: Telemetry request error for node {node.longName}, {str(e)}",
                             level=logging.ERROR, echoStatus=True)

    # --------------------------------------------------------------- settings
    def doOptionInit(self):
        cfg = MeshAppContext.getConfigOption
        with self.prevent(Checkbox.Changed, Input.Changed, Select.Changed):
            self.query_one("#log-dir", Input).value = str(cfg('General:LogDirectory', default='') or '')
            self.query_one("#cb-autoconnect", Checkbox).value = bool(cfg('General:AutoConnect', default=False))
            self.query_one("#cb-enter", Checkbox).value = bool(cfg('General:UseEnterToSend', default=False))
            self.query_one("#cb-sounds", Checkbox).value = bool(cfg('General:EnableSounds', default=False))
            self.query_one("#cb-echo", Checkbox).value = bool(cfg('General:EnableDeviceLogEcho', default=False))
            self.query_one("#cb-dark", Checkbox).value = bool(cfg('GUI:UseDarkStyle', default=False))
            channel = cfg('General:AutoTapbackChannel', default=0)
            self.query_one("#tapback-channel", Select).value = channel if channel in range(8) else 0
            self.query_one("#cb-autotapback", Checkbox).value = bool(cfg('General:AutoTapback', default=False))
            self.query_one("#tapback-keyword", Input).value = str(cfg('General:AutoTapbackKeyword', default="response"))
        MeshAppContext.deviceLogEchoEnabled = self.query_one("#cb-echo", Checkbox).value
        self.applyTheme()
        self.updateConnectionWidgets()

    def applyTheme(self):
        self.theme = "textual-dark" if isDarkStyle() else "textual-light"

    @guarded
    def on_checkbox_changed(self, event):
        cid = event.checkbox.id
        value = event.value
        setOption = MeshAppContext.setConfigOption
        if cid == "cb-autoconnect":
            setOption('General:AutoConnect', value)
            self.updateConnectionWidgets()
        elif cid == "cb-enter":
            setOption('General:UseEnterToSend', value)
        elif cid == "cb-sounds":
            setOption('General:EnableSounds', value)
        elif cid == "cb-echo":
            setOption('General:EnableDeviceLogEcho', value)
            MeshAppContext.deviceLogEchoEnabled = value
        elif cid == "cb-autotapback":
            setOption('General:AutoTapback', value)
        elif cid == "cb-dark":
            setOption('GUI:UseDarkStyle', value)
            self.applyTheme()
        elif cid == "nodes-hide-old":
            self.updateNodeListOnSortFilterChange()

    @guarded
    def on_select_changed(self, event):
        sid = event.select.id
        if sid == "tapback-channel" and isinstance(event.value, int):
            MeshAppContext.setConfigOption('General:AutoTapbackChannel', event.value)
        elif sid == "nodes-sort":
            self.updateNodeListOnSortFilterChange()

    @guarded
    def on_input_changed(self, event):
        iid = event.input.id
        if iid == "nodes-filter":
            self.updateNodeListOnSortFilterChange()
        elif iid == "tapback-keyword":
            if event.value:   # an empty keyword is not saved (same as the GUI)
                MeshAppContext.setConfigOption('General:AutoTapbackKeyword', event.value)

    @guarded
    def on_input_submitted(self, event):
        if event.input.id == "log-dir":
            path = event.value.strip()
            if path == "" or os.path.isdir(path):
                MeshAppContext.setConfigOption('General:LogDirectory', path)
                outputStatusMessageMainWindow("Log directory saved (takes effect on restart)")
            else:
                outputStatusMessageMainWindow(f"Not a directory: {path}", level=logging.ERROR)

    @guarded
    def doBrowseDefaultLogDirPushButton(self):
        start = MeshAppContext.getConfigOption('General:LogDirectory', default='')
        if not start or not os.path.isdir(start):
            start = getHomeDirectory()

        def chosen(path):
            if path:
                MeshAppContext.setConfigOption('General:LogDirectory', path)
                self.query_one("#log-dir", Input).value = path
                outputStatusMessageMainWindow("Log directory saved (takes effect on restart)")
        self.push_screen(DirPickerScreen(start), chosen)

    def writeConfig(self, path):
        with open(path, 'w') as f:
            yaml.safe_dump(MeshAppContext.configData, f)
        if path == MeshAppContext.getConfigFilePath():
            MeshAppContext.configDataOrg = deepcopy(MeshAppContext.configData)
        outputStatusMessageMainWindow(f"Configuration saved to {path}")

    @guarded
    def doConfigButton(self, which):
        default = MeshAppContext.getConfigFilePath()
        if which == "config-save":
            self.writeConfig(default)
            return

        def got(path):
            if not path:
                return
            path = os.path.expanduser(path.strip())
            if which == "config-saveas":
                try:
                    self.writeConfig(path)
                except Exception as e:
                    outputStatusMessageMainWindow(f"ERROR: unable to write {path}: {e}", level=logging.ERROR)
            else:
                if not os.path.isfile(path):
                    outputStatusMessageMainWindow(f"No such file: {path}", level=logging.ERROR)
                    return
                MeshAppContext.loadConfigFile(path)
                self.doOptionInit()
                outputStatusMessageMainWindow(f"Configuration loaded from {path}")
        title = "Save configuration as:" if which == "config-saveas" else "Load configuration from:"
        self.push_screen(PromptScreen(title, default), got)

    # ------------------------------------------------------ widget events
    @guarded
    def on_button_pressed(self, event):
        bid = event.button.id
        if bid == "clear-log":
            self.doClearCurrentLogWindowPushButton()
        elif bid == "connect":
            self.doConnectDevicePushButton()
        elif bid == "close-interface":
            self.doCloseConnectionDevicePushButton()
        elif bid == "send":
            self.doSendMessageClicked()
        elif bid == "clear-msg":
            self.query_one("#send-text", MessageInput).clear()
        elif bid == "emoji":
            self.action_pick_emoji()
        elif bid == "tapback":
            self.action_pick_tapback()
        elif bid == "add-dm":
            self.doAddDmTabPushButton()
        elif bid == "nodes-open":
            self.doNodeOpenOneLevel()
        elif bid == "nodes-close":
            self.doNodeCloseAll()
        elif bid == "nodes-actions":
            self.openNodeActions()
        elif bid == "browse-logdir":
            self.doBrowseDefaultLogDirPushButton()
        elif bid in ("config-load", "config-save", "config-saveas"):
            self.doConfigButton(bid)

    @guarded
    def on_message_input_send_requested(self, event):
        self.doSendMessageClicked()

    @guarded
    def on_text_area_changed(self, event):
        if event.text_area.id != "send-text":
            return
        count = byteCount(event.text_area.text)
        counter = self.query_one("#char-count", Static)
        if count > MAX_MESSAGE_BYTES:
            counter.update(Text(f"{count}/{MAX_MESSAGE_BYTES}", style="bold red"))
            outputStatusMessageMainWindow(
                f"Send text byte count exceeded. The message will be clipped to {MAX_MESSAGE_BYTES} bytes.",
                level=logging.ERROR)
        else:
            counter.update(Text(f"{count}/{MAX_MESSAGE_BYTES}"))

    @guarded
    def on_option_list_option_selected(self, event):
        if isinstance(event.option_list, MessageList):
            event.option_list.page.toggleSelection(event.option_index)
            self.updateReplyHint()

    @guarded
    def on_tabbed_content_tab_activated(self, event):
        tid = event.tabbed_content.id
        paneId = event.pane.id
        if tid == "main":
            if paneId == "messages":
                self.updateDmTabsComboBox()
                self.updateReplyHint()
            elif paneId == "nodes":
                self.rebuildNodesTree()
        elif tid == "msgtabs":
            self.updateReplyHint()

    # ---------------------------------------------------------------- actions
    def showMainTab(self, tab):
        """Switch main tab.  Focus is dropped first: a focused widget inside the old tab would
        otherwise pull the TabbedContent straight back to that tab."""
        self.set_focus(None)
        self.query_one("#main", TabbedContent).active = tab
        target = {"messages": "#send-text", "nodes": "#nodes-tree"}.get(tab)
        if target:
            self.call_after_refresh(lambda: self.query_one(target).focus())

    def action_show_tab(self, tab):
        self.showMainTab(tab)

    def action_message_tab(self, step):
        tabbed = self.messageTabs()
        ids = [p.paneId for p in self.pagesByPane.values() if tabbed.get_pane(p.paneId) is not None]
        if tabbed.active in ids and len(ids) > 1:
            self.set_focus(None)
            tabbed.active = ids[(ids.index(tabbed.active) + int(step)) % len(ids)]

    @guarded
    def action_send_message(self):
        if self.isTabExposed("Messages"):
            self.doSendMessageClicked()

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


def main():
    MeshAppContext.loadConfigFile()
    MeshAppContext.loadNodeDb()
    MeshAppContext.disableEventProcessingFlag = True   # no Qt event loop to pump
    realStderr = sys.__stderr__
    logfile = configureLogging()
    stderrCapture = sys.stderr
    app = MeshMainApp()
    MeshAppContext.mainWindow = app
    returnCode = 0
    try:
        app.run()
        returnCode = app.return_code or 0
    finally:
        sys.stderr = realStderr
        app.cleanup()
        if returnCode and isinstance(stderrCapture, StreamToLogger):
            for line in stderrCapture.recent:
                print(line, file=realStderr)
        print(f"MeshApp log file: {logfile}")
    sys.exit(returnCode)


if __name__ == '__main__':
    main()
