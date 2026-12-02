#!/usr/bin/env python3
"""Headless track rounding and DRC verification for KiCad PCBs.

Loads a `.kicad_pcb` file, runs the installed mitxela `kicad-round-tracks`
plugin using the project's `.round-tracks-config` (if present), refills copper
zones and runs DRC via `kicad-cli`, and writes the resulting board only if DRC
reports zero errors (warnings are permitted).

Supports both:
  - KiCad <= 10: via the legacy SWIG `pcbnew` Python module.
  - KiCad 10.99 / 11+: via headless `kicad-cli api-server` + `kipy`
    (`kicad-python`) using an in-process `pcbnew` compatibility shim.
"""

import argparse
from contextlib import contextmanager
import glob
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types


PLUGIN_DIR_NAME = "com_github_mitxela_kicad-round-tracks"

# ---------------------------------------------------------------------------
# pcbnew-over-kipy compatibility shim (used on KiCad 10.99 / 11+)
#
# Why this exists:
#   Starting with KiCad 10.99 / 11, upstream removed the legacy SWIG `pcbnew`
#   Python bindings in favor of the IPC API (`kicad-cli api-server` + `kipy`).
#   The upstream mitxela `kicad-round-tracks` plugin still imports `pcbnew`
#   and manipulates SWIG-style board/track/arc/via/pad/net objects directly.
#   Rather than forking the plugin's geometry algorithm, this shim exposes the
#   small subset of `pcbnew` that `round_tracks_action.py` and
#   `round_tracks_utils.py` actually touch, backed by a live `kipy` session.
#
#   On KiCad <= 10 (where `kicad-cli api-server` does not exist), this shim is
#   bypassed and the script uses the real SWIG `pcbnew` module directly.
#
# How the shim works:
#   1. `_open_kicad_api_board()` starts a headless `kicad-cli api-server` on a
#      temporary Unix socket for the input board and connects a `kipy.KiCad`
#      client to it.
#   2. `_install_pcbnew_shim()` registers a synthetic `pcbnew` module in
#      `sys.modules` before the plugin is imported, providing `VECTOR2I`,
#      `FromMM`, `PCB_TRACK`, `PCB_ARC`, `PAD_ATTRIB_*`, and `ActionPlugin`.
#   3. `_KipyBoardShim` snapshots all nets/netclasses, tracks, arcs, vias, and
#      pads (with bounding boxes fetched in a single batched IPC call) into
#      lightweight shim objects:
#        - Copper layer IDs are translated between IPC `BoardLayer` enums
#          (`BL_F_Cu..BL_B_Cu`) and legacy SWIG indices (`0..31`, which the
#          plugin hardcodes as `0` for F.Cu and `31` for B.Cu).
#        - Nets are mapped by name to synthetic integer netcodes because
#          numeric net codes on items are deprecated/zeroed in KiCad 10.99+.
#        - Through-vias report all 32 copper layers in `CuStack()`, matching
#          SWIG `LSET::CuStack()` semantics.
#   4. Mutations (`SetStart`/`SetEnd`, `Add`, `Remove`) are buffered in memory
#      while the plugin runs (supporting multi-pass rounding and the plugin's
#      habit of calling `board.Add(item)` before `item.SetNetCode(...)`).
#      On `Save()`, the shim flushes deletions, updates, and creations to
#      KiCad in three batched IPC calls and writes the result via `save_as()`.
# ---------------------------------------------------------------------------


def _import_kipy():
    """Lazily import kipy modules (only needed for the KiCad 11+ IPC backend)."""
    try:
        import kipy
        from kipy import board_types
        from kipy.geometry import Vector2
        from kipy.proto.board import board_types_pb2
    except ImportError as exc:
        raise RuntimeError(
            "KiCad IPC API backend requires the 'kicad-python' ('kipy') Python "
            f"package, which could not be imported: {exc}"
        ) from exc
    return kipy, board_types, Vector2, board_types_pb2


class _Vector2I:
    __slots__ = ("x", "y")

    def __init__(self, x=0, y=0):
        self.x = int(x)
        self.y = int(y)

    def __eq__(self, other):
        return isinstance(other, _Vector2I) and self.x == other.x and self.y == other.y


