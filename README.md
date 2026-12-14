# winlayout

Sets up a whole GNOME desktop for a project in one command. It starts the
apps (opening the files and folders you name), then puts every window on the
right workspace and monitor, at the right position and size.

Each layout is a plain TOML text file in `~/.config/winlayout/`. You can save
one from the windows you have open, then edit it by hand, copy it for a new
project, or write one from scratch.

Wayland doesn't let ordinary programs read or move other apps' windows, so a
small GNOME Shell extension in this folder does that part. `winlayout.py`
talks to it over D-Bus.

## Install (one time)

```sh
mkdir -p ~/.local/share/gnome-shell/extensions
ln -s "$PWD/window-layout@utils.local" ~/.local/share/gnome-shell/extensions/
```

Log out and back in, because Wayland can't reload GNOME Shell in place. Then:

```sh
gnome-extensions enable window-layout@utils.local
```

Needs Python 3.11 or later and PyGObject (`python3-gi`), which Ubuntu
includes.

## Use

```sh
python3 winlayout.py save projx            # this workspace's windows -> ~/.config/winlayout/projx.toml
python3 winlayout.py save all -a           # windows from every workspace
python3 winlayout.py edit projx            # open it in $VISUAL / $EDITOR
python3 winlayout.py restore projx -n      # preview: what would start and move
python3 winlayout.py restore projx         # set up the desktop
python3 winlayout.py layouts               # list saved layouts
python3 winlayout.py list                  # list the windows open now (* = this workspace)
```

`save` records only the windows on the workspace you're on, plus any window
pinned to all workspaces. The file doesn't name a workspace for them, so
`restore` sets them up on whichever workspace is active when you run it. That
way one layout can fill any empty workspace. Use `save --all-workspaces` (or
`-a`) to record every workspace instead. Each window then keeps its own
workspace number.

`save` won't replace a layout that already exists, so you won't lose your
edits by accident. Use `--force` to replace it.

A name with a `/` or ending in `.toml` is used as a file path, so layouts can
also live in a project's own folder: `winlayout.py restore ./desk.toml`.

## Layout files

```toml
[layout]
description = "Project X: code left, docs right"
launch_timeout = 20          # seconds to wait for a started app's window

[vars]
project = "~/projects/x"     # use as ${project} anywhere below

# Windows are listed bottom to top. x and y count from the top-left corner
# of the given monitor.

[[window]]
app = "org.gnome.Ptyxis.desktop"
cwd = "${project}"           # terminal opens in this folder
monitor = 0                  # no workspace line: the active workspace
x = 0
y = 0
width = 1280
height = 1440

[[window]]
app = "org.gnome.TextEditor.desktop"
file = ["${project}/TODO.md", "${project}/notes.md"]
monitor = 0
x = 1280
y = 0
width = 1280
height = 1440

[[window]]
app = "firefox_firefox.desktop"
title = "Project X docs — Mozilla Firefox"
command = "firefox --new-window https://example.com/projx-docs"
workspace = 1                # always workspace 1, wherever you restore from
maximized = true
```

| Field | Meaning |
|---|---|
| `app` | **Required.** The app's desktop file id (as `list` and `save` show it). Used to recognise its windows and to start it. |
| `title` | Exact title of an open window to reuse instead of starting a new one. |
| `match_title` | Like `title`, but `*` and `?` are wildcards, e.g. `"*projects/x*"`. |
| `file` | A file, URL, or list of them, to open when the app starts. |
| `cwd` | Folder to start in. Terminals open a shell there. |
| `command` | A full command line to run instead of the app's usual one. Use it for options the app needs, or to run something in a terminal. |
| `launch` | `"if-missing"` (the default) starts the app only if no matching window is open. `"always"` always starts a new one. `"never"` only moves an open window. |
| `workspace` | Number counting from 0, or `"all"`. Leave it out to use the workspace that's active when you restore. Missing workspaces are created. |
| `monitor`, `x`, `y`, `width`, `height` | Where the window goes. Leave any out to keep what the window has. |
| `maximized`, `fullscreen`, `minimized`, `above` | `true` or `false` (the default). |

Relative paths in `file` count from `cwd` if the window has one, otherwise
from your home folder. A leading `~` works everywhere.

**Variables:** `${name}` in any text is replaced by a value from `[vars]`, by
an environment variable (`${HOME}`), or by one given on the command line.
That lets one layout serve several projects:

```sh
python3 winlayout.py restore coding --set project=~/projects/y
```

### Which open windows get reused

Before starting anything, `restore` looks for an open window of the same app
to reuse. It only looks on the workspace the entry is going to: the active
one, or the one its `workspace` line names. Windows pinned to all workspaces
count as being on every workspace. Windows on other workspaces are left
alone. Among the windows it does look at, it reuses:

1. A window whose title matches `title` or `match_title`.
2. If neither of those matches and the entry has no `file`, `cwd` or
   `command`, any window of that app.

An entry that names a file, folder or command is only matched by its title.
Otherwise a terminal open somewhere else could take its place. Add
`match_title` if you want such an entry to reuse a window.

### Terminals

With `cwd`, these terminals open a new window in that folder: Ptyxis (Ubuntu's
default), GNOME Terminal, GNOME Console, kitty, Alacritty, WezTerm, Konsole,
Ghostty and Tilix. Only Ptyxis and GNOME Terminal have been checked on this
machine. For anything else, use `command`, for example
`command = "xterm -e htop"`.

## Limits

- Started apps are recognised by app id. If an app's windows show a different
  id from the one in `app` (`list` shows what they report), `restore` waits
  `launch_timeout` seconds and reports it. Change `app` to match.
- Apps that hand a file to a window that's already open (for example a
  browser adding a tab) don't produce a new window. Use `command` with the
  app's "new window" option, as in the Firefox example above.
- Windows snapped to half the screen come back at the right size and place,
  but not snapped.
- `save` can't tell which file or folder a window has open. It writes
  commented-out `file` or `cwd` lines for you to fill in.
- While the extension is enabled, any program running as you can use its
  D-Bus interface to move your windows.
- `metadata.json` lists GNOME Shell 50 only. After a GNOME upgrade, add the
  new version there and test again.
