"""Screenshots of the real KiCad window, as the user sees it.

Backends, tried in order for the session type:
- KDE Plasma (Wayland or X11): a KWin script finds the window and reports it over
  DBus; spectacle grabs the desktop, which is cropped to the window. If another
  window covers KiCad, KiCad is raised for the grab and the previous window is
  given focus back afterwards.
- Hyprland / sway: window geometry from hyprctl / swaymsg, grabbed by grim.
- GNOME: the desktop portal, whole desktop only (GNOME does not tell clients
  where windows are).
- X11, Xvfb and XWayland: xwininfo finds the window, ImageMagick's import grabs it.

Only KiCad's window is returned unless the whole desktop is asked for.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from . import render

# Window titles of KiCad's frames, per screenshot target.
TITLES = {
    "pcb": r"PCB Editor",
    "schematic": r"Schematic Editor",
    "symbol": r"Symbol Editor",
    "footprint": r"Footprint Editor",
    "3d": r"3D Viewer",
}
ANY_KICAD = (r"PCB Editor|Schematic Editor|Symbol Editor|Footprint Editor|3D Viewer|"
             r"Gerber Viewer|PCB Calculator|Drawing Sheet Editor|KiCad")


class Unavailable(Exception):
    """No backend could take the screenshot; the message says why."""


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise Unavailable("capture did not produce a PNG")
    return struct.unpack(">II", png[16:24])


def crop(png: bytes, rect: tuple[float, float, float, float] | None, width: int,
         rsvg: str) -> bytes:
    """Crop to rect (pixels) and scale down to at most width, via rsvg-convert."""
    big_w, big_h = png_size(png)
    x, y, w, h = rect or (0, 0, big_w, big_h)
    x, y = max(0, x), max(0, y)
    w, h = min(w, big_w - x), min(h, big_h - y)
    if w <= 0 or h <= 0:
        raise Unavailable("the window is outside the captured screen")
    out_w = min(width, round(w))
    out_h = max(1, round(h * out_w / w))
    data = base64.b64encode(png).decode()
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
           f'width="{out_w}" height="{out_h}" viewBox="{x} {y} {w} {h}" '
           f'preserveAspectRatio="none"><image width="{big_w}" height="{big_h}" '
           f'xlink:href="data:image/png;base64,{data}"/></svg>')
    return render.rasterise(svg, rsvg)


def _run(cmd: list[str], timeout: float = 20) -> bytes:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unavailable(f"{cmd[0]}: {e}") from e
    if proc.returncode != 0:
        msg = proc.stderr.decode(errors="replace").strip()[-300:]
        raise Unavailable(f"{cmd[0]} failed: {msg or proc.returncode}")
    return proc.stdout


def _session() -> tuple[bool, str]:
    wayland = bool(os.environ.get("WAYLAND_DISPLAY")) or \
        os.environ.get("XDG_SESSION_TYPE") == "wayland"
    return wayland, os.environ.get("XDG_CURRENT_DESKTOP", "").upper()


def backends() -> list[str]:
    """Backends worth trying here, in order."""
    wayland, desktop = _session()
    out = []
    if "KDE" in desktop:
        out.append("kde")
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        out.append("hyprland")
    if os.environ.get("SWAYSOCK"):
        out.append("sway")
    if "GNOME" in desktop and wayland:
        out.append("gnome")
    if os.environ.get("DISPLAY"):
        out.append("xwayland" if wayland else "x11")
    return out


def status() -> dict:
    """What kicad_status reports about window screenshots."""
    tools = {t: bool(shutil.which(t)) for t in
             ("spectacle", "grim", "hyprctl", "swaymsg", "xwininfo", "import")}
    try:
        import jeepney  # noqa: F401
        tools["jeepney (python)"] = True
    except ImportError:
        tools["jeepney (python)"] = False
    return {"backends": backends(), "tools": tools}


def screen_locked() -> bool:
    """True if the session's screen locker is up (a grab would show the lock screen)."""
    try:
        from jeepney import DBusAddress, new_method_call
        from jeepney.io.blocking import open_dbus_connection
    except ImportError:
        return False
    for bus_name, path in (("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver"),
                           ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver")):
        try:
            with open_dbus_connection(bus="SESSION") as conn:
                msg = conn.send_and_get_reply(new_method_call(
                    DBusAddress(path, bus_name=bus_name, interface=bus_name), "GetActive"),
                    timeout=2)
            if msg.body and msg.body[0] is True:
                return True
        except Exception:  # noqa: BLE001 - no bus or no screensaver service
            continue
    return False


def capture(target: str | None, full_screen: bool, width: int, rsvg: str) -> tuple[bytes, dict]:
    """Grab the KiCad window for target (or any KiCad window), or the whole desktop."""
    if screen_locked():
        raise Unavailable("the screen is locked")
    patterns = [TITLES[target], ANY_KICAD] if target in TITLES else [ANY_KICAD]
    reasons = []
    for name in backends():
        try:
            png, rect, meta = _BACKENDS[name](patterns, full_screen)
            out = crop(png, rect, width, rsvg)
            w, h = png_size(out)
            return out, {"backend": name, "width_px": w, "height_px": h, **meta}
        except Unavailable as e:
            reasons.append(f"{name}: {e}")
    raise Unavailable("; ".join(reasons) or "no screenshot backend for this session "
                      "(no DISPLAY, and not KDE, GNOME, Hyprland or sway)")


# --- X11 / Xvfb / XWayland ---------------------------------------------------------

_XWIN = re.compile(r'^\s*(0x[0-9a-f]+) "(.*)": \(.*?\)\s+(\d+)x(\d+)[+-]-?\d+[+-]-?\d+\s+'
                   r'([+-]-?\d+)([+-]-?\d+)\s*$')


def x11_windows() -> list[dict]:
    if not (shutil.which("xwininfo") and shutil.which("import")):
        raise Unavailable("needs xwininfo and ImageMagick's import")
    tree = _run(["xwininfo", "-root", "-tree"]).decode(errors="replace")
    out = []
    for line in tree.splitlines():
        m = _XWIN.match(line)
        if m:
            wid, title, w, h, x, y = m.groups()
            out.append({"id": wid, "title": title, "x": int(x), "y": int(y),
                        "w": int(w), "h": int(h)})
    return out


def _viewable(wid: str) -> bool:
    try:
        return "IsViewable" in _run(["xwininfo", "-id", wid], 5).decode(errors="replace")
    except Unavailable:
        return False


def _x11_find(patterns: list[str]) -> dict:
    wins = x11_windows()
    for pat in patterns:
        found = [w for w in wins if re.search(pat, w["title"]) and w["w"] > 50 and w["h"] > 50
                 and _viewable(w["id"])]
        if found:
            return max(found, key=lambda w: w["w"] * w["h"])
    raise Unavailable("no KiCad window on this display")


def _x11(patterns, full_screen, rootless=False):
    if full_screen and not rootless:
        return _run(["import", "-window", "root", "png:-"]), None, {"full_screen": True}
    win = _x11_find(patterns)
    meta = {"window": win["title"]}
    if rootless:
        # XWayland has no usable root window: grab the window itself (dialogs excluded).
        return _run(["import", "-window", win["id"], "png:-"]), None, meta
    # The root grab keeps dialogs and menus over KiCad, as the user sees them.
    png = _run(["import", "-window", "root", "png:-"])
    return png, (win["x"], win["y"], win["w"], win["h"]), meta


def _xwayland(patterns, full_screen):
    if full_screen:
        raise Unavailable("XWayland cannot grab the whole desktop")
    return _x11(patterns, False, rootless=True)


# --- KDE Plasma ------------------------------------------------------------------

_KWIN_FIND = r"""
var pats = %(pats)s;
function list() { return workspace.windowList ? workspace.windowList() : workspace.clientList(); }
function active() { return workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient; }
function geo(w) { var g = w.frameGeometry || w.geometry; return {x: g.x, y: g.y, w: g.width, h: g.height}; }
function shown(w) {
  if (w.minimized) return false;
  if (w.onAllDesktops) return true;
  if (w.desktops) return w.desktops.indexOf(workspace.currentDesktop) >= 0;
  return w.desktop === workspace.currentDesktop;
}
function overlap(a, b) { return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h; }
var order = workspace.stackingOrder || list();
var target = null;
for (var p = 0; p < pats.length && !target; p++) {
  var re = new RegExp(pats[p]);
  for (var i = order.length - 1; i >= 0; i--) {
    var w = order[i];
    if ((w.normalWindow || w.dialog) && re.test(w.caption || "")) { target = w; break; }
  }
}
var res = {found: false};
if (target) {
  var g = geo(target), covered = false, above = false;
  for (var j = 0; j < order.length; j++) {
    var o = order[j];
    if (o === target) { above = true; continue; }
    if (!above || !shown(o) || o.pid === target.pid || o.desktopWindow) continue;
    if (!(o.normalWindow || o.dialog || o.utility || o.dock)) continue;
    if (overlap(g, geo(o))) { covered = true; break; }
  }
  var act = active(), vs = workspace.virtualScreenGeometry;
  res = {found: true, caption: target.caption, id: String(target.internalId), geo: g,
         visible: shown(target), covered: covered, minimized: target.minimized,
         previous: act ? String(act.internalId) : "", screen: {x: vs.x, y: vs.y, w: vs.width, h: vs.height}};
}
__reply(JSON.stringify(res));
"""

_KWIN_ACTIVATE = r"""
var want = %(id)s, minimize = %(minimize)s;
var ws = workspace.windowList ? workspace.windowList() : workspace.clientList();
var ok = false;
for (var i = 0; i < ws.length; i++) {
  var w = ws[i];
  if (String(w.internalId) !== want) continue;
  if (minimize) { w.minimized = true; }
  else if (workspace.activeWindow !== undefined) { workspace.activeWindow = w; }
  else { workspace.activeClient = w; }
  ok = true;
}
__reply(JSON.stringify(ok));
"""


def kwin_script(body: str, timeout: float = 4) -> str:
    """Run a KWin script; it answers by calling __reply(text) once."""
    try:
        from jeepney import DBusAddress, MatchRule, new_method_call
        from jeepney.bus_messages import message_bus
        from jeepney.io.blocking import open_dbus_connection
    except ImportError as e:
        raise Unavailable("needs the jeepney Python package to talk to KWin") from e
    tag = uuid.uuid4().hex[:12]
    name = f"org.kicad_mcp.shot{tag}"
    plugin = f"kicad-mcp-{tag}"
    reply = f'function __reply(s) {{ callDBus("{name}", "/", "org.kicad_mcp", "reply", s); }}\n'
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(reply + body)
    scripting = DBusAddress("/Scripting", bus_name="org.kde.KWin",
                            interface="org.kde.kwin.Scripting")
    try:
        with open_dbus_connection(bus="SESSION") as conn:
            conn.send_and_get_reply(message_bus.RequestName(name), timeout=timeout)
            rule = MatchRule(type="method_call", interface="org.kicad_mcp")
            with conn.filter(rule) as queue:
                sid = conn.send_and_get_reply(
                    new_method_call(scripting, "loadScript", "ss", (f.name, plugin)),
                    timeout=timeout).body
                if not sid or sid[0] < 0:
                    raise Unavailable("KWin refused the script")
                script = DBusAddress(f"/Scripting/Script{sid[0]}", bus_name="org.kde.KWin",
                                     interface="org.kde.kwin.Script")
                try:
                    conn.send_and_get_reply(new_method_call(script, "run"), timeout=timeout)
                    msg = conn.recv_until_filtered(queue, timeout=timeout)
                finally:
                    conn.send_and_get_reply(
                        new_method_call(scripting, "unloadScript", "s", (plugin,)),
                        timeout=timeout)
            return msg.body[0]
    except Unavailable:
        raise
    except Exception as e:  # noqa: BLE001 - no session bus, no KWin, timeout
        raise Unavailable(f"KWin script failed: {type(e).__name__}: {e}") from e
    finally:
        Path(f.name).unlink(missing_ok=True)


def _spectacle() -> bytes:
    if not shutil.which("spectacle"):
        raise Unavailable("spectacle not installed")
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-win-") as tmp:
        out = Path(tmp) / "shot.png"
        _run(["spectacle", "--background", "--nonotify", "--fullscreen", "--output", str(out)])
        if not out.is_file():
            raise Unavailable("spectacle saved nothing")
        return out.read_bytes()


def _kde(patterns, full_screen):
    if full_screen:
        return _spectacle(), None, {"full_screen": True}
    info = json.loads(kwin_script(_KWIN_FIND % {"pats": json.dumps(patterns)}))
    if not info.get("found"):
        raise Unavailable("KWin sees no KiCad window")
    raised = info["covered"] or not info["visible"]
    if raised:
        kwin_script(_KWIN_ACTIVATE % {"id": json.dumps(info["id"]), "minimize": "false"})
        time.sleep(0.6)  # let the compositor repaint
    try:
        png = _spectacle()
    finally:
        if raised:
            if info["minimized"]:
                kwin_script(_KWIN_ACTIVATE % {"id": json.dumps(info["id"]), "minimize": "true"})
            if info["previous"] and info["previous"] != info["id"]:
                kwin_script(_KWIN_ACTIVATE % {"id": json.dumps(info["previous"]),
                                              "minimize": "false"})
    img_w, _ = png_size(png)
    s, g, scr = img_w / info["screen"]["w"], info["geo"], info["screen"]
    rect = ((g["x"] - scr["x"]) * s, (g["y"] - scr["y"]) * s, g["w"] * s, g["h"] * s)
    meta = {"window": info["caption"]}
    if raised:
        meta["raised"] = "KiCad was covered or hidden, so it was raised for the grab"
    return png, rect, meta


# --- Hyprland / sway -------------------------------------------------------------

def _grim(geometry: str | None) -> bytes:
    if not shutil.which("grim"):
        raise Unavailable("grim not installed")
    return _run(["grim", *(["-g", geometry] if geometry else []), "-"])


def _hyprland(patterns, full_screen):
    if full_screen:
        return _grim(None), None, {"full_screen": True}
    if not shutil.which("hyprctl"):
        raise Unavailable("hyprctl not found")
    clients = json.loads(_run(["hyprctl", "clients", "-j"]))
    shown = {m["activeWorkspace"]["id"] for m in json.loads(_run(["hyprctl", "monitors", "-j"]))}
    for pat in patterns:
        for c in clients:
            if re.search(pat, c.get("title", "")) and c.get("mapped", True) \
                    and not c.get("hidden") and c.get("workspace", {}).get("id") in shown:
                (x, y), (w, h) = c["at"], c["size"]
                return _grim(f"{x},{y} {w}x{h}"), None, {"window": c["title"]}
    raise Unavailable("no KiCad window on a visible Hyprland workspace")


def _sway(patterns, full_screen):
    if full_screen:
        return _grim(None), None, {"full_screen": True}
    if not shutil.which("swaymsg"):
        raise Unavailable("swaymsg not found")
    tree = json.loads(_run(["swaymsg", "-t", "get_tree", "-r"]))
    nodes, stack = [], [tree]
    while stack:
        n = stack.pop()
        nodes.append(n)
        stack += n.get("nodes", []) + n.get("floating_nodes", [])
    for pat in patterns:
        for n in nodes:
            if n.get("pid") and n.get("visible") and re.search(pat, n.get("name") or ""):
                r = n["rect"]
                return (_grim(f"{r['x']},{r['y']} {r['width']}x{r['height']}"), None,
                        {"window": n["name"]})
    raise Unavailable("no visible KiCad window in sway")


# --- GNOME (desktop portal) -------------------------------------------------------

def _gnome(patterns, full_screen):
    if not full_screen:
        raise Unavailable("GNOME does not tell clients where windows are; "
                          "pass full_screen=true or use view mode")
    try:
        from jeepney import DBusAddress, MatchRule, new_method_call
        from jeepney.io.blocking import open_dbus_connection
    except ImportError as e:
        raise Unavailable("needs the jeepney Python package for the portal") from e
    token = "kicad_mcp_" + uuid.uuid4().hex[:8]
    portal = DBusAddress("/org/freedesktop/portal/desktop",
                         bus_name="org.freedesktop.portal.Desktop",
                         interface="org.freedesktop.portal.Screenshot")
    try:
        with open_dbus_connection(bus="SESSION") as conn:
            sender = conn.unique_name[1:].replace(".", "_")
            path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
            rule = MatchRule(type="signal", interface="org.freedesktop.portal.Request",
                             member="Response", path=path)
            conn.send_and_get_reply(new_method_call(
                DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                            interface="org.freedesktop.DBus"),
                "AddMatch", "s", (rule.serialise(),)))
            with conn.filter(rule) as queue:
                conn.send_and_get_reply(new_method_call(
                    portal, "Screenshot", "sa{sv}",
                    ("", {"handle_token": ("s", token), "interactive": ("b", False)})))
                code, results = conn.recv_until_filtered(queue, timeout=60).body
    except Exception as e:  # noqa: BLE001 - no portal, timeout
        raise Unavailable(f"portal screenshot failed: {type(e).__name__}: {e}") from e
    if code != 0:
        raise Unavailable("the portal screenshot was refused or cancelled")
    from urllib.parse import unquote, urlparse
    # The portal keeps its own copy (it may be in the user's Pictures folder).
    file = Path(unquote(urlparse(results["uri"][1]).path))
    return file.read_bytes(), None, {"full_screen": True, "saved_by_portal": str(file)}


_BACKENDS = {"kde": _kde, "hyprland": _hyprland, "sway": _sway, "gnome": _gnome,
             "x11": _x11, "xwayland": _xwayland}
