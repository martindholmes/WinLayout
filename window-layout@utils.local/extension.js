// Window Layout D-Bus: lets winlayout.py read and set window geometry on
// GNOME Shell (Wayland or X11), where ordinary clients cannot do this.
//
// Exported on the session bus under the name org.gnome.Shell at
// /org/gnome/Shell/Extensions/WindowLayout.

import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const OBJECT_PATH = '/org/gnome/Shell/Extensions/WindowLayout';

const IFACE_XML = `
<node>
  <interface name="org.gnome.Shell.Extensions.WindowLayout">
    <method name="List">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="Apply">
      <arg type="s" direction="in" name="json"/>
      <arg type="b" direction="out" name="found"/>
    </method>
  </interface>
</node>`;

// How long to wait after unmaximizing/moving before the second pass.
// Wayland clients must acknowledge the first resize before a maximize
// or a repeated move sticks.
const SETTLE_MS = 250;

// Mutter changed the maximize API around GNOME 49; support both shapes.
function maximizeFlags(win) {
    if (typeof win.get_maximize_flags === 'function')
        return win.get_maximize_flags();
    if (typeof win.get_maximized === 'function')
        return win.get_maximized();
    return 0;
}

function unmaximize(win) {
    try {
        win.unmaximize(Meta.MaximizeFlags.BOTH);
    } catch (e) {
        win.unmaximize();
    }
}

function maximize(win) {
    try {
        win.maximize(Meta.MaximizeFlags.BOTH);
    } catch (e) {
        win.maximize();
    }
}

function windowId(win) {
    return Number(win.get_id());
}

// Normal, taskbar-visible windows, bottom of the stack first.
function managedWindows() {
    return global.get_window_actors()
        .map(actor => actor.get_meta_window())
        .filter(win => win &&
            win.get_window_type() === Meta.WindowType.NORMAL &&
            !win.is_skip_taskbar());
}

function findWindow(id) {
    return managedWindows().find(win => windowId(win) === id) ?? null;
}

function describe(win, stackIndex) {
    const rect = win.get_frame_rect();
    const ws = win.get_workspace();
    const app = Shell.WindowTracker.get_default().get_window_app(win);
    return {
        id: windowId(win),
        app_id: app ? app.get_id() : null,
        wm_class: win.get_wm_class(),
        wm_class_instance: win.get_wm_class_instance(),
        title: win.get_title(),
        pid: win.get_pid(),
        stack: stackIndex,
        workspace: ws ? ws.index() : -1,
        on_all_workspaces: win.is_on_all_workspaces(),
        monitor: win.get_monitor(),
        x: rect.x,
        y: rect.y,
        width: rect.width,
        height: rect.height,
        maximized: maximizeFlags(win) === Meta.MaximizeFlags.BOTH,
        fullscreen: win.is_fullscreen(),
        minimized: win.minimized,
        above: win.is_above(),
    };
}

class WindowLayoutService {
    constructor() {
        this._pending = new Set();
        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE_XML, this);
        this._dbus.export(Gio.DBus.session, OBJECT_PATH);
    }

    destroy() {
        for (const id of this._pending)
            GLib.source_remove(id);
        this._pending.clear();
        this._dbus.unexport();
        this._dbus = null;
    }

    List() {
        const display = global.display;
        const monitors = [];
        for (let i = 0; i < display.get_n_monitors(); i++) {
            const g = display.get_monitor_geometry(i);
            monitors.push({
                index: i, x: g.x, y: g.y, width: g.width, height: g.height,
                scale: display.get_monitor_scale(i),
            });
        }
        const wm = global.workspace_manager;
        return JSON.stringify({
            workspaces: wm.get_n_workspaces(),
            active_workspace: wm.get_active_workspace_index(),
            monitors,
            windows: managedWindows().map((win, i) => describe(win, i)),
        });
    }

    // Takes one saved window entry plus the target window's "id" and an
    // optional "raise". Returns false if no window has that id.
    Apply(json) {
        const s = JSON.parse(json);
        const win = findWindow(s.id);
        if (!win)
            return false;

        // Get the window into a plain, movable state first.
        if (win.is_fullscreen())
            win.unmake_fullscreen();
        if (maximizeFlags(win) !== 0)
            unmaximize(win);
        if (win.minimized)
            win.unminimize();

        if (s.on_all_workspaces) {
            if (!win.is_on_all_workspaces())
                win.stick();
        } else {
            if (win.is_on_all_workspaces())
                win.unstick();
            if (s.workspace >= 0) {
                const wm = global.workspace_manager;
                while (wm.get_n_workspaces() <= s.workspace)
                    wm.append_new_workspace(false, global.get_current_time());
                win.change_workspace_by_index(s.workspace, false);
            }
        }

        win.move_resize_frame(true, s.x, s.y, s.width, s.height);

        const source = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SETTLE_MS, () => {
            this._pending.delete(source);
            const w = findWindow(s.id);
            if (!w)
                return GLib.SOURCE_REMOVE;

            w.move_resize_frame(true, s.x, s.y, s.width, s.height);
            if (s.maximized)
                maximize(w);
            if (s.fullscreen && !w.is_fullscreen())
                w.make_fullscreen();
            if (s.above && !w.is_above())
                w.make_above();
            else if (!s.above && w.is_above())
                w.unmake_above();
            if (s.raise)
                w.raise();
            if (s.minimized)
                w.minimize();
            return GLib.SOURCE_REMOVE;
        });
        this._pending.add(source);
        return true;
    }
}

export default class WindowLayoutExtension extends Extension {
    enable() {
        this._service = new WindowLayoutService();
    }

    disable() {
        this._service?.destroy();
        this._service = null;
    }
}
