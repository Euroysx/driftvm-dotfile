#!/usr/bin/python3
"""Shared plumbing for the AsciiWm canvas: IPC, geometry, scenes, notes, todo.

Imported by ``awm`` (the CLI) and by every canvas widget. Standard library
only at import time so layout code stays unit-testable without GTK; GTK lives
in ``widgets/kit.py``.
"""
from __future__ import annotations

import json
import math
import os
import re
import socket as pysocket
import struct
import subprocess as sp
import tempfile
import time
import tomllib
from pathlib import Path

HOME = Path.home()
UNIT = 'asciiwm.service'
SCENE_VERSION = 1
WIDGET_NAMES = ('clock', 'sessions', 'sysmon', 'focus', 'notes', 'todo', 'map', 'jump', 'mission', 'settings', 'clipboard', 'ocr', 'pin', 'shelf', 'network', 'mixer', 'services', 'quick', 'media', 'radar', 'thermal', 'calendar', 'calc', 'stopwatch', 'world', 'procs', 'layouts', 'watch', 'colors', 'updates', 'wifi', 'bluetooth', 'weather', 'risk', 'power')
# Avoid shadowing the standard library calendar module in the script directory.
WIDGET_SCRIPTS = {n: ('month.py' if n == 'calendar' else 'jump.py' if n == 'mission' else f'{n}.py') for n in WIDGET_NAMES}
INTERACTIVE = ('focus', 'notes', 'todo', 'clipboard', 'ocr', 'pin', 'shelf', 'network', 'mixer', 'services', 'quick', 'media', 'radar', 'thermal', 'calendar', 'calc', 'stopwatch', 'world', 'procs', 'layouts', 'watch', 'colors', 'updates', 'wifi', 'bluetooth', 'weather', 'risk', 'power')
# Cards placed beside each other near the middle of the view.
CARDS = tuple(n for n in INTERACTIVE if n not in ('focus', 'notes', 'todo'))

# Fixed card sizes, also used for placement. Keep in sync with the widget
# scripts' set_default_size calls.
WIDGET_SIZES = {
    'clock': (286, 214),
    'sessions': (330, 300),
    'sysmon': (320, 312),
    'focus': (320, 360),
    'notes': (640, 430),
    'todo': (350, 420),
    'map': (340, 236),
    'jump': (880, 580),  # maximum; adapts to output and window count
    'mission': (1200, 700),  # full-screen overview
    'settings': (300, 420),  # settings panel
    'calendar': (374, 388),
    'calc': (314, 400),
    'stopwatch': (348, 360),
    'world': (334, 350),
    'clipboard': (384, 560), 'ocr': (380, 340), 'pin': (390, 328),
    'shelf': (380, 374), 'network': (378, 324),
    'mixer': (386, 376), 'services': (390, 410),
    'quick': (344, 320), 'media': (356, 268),
    'radar': (370, 392), 'thermal': (358, 374),
    'procs': (392, 440), 'layouts': (360, 420), 'watch': (600, 400),
    'colors': (340, 372), 'updates': (408, 440),
    'wifi': (372, 440), 'bluetooth': (352, 372), 'weather': (352, 356), 'risk': (352, 440),
    'power': (300, 292),
}


# ------------------------------------------------------------------ paths
def root() -> Path:
    here = Path(__file__).resolve().parent
    if (here / '.standalone').is_file():
        return here
    return Path(os.environ.get('AWM_ROOT', HOME / '.local/share/asciiwm-hypr'))


def runtime() -> Path:
    p = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
    return p


def state_home() -> Path:
    return Path(os.environ.get('XDG_STATE_HOME', HOME / '.local/state'))


def awm_state() -> Path:
    p = state_home() / 'awm'
    p.mkdir(parents=True, exist_ok=True)
    return p


def pictures_dir() -> Path:
    """Respect XDG_PICTURES_DIR; fall back to ~/Pictures."""
    cfg = HOME / '.config/user-dirs.dirs'
    try:
        for line in cfg.read_text().splitlines():
            m = re.match(r'\s*XDG_PICTURES_DIR="(.*)"', line)
            if m:
                return Path(os.path.expandvars(m.group(1)))
    except OSError:
        pass
    return HOME / 'Pictures'


# ------------------------------------------------------------------ process helpers
def _run(*cmd, timeout=6, env=None):
    """Never raises: a program that is not installed reads as exit 127, one that takes too long as 124."""
    try:
        return sp.run([str(c) for c in cmd], capture_output=True, text=True,
                      timeout=timeout, env=env, check=False)
    except sp.TimeoutExpired as exc:
        return sp.CompletedProcess(cmd, 124, '', str(exc))
    except OSError as exc:
        return sp.CompletedProcess(cmd, 127, '', str(exc))


def unit_prop(prop: str) -> str:
    if (root()/'.standalone').is_file():
        sock = ipc_socket()
        return {'ActiveState': 'active' if sock else 'inactive', 'MainPID': str(_peer_pid(Path(sock))) if sock else '0'}.get(prop, '')
    return _run('systemctl', '--user', 'show', UNIT, '-p', prop, '--value').stdout.strip()


def unit_active() -> bool:
    return unit_prop('ActiveState') == 'active'


def unit_pid() -> int:
    pid = unit_prop('MainPID')
    return int(pid) if pid.isdigit() else 0


