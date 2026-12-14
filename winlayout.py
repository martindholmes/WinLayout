#!/usr/bin/env python3
"""Save, edit and restore whole-desktop window layouts on GNOME.

    winlayout.py save NAME [--force]      save the current windows as layout NAME
    winlayout.py restore NAME [options]   start apps and put windows in place
    winlayout.py edit NAME                open layout NAME in $VISUAL / $EDITOR
    winlayout.py layouts                  list saved layouts
    winlayout.py list                     list the windows open now

A NAME is stored as ~/.config/winlayout/NAME.toml. Anything containing a "/"
or ending in ".toml" is used as a file path instead.

Restore options:
    -n, --dry-run          show what would happen, change nothing
    --no-launch            only move windows that are already open
    --set NAME=VALUE       set a ${NAME} variable used in the layout file
    --timeout SECONDS      how long to wait for a started app's window

Needs the "window-layout@utils.local" GNOME Shell extension from this folder
(see README.md). Relative paths in a layout count from cwd if the window
has one, else from your home folder. The layout file format is described in README.md and in the
comments at the top of every saved file.
"""

import argparse
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

BUS_NAME = "org.gnome.Shell"
OBJECT_PATH = "/org/gnome/Shell/Extensions/WindowLayout"
INTERFACE = "org.gnome.Shell.Extensions.WindowLayout"
EXTENSION_UUID = "window-layout@utils.local"

LAYOUT_DIR = Path(os.environ.get("XDG_CONFIG_HOME")
                  or Path.home() / ".config") / "winlayout"

DEFAULT_TIMEOUT = 20.0
POLL_SECONDS = 0.3
LAUNCH_MODES = ("if-missing", "always", "never")

# How to open a new terminal window in a given folder, by executable name.
TERMINALS = {
    "ptyxis": ["ptyxis", "--new-window", "--working-directory={cwd}"],
    "gnome-terminal": ["gnome-terminal", "--window", "--working-directory={cwd}"],
    "kgx": ["kgx", "--working-directory={cwd}"],
    "kitty": ["kitty", "--directory={cwd}"],
    "alacritty": ["alacritty", "--working-directory", "{cwd}"],
    "wezterm": ["wezterm", "start", "--cwd", "{cwd}"],
    "konsole": ["konsole", "--workdir", "{cwd}"],
    "ghostty": ["ghostty", "--working-directory={cwd}"],
    "tilix": ["tilix", "--working-directory={cwd}"],
}
# Desktop ids of the same terminals, for when the .desktop file's Exec line
# doesn't name the executable directly.
TERMINAL_APP_IDS = {
    "org.gnome.ptyxis": "ptyxis",
    "org.gnome.terminal": "gnome-terminal",
    "org.gnome.console": "kgx",
    "kitty": "kitty",
    "alacritty": "alacritty",
    "org.wezfurlong.wezterm": "wezterm",
    "org.kde.konsole": "konsole",
    "com.mitchellh.ghostty": "ghostty",
    "com.gexperts.tilix": "tilix",
}


class WinlayoutError(Exception):
    pass


# --- Talking to the GNOME Shell extension ---------------------------------

def _call(method, args=None, reply="(s)"):
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        result = bus.call_sync(
            BUS_NAME, OBJECT_PATH, INTERFACE, method, args,
            GLib.VariantType.new(reply), Gio.DBusCallFlags.NONE, 5000, None)
    except GLib.Error as err:
        raise WinlayoutError(
            f"could not reach the {EXTENSION_UUID} GNOME Shell extension "
            f"({err.message}).\nIs it installed and enabled? "
            f"Try: gnome-extensions enable {EXTENSION_UUID}") from err
    return result.unpack()[0]


def current_state():
    state = json.loads(_call("List"))
    if "active_workspace" not in state:
        raise WinlayoutError(
            "the running GNOME Shell extension is an older version. Log out "
            "and back in to load the updated one.")
    return state