class _Box2:
    __slots__ = ("x0", "y0", "x1", "y1")

    def __init__(self, box):
        x_a, x_b = int(box.pos.x), int(box.pos.x + box.size.x)
        y_a, y_b = int(box.pos.y), int(box.pos.y + box.size.y)
        self.x0, self.x1 = (x_a, x_b) if x_a <= x_b else (x_b, x_a)
        self.y0, self.y1 = (y_a, y_b) if y_a <= y_b else (y_b, y_a)

    def Contains(self, pt):
        return self.x0 <= pt.x <= self.x1 and self.y0 <= pt.y <= self.y1


class _LayerSet:
    def __init__(self, cu_layers):
        self._cu_layers = list(cu_layers)
        self._cu_set = set(cu_layers)

    def CuStack(self):
        return list(self._cu_layers)

    def Contains(self, layer):
        return layer in self._cu_set


class _NetShim:
    def __init__(self, code, kipy_net, netclass_name):
        self._code = code
        self._kipy_net = kipy_net
        self._netclass_name = netclass_name

    def GetNetCode(self):
        return self._code

    def GetNetClassName(self):
        return self._netclass_name


class _TrackShim:
    def __init__(self, board=None, kipy_track=None, netcode=0, bl_f_cu=3, bl_b_cu=34):
        self._kipy_item = kipy_track
        self._bl_f_cu = bl_f_cu
        self._bl_b_cu = bl_b_cu
        self._modified = False
        self._selected = False
        if kipy_track is not None:
            self._start = _Vector2I(kipy_track.start.x, kipy_track.start.y)
            self._end = _Vector2I(kipy_track.end.x, kipy_track.end.y)
            self._width = int(kipy_track.width)
            self._layer = (
                kipy_track.layer - bl_f_cu
                if bl_f_cu <= kipy_track.layer <= bl_b_cu
                else kipy_track.layer
            )
            self._netcode = netcode
        else:
            self._start = _Vector2I()
            self._end = _Vector2I()
            self._width = 0
            self._layer = 0
            self._netcode = 0

    def GetClass(self):
        return "PCB_TRACK"

    def GetStart(self):
        return self._start

    def SetStart(self, pt):
        self._start = _Vector2I(pt.x, pt.y)
        self._modified = True

    def GetEnd(self):
        return self._end

    def SetEnd(self, pt):
        self._end = _Vector2I(pt.x, pt.y)
        self._modified = True

    def GetWidth(self):
        return self._width

    def SetWidth(self, width):
        self._width = int(width)
        self._modified = True

    def GetLayer(self):
        return self._layer

    def SetLayer(self, layer):
        self._layer = int(layer)
        self._modified = True

    def GetNetCode(self):
        return self._netcode

    def SetNetCode(self, netcode):
        self._netcode = int(netcode)
        self._modified = True

    def GetLength(self):
        return math.hypot(self._end.x - self._start.x, self._end.y - self._start.y)

    def IsPointOnEnds(self, pt):
        return pt == self._start or pt == self._end

    def IsSelected(self):
        return self._selected

    def SetSelected(self, selected=True):
        self._selected = bool(selected)

    def to_kipy(self, kipy_net_by_code, board_types, Vector2):
        if self._kipy_item is not None:
            self._kipy_item.start = Vector2.from_xy(self._start.x, self._start.y)
            self._kipy_item.end = Vector2.from_xy(self._end.x, self._end.y)
            return self._kipy_item
        t = board_types.Track()
        t.start = Vector2.from_xy(self._start.x, self._start.y)
        t.end = Vector2.from_xy(self._end.x, self._end.y)
        t.width = self._width
        t.layer = self._layer + self._bl_f_cu if 0 <= self._layer <= 31 else self._layer
        if self._netcode in kipy_net_by_code:
            t.net = kipy_net_by_code[self._netcode]
        return t