def _peer_pid(path: Path) -> int:
    with pysocket.socket(pysocket.AF_UNIX, pysocket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        s.connect(str(path))
        return struct.unpack('3i', s.getsockopt(pysocket.SOL_SOCKET,
                                                pysocket.SO_PEERCRED, 12))[0]


_socket_cache = None


def ipc_socket(refresh: bool = False) -> str | None:
    """The canvas IPC socket, matched to the service MainPID (not guessed)."""
    global _socket_cache
    if _socket_cache and not refresh and Path(_socket_cache).is_socket():
        return _socket_cache
    d = runtime() / 'asciiwm'
    if not d.is_dir():
        return None
    cands = [s for s in d.glob('ipc-*.sock') if s.is_socket()]
    if (root()/'.standalone').is_file():
        # Ignore all other sessions, even if only one socket is visible.
        matches = []
        for candidate in cands:
            try:
                pid = _peer_pid(candidate)
                if (candidate.stat().st_uid == os.getuid()
                        and Path(f'/proc/{pid}/exe').resolve() == root()/'asciiwm'):
                    matches.append(candidate)
            except OSError:
                continue
        return str(matches[0]) if len(matches) == 1 else None
    pid = unit_pid()
    if pid:
        for s in cands:
            try:
                if _peer_pid(s) == pid:
                    _socket_cache = str(s)
                    return _socket_cache
            except OSError:
                continue
        # Never use a different compositor while the managed instance starts.
        return None
    ours = [s for s in cands if s.stat().st_uid == os.getuid()]
    if len(ours) == 1:
        _socket_cache = str(ours[0])
        return _socket_cache
    return None


def display_name() -> str | None:
    s = ipc_socket()
    if not s:
        return None
    m = re.search(r'ipc-(wayland-[^.]+)\.sock$', s)
    return m.group(1) if m else None


def canvas_env() -> dict:
    e = dict(os.environ)
    e.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return e


def is_session(pid: int | None = None) -> bool:
    """Is AsciiWm the window manager of this login, not a window on another desktop?"""
    try:
        sock = ipc_socket() if pid is None else None
        pid = pid or (_peer_pid(Path(sock)) if sock else 0)
        return bool(pid) and b'--backend\0udev\0' in Path(f'/proc/{pid}/cmdline').read_bytes()
    except OSError:
        return False


_mod_cache = None


def mod_name() -> str:
    """The key that starts every shortcut, asked from the running compositor: Alt or Super."""
    global _mod_cache
    if _mod_cache:
        return _mod_cache
    reply = (canvas_json('bindings') or {}).get('Ok') or {}
    key = (reply.get('Bindings') or {}).get('mod_key')
    if key:
        _mod_cache = key.capitalize()
        return _mod_cache
    try:
        key = tomllib.loads((root()/'config.toml').read_text()).get('mod_key')
    except (OSError, ValueError):
        key = None
    return str(key or 'alt').capitalize()


def keys(text: str) -> str:
    """Shortcuts in a text are written with Alt; say the key that works here."""
    return re.sub(r'\bAlt\b', mod_name(), text)


def canvas_msg(*args, timeout=5) -> str | None:
    """Send one IPC command; returns stdout on success, None on failure."""
    sock = ipc_socket()
    if not sock or not (root() / 'asciiwm').is_file():
        return None
    e = canvas_env()
    e['ASCIIWM_SOCKET'] = sock
    r = _run(root() / 'asciiwm', 'msg', *args, timeout=timeout, env=e)
    return r.stdout if r.returncode == 0 else None


def canvas_json(*args, timeout=5):
    out = canvas_msg('--json', *args, timeout=timeout)
    if not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def state() -> dict | None:
    reply = canvas_json('state')
    if not reply or 'Ok' not in reply:
        return None
    return reply['Ok'].get('State')


def windows(st: dict | None = None) -> list[dict]:
    st = st or state() or {}
    return [w for w in st.get('windows', []) if w.get('position') and w.get('size')]


def viewport(st: dict | None = None) -> tuple[float, float]:
    st = st or state() or {}
    outs = st.get('outputs') or []
    active = next((o for o in outs if o.get('active')), outs[0] if outs else {})
    size = active.get('size') or [1920, 1036]
    return float(size[0]), float(size[1])


def camera(st: dict | None = None) -> tuple[float, float]:
    st = st or state() or {}
    c = st.get('camera') or [0.0, 0.0]
    return float(c[0]), float(c[1])


def zoom(st: dict | None = None) -> float:
    st = st or state() or {}
    try:
        return float(st.get('zoom') or 1.0)
    except (TypeError, ValueError):
        return 1.0


def parse_zoom(arg: str, cur: float = 1.0) -> float | None:
    """Parse a zoom level the user typed: 25%, 0.25, 25 -> 0.25.

    Returns None when it is not a number. Clamped to the compositor's range so
    a typo like 5000 cannot wedge the view at an unusable scale.
    """
    a = str(arg).strip().lower()
    if a.endswith('%'):
        a = a[:-1]
    try:
        v = float(a)
    except (TypeError, ValueError):
        return None
    if v > 1.0:
        v /= 100.0
    return min(4.0, max(0.001, v))


def msg_ok(*args) -> bool:
    return canvas_msg(*args) is not None


def focus_window(w) -> bool:
    if isinstance(w, dict):
        return msg_ok('focus', '--id', str(w['id']))
    return msg_ok('focus', '--id', str(w))


def close_window(w) -> bool:
    if isinstance(w, dict):
        return msg_ok('close', '--id', str(w['id']))
    return msg_ok('close', '--id', str(w))


# ------------------------------------------------------------------ window picking
def _score(pattern: str, w: dict) -> int:
    p = pattern.lower().strip()
    app = (w.get('app_id') or '').lower()
    title = (w.get('title') or '').lower()
    if p == str(w.get('id')):
        return 1000
    if p == app:
        return 900
    if p and p in app:
        return 700 - app.index(p)
    if p and p in title:
        return 500 - title.index(p)
    # subsequence match on app_id (typing "nts" finds "notes")
    it = iter(app)
    if p and all(ch in it for ch in p):
        return 300
    return 0


def pick_window(pattern: str, st: dict | None = None) -> dict | None:
    ws = windows(st)
    ranked = sorted((( _score(pattern, w), w) for w in ws), key=lambda x: -x[0])
    return ranked[0][1] if ranked and ranked[0][0] > 0 else None


# ------------------------------------------------------------------ geometry
def bbox(ws: list[dict]) -> tuple[float, float, float, float]:
    """(x0, y0, x1, y1) in canvas coords (Y-up) for window frames."""
    xs, ys = [], []
    for w in ws:
        x, y = w['position']
        cw, ch = w['size']
        xs += [x - cw / 2, x + cw / 2]
        ys += [y - ch / 2, y + ch / 2]
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def fit_view(ws: list[dict], viewport_size: tuple[float, float],
             padding: float = 80.0, max_zoom: float = 1.0,
             min_zoom: float = 0.03) -> tuple[tuple[float, float], float]:
    """Camera and zoom that frame every window, keeping a margin."""
    x0, y0, x1, y1 = bbox(ws)
    bw, bh = max(1.0, x1 - x0), max(1.0, y1 - y0)
    vw, vh = viewport_size
    z = min(max_zoom, (vw - 2 * padding) / bw, (vh - 2 * padding) / bh)
    z = max(min_zoom, z)
    return ((x0 + x1) / 2, (y0 + y1) / 2), z


def _sort_key(w: dict, mode: str):
    if mode == 'app':
        return ((w.get('app_id') or '').lower(), w.get('title') or '')
    if mode == 'title':
        return ((w.get('title') or '').lower(), w.get('app_id') or '')
    x, y = w['position']
    return (-round(y / 10), round(x / 10), w.get('app_id') or '')


def arrange(ws: list[dict], mode: str = 'grid', gap: float = 48.0,
            center: tuple[float, float] = (0.0, 0.0),
            sort: str = 'position') -> tuple[list[tuple[dict, float, float]],
                                             tuple[float, float, float, float]]:
    """Lay windows out without overlap; returns [(window, x, y)] and the bbox.

    Positions are frame centers in canvas coords (Y-up). ``grid`` uses a
    near-square matrix, ``row`` one horizontal line, ``column`` one vertical.
    Column widths and row heights come from the largest frame, so mixed window
    sizes never overlap.
    """
    if mode not in ('grid', 'row', 'column'):
        raise ValueError(f'unknown arrange mode: {mode}')
    items = [w for w in ws if w.get('position') and w.get('size')]
    items.sort(key=lambda w: _sort_key(w, sort))
    n = len(items)
    if not n:
        return [], (0.0, 0.0, 0.0, 0.0)
    if mode == 'row':
        cols, rows = n, 1
    elif mode == 'column':
        cols, rows = 1, n
    else:
        cols = math.ceil(math.sqrt(n))
        rows = math.ceil(n / cols)

    col_w = [0.0] * cols
    row_h = [0.0] * rows
    for i, w in enumerate(items):
        r, c = divmod(i, cols)
        col_w[c] = max(col_w[c], float(w['size'][0]))
        row_h[r] = max(row_h[r], float(w['size'][1]))

    total_w = sum(col_w) + gap * (cols - 1)
    total_h = sum(row_h) + gap * (rows - 1)
    left = center[0] - total_w / 2
    top = center[1] + total_h / 2
    placed = []
    for i, w in enumerate(items):
        r, c = divmod(i, cols)
        cx = left + sum(col_w[:c]) + gap * c + col_w[c] / 2
        cy = top - (sum(row_h[:r]) + gap * r + row_h[r] / 2)
        placed.append((w, cx, cy))
    return placed, (left, top - total_h, left + total_w, top)


def map_transform(rect: tuple[float, float, float, float],
                  world: tuple[float, float, float, float],
                  pad: float = 8.0) -> tuple[float, float, float]:
    """Return (scale, off_x, off_y) mapping world (Y-up) into rect (Y-down)."""
    rx, ry, rw, rh = rect
    x0, y0, x1, y1 = world
    ww, wh = max(1.0, x1 - x0), max(1.0, y1 - y0)
    s = min((rw - 2 * pad) / ww, (rh - 2 * pad) / wh)
    s = max(s, 1e-9)
    ox = rx + rw / 2 - (x0 + x1) / 2 * s
    oy = ry + rh / 2 + (y0 + y1) / 2 * s  # Y-up -> Y-down
    return s, ox, oy


def world_to_map(x: float, y: float, t: tuple[float, float, float]) -> tuple[float, float]:
    s, ox, oy = t
    return ox + x * s, oy - y * s


def map_to_world(mx: float, my: float, t: tuple[float, float, float]) -> tuple[float, float]:
    s, ox, oy = t
    return (mx - ox) / s, (oy - my) / s


# Scratchpads: summon / tuck away one window per name, without ever closing it.
# `cmd` runs through `launch` inside the canvas; `apps` are the app_ids it may map as.
SCRATCHPADS = {
    'terminal': {'apps': ('foot',), 'cmd': ('foot',)},
    'calc': {'apps': ('gnome-calculator', 'org.gnome.calculator'), 'cmd': ('gnome-calculator',)},
    'files': {'apps': ('dolphin', 'org.kde.dolphin'), 'cmd': ('dolphin',)},
    'notes': {'apps': ('gnome-text-editor', 'org.gnome.texteditor'),
              'cmd': ('gnome-text-editor', '--new-window')},
}


def scratch_path() -> Path:
    return runtime() / 'awm' / 'scratchpads.json'


def scratch_window(name: str, st: dict) -> dict | None:
    """The window this scratchpad opened, never another window of the same app.

    Ids restart with the compositor, so the pid has to match as well."""
    rec = (read_json(scratch_path(), {}) or {}).get(name) or {}
    return next((w for w in st.get('windows', []) if rec.get('pid')
                 and w.get('id') == rec.get('id') and w.get('pid') == rec['pid']), None)


def scratch_save(name: str, w: dict, home=None) -> None:
    data = read_json(scratch_path(), {}) or {}
    data[name] = {'id': w['id'], 'pid': w.get('pid'), 'home': home}
    write_json(scratch_path(), data)


def view_box(st: dict) -> tuple[float, float, float, float]:
    (cx, cy), (vw, vh), z = camera(st), viewport(st), zoom(st)
    return cx - vw / (2 * z), cy - vh / (2 * z), cx + vw / (2 * z), cy + vh / (2 * z)


def in_view(pos, size, st: dict) -> bool:
    """Any part of the frame is on screen."""
    x0, y0, x1, y1 = view_box(st)
    return (pos[0] + size[0] / 2 > x0 and pos[0] - size[0] / 2 < x1 and
            pos[1] + size[1] / 2 > y0 and pos[1] - size[1] / 2 < y1)


def scratch_status(name: str, st: dict) -> str:
    w = scratch_window(name, st)
    return 'closed' if not w else 'open' if in_view(w['position'], w['size'], st) else 'hidden'


def tuck_spot(w: dict, st: dict, home=None) -> tuple[float, float]:
    """Where a scratchpad goes when hidden: its old place if that is off screen,
    else just below everything else, so zoom-to-fit stays meaningful."""
    if home and not in_view(home, w['size'], st):
        return float(home[0]), float(home[1])
    others = [q for q in st.get('windows', []) if q['id'] != w['id'] and not q.get('is_widget')]
    x0, y0, _, _ = bbox(others) if others else view_box(st)
    y0 = min(y0, view_box(st)[1])
    return x0 + w['size'][0] / 2, y0 - 80 - w['size'][1] / 2



# Moving backgrounds: name -> (layer namespace, accent). The eye renders as awm-vermilion.
BACKDROPS = {
    'eye': ('awm-vermilion', '#ff8a7a'), 'skull': ('awm-skull', '#ffa45c'), 'ink': ('awm-ink', '#ff7d8f'),
    'matrix': ('awm-matrix', '#6fe88a'), 'torii': ('awm-torii', '#ff7a55'),
    'peaks': ('awm-peaks', '#9fc0ff'), 'knot': ('awm-knot', '#d59bff'),
    'blackhole': ('awm-blackhole', '#ffa060'), 'whale': ('awm-whale', '#7fc4ff'),
    'wheat': ('awm-wheat', '#f2b84b'), 'forest': ('awm-forest', '#ffbe5c'),
    'swarm': ('awm-swarm', '#ff9468'), 'city': ('awm-city', '#b9a1ff'),
    'dragon': ('awm-dragon', '#4fe0a8'), 'kraken': ('awm-kraken', '#ff6f8c'),
    'spider': ('awm-spider', '#ff9f4a'), 'dungeon': ('awm-dungeon', '#e39a62'),
    'lighthouse': ('awm-lighthouse', '#ffe0a0'), 'gears': ('awm-gears', '#e2b04a'),
    'harp': ('awm-harp', '#c98bff'), 'letters': ('awm-letters', '#5fd8d0'),
    'ufo': ('awm-ufo', '#6df0a4'), 'sakura': ('awm-sakura', '#ff9fc4'),
    'owl': ('awm-owl', '#f0a848'), 'astronaut': ('awm-astronaut', '#7fbaff'),
    'tornado': ('awm-tornado', '#b7c98a'), 'fireworks': ('awm-fireworks', '#ff7fd0'),
    'silk': ('awm-silk', '#ff5f78'), 'train': ('awm-train', '#ffc46a'),
    'kaiju': ('awm-kaiju', '#7fe0ff'),
    'bamboo': ('awm-bamboo', '#7fdc6a'),
    'puppet': ('awm-puppet', '#ff6670'),
    'snowglobe': ('awm-snowglobe', '#a9d4ff'),
    'pyramids': ('awm-pyramids', '#f0b860'),
    'dandelion': ('awm-dandelion', '#e8dcc0'),
    'carousel': ('awm-carousel', '#ff7a80'),
    'koi': ('awm-koi', '#ff8f4a'),
    'plasma': ('awm-plasma', '#bd79ff'),
    'frost': ('awm-frost', '#a1ddff'),
    'fox': ('awm-fox', '#ff742a'),
    'pinball': ('awm-pinball', '#ff51ad'),
    'vinyl': ('awm-vinyl', '#ff8a5c'),
    'jelly': ('awm-jelly', '#b385ff'),
    'kaleido': ('awm-kaleido', '#e2af48'),
    'highway': ('awm-highway', '#ff439d'),
    'bloom': ('awm-bloom', '#ff78b0'),
    'castle': ('awm-castle', '#ff8a33'),
    'shrine': ('awm-shrine', '#ff3a26'),
    'titan': ('awm-titan', '#ff7a4a'),
    'wave': ('awm-wave', '#7fb4d8'),
    'phoenix': ('awm-phoenix', '#ffa030'),
    'hourglass': ('awm-hourglass', '#e0a050'),
    'hollow': ('awm-hollow', '#a56bff'),
    'thunder': ('awm-thunder', '#ffd23a'),
    'clash': ('awm-clash', '#5fc8ff'),
    'angler': ('awm-angler', '#5ce6e0'),
    'shark': ('awm-shark', '#7fc4e8'),
    'python': ('awm-python', '#d9a441'),
    'scorpion': ('awm-scorpion', '#f0a860'),
    'crocodile': ('awm-crocodile', '#9fc46a'),
    'eagle': ('awm-eagle', '#ffcf87'),
    'manta': ('awm-manta', '#5fe0e8'),
    'tiger': ('awm-tiger', '#ff8a3a'),
}
STILL_ACCENT = '#86e0d1'


def scene_accent(text: str) -> str:
    """The colour of the background a config shows."""
    try:
        path = tomllib.loads(text)['background']['path']
    except (KeyError, TypeError, ValueError):
        return STILL_ACCENT
    return BACKDROPS.get(Path(path).stem, (None, STILL_ACCENT))[1]


def tint_titles(text: str) -> str:
    """A config whose title bars glow in the colour of its background, if they glow."""
    try:
        glow = tomllib.loads(text)['decorations']['title_bar_glow']
    except (KeyError, TypeError, ValueError):
        return text
    return text if glow == 'none' else set_config_value(text, 'decorations', 'title_bar_glow', scene_accent(text))


def follow_titles(on: bool) -> bool:
    """Title bars that glow where the mouse is, or keep still."""
    try:
        accent = scene_accent((root() / 'config.toml').read_text())
    except OSError:
        return False
    return tune({('decorations', 'title_bar_glow'): accent if on else 'none'})


DETAILS = ('auto', 'full', 'light')


def scene_detail() -> str:
    """How finely moving backgrounds are drawn; "auto" is as fine as this PC manages."""
    try:
        word = (root() / 'scene-detail').read_text().strip()
    except OSError:
        return 'auto'
    return word if word in DETAILS else 'auto'


def set_scene_detail(word: str) -> bool:
    """The renderer watches this folder and follows at once."""
    if word not in DETAILS:
        return False
    fresh = root() / '.scene-detail.new'
    fresh.write_text(word + '\n')
    fresh.replace(root() / 'scene-detail')
    return True


def shell_colors() -> Path:
    return state_home() / 'quickshell/user/generated/colors.json'


def shell_palette() -> dict:
    """The illogical-impulse shell's colours when it is installed, else our own."""
    got = read_json(shell_colors(), {}) or {}

    def pick(key, default):
        value = got.get(key)
        return value if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', value) else default
    return {'bg': pick('surface_container_low', '#0f1522'), 'raised': pick('surface_container_high', '#212c40'),
            'text': pick('on_surface', '#edf2ff'), 'dim': pick('on_surface_variant', '#9aa8c1'),
            'line': pick('outline_variant', '#33415a')}


def tune(changes: dict) -> bool:
    """Write {(table, key): value} to the live config and reload it.

    The compositor checks the result first; an invalid or concurrently edited
    config is left alone. Table '' means the top of the file."""
    path = root() / 'config.toml'
    try:
        original = path.read_text()
        text = original
        for (table, key), value in changes.items():
            text = set_config_value(text, table, key, value)
        if text == original:
            return True
        with tempfile.TemporaryDirectory(dir=root()) as tmp:
            candidate = Path(tmp) / 'config.toml'
            candidate.write_text(text)
            candidate.chmod(path.stat().st_mode & 0o777)
            check = sp.run([str(root() / 'asciiwm'), '--config', str(candidate), '--check-config'],
                                   capture_output=True, timeout=8)
            if check.returncode or path.read_text() != original:
                return False
            candidate.replace(path)
    except (OSError, sp.SubprocessError):
        return False
    canvas_msg('action', 'reload-config')
    return True


SEE_THROUGH = 35  # percent, when it is first switched on


def solid() -> float:
    """How opaque the app windows are, from the live config."""
    try:
        return float(tomllib.loads((root() / 'config.toml').read_text())['decorations']['opacity'])
    except (OSError, ValueError, KeyError, TypeError):
        return 1.0


def see_through(percent: float) -> bool:
    """Let the background show through every window; 0 makes them solid again.

    The first time it also blurs what is behind them, so text stays readable."""
    old, new = solid(), round(1 - min(90, max(0, percent)) / 100, 2)
    changes = {('decorations', 'opacity'): new, ('decorations', 'opacity_focused'): new}
    try:
        if new < 1 and 'blur' not in tomllib.loads((root() / 'config.toml').read_text()).get('decorations', {}):
            changes['decorations', 'blur'] = True
    except (OSError, ValueError):
        return False
    if not tune(changes):
        return False
    if new < 1:
        set_pref('see_through', round(percent))
    # A window that was given an opacity of its own (focus mode does that) ignores the config.
    for w in (state() or {}).get('windows', []) if new != old else []:
        got = canvas_json('opacity', '--id', str(w['id'])) or {}
        if abs(((got.get('Ok') or {}).get('Opacity') or 0) - old) < .005:
            canvas_msg('opacity', '--id', str(w['id']), str(new))
    return True


def one_screen(st: dict | None = None) -> list[str]:
    """What to tell grim: with several monitors only the one in use, or it joins them all."""
    outputs = (st or state() or {}).get('outputs', [])
    name = next((o.get('name') for o in outputs if o.get('active')), None)
    return ['-o', name] if name and len(outputs) > 1 else []


# ------------------------------------------------------------------ files
def set_aside(path: Path) -> None:
    """Before saving over a file that cannot be read, such as one edited by hand: keep it."""
    try:
        json.loads(path.read_text())
    except ValueError:
        os.replace(path, path.with_name(path.name + time.strftime('.broken-%Y%m%d-%H%M%S')))
    except OSError:
        pass


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, indent=1, sort_keys=True)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def set_config_value(text: str, table: str, key: str, value) -> str:
    """Rewrite one key inside a TOML ``[table]``, keeping comments and order.

    Only the matched key line changes (its trailing comment is kept); the key is
    inserted at the end of the table when it is missing, and a missing table is
    appended. Values are written as TOML scalars - a float keeps its decimal
    point, so ``1.0`` never becomes the integer ``1``. Used by the settings
    panel to tune the live config and by render_config to carry that tuning
    across installs.
    """
    if isinstance(value, bool):
        scalar = 'true' if value else 'false'
    elif isinstance(value, float):
        scalar = repr(value)
    elif isinstance(value, int):
        scalar = str(value)
    else:
        scalar = '"%s"' % str(value).replace('\\', '\\\\').replace('"', '\\"')
    lines = text.splitlines()
    header = '[%s]' % table
    # Table '' is the top of the file, before the first header.
    start = -1 if not table else next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        body = text if not text or text.endswith('\n') else text + '\n'
        return body + '%s\n%s = %s\n' % (header, key, scalar)
    end = len(lines)
    for j in range(start + 1, len(lines)):
        s = lines[j].strip()
        if s.startswith('[') and s.endswith(']'):
            end = j
            break
    key_re = re.compile(r'^(\s*)%s(\s*=\s*)("(?:[^"\\]|\\.)*"|\'[^\']*\'|[^#\n]*?)(\s*#.*)?$' % re.escape(key))
    for j in range(start + 1, end):
        m = key_re.match(lines[j])
        if m:
            lines[j] = '%s%s%s%s%s' % (m.group(1), key, m.group(2), scalar, m.group(4) or '')
            return '\n'.join(lines) + ('\n' if text.endswith('\n') else '')
    at = start + 1
    for j in range(end - 1, start, -1):
        if lines[j].strip():
            at = j + 1
            break
    lines.insert(at, '%s = %s' % (key, scalar))
    return '\n'.join(lines) + ('\n' if text.endswith('\n') else '')