def on_workspace(win, workspace):
    """True if the window shows on that workspace (or on all of them)."""
    return win["on_all_workspaces"] or win["workspace"] == workspace


def shell_apply(placement):
    return _call("Apply", GLib.Variant("(s)", (json.dumps(placement),)), "(b)")


# --- Layout files ----------------------------------------------------------

WINDOW_FIELDS = {
    "app": str, "title": str, "match_title": str, "file": (str, list),
    "cwd": str, "command": str, "launch": str, "workspace": (int, str),
    "monitor": int, "x": int, "y": int, "width": int, "height": int,
    "maximized": bool, "fullscreen": bool, "minimized": bool, "above": bool,
}
VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def layout_path(name):
    if "/" in name or name.endswith(".toml"):
        return Path(name).expanduser()
    return LAYOUT_DIR / f"{name}.toml"


def expand_vars(text, variables, where):
    def sub(m):
        name = m.group(1)
        if name in variables:
            return variables[name]
        if name in os.environ:
            return os.environ[name]
        raise WinlayoutError(f"{where}: unknown variable ${{{name}}} "
                             f"(define it in [vars] or use --set {name}=...)")
    return VAR_RE.sub(sub, text)


def is_url(text):
    return "://" in text


def expand_path(text):
    return text if is_url(text) else os.path.expanduser(text)


@dataclass
class Entry:
    index: int
    app: str
    title: str | None = None
    match_title: str | None = None
    files: list = field(default_factory=list)
    cwd: str | None = None
    command: str | None = None
    launch: str = "if-missing"
    workspace: int | None = None       # None: the active workspace
    all_workspaces: bool | None = None  # None: as the window is now
    monitor: int | None = None
    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    maximized: bool = False
    fullscreen: bool = False
    minimized: bool = False
    above: bool = False

    @property
    def where(self):
        return f"window {self.index} ({self.app})"

    @property
    def specific(self):
        """True if this entry says exactly what to open."""
        return bool(self.files or self.cwd or self.command)


def _check_type(where, key, value, expected):
    types = expected if isinstance(expected, tuple) else (expected,)
    # bool is a subclass of int in Python; don't accept true for a number.
    if isinstance(value, bool) and bool not in types:
        ok = False
    else:
        ok = isinstance(value, types)
    if not ok:
        names = " or ".join({str: "text", int: "a whole number",
                             bool: "true/false", list: "a list"}[t]
                            for t in types)
        raise WinlayoutError(f"{where}: {key} must be {names}, "
                             f"not {value!r}")


def parse_entry(index, raw, variables):
    where = f"window {index}"
    if not isinstance(raw, dict):
        raise WinlayoutError(f"{where}: expected a [[window]] table")
    for key, value in raw.items():
        if key not in WINDOW_FIELDS:
            raise WinlayoutError(f"{where}: unknown field {key!r}")
        _check_type(where, key, value, WINDOW_FIELDS[key])
    if "app" not in raw:
        raise WinlayoutError(f"{where}: app is required")

    def text(key):
        value = raw.get(key)
        return None if value is None else expand_vars(value, variables, where)

    e = Entry(index=index, app=text("app"))
    e.title = text("title")
    e.match_title = text("match_title")
    e.command = text("command")
    if "cwd" in raw:
        # Relative folders count from the home folder, like relative files.
        e.cwd = os.path.join(Path.home(), os.path.expanduser(text("cwd")))

    files = raw.get("file", [])
    if isinstance(files, str):
        files = [files]
    for f in files:
        _check_type(where, "file", f, str)
        f = expand_path(expand_vars(f, variables, where))
        if not is_url(f) and not os.path.isabs(f):
            f = os.path.join(e.cwd or str(Path.home()), f)
        e.files.append(f)

    e.launch = raw.get("launch", "if-missing")
    if e.launch not in LAUNCH_MODES:
        raise WinlayoutError(f"{where}: launch must be one of "
                             f"{', '.join(LAUNCH_MODES)}")

    ws = raw.get("workspace")
    if ws == "all":
        e.all_workspaces = True
    elif isinstance(ws, int) and ws >= 0:
        e.workspace, e.all_workspaces = ws, False
    elif ws is not None:
        raise WinlayoutError(f"{where}: workspace must be a number from 0, "
                             f"or \"all\"")

    for key in ("monitor", "x", "y", "width", "height"):
        setattr(e, key, raw.get(key))
    for key in ("width", "height"):
        if getattr(e, key) is not None and getattr(e, key) <= 0:
            raise WinlayoutError(f"{where}: {key} must be more than 0")
    for key in ("maximized", "fullscreen", "minimized", "above"):
        setattr(e, key, raw.get(key, False))
    return e