class _ArcShim:
    def __init__(self, board=None, kipy_arc=None, netcode=0, bl_f_cu=3, bl_b_cu=34):
        self._kipy_item = kipy_arc
        self._bl_f_cu = bl_f_cu
        self._bl_b_cu = bl_b_cu
        self._modified = False
        self._selected = False
        if kipy_arc is not None:
            self._start = _Vector2I(kipy_arc.start.x, kipy_arc.start.y)
            self._mid = _Vector2I(kipy_arc.mid.x, kipy_arc.mid.y)
            self._end = _Vector2I(kipy_arc.end.x, kipy_arc.end.y)
            self._width = int(kipy_arc.width)
            self._layer = (
                kipy_arc.layer - bl_f_cu
                if bl_f_cu <= kipy_arc.layer <= bl_b_cu
                else kipy_arc.layer
            )
            self._netcode = netcode
        else:
            self._start = _Vector2I()
            self._mid = _Vector2I()
            self._end = _Vector2I()
            self._width = 0
            self._layer = 0
            self._netcode = 0

    def GetClass(self):
        return "PCB_ARC"

    def GetStart(self):
        return self._start

    def SetStart(self, pt):
        self._start = _Vector2I(pt.x, pt.y)
        self._modified = True

    def GetMid(self):
        return self._mid

    def SetMid(self, pt):
        self._mid = _Vector2I(pt.x, pt.y)
        self._modified = True

    def GetEnd(self):
        return self._end

    def SetEnd(self, pt):
        self._end = _Vector2I(pt.x, pt.y)
        self._modified = True

    def GetWidth(self):
        return self._width

    def SetWidth(self, width):
        self._width = int(width)
        self._modified = True

    def GetLayer(self):
        return self._layer

    def SetLayer(self, layer):
        self._layer = int(layer)
        self._modified = True

    def GetNetCode(self):
        return self._netcode

    def SetNetCode(self, netcode):
        self._netcode = int(netcode)
        self._modified = True

    def IsPointOnEnds(self, pt):
        return pt == self._start or pt == self._end

    def IsSelected(self):
        return self._selected

    def SetSelected(self, selected=True):
        self._selected = bool(selected)

    def to_kipy(self, kipy_net_by_code, board_types, Vector2):
        if self._kipy_item is not None:
            self._kipy_item.start = Vector2.from_xy(self._start.x, self._start.y)
            self._kipy_item.mid = Vector2.from_xy(self._mid.x, self._mid.y)
            self._kipy_item.end = Vector2.from_xy(self._end.x, self._end.y)
            return self._kipy_item
        a = board_types.ArcTrack()
        a.start = Vector2.from_xy(self._start.x, self._start.y)
        a.mid = Vector2.from_xy(self._mid.x, self._mid.y)
        a.end = Vector2.from_xy(self._end.x, self._end.y)
        a.width = self._width
        a.layer = self._layer + self._bl_f_cu if 0 <= self._layer <= 31 else self._layer
        if self._netcode in kipy_net_by_code:
            a.net = kipy_net_by_code[self._netcode]
        return a


class _ViaShim:
    def __init__(self, kipy_via, netcode, board_types_pb2):
        bl_f_cu = board_types_pb2.BoardLayer.BL_F_Cu
        bl_b_cu = board_types_pb2.BoardLayer.BL_B_Cu
        self._kipy_item = kipy_via
        self._pos = _Vector2I(kipy_via.position.x, kipy_via.position.y)
        self._netcode = netcode
        if kipy_via.type == board_types_pb2.ViaType.VT_THROUGH:
            cu_layers = list(range(32))
        else:
            cu_layers = [
                l - bl_f_cu
                for l in kipy_via.padstack.layers
                if bl_f_cu <= l <= bl_b_cu
            ]
        self._layerset = _LayerSet(cu_layers)

    def GetClass(self):
        return "PCB_VIA"

    def GetStart(self):
        return self._pos

    def GetEnd(self):
        return self._pos

    def GetNetCode(self):
        return self._netcode

    def GetLayerSet(self):
        return self._layerset

    def IsPointOnEnds(self, pt):
        return pt == self._pos

    def IsSelected(self):
        return False


class _PadShim:
    def __init__(self, kipy_pad, bbox, netcode, board_types_pb2):
        bl_f_cu = board_types_pb2.BoardLayer.BL_F_Cu
        bl_b_cu = board_types_pb2.BoardLayer.BL_B_Cu
        self._kipy_item = kipy_pad
        self._bbox = _Box2(bbox)
        self._netcode = netcode
        self._attrib = kipy_pad.pad_type
        cu_layers = [
            l - bl_f_cu
            for l in kipy_pad.padstack.layers
            if bl_f_cu <= l <= bl_b_cu
        ]
        self._layerset = _LayerSet(cu_layers)

    def GetNetCode(self):
        return self._netcode

    def GetAttribute(self):
        return self._attrib

    def GetLayerSet(self):
        return self._layerset

    def GetBoundingBox(self):
        return self._bbox

    def IsSelected(self):
        return False