# ------------------------------------------------------------------ preferences and session
def say(text: str) -> str:
    """One of AsciiWm's own sentences in the language chosen in Settings, for messages from outside a window."""
    try:
        lang = _lang()
        return lang.t(text) if lang else text
    except (ImportError, OSError, ValueError):
        return text


def _lang():
    """The words of the chosen language, or None for English."""
    if prefs().get('language', 'en') == 'en':
        return None
    import sys
    folder = str(root()/'widgets')
    if folder not in sys.path:
        sys.path.append(folder)
    import lang
    lang.load(lang.chosen())
    return lang if lang.now != 'en' else None


def lock_words() -> dict:
    """What the lock screen says, for its environment. Whatever goes wrong here, it locks, in English."""
    try:
        lang = _lang()
        return {'AWM_LANG': lang.SCRIPTS.get(lang.now, lang.now), 'AWM_WORDS': lang.lock_words()} if lang else {}
    except Exception:
        return {}


def prefs_path() -> Path:
    return awm_state() / 'panel.json'


def prefs() -> dict:
    got = read_json(prefs_path(), {})
    return got if isinstance(got, dict) else {}


def set_pref(key: str, value) -> None:
    write_json(prefs_path(), {**prefs(), key: value})


def clock_12() -> bool:
    """Hours from 1 to 12 with AM and PM, instead of 0 to 23."""
    return prefs().get('clock_12') is True


