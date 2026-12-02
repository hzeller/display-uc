#!/usr/bin/env python3
"""Headless track rounding and DRC verification for KiCad PCBs.

Loads a .kicad_pcb file, runs the installed mitxela kicad-round-tracks plugin
using the project's .round-tracks-config (if present), refills copper zones and
runs DRC via kicad-cli, and writes the resulting board only if DRC reports zero
errors (warnings are permitted).
"""

import argparse
import glob
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

import pcbnew


PLUGIN_DIR_NAME = "com_github_mitxela_kicad-round-tracks"


class _NullProgress:
    """Drop-in replacement for wx.ProgressDialog used by RoundTracks."""

    def Pulse(self, msg=""):
        pass


def _find_plugin_dir(explicit_dir=None):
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

    major_minor = pcbnew.GetMajorMinorVersion()
    xdg_data_home = os.environ.get(
        "XDG_DATA_HOME", os.path.expanduser("~/.local/share")
    )
    candidates.extend([
        os.path.join(xdg_data_home, "kicad", major_minor, "3rdparty", "plugins", PLUGIN_DIR_NAME),
        os.path.join(xdg_data_home, "kicad", major_minor, "scripting", "plugins", PLUGIN_DIR_NAME),
        os.path.join(
            pcbnew.SETTINGS_MANAGER.GetUserSettingsPath(),
            "scripting",
            "plugins",
            PLUGIN_DIR_NAME,
        ),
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
    """Run RoundTracks on an already-loaded pcbnew.BOARD using its config file."""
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

    plugin_dir = _find_plugin_dir(args.plugin_dir)
    action_mod = _load_round_tracks_module(plugin_dir)

    board = pcbnew.LoadBoard(input_pcb)
    arcs_before = sum(1 for t in board.GetTracks() if t.GetClass() == "PCB_ARC")
    _round_board_tracks(board, action_mod)
    arcs_after = sum(1 for t in board.GetTracks() if t.GetClass() == "PCB_ARC")
    print(f"Rounded tracks: {arcs_after - arcs_before} arcs added ({arcs_after} total).")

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

        board.Save(tmp_pcb)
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