class _KipyBoardShim:
    """Minimal pcbnew.BOARD-compatible adapter backed by a kipy.board.Board."""

    def __init__(self, kipy_board, filename, board_types, Vector2, board_types_pb2):
        self._kipy_board = kipy_board
        self._filename = filename
        self._board_types = board_types
        self._Vector2 = Vector2

        bl_f_cu = board_types_pb2.BoardLayer.BL_F_Cu
        bl_b_cu = board_types_pb2.BoardLayer.BL_B_Cu

        kipy_nets = kipy_board.get_nets()
        netclass_by_net = (
            kipy_board.get_netclass_for_nets(kipy_nets) if kipy_nets else {}
        )

        self._netcode_by_name = {}
        self._kipy_net_by_code = {}
        self._nets_by_code = {}
        netclasses = set()

        # Assign deterministic integer netcodes without relying on deprecated net.code.
        ordered_nets = sorted(kipy_nets, key=lambda n: (n.name != "", n.name))
        for code, net in enumerate(ordered_nets):
            nc = netclass_by_net.get(net.name)
            nc_name = nc.name if nc is not None else "Default"
            netclasses.add(nc_name)
            self._netcode_by_name[net.name] = code
            self._kipy_net_by_code[code] = net
            self._nets_by_code[code] = _NetShim(code, net, nc_name)

        self._netclasses = sorted(netclasses) or ["Default"]

        self._tracks = []
        for item in kipy_board.get_tracks():
            code = self._code_for_net(item.net)
            if isinstance(item, board_types.ArcTrack):
                self._tracks.append(
                    _ArcShim(kipy_arc=item, netcode=code, bl_f_cu=bl_f_cu, bl_b_cu=bl_b_cu)
                )
            else:
                self._tracks.append(
                    _TrackShim(kipy_track=item, netcode=code, bl_f_cu=bl_f_cu, bl_b_cu=bl_b_cu)
                )

        for via in kipy_board.get_vias():
            self._tracks.append(
                _ViaShim(via, self._code_for_net(via.net), board_types_pb2)
            )

        kipy_pads = kipy_board.get_pads()
        bboxes = kipy_board.get_item_bounding_box(kipy_pads) if kipy_pads else []
        self._pads = [
            _PadShim(pad, bbox, self._code_for_net(pad.net), board_types_pb2)
            for pad, bbox in zip(kipy_pads, bboxes)
        ]

        self._added = []
        self._removed = []
        self._removed_ids = set()

    def _code_for_net(self, net):
        if net is None:
            return self._netcode_by_name.get("", 0)
        return self._netcode_by_name.get(net.name, 0)

    def GetFileName(self):
        return self._filename

    def GetNetClasses(self):
        return list(self._netclasses)

    def GetNetsByNetcode(self):
        return self._nets_by_code

    def GetTracks(self):
        return list(self._tracks)

    def GetPads(self):
        return list(self._pads)

    def Add(self, item):
        self._tracks.append(item)
        self._added.append(item)

    def Remove(self, item):
        try:
            self._tracks.remove(item)
        except ValueError:
            pass
        if item in self._added:
            self._added.remove(item)
        elif id(item) not in self._removed_ids:
            self._removed_ids.add(id(item))
            self._removed.append(item)

    def Save(self, path):
        removed_kipy = [
            item._kipy_item
            for item in self._removed
            if item._kipy_item is not None
        ]
        if removed_kipy:
            self._kipy_board.remove_items(removed_kipy)

        modified_kipy = [
            item.to_kipy(self._kipy_net_by_code, self._board_types, self._Vector2)
            for item in self._tracks
            if item._kipy_item is not None and getattr(item, "_modified", False)
        ]
        if modified_kipy:
            self._kipy_board.update_items(modified_kipy)

        created_kipy = [
            item.to_kipy(self._kipy_net_by_code, self._board_types, self._Vector2)
            for item in self._added
        ]
        if created_kipy:
            self._kipy_board.create_items(created_kipy)

        self._kipy_board.save_as(path, overwrite=True, include_project=False)

        self._added.clear()
        self._removed.clear()
        self._removed_ids.clear()
        for item in self._tracks:
            if hasattr(item, "_modified"):
                item._modified = False