def clock_half(t=None) -> str:
    """AM or PM where the user wants that, else nothing. t is a struct_time or a datetime."""
    t = t or time.localtime()
    return ('AM' if getattr(t, 'tm_hour', getattr(t, 'hour', 0)) < 12 else 'PM') if clock_12() else ''


def clock_text(t=None, half=True) -> str:
    """The time as the user wants to read it: 13:07, or 1:07 PM."""
    t = t or time.localtime()
    hour, minute = (t.tm_hour, t.tm_min) if hasattr(t, 'tm_hour') else (t.hour, t.minute)
    if not clock_12():
        return f'{hour:02}:{minute:02}'
    return f'{hour % 12 or 12}:{minute:02}' + (' ' + clock_half(t) if half else '')


def sleep_after() -> int:
    """Minutes without mouse and keys until the sleep screen comes; 0 for never."""
    got = prefs().get('sleep_after', 5)
    return got if type(got) is int and 0 <= got <= 1440 else 5


BAR_GROUPS = {
    'Tools': {'launcher': 'Apps', 'picker': 'Widgets', 'snip': 'Screenshot', 'record': 'Record', 'clipboard': 'Clipboard',
              'ocr': 'Read text', 'colors': 'Colours', 'notes': 'Notes', 'calc': 'Calculator', 'zen': 'Focus mode'},
    'Canvas': {'radar': 'Radar', 'title': 'Title', 'apps': 'App icons', 'background': 'Background'},
    'Status': {'media': 'Media', 'stats': 'CPU, RAM', 'gpu': 'GPU', 'speed': 'Net speed', 'wifi': 'Wi-Fi', 'bluetooth': 'Bluetooth',
               'weather': 'Weather', 'updates': 'Updates', 'awake': 'Keep awake', 'volume': 'Volume', 'mic': 'Mic',
               'brightness': 'Brightness', 'battery': 'Battery', 'date': 'Date', 'power': 'Power', 'tray': 'System tray'},
}
BAR_PARTS = {name: text for group in BAR_GROUPS.values() for name, text in group.items()}