@dataclass
class Layout:
    path: Path
    description: str
    timeout: float
    entries: list


def load_layout(path, overrides):
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise WinlayoutError(f"no layout file at {path}") from None
    except tomllib.TOMLDecodeError as err:
        raise WinlayoutError(f"{path}: {err}") from None

    for key in raw:
        if key not in ("layout", "vars", "window"):
            raise WinlayoutError(f"{path}: unknown section {key!r}")
    meta = raw.get("layout", {})
    raw_vars = raw.get("vars", {})
    windows = raw.get("window", [])
    if not isinstance(meta, dict) or not isinstance(raw_vars, dict):
        raise WinlayoutError(f"{path}: [layout] and [vars] must be tables")
    if not isinstance(windows, list):
        raise WinlayoutError(f"{path}: windows must be [[window]] tables")

    # Command-line values win; each var may use the ones before it.
    merged = {k: str(v) for k, v in raw_vars.items()}
    merged.update(overrides)
    variables = {}
    for name, value in merged.items():
        variables[name] = expand_vars(value, variables, f"[vars] {name}")

    timeout = meta.get("launch_timeout", DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise WinlayoutError(f"{path}: launch_timeout must be a number")

    try:
        entries = [parse_entry(i + 1, w, variables)
                   for i, w in enumerate(windows)]
    except WinlayoutError as err:
        raise WinlayoutError(f"{path}: {err}") from None
    return Layout(path, str(meta.get("description", "")), float(timeout),
                  entries)


def toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        # A JSON string is also a valid TOML basic string.
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(value)


LAYOUT_HEADER = """\
# winlayout layout "{name}", saved {when}{scope}.
# Restore it with:  winlayout.py restore {name}
#
# Windows without a workspace line go on the workspace that is active when
# you restore. Only windows already on that workspace are reused; anything
# missing is started there.
#
# Windows are listed bottom to top: later windows are placed on top.
# x and y are pixels from the top-left corner of the window's monitor.
# Monitors when saved: {monitors}
#
# Fields for each [[window]] (only app is required; leave out a position
# or size field to keep whatever the window has):
#   app          desktop file id (or WM class) used to find and start the app
#   title        exact title of an open window to reuse instead of starting one
#   match_title  like title, but * and ? are wildcards: "*projects/demo*"
#   file         file, URL or list of them to open when starting the app
#   cwd          folder to start in; terminals open a shell there
#   command      full command line to run instead of the app's own
#   launch       "if-missing" (default), "always" or "never"
#   workspace    number counting from 0, or "all"; leave out for the active one
#   monitor, x, y, width, height
#   maximized, fullscreen, minimized, above     true or false
#
# Write ${{name}} in any text to insert a value from [vars], an environment
# variable, or one given with --set name=value when restoring.

[layout]
description = ""
launch_timeout = {timeout:g}   # seconds to wait for a started app's window

[vars]
# project = "~/projects/example"
"""


def saved_app(win):
    app_id = win.get("app_id") or ""
    if app_id and not app_id.startswith("window:"):
        return app_id
    return win.get("wm_class") or ""


def windows_to_save(state, all_workspaces):
    if all_workspaces:
        return list(state["windows"])
    active = state["active_workspace"]
    return [w for w in state["windows"] if on_workspace(w, active)]


def format_layout(name, state, all_workspaces=False):
    """The layout file text and the number of windows left out of it."""
    monitors = state["monitors"]
    mon_text = "; ".join(
        f"{m['index']} = {m['width']}x{m['height']} at {m['x']},{m['y']}"
        for m in monitors) or "none"
    scope = "" if all_workspaces else \
        f" from workspace {state['active_workspace']}"
    lines = [LAYOUT_HEADER.format(
        name=name, when=time.strftime("%Y-%m-%d %H:%M"), scope=scope,
        monitors=mon_text, timeout=DEFAULT_TIMEOUT)]
    skipped = 0
    windows = windows_to_save(state, all_workspaces)
    for win in sorted(windows, key=lambda w: w["stack"]):
        app = saved_app(win)
        if not app:
            skipped += 1
            continue
        mi = win["monitor"] if 0 <= win["monitor"] < len(monitors) else 0
        mon = monitors[mi] if monitors else {"x": 0, "y": 0}
        lines.append("[[window]]")
        lines.append(f"app = {toml_value(app)}")
        lines.append(f"title = {toml_value(win.get('title') or '')}")
        if is_terminal(app):
            lines.append('# cwd = "~"')
        else:
            lines.append('# file = ""')
        if win["on_all_workspaces"]:
            lines.append('workspace = "all"')
        elif all_workspaces:
            lines.append(f"workspace = {max(win['workspace'], 0)}")
        lines.append(f"monitor = {mi}")
        lines.append(f"x = {win['x'] - mon['x']}")
        lines.append(f"y = {win['y'] - mon['y']}")
        lines.append(f"width = {win['width']}")
        lines.append(f"height = {win['height']}")
        for key in ("maximized", "fullscreen", "minimized", "above"):
            if win.get(key):
                lines.append(f"{key} = true")
        lines.append("")
    return "\n".join(lines), skipped


# --- Starting applications -------------------------------------------------

def desktop_info(app):
    for app_id in (app, f"{app}.desktop"):
        try:
            info = Gio.DesktopAppInfo.new(app_id)
        except TypeError:
            info = None
        if info:
            return info
    return None


def terminal_key(app, info=None):
    info = info if info is not None else desktop_info(app)
    if info:
        exe = os.path.basename(info.get_executable() or "")
        if exe in TERMINALS:
            return exe
    return TERMINAL_APP_IDS.get(app.lower().removesuffix(".desktop"))


def is_terminal(app):
    info = desktop_info(app)
    if terminal_key(app, info):
        return True
    categories = (info.get_categories() or "") if info else ""
    return "TerminalEmulator" in categories.split(";")


def exec_argv(info, files):
    """The .desktop Exec line as an argv, with %f/%u codes filled in."""
    argv = []
    for token in shlex.split(info.get_commandline() or ""):
        if token in ("%f", "%u"):
            argv.extend(files[:1])
        elif token in ("%F", "%U"):
            argv.extend(files)
        elif re.fullmatch(r"%[a-zA-Z]", token):
            continue  # %i, %c, %k and old codes: not needed
        else:
            argv.append(token.replace("%%", "%"))
    return argv


@dataclass
class LaunchPlan:
    argv: list | None = None        # run this with cwd ...
    cwd: str | None = None
    info: object = None             # ... or launch this desktop app
    files: list = field(default_factory=list)

    def describe(self):
        if self.argv is not None:
            text = shlex.join(self.argv)
            return f"{text}  (in {self.cwd})" if self.cwd else text
        names = " ".join(shlex.quote(f) for f in self.files)
        return f"{self.info.get_id()} {names}".rstrip()


def plan_launch(e):
    if e.cwd and not os.path.isdir(e.cwd):
        raise WinlayoutError(f"{e.where}: folder {e.cwd} does not exist")
    for f in e.files:
        if not is_url(f) and not os.path.exists(f):
            print(f"warning: {e.where}: {f} does not exist; the app may "
                  f"create it or show an error", file=sys.stderr)

    if e.command:
        argv = [os.path.expanduser(t) for t in shlex.split(e.command)]
        return LaunchPlan(argv=argv + e.files, cwd=e.cwd)

    info = desktop_info(e.app)
    if e.cwd:
        term = terminal_key(e.app, info)
        if term:
            if e.files:
                print(f"warning: {e.where}: file is ignored for terminals",
                      file=sys.stderr)
            argv = [a.format(cwd=e.cwd) for a in TERMINALS[term]]
            return LaunchPlan(argv=argv, cwd=e.cwd)
    if info is None:
        raise WinlayoutError(
            f"{e.where}: no installed app with desktop id {e.app!r}; "
            f"fix app or give a command")
    if e.cwd:
        return LaunchPlan(argv=exec_argv(info, e.files), cwd=e.cwd)
    return LaunchPlan(info=info, files=e.files)


def run_launch(plan, where):
    if plan.argv is not None:
        try:
            subprocess.Popen(plan.argv, cwd=plan.cwd,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as err:
            raise WinlayoutError(f"{where}: could not run "
                                 f"{plan.argv[0]}: {err}") from None
        return
    gfiles = [Gio.File.new_for_commandline_arg(f) for f in plan.files]
    try:
        plan.info.launch(gfiles, None)
    except GLib.Error as err:
        raise WinlayoutError(f"{where}: could not start "
                             f"{plan.info.get_id()}: {err.message}") from None


# --- Matching and placing windows ------------------------------------------

def _norm(name):
    return (name or "").lower().removesuffix(".desktop")


def app_matches(app, win):
    names = {_norm(win.get("app_id")), _norm(win.get("wm_class")),
             _norm(win.get("wm_class_instance"))}
    names.discard("")
    return _norm(app) in names


def title_matches(e, win):
    title = win.get("title") or ""
    if e.match_title is not None:
        return fnmatch.fnmatchcase(title, e.match_title)
    return e.title is not None and title == e.title


def match_open_windows(entries, windows, active):
    """Pair entries with windows that are already open: {index: window}.

    An entry only reuses a window that is already on the workspace it
    targets (the active one, unless it names a workspace). Windows shown
    on all workspaces count as being on every workspace.
    """
    free = list(windows)
    pairs = {}

    def take(e, pred):
        target = e.workspace if e.workspace is not None else active
        for win in free:
            if (app_matches(e.app, win) and on_workspace(win, target)
                    and pred(win)):
                pairs[e.index] = win
                free.remove(win)
                return

    candidates = [e for e in entries if e.launch != "always"]
    for e in candidates:
        take(e, lambda w, e=e: title_matches(e, w))
    # Entries that don't name what to open may take any window of the app.
    for e in candidates:
        loose = e.match_title is None and (not e.specific
                                           or e.launch == "never")
        if e.index not in pairs and loose:
            take(e, lambda w: True)
    return pairs


def placement(e, win, monitors, active):
    mi = e.monitor if e.monitor is not None else win["monitor"]
    if not 0 <= mi < len(monitors):
        print(f"warning: {e.where}: no monitor {mi}; using monitor 0",
              file=sys.stderr)
        mi = 0
    mon = monitors[mi]
    cur = monitors[win["monitor"]] if 0 <= win["monitor"] < len(monitors) \
        else mon

    def pick(value, current):
        return value if value is not None else current

    return {
        "id": win["id"],
        "x": mon["x"] + pick(e.x, win["x"] - cur["x"]),
        "y": mon["y"] + pick(e.y, win["y"] - cur["y"]),
        "width": pick(e.width, win["width"]),
        "height": pick(e.height, win["height"]),
        "workspace": pick(e.workspace, active),
        "on_all_workspaces": bool(e.all_workspaces),
        "maximized": e.maximized,
        "fullscreen": e.fullscreen,
        "minimized": e.minimized,
        "above": e.above,
        "raise": True,
    }


def where_text(e):
    ws = "all workspaces" if e.all_workspaces else (
        f"workspace {e.workspace}" if e.workspace is not None
        else "this workspace")
    parts = [ws]
    if e.monitor is not None:
        parts.append(f"monitor {e.monitor}")
    if None not in (e.width, e.height):
        parts.append(f"{e.width}x{e.height}")
    if None not in (e.x, e.y):
        parts.append(f"at {e.x},{e.y}")
    parts += [k for k in ("maximized", "fullscreen", "minimized", "above")
              if getattr(e, k)]
    return ", ".join(parts) or "as it is"


def launch_and_wait(to_launch, known_ids, timeout):
    """Start apps and pair each with its new window: {index: window}.

    Entries for different apps start together. Entries for the same app
    start one after another, so each new window goes to the right entry.
    """
    queue = list(to_launch)
    pending = []  # (entry, deadline)
    pairs = {}
    known = set(known_ids)
    while queue or pending:
        for e, plan in list(queue):
            if any(_norm(p.app) == _norm(e.app) for p, _ in pending):
                continue
            queue.remove((e, plan))
            print(f"start  [{e.index}] {plan.describe()}")
            try:
                run_launch(plan, e.where)
            except WinlayoutError as err:
                print(f"error: {err}", file=sys.stderr)
                continue
            pending.append((e, time.monotonic() + timeout))

        time.sleep(POLL_SECONDS)
        for win in current_state()["windows"]:
            if win["id"] in known:
                continue
            for item in pending:
                if app_matches(item[0].app, win):
                    pairs[item[0].index] = win
                    pending.remove(item)
                    known.add(win["id"])
                    break
            # A new window no entry asked for (a dialog, another app's
            # window) stays unknown and may still match a later launch.

        now = time.monotonic()
        for item in list(pending):
            if now > item[1]:
                e = item[0]
                print(f"error: {e.where}: no new window within "
                      f"{timeout:g}s (the app may have reused a window that "
                      f"is already open, or its app id differs)",
                      file=sys.stderr)
                pending.remove(item)
    return pairs


# --- Commands --------------------------------------------------------------

def cmd_save(args):
    path = layout_path(args.name)
    if path.exists() and not args.force:
        raise WinlayoutError(f"{path} already exists; use --force to replace "
                             f"it (and lose any edits made to it)")
    state = current_state()
    name = path.stem
    text, skipped = format_layout(name, state, args.all_workspaces)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    saved = len(windows_to_save(state, args.all_workspaces)) - skipped
    where = "all workspaces" if args.all_workspaces else \
        f"workspace {state['active_workspace']}"
    print(f"Saved {saved} windows from {where} to {path}")
    if skipped:
        print(f"Skipped {skipped} windows that have no app id or WM class.",
              file=sys.stderr)
    return 0


def cmd_restore(args):
    overrides = {}
    for item in args.set:
        name, sep, value = item.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise WinlayoutError(f"--set needs NAME=VALUE, not {item!r}")
        overrides[name] = value

    layout = load_layout(layout_path(args.name), overrides)
    timeout = args.timeout if args.timeout is not None else layout.timeout
    state = current_state()
    entries = layout.entries
    # Fixed now, so switching workspace mid-restore doesn't split the layout.
    active = state["active_workspace"]
    pairs = match_open_windows(entries, state["windows"], active)

    to_launch, missing = [], []
    for e in entries:
        if e.index in pairs:
            continue
        if e.launch == "never" or args.no_launch:
            missing.append(e)
        else:
            to_launch.append((e, plan_launch(e)))

    for e in entries:
        if e.index in pairs:
            print(f"move   [{e.index}] {e.app}: \"{pairs[e.index]['title']}\""
                  f" -> {where_text(e)}")
    if args.dry_run:
        for e, plan in to_launch:
            print(f"start  [{e.index}] {plan.describe()} -> {where_text(e)}")
        for e in missing:
            print(f"skip   [{e.index}] {e.app}: not open")
        return 0

    if to_launch:
        known = {w["id"] for w in state["windows"]}
        pairs.update(launch_and_wait(to_launch, known, timeout))
        time.sleep(0.5)  # let new windows finish sizing themselves

    monitors = current_state()["monitors"]
    placed = 0
    for e in entries:  # file order is stacking order, bottom first
        win = pairs.get(e.index)
        if win and shell_apply(placement(e, win, monitors, active)):
            placed += 1
        elif win:
            print(f"error: {e.where}: window closed before it could be "
                  f"moved", file=sys.stderr)
    for e in missing:
        print(f"skip   [{e.index}] {e.app}: not open", file=sys.stderr)
    print(f"Placed {placed} of {len(entries)} windows.")
    return 0 if placed == len(entries) else 1


def cmd_edit(args):
    path = layout_path(args.name)
    if not path.exists():
        raise WinlayoutError(f"no layout file at {path}; create one with "
                             f"save first")
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
    return subprocess.call(shlex.split(editor) + [str(path)])


def cmd_layouts(_args):
    files = sorted(LAYOUT_DIR.glob("*.toml"))
    if not files:
        print(f"No layouts in {LAYOUT_DIR} yet.")
        return 0
    for f in files:
        try:
            desc = tomllib.loads(f.read_text(encoding="utf-8")) \
                .get("layout", {}).get("description", "")
        except (OSError, tomllib.TOMLDecodeError, AttributeError):
            desc = "(can't read this file)"
        print(f"{f.stem:<24} {desc}")
    return 0


def cmd_list(_args):
    state = current_state()
    monitors = state["monitors"]
    for win in sorted(state["windows"], key=lambda w: w["stack"]):
        mi = win["monitor"]
        mon = monitors[mi] if 0 <= mi < len(monitors) else {"x": 0, "y": 0}
        ws = "all" if win["on_all_workspaces"] else str(win["workspace"])
        if on_workspace(win, state["active_workspace"]):
            ws += "*"
        title = win.get("title") or ""
        if len(title) > 50:
            title = title[:47] + "..."
        print(f"{saved_app(win):<32.32} ws {ws:>4}  mon {mi}  "
              f"{win['width']:>5}x{win['height']:<5} at "
              f"{win['x'] - mon['x']:>5},{win['y'] - mon['y']:<5} {title}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Save and restore GNOME desktop window layouts.",
        epilog=f"Layout NAMEs are stored as {LAYOUT_DIR}/NAME.toml.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("save", help="save the open windows as layout NAME")
    p.add_argument("name")
    p.add_argument("-f", "--force", action="store_true",
                   help="replace the layout if it exists")
    p.add_argument("-a", "--all-workspaces", action="store_true",
                   help="save windows from every workspace, not just the "
                        "active one")
    p.set_defaults(func=cmd_save)

    p = sub.add_parser("restore", help="start apps and place windows")
    p.add_argument("name")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="show what would happen without changing anything")
    p.add_argument("--no-launch", action="store_true",
                   help="only move windows that are already open")
    p.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                   help="set a ${NAME} variable (may be repeated)")
    p.add_argument("--timeout", type=float, metavar="SECONDS",
                   help="how long to wait for each started app's window")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("edit", help="open layout NAME in your editor")
    p.add_argument("name")
    p.set_defaults(func=cmd_edit)

    p = sub.add_parser("layouts", help="list saved layouts")
    p.set_defaults(func=cmd_layouts)

    p = sub.add_parser("list", help="list the windows open now (* marks "
                                    "those on the active workspace)")
    p.set_defaults(func=cmd_list)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except WinlayoutError as err:
        print(f"winlayout: {err}", file=sys.stderr)
        return 2
    except OSError as err:
        print(f"winlayout: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