def _install_pcbnew_shim(board_types_pb2):
    """Install a minimal pcbnew compatibility shim in sys.modules for the plugin."""
    bl_f_cu = board_types_pb2.BoardLayer.BL_F_Cu
    bl_b_cu = board_types_pb2.BoardLayer.BL_B_Cu

    mod = types.ModuleType("pcbnew")
    mod.FromMM = lambda mm: int(round(mm * 1_000_000))
    mod.VECTOR2I = _Vector2I
    mod.PCB_TRACK = lambda board=None: _TrackShim(board=board, bl_f_cu=bl_f_cu, bl_b_cu=bl_b_cu)
    mod.PCB_ARC = lambda board=None: _ArcShim(board=board, bl_f_cu=bl_f_cu, bl_b_cu=bl_b_cu)
    mod.PAD_ATTRIB_PTH = board_types_pb2.PadType.PT_PTH
    mod.PAD_ATTRIB_NPTH = board_types_pb2.PadType.PT_NPTH
    mod.ActionPlugin = type("ActionPlugin", (), {})
    sys.modules["pcbnew"] = mod
    return mod


def _kicad_cli_supports_api_server():
    """Return True if `kicad-cli` exposes the `api-server` subcommand (KiCad 10.99/11+)."""
    try:
        result = subprocess.run(
            ["kicad-cli", "--help"],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and "api-server" in result.stdout
    except FileNotFoundError:
        return False


def _wait_for_api_board(kipy, proc, sock_path, timeout=15.0):
    """Wait until `kicad-cli api-server` binds sock_path and finishes loading the PCB."""
    from kipy.errors import ApiError, ConnectionError as KipyConnectionError
    from kipy.proto.common import ApiStatusCode
    from kipy.proto.common.types import DocumentType

    def _check_alive():
        if proc.poll() is not None:
            stdout, stderr = proc.communicate()
            raise RuntimeError(
                f"kicad-cli api-server exited early (code {proc.returncode}):\n"
                f"{stdout}{stderr}"
            )

    deadline = time.monotonic() + timeout
    while not os.path.exists(sock_path):
        _check_alive()
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Timed out waiting for kicad-cli api-server socket {sock_path}"
            )
        time.sleep(0.05)

    # The socket file can appear before KiCad finishes initializing and loading
    # the pre-loaded PCB; poll until the API is ready to reply.
    socket_uri = f"ipc://{sock_path}"
    kc = kipy.KiCad(socket_path=socket_uri, timeout_ms=10000)
    last_err = None
    while time.monotonic() <= deadline:
        _check_alive()
        try:
            if kc.get_open_documents(DocumentType.DOCTYPE_PCB):
                return kc, kc.get_board()
            last_err = "board not yet open"
        except KipyConnectionError as err:
            last_err = err
            kc = kipy.KiCad(socket_path=socket_uri, timeout_ms=10000)
        except ApiError as err:
            if err.code not in (
                ApiStatusCode.AS_NOT_READY,
                ApiStatusCode.AS_BUSY,
                ApiStatusCode.AS_TIMEOUT,
            ):
                raise
            last_err = err
        time.sleep(0.05)

    raise TimeoutError(
        f"Timed out waiting for kicad-cli api-server to become ready: {last_err}"
    )