BAR_FEW = {'launcher', 'snip', 'apps', 'tray', 'volume', 'battery', 'wifi', 'date', 'power'}


def bar_hidden() -> set:
    got = prefs().get('bar_hide', [])
    return {n for n in got if n in BAR_PARTS} if isinstance(got, list) else set()


def bar_ascii() -> bool:
    """Draw the bar from characters that follow the pointer. On unless switched off."""
    return prefs().get('bar_ascii', True) is not False


BAR_SIDES = {'top': 'Top', 'bottom': 'Bottom', 'left': 'Left', 'right': 'Right'}
BAR_ROOM = 58  # px a bar at the top or bottom takes from the view, its margin included
BAR_SIDE_ROOM = 70  # the same for one at the left or right


def bar_side() -> str:
    """The edge of the screen the status bar is on."""
    side = prefs().get('bar_side')
    return side if side in tuple(BAR_SIDES) else 'top'


def bar_room(st: dict | None = None) -> tuple[int, int, int, int]:
    """What the bar takes from the view, in px: left, top, right, bottom. Without a state it counts as shown."""
    if st is not None and not any(n.endswith('-bar') for n in st.get('layers', [])):
        return 0, 0, 0, 0
    side = bar_side()
    return tuple((BAR_SIDE_ROOM if side in ('left', 'right') else BAR_ROOM) if side == edge else 0
                 for edge in ('left', 'top', 'right', 'bottom'))