@contextmanager
def _open_kicad_api_board(kipy, pcb_path):
    """Run headless `kicad-cli api-server` for pcb_path and yield (kicad, board)."""
    sock_dir = tempfile.mkdtemp(prefix="kicad-api-")
    sock_path = os.path.join(sock_dir, "s.sock")
    proc = subprocess.Popen(
        ["kicad-cli", "api-server", "--socket", sock_path, pcb_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield _wait_for_api_board(kipy, proc, sock_path)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        shutil.rmtree(sock_dir, ignore_errors=True)


class _NullProgress:
    """Drop-in replacement for wx.ProgressDialog used by RoundTracks."""

    def Pulse(self, msg=""):
        pass


def _find_plugin_dir(explicit_dir=None, major_minor=None, user_settings_path=None):
    """Locate the installed mitxela kicad-round-tracks plugin directory."""
    candidates = []

    if explicit_dir:
        candidates.append(os.path.expanduser(explicit_dir))

    env_dir = os.environ.get("KICAD_ROUND_TRACKS_PLUGIN")
    if env_dir:
        candidates.append(os.path.expanduser(env_dir))

    third_party = os.environ.get("KICAD_3RD_PARTY")
    if third_party:
        candidates.append(os.path.join(third_party, "plugins", PLUGIN_DIR_NAME))

    xdg_data_home = os.environ.get(
        "XDG_DATA_HOME", os.path.expanduser("~/.local/share")
    )
    if major_minor:
        candidates.extend([
            os.path.join(xdg_data_home, "kicad", major_minor, "3rdparty", "plugins", PLUGIN_DIR_NAME),
            os.path.join(xdg_data_home, "kicad", major_minor, "scripting", "plugins", PLUGIN_DIR_NAME),
        ])
    if user_settings_path:
        candidates.append(
            os.path.join(user_settings_path, "scripting", "plugins", PLUGIN_DIR_NAME)
        )
    if major_minor:
        candidates.extend([
            os.path.expanduser(f"~/Documents/KiCad/{major_minor}/3rdparty/plugins/{PLUGIN_DIR_NAME}"),
            os.path.expanduser(f"~/Documents/KiCad/{major_minor}/scripting/plugins/{PLUGIN_DIR_NAME}"),
        ])

    # Fallback: search any installed KiCad version directory (newest first).
    for pattern in (
        os.path.join(xdg_data_home, "kicad", "*", "3rdparty", "plugins", "*round*tracks*"),
        os.path.join(xdg_data_home, "kicad", "*", "scripting", "plugins", "*round*tracks*"),
        os.path.expanduser("~/Documents/KiCad/*/3rdparty/plugins/*round*tracks*"),
    ):
        candidates.extend(sorted(glob.glob(pattern), reverse=True))

    for path in candidates:
        if os.path.isfile(os.path.join(path, "round_tracks_action.py")):
            return path

    raise FileNotFoundError(
        f"Could not locate '{PLUGIN_DIR_NAME}' plugin (round_tracks_action.py). "
        "Install 'Round Tracks' via KiCad Plugin and Content Manager or pass --plugin-dir."
    )


def _load_round_tracks_module(plugin_dir):
    """Import round_tracks_action headless without requiring wxPython or a display."""
    if "wx" not in sys.modules:
        wx_stub = types.ModuleType("wx")
        wx_stub.Dialog = object
        sys.modules["wx"] = wx_stub
        sys.modules["wx.xrc"] = types.ModuleType("wx.xrc")
        sys.modules["wx.dataview"] = types.ModuleType("wx.dataview")

    pkg_name = "com_github_mitxela_kicad_round_tracks"
    pkg_spec = importlib.util.spec_from_file_location(
        pkg_name,
        os.path.join(plugin_dir, "__init__.py"),
        submodule_search_locations=[plugin_dir],
    )
    pkg = importlib.util.module_from_spec(pkg_spec)
    sys.modules[pkg_name] = pkg

    action_name = f"{pkg_name}.round_tracks_action"
    action_spec = importlib.util.spec_from_file_location(
        action_name,
        os.path.join(plugin_dir, "round_tracks_action.py"),
    )
    action_mod = importlib.util.module_from_spec(action_spec)
    sys.modules[action_name] = action_mod
    action_spec.loader.exec_module(action_mod)
    return action_mod


def _round_board_tracks(board, action_mod):
    """Run RoundTracks on an already-loaded board (SWIG or kipy shim)."""
    rt = object.__new__(action_mod.RoundTracks)
    rt.board = board
    rt.basefilename = os.path.splitext(board.GetFileName())[0]
    if rt.basefilename.endswith("-rounded"):
        rt.basefilename = rt.basefilename[: -len("-rounded")]
    rt.configfilepath = rt.basefilename + ".round-tracks-config"
    rt.config = {}
    rt.prog = _NullProgress()
    rt.load_config()

    checkboxes = rt.config.get("checkboxes", {})
    use_native = checkboxes.get("native", True)
    avoid_junctions = checkboxes.get("avoid_junctions", False)

    classes = rt.config.get("classes", {})
    netclass_names = ["Default"]
    for class_id in board.GetNetClasses():
        name = str(class_id)
        if name not in netclass_names:
            netclass_names.append(name)
    for net in board.GetNetsByNetcode().values():
        name = net.GetNetClassName()
        if name and name not in netclass_names:
            netclass_names.append(name)

    for classname in netclass_names:
        if classname not in classes:
            classes[classname] = {
                "do_round": True,
                "scaling": action_mod.RADIUS_DEFAULT,
                "passes": action_mod.PASSES_DEFAULT,
            }

    for classname, cfg in classes.items():
        if not cfg["do_round"]:
            continue
        if use_native:
            rt.addIntermediateTracks(
                scaling=cfg["scaling"],
                netclass=classname,
                native=True,
                onlySelection=False,
                avoid_junctions=avoid_junctions,
            )
        else:
            for i in range(cfg["passes"]):
                rt.addIntermediateTracks(
                    scaling=cfg["scaling"],
                    netclass=classname,
                    native=False,
                    onlySelection=False,
                    avoid_junctions=avoid_junctions,
                    msg=f", pass {i + 1}",
                )


def _round_with_ipc_api(input_pcb, tmp_pcb, explicit_plugin_dir):
    """Round tracks using KiCad 10.99/11+ `kicad-cli api-server` + `kipy`."""
    kipy, board_types, Vector2, board_types_pb2 = _import_kipy()
    _install_pcbnew_shim(board_types_pb2)

    with _open_kicad_api_board(kipy, input_pcb) as (kc, kipy_board):
        ver = kc.get_version()
        major_minor = f"{ver.major}.{ver.minor}"
        plugin_dir = _find_plugin_dir(explicit_plugin_dir, major_minor=major_minor)
        action_mod = _load_round_tracks_module(plugin_dir)

        board = _KipyBoardShim(
            kipy_board, input_pcb, board_types, Vector2, board_types_pb2
        )
        arcs_before = sum(1 for t in board.GetTracks() if t.GetClass() == "PCB_ARC")
        _round_board_tracks(board, action_mod)
        arcs_after = sum(1 for t in board.GetTracks() if t.GetClass() == "PCB_ARC")
        print(f"Rounded tracks: {arcs_after - arcs_before} arcs added ({arcs_after} total).")

        board.Save(tmp_pcb)


def _round_with_swig_pcbnew(input_pcb, tmp_pcb, explicit_plugin_dir):
    """Round tracks using legacy KiCad <= 10 SWIG `pcbnew` Python bindings."""
    try:
        import pcbnew
    except ImportError as exc:
        raise RuntimeError(
            "KiCad <= 10 backend requires the SWIG 'pcbnew' Python module "
            "(e.g. python3Packages.kicad), which could not be imported: "
            f"{exc}"
        ) from exc

    plugin_dir = _find_plugin_dir(
        explicit_plugin_dir,
        major_minor=pcbnew.GetMajorMinorVersion(),
        user_settings_path=pcbnew.SETTINGS_MANAGER.GetUserSettingsPath(),
    )
    action_mod = _load_round_tracks_module(plugin_dir)

    board = pcbnew.LoadBoard(input_pcb)
    if board is None:
        raise RuntimeError(
            f"pcbnew ({pcbnew.GetBuildVersion()}) failed to load '{input_pcb}'. "
            "Check that the board file format is not newer than this KiCad version."
        )

    arcs_before = sum(1 for t in board.GetTracks() if t.GetClass() == "PCB_ARC")
    _round_board_tracks(board, action_mod)
    arcs_after = sum(1 for t in board.GetTracks() if t.GetClass() == "PCB_ARC")
    print(f"Rounded tracks: {arcs_after - arcs_before} arcs added ({arcs_after} total).")

    board.Save(tmp_pcb)


def _format_finding(entry):
    """Format a DRC JSON finding for human-readable console output."""
    severity = entry.get("severity", "unknown")
    kind = entry.get("type", "unknown")
    desc = entry.get("description", "")
    lines = [f"  [{severity}] {kind}: {desc}"]
    for item in entry.get("items", []):
        pos = item.get("pos")
        item_desc = item.get("description", "")
        if pos is not None:
            lines.append(f"      @({pos['x']:.4f} mm, {pos['y']:.4f} mm): {item_desc}")
        else:
            lines.append(f"      {item_desc}")
    return "\n".join(lines)


def _run_drc(tmp_pcb, report_path):
    """Refill zones, run DRC via kicad-cli, save the board, and return parsed JSON."""
    cmd = [
        "kicad-cli",
        "pcb",
        "drc",
        "--refill-zones",
        "--save-board",
        "--all-track-errors",
        "--format",
        "json",
        "--severity-error",
        "--severity-warning",
        "--output",
        report_path,
        tmp_pcb,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"kicad-cli pcb drc failed (exit code {result.returncode}):\n"
            f"{result.stdout}{result.stderr}"
        )
    with open(report_path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    parser = argparse.ArgumentParser(
        description="Round PCB tracks using kicad-round-tracks and verify with DRC."
    )
    parser.add_argument("input_pcb", help="Input .kicad_pcb file")
    parser.add_argument(
        "output_pcb",
        nargs="?",
        help="Output .kicad_pcb file (default: <input>-rounded.kicad_pcb)",
    )
    parser.add_argument(
        "--plugin-dir",
        help=f"Path to {PLUGIN_DIR_NAME} plugin directory (auto-detected if omitted)",
    )
    args = parser.parse_args()

    input_pcb = os.path.abspath(args.input_pcb)
    if not os.path.isfile(input_pcb):
        print(f"Error: input file not found: {input_pcb}", file=sys.stderr)
        return 1

    input_base, ext = os.path.splitext(input_pcb)
    if args.output_pcb:
        output_pcb = os.path.abspath(args.output_pcb)
    else:
        output_pcb = f"{input_base}-rounded{ext}"

    # Place temporary files in the input directory so ${KIPRJMOD} and fp-lib-table
    # resolve identically to the original project during DRC.
    input_dir = os.path.dirname(input_pcb)
    input_stem = os.path.basename(input_base)
    fd, tmp_pcb = tempfile.mkstemp(
        dir=input_dir, prefix=f".{input_stem}-round-", suffix=".kicad_pcb"
    )
    os.close(fd)
    tmp_base = tmp_pcb[: -len(".kicad_pcb")]
    tmp_report = f"{tmp_base}.drc.json"
    copied_companions = []

    try:
        for suffix in (".kicad_pro", ".kicad_dru"):
            src = input_base + suffix
            if os.path.isfile(src):
                dst = tmp_base + suffix
                shutil.copyfile(src, dst)
                copied_companions.append(dst)

        if _kicad_cli_supports_api_server():
            _round_with_ipc_api(input_pcb, tmp_pcb, args.plugin_dir)
        else:
            _round_with_swig_pcbnew(input_pcb, tmp_pcb, args.plugin_dir)

        drc_report = _run_drc(tmp_pcb, tmp_report)

        findings = []
        for section in (
            "violations",
            "unconnected_items",
            "schematic_parity",
            "footprint_errors",
        ):
            findings.extend(drc_report.get(section, []))

        errors = [e for e in findings if e.get("severity", "error") == "error"]
        warnings = [e for e in findings if e.get("severity") == "warning"]

        if warnings:
            print(f"DRC warnings ({len(warnings)}):")
            for w in warnings:
                print(_format_finding(w))

        if errors:
            print(f"DRC failed with {len(errors)} error(s):", file=sys.stderr)
            for e in errors:
                print(_format_finding(e), file=sys.stderr)
            print(f"Not writing {output_pcb}.", file=sys.stderr)
            return 1

        print(f"DRC passed: 0 errors, {len(warnings)} warning(s).")
        shutil.copymode(input_pcb, tmp_pcb)
        if os.path.dirname(output_pcb) == input_dir:
            os.replace(tmp_pcb, output_pcb)
        else:
            shutil.move(tmp_pcb, output_pcb)
        print(f"Saved {output_pcb}")
        return 0
    finally:
        for path in [tmp_pcb, tmp_report, f"{tmp_base}.kicad_prl", *copied_companions]:
            if os.path.lexists(path):
                os.unlink(path)
        backups_dir = f"{tmp_base}-backups"
        if os.path.isdir(backups_dir):
            shutil.rmtree(backups_dir)


if __name__ == "__main__":
    sys.exit(main())