def cards_ascii() -> bool:
    """Frame cards and build signs with characters. On unless switched off."""
    return prefs().get('cards_ascii', True) is not False


def menu_ascii() -> bool:
    """Draw the app menu from characters. Fuzzel shows it when this is switched off."""
    return prefs().get('menu_ascii', True) is not False


def choose(title: str, rows=None, prompt: str = 'Type to search', wide: int = 54):
    """Let the user pick one of rows, or type a line when there are none. Each row is a dict
    with a name and, if you like, about and mark. Returns the row's number, the line, or None.
    The menu of characters shows it; fuzzel does where that is switched off or cannot run."""
    if menu_ascii():
        layer = 'libgtk4-layer-shell.so.0'
        env = dict(os.environ)
        env['LD_PRELOAD'] = ':'.join(p for p in (layer, env.get('LD_PRELOAD')) if p)
        got = sp.run(['/usr/bin/python3', str(root()/'widgets/menu.py'), '--list'], text=True, stdout=sp.PIPE, env=env,
                     input=json.dumps({'title': title, 'rows': rows, 'prompt': prompt}))
        if got.returncode in (0, 2) or got.returncode < 0:  # 2: closed without a choice
            return _chosen(got.stdout, rows) if got.returncode == 0 else None
    cmd = ['fuzzel', '--dmenu', '--config=/dev/null', f'--prompt={prompt}  ', f'--width={wide}',
           f'--lines={min(15, len(rows or []))}', '--font=monospace:size=11',
           '--background-color=141b2aff', '--text-color=edf2ffff', '--selection-color=263c4fff',
           '--input-color=edf2ffff', '--prompt-color=86e0d1ff', '--selection-text-color=9ff0e2ff',
           '--border-color=52877fff', '--border-radius=16', *(['--index'] if rows else [])]
    lines = [' '.join('  '.join(r[k] for k in ('mark', 'name', 'about') if r.get(k)).split('\n')) for r in rows or []]
    got = sp.run(cmd, input='\n'.join(lines) + '\n' if lines else '', text=True, stdout=sp.PIPE, timeout=120)
    return _chosen(got.stdout, rows) if got.returncode == 0 else None


def _chosen(text: str, rows):
    """Only a number from the list counts, never text that was typed over it."""
    text = text.strip()
    if not rows:
        return text or None
    return int(text) if text in {str(n) for n in range(len(rows))} else None


def show_switch(switch, on: bool) -> None:
    """Show a value on a GTK switch. Setting the value it already has would cancel a click
    that is still sliding, so a refresh at that moment would swallow it."""
    if switch.get_active() != bool(on):
        switch.set_active(bool(on))


def session_path() -> Path:
    return awm_state() / 'session.json'


def session_widgets(st: dict) -> dict:
    """Open widget cards as {name: [x, y]}. Overlays you call up briefly are left out."""
    found = {}
    for w in st.get('windows', []) + st.get('pinned', []):
        app = w.get('app_id') or ''
        name = app.removeprefix('awm-') if app.startswith('awm-') else ''
        if name in WIDGET_NAMES and w.get('position'):
            found[name] = [round(v) for v in w['position'][:2]]
        elif app.endswith('.hud'):
            found['hud'] = None
    return found


# ------------------------------------------------------------------ places and layouts
def places() -> dict:
    """Saved views: {name: {'camera': [x, y], 'zoom': z}}."""
    got = read_json(awm_state() / 'places.json', {})
    return {n: p for n, p in got.items() if isinstance(p, dict) and len(p.get('camera', [])) == 2
            and p.get('zoom', 0) > 0} if isinstance(got, dict) else {}


def save_places(items: dict) -> None:
    write_json(awm_state() / 'places.json', items)


# ------------------------------------------------------------------ signs
SIGN_COLOURS = ('#86e0d1', '#ffc27a', '#8fb8ff', '#ff8fa3', '#b9a1ff', '#9be08a')


def signs_path() -> Path:
    return awm_state() / 'signs.json'


def signs() -> list[dict]:
    """Names on the canvas floor. Anything malformed is left out, never shown half."""
    out = []
    got = read_json(signs_path(), [])
    for s in got if isinstance(got, list) else []:
        try:
            out.append({'id': int(s['id']), 'text': str(s['text'])[:40], 'x': int(s['x']), 'y': int(s['y']),
                        'size': min(600, max(24, int(s['size']))),
                        'color': s['color'] if re.fullmatch(r'#[0-9a-fA-F]{6}', s['color']) else SIGN_COLOURS[0]})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def save_signs(items: list[dict]) -> None:
    write_json(signs_path(), items)


def sign_spot(st: dict, size: int) -> tuple[int, int]:
    """Above the windows in view, as their heading; the view centre when there are none."""
    seen = [w for w in windows(st) if w.get('app_id') != 'awm-sign' and in_view(w['position'], w['size'], st)]
    if not seen:
        return tuple(map(round, camera(st)))
    x0, _, x1, y1 = bbox(seen)
    return round((x0 + x1) / 2), round(y1 + 60 + size * .75)


def hands_off(w: dict) -> bool:
    """Windows no tool may move, resize or start: Windows programs and AWM_PROTECT."""
    app = (w.get('app_id') or '').lower()
    listed = {a.strip().lower() for a in os.environ.get('AWM_PROTECT', '').split(',') if a.strip()}
    return app.endswith('.exe') or app in listed


def is_app(w: dict) -> bool:
    app = w.get('app_id') or ''
    return bool(app) and not w.get('is_widget') and not app.startswith('awm-')


def match_layout(wanted: list, live: list) -> list:
    """The open window for each saved one, or None. Two windows of the same app
    never share a match, and a matching title wins."""
    free = [w for w in live if is_app(w) and not hands_off(w)]
    out = [None] * len(wanted)
    for by_title in (True, False):
        for i, want in enumerate(wanted):
            if out[i] is not None:
                continue
            hit = next((w for w in free if w.get('app_id') == want.get('app_id') and
                        (not by_title or w.get('title') == want.get('title'))), None)
            if hit:
                out[i] = hit
                free.remove(hit)
    return out


# ------------------------------------------------------------------ settings backups
def backups() -> list:
    """Newest first."""
    return sorted((awm_state() / 'backups').glob('*.toml'), reverse=True)


def backup_config(keep: int = 10) -> Path | None:
    try:
        text = (root() / 'config.toml').read_text()
        folder = awm_state() / 'backups'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        old = backups()
        if old and old[0].read_text() == text:
            return old[0]
        path = folder / (time.strftime('%Y%m%d-%H%M%S') + '.toml')
        path.write_text(text)
        for extra in backups()[keep:]:
            extra.unlink()
        return path
    except OSError:
        return None


def restore_config(path: Path) -> bool:
    """Put a backup back if the compositor accepts it. Keys and paths come with it."""
    live = root() / 'config.toml'
    try:
        text = Path(path).read_text()
        with tempfile.TemporaryDirectory(dir=root()) as tmp:
            candidate = Path(tmp) / 'config.toml'
            candidate.write_text(text)
            candidate.chmod(live.stat().st_mode & 0o777)
            if sp.run([str(root() / 'asciiwm'), '--config', str(candidate), '--check-config'],
                      capture_output=True, timeout=8).returncode:
                return False
            candidate.replace(live)
    except (OSError, sp.SubprocessError):
        return False
    canvas_msg('action', 'reload-config')
    return True


# ------------------------------------------------------------------ scenes
def scenes_dir() -> Path:
    p = awm_state() / 'scenes'
    p.mkdir(parents=True, exist_ok=True)
    return p


def scene_slug(name: str) -> str:
    slug = re.sub(r'[^a-z0-9_-]+', '-', (name or '').strip().lower()).strip('-')
    return slug[:64] or 'default'


def scene_path(name: str) -> Path:
    return scenes_dir() / (scene_slug(name) + '.json')


def list_scenes() -> list[dict]:
    out = []
    for p in sorted(scenes_dir().glob('*.json')):
        d = read_json(p, {})
        if isinstance(d, dict) and d.get('windows') is not None:
            d['_path'] = str(p)
            out.append(d)
    return out


def scene_snapshot(name: str, st: dict | None = None) -> dict:
    st = st or state() or {}
    ws = []
    for w in st.get('windows', []):
        if not w.get('position') or not w.get('size'):
            continue
        rec = {
            'app_id': w.get('app_id') or '',
            'title': w.get('title') or '',
            'position': [float(w['position'][0]), float(w['position'][1])],
            'size': [float(w['size'][0]), float(w['size'][1])],
            'suspended': bool(w.get('suspended')),
            'widget': bool(w.get('is_widget')),
        }
        op = canvas_json('opacity', '--id', str(w['id']))
        if op and 'Ok' in op and isinstance(op['Ok'], dict):
            rec['opacity'] = float(op['Ok'].get('Opacity', 1.0))
        pin = canvas_json('pin', '--id', str(w['id']))
        if pin and 'Ok' in pin and isinstance(pin['Ok'], dict):
            rec['pinned'] = bool(pin['Ok'].get('Pin'))
        rc = canvas_json('relaunch-command', '--id', str(w['id']))
        if rc and 'Ok' in rc and isinstance(rc['Ok'], dict):
            cmd = rc['Ok'].get('RelaunchCommand') or {}
            if cmd.get('command'):
                rec['command'] = cmd['command']
                rec['label'] = cmd.get('label')
        ws.append(rec)
    return {
        'version': SCENE_VERSION,
        'name': name,
        'saved': time.strftime('%Y-%m-%d %H:%M:%S'),
        'camera': [float(st.get('camera', [0, 0])[0]), float(st.get('camera', [0, 0])[1])],
        'zoom': float(st.get('zoom') or 1.0),
        'windows': ws,
    }


def save_scene(name: str, st: dict | None = None) -> Path:
    snap = scene_snapshot(name, st)
    p = scene_path(name)
    write_json(p, snap)
    return p


def match_scene(saved: list[dict], current: list[dict]) -> tuple[list[tuple[dict, dict]],
                                                                 list[dict], list[dict]]:
    """Pair saved windows with live ones; return (pairs, missing, extra).

    Greedy by score, so two terminals do not both claim the same live window.
    """
    pairs: list[tuple[int, int]] = []
    used_saved, used_cur = set(), set()
    while True:
        best = None
        for i, sw in enumerate(saved):
            if i in used_saved:
                continue
            for j, cw in enumerate(current):
                if j in used_cur:
                    continue
                s = 0
                a, b = (sw.get('app_id') or ''), (cw.get('app_id') or '')
                if a and b and a == b:
                    s += 200
                elif a and b and (a in b or b in a):
                    s += 90
                if s == 0:
                    continue
                ta, tb = (sw.get('title') or ''), (cw.get('title') or '')
                if ta and tb:
                    if ta == tb:
                        s += 40
                    elif ta.lower() in tb.lower() or tb.lower() in ta.lower():
                        s += 15
                if best is None or s > best[0]:
                    best = (s, i, j)
        if not best:
            break
        _, i, j = best
        used_saved.add(i)
        used_cur.add(j)
        pairs.append((i, j))
    matched = [(saved[i], current[j]) for i, j in pairs]
    missing = [w for i, w in enumerate(saved) if i not in used_saved]
    extra = [w for j, w in enumerate(current) if j not in used_cur]
    return matched, missing, extra


# ------------------------------------------------------------------ notes and todo
def notes_path() -> Path:
    return awm_state() / 'notes.json'


def load_notes() -> list[dict]:
    d = read_json(notes_path(), {})
    if isinstance(d, dict):
        notes = d.get('notes') or []
    elif isinstance(d, list):
        notes = d
    else:
        notes = []
    return [n for n in notes if isinstance(n, dict)]


def save_notes(notes: list[dict]) -> None:
    set_aside(notes_path())
    write_json(notes_path(), {'version': 1, 'notes': notes})


def note_title(body: str, fallback: str = 'Untitled') -> str:
    for line in (body or '').splitlines():
        line = line.strip().lstrip('#').strip()
        if line:
            return line[:48]
    return fallback


def add_note(text: str) -> dict:
    notes = load_notes()
    now = time.time()
    n = {
        'id': int(now * 1000),
        'title': note_title(text),
        'body': text,
        'updated': now,
    }
    notes.insert(0, n)
    save_notes(notes)
    return n


def todo_path() -> Path:
    return awm_state() / 'todo.json'


def load_todo() -> list[dict]:
    d = read_json(todo_path(), {})
    items = d.get('items') if isinstance(d, dict) else d
    return [i for i in (items or []) if isinstance(i, dict)]


def save_todo(items: list[dict]) -> None:
    set_aside(todo_path())
    write_json(todo_path(), {'version': 1, 'items': items})


def add_todo(text: str) -> dict:
    items = load_todo()
    it = {'text': text.strip(), 'done': False, 'created': time.time()}
    items.append(it)
    save_todo(items)
    return it


# ------------------------------------------------------------------ widget pid helpers
def widget_pid_path(name: str) -> Path:
    import hashlib
    namespace = hashlib.sha256(os.fsencode(root())).hexdigest()[:16]
    d = runtime() / 'awm' / namespace
    d.mkdir(parents=True, exist_ok=True)
    return d / f'{name}.pid'


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_pid(name: str) -> int:
    try:
        return int(widget_pid_path(name).read_text().strip())
    except (OSError, ValueError):
        return 0


def write_pid(name: str, pid: int) -> None:
    widget_pid_path(name).write_text(str(pid))


def clear_pid(name: str) -> None:
    try:
        widget_pid_path(name).unlink()
    except OSError:
        pass


def widget_running(name: str, st: dict | None = None) -> dict | None:
    app = f'awm-{name}'
    live = st or state() or {}
    for w in live.get('windows', []) + live.get('pinned', []):
        if (w.get('app_id') or '') == app:
            return w
    return None


def find_widget_window(name: str, st: dict | None = None) -> dict | None:
    return widget_running(name, st)


# ------------------------------------------------------------------ placement
def widget_target(name: str, st: dict | None = None) -> tuple[float, float]:
    """Where a new widget should sit: display widgets on a left rail,
    interactive ones in the emptiest spot near the view centre."""
    st = st or state() or {}
    cx, cy = camera(st)
    vw, vh = viewport(st)
    z = zoom(st)
    hw, hh = vw / (2 * z), vh / (2 * z)
    w, h = WIDGET_SIZES.get(name, (320, 320))
    bar_l, bar_t, bar_r, bar_b = (n / z for n in bar_room(st))

    if name in ('clock', 'sessions', 'sysmon'):
        # left rail, top down, in the order the three are listed
        rail = ['clock', 'sessions', 'sysmon']
        top = first = max(30, bar_t)
        left = max(34, bar_l)
        for card in rail:  # a second column where the screen is not high enough for one
            cw, ch = WIDGET_SIZES[card]
            if top > first and top + ch > 2 * hh - bar_b:
                left, top = left + max(WIDGET_SIZES[c][0] for c in rail) + 16, first
            if card == name:
                break
            top += ch + 16
        return round(cx - hw + left + w / 2), round(cy + hh - top - h / 2)

    # interactive: scan a grid for the least overlap, prefer above-centre
    ws = windows(st)
    # Leave room for four small cards without moving previously placed windows.
    # At 100% the cells fit even on a 1440x900 canvas. On smaller outputs
    # clamp to the visible rectangle and prefer unobstructed positions.
    if name in CARDS:
        def rank(point):
            x, y = point
            area = 0
            for item in ws:
                ox, oy = item['position']
                ow, oh = item['size']
                dx = max(0, min(x+w/2+8, ox+ow/2) - max(x-w/2-8, ox-ow/2))
                dy = max(0, min(y+h/2+8, oy+oh/2) - max(y-h/2-8, oy-oh/2))
                area += dx * dy
            return area
        dx = max(0, hw - w/2 - 12)
        dy = max(0, hh - h/2 - 12)
        left, right = max(0, dx - bar_l), max(0, dx - bar_r)
        top, low = max(0, dy - bar_t), max(0, dy - bar_b)
        points = [(cx+x, cy+y) for y in (min(212, top), -min(212, low)) for x in (-min(198, left), min(198, right))]
        points.extend((cx+x, cy+y) for y in (top, -low, 0) for x in (-left, right, 0))
        return tuple(map(round, min(points, key=rank)))
    best = None
    for gy in range(5):
        for gx in range(5):
            x = cx + (gx - 2) * (w + 40) / 2
            y = cy + (2 - gy) * (h + 40) / 2
            if abs(x - cx) + w / 2 > hw + 120 or abs(y - cy) + h / 2 > hh + 80:
                continue
            overlap = 0.0
            for o in ws:
                ox, oy = o['position']
                ow, oh = o['size']
                dx = max(0.0, min(x + w / 2, ox + ow / 2) - max(x - w / 2, ox - ow / 2))
                dy = max(0.0, min(y + h / 2, oy + oh / 2) - max(y - h / 2, oy - oh / 2))
                overlap += dx * dy
            pref = abs(gx - 2) + abs(gy - 2)
            score = (overlap, pref)
            if best is None or score < best[0]:
                best = (score, x, y)
    if best:
        return round(best[1]), round(best[2])
    return round(cx), round(cy)
