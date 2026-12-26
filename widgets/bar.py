#!/usr/bin/python3
"""AsciiWm status bar: five floating islands over the canvas.

Everything is drawn from characters that follow the pointer (bar_skin.py); Settings can switch that off.

  left    zoom ring and a live radar of the whole canvas (click to fly there)
  tools   apps, widgets, screenshot, record, clipboard, read text, colours, notes, calculator, focus mode
  middle  the focused window, then every open window as its own icon
  links   system tray, weather, network speed, Wi-Fi, Bluetooth, keep awake, updates
  right   media, CPU, memory, GPU, volume, mic, brightness, battery, background, clock, settings, power

It hangs from any edge of the screen. At the left or right the same islands stand on top of each other,
without the words that need room. Settings writes the choice; the bar then starts itself again.

State is pushed by `asciiwm msg subscribe`, so the radar moves with the camera
and an idle canvas costs nothing. The accent follows the running background and
the surfaces follow the illogical-impulse palette when that shell is installed.
"""
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

LIB = 'libgtk4-layer-shell.so.0'
if 'libgtk4-layer-shell' not in os.environ.get('LD_PRELOAD', ''):
    _env = dict(os.environ)
    _env['LD_PRELOAD'] = LIB + (':' + _env['LD_PRELOAD'] if _env.get('LD_PRELOAD') else '')
    os.execve(sys.executable, [sys.executable] + sys.argv, _env)
# Only the bar needs layer-shell: do not preload it in anything started from here.
_rest = ':'.join(p for p in os.environ.pop('LD_PRELOAD', '').split(':') if p and 'libgtk4-layer-shell' not in p)
if _rest:
    os.environ['LD_PRELOAD'] = _rest

WL = Path(os.environ['WAYLAND_DISPLAY']).name
RUNTIME = Path(os.environ['XDG_RUNTIME_DIR'])
lock = (RUNTIME / f'awm-bar-{WL}.pid').open('a+')
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(0)
lock.truncate(0)
lock.write(str(os.getpid()))
lock.flush()

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parent)]

CHILD_ENV = dict(os.environ)  # apps started from the bar do not inherit the lines below
os.environ.setdefault('GTK_A11Y', 'none')
os.environ.setdefault('GSK_RENDERER', 'cairo')  # half the memory of a GPU context, and a faster start

import gi  # noqa: E402
gi.require_version('Gtk4LayerShell', '1.0')
from gi.repository import Gtk4LayerShell as LS  # noqa: E402
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk, Gdk, Gio, GLib, Pango  # noqa: E402

import awmlib as dl  # noqa: E402
import desktop_data as dd  # noqa: E402
import gadgets  # noqa: E402
import bar_date  # noqa: E402
import tray  # noqa: E402
import bar_skin as skin  # noqa: E402
from bar_skin import WARN, ascii_css, css  # noqa: E402
import lang  # noqa: E402
from kit import cairo_rgba, rounded_rect  # noqa: E402

NAME = 'asciiwm.bar'
SOCK = str(RUNTIME / 'asciiwm' / f'ipc-{WL}.sock')
ASCIIWM, AWM, AWMW = (str(ROOT / n) for n in ('asciiwm', 'awm', 'awmw'))

SCENES = {layer: (name, accent) for name, (layer, accent) in dl.BACKDROPS.items()}
STILL = ('still', dl.STILL_ACCENT)
SHELL_COLORS = dl.shell_colors()
SIDE = dl.bar_side()
TALL = SIDE in ('left', 'right')
MARGIN = 8  # between the bar and the edge of the screen
ICONS = 6 if TALL else 9  # windows that get an icon before other parts make room
MOST_ICONS = 40  # where the screen has the room
ZEN_MARK = 'awm-zen.json'
CAN_UPDATE = bool(shutil.which('checkupdates'))
# On a narrow screen the first of these go first. 'wide date' is the date in characters: after it comes the plain one.
DROP_ORDER = ('title', 'speed', 'ocr', 'colors', 'calc', 'brightness', 'media', 'notes', 'zen', 'weather', 'stats',
              'gpu', 'mic', 'background', 'updates', 'clipboard', 'wide date', 'date', 'radar', 'record', 'awake', 'bluetooth',
              'picker')
# Only on tiny screens. The zoom ring, apps, clock, settings and power always stay.
LAST_RESORT = ('battery', 'volume', 'wifi', 'snip')


def making_room(idle=()):
    """What gives way, step by step: the name of a part, or how many icons are left."""
    early = DROP_ORDER.index('updates')
    return (*idle, *DROP_ORDER[:early], ICONS*2//3, *DROP_ORDER[early:], ICONS//3, *LAST_RESORT, 1, 0)


def tall_css():
    """On top of the others: a bar at the left or right."""
    return """
.island { padding: 6px 3px; min-width: 44px; min-height: 0; }
.island button { padding: 0; min-height: 29px; }
.island button.tool { padding: 0; min-height: 26px; }
.island .main { font-size: 11px; }
"""


def run(*cmd):
    """Fire and forget, off the main loop; waits so no zombies are left."""
    env = dict(CHILD_ENV, ASCIIWM_SOCKET=SOCK)

    def work():
        try:
            subprocess.run([str(c) for c in cmd], env=env, timeout=30, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
    threading.Thread(target=work, daemon=True).start()


def start(*cmd):
    """Like run(), for things that stay open. Returns the process, in a group of its own."""
    try:
        proc = subprocess.Popen([str(c) for c in cmd], env=dict(CHILD_ENV, ASCIIWM_SOCKET=SOCK), start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    threading.Thread(target=proc.wait, daemon=True).start()
    return proc


def lit(widget, on, cls='lit'):
    (widget.add_css_class if on else widget.remove_css_class)(cls)


def line(spacing=0, **kw):
    """Things along the bar: beside each other, or below each other where it stands."""
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL if TALL else Gtk.Orientation.HORIZONTAL, spacing=spacing, **kw)


def label(cls, text='', chars=0):
    lab = Gtk.Label(label=text, xalign=.5 if TALL else 0, css_classes=cls.split())
    if TALL:
        lab.set_justify(Gtk.Justification.CENTER)
    if chars:
        lab.set_ellipsize(Pango.EllipsizeMode.END)
        lab.set_width_chars(chars)
        lab.set_max_width_chars(chars)
    return lab


def button(child, tip, action, cls=''):
    b = Gtk.Button(child=child, css_classes=cls.split(), valign=Gtk.Align.CENTER, tooltip_text=tip)
    b.connect('clicked', lambda *_: action())
    return b


def on_press(widget, number, action):
    g = Gtk.GestureClick(button=number, propagation_phase=Gtk.PropagationPhase.CAPTURE)
    g.connect('released', lambda _g, _n, x, y: action(x, y))
    widget.add_controller(g)


def on_scroll(widget, action):
    c = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL |
                                  Gtk.EventControllerScrollFlags.DISCRETE)
    c.connect('scroll', lambda _c, _dx, dy: bool(dy) and (action(dy < 0) or True))
    widget.add_controller(c)


class Pairs(Gtk.Grid):
    """Buttons two by two, without gaps where one is hidden."""
    def __init__(self, buttons):
        super().__init__(column_homogeneous=True)
        self.buttons, self.shown = buttons, []

    def arrange(self):
        shown = [b for b in self.buttons if b.get_visible()]
        if shown != self.shown:
            for b in self.shown:
                self.remove(b)
            for n, b in enumerate(shown):
                self.attach(b, n % 2, n // 2, 1, 1)
            self.shown = shown


class Ring(Gtk.Overlay):
    """A gauge with a symbol, or a short word when the symbol font is missing."""
    def __init__(self, bar, glyph='', word='', size=28):
        super().__init__(valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.bar, self.value, self.warn = bar, 0.0, False
        bar.rings.append(self)
        self.area = Gtk.DrawingArea(content_width=size, content_height=size)
        self.area.set_draw_func(self.draw)
        self.set_child(self.area)
        self.text = label('glyph' if bar.symbols else 'word')
        self.text.set_halign(Gtk.Align.CENTER)
        self.text.set_valign(Gtk.Align.CENTER)
        self.add_overlay(self.text)
        self.symbol(glyph, word)

    def symbol(self, glyph, word):
        self.text.set_text(glyph if self.bar.symbols else word)

    def number(self, text):
        self.text.set_css_classes(['num'])
        self.text.set_text(text)

    def update(self, value, warn=False):
        value = max(0.0, min(1.0, value))
        if abs(value - self.value) > .004 or warn != self.warn:
            self.value, self.warn = value, warn
            self.area.queue_draw()
            self.bar.touch()

    def draw(self, _a, cr, w, h):
        if self.bar.ascii:
            return
        r = min(w, h) / 2 - 2
        cr.set_line_width(2.6)
        cr.set_line_cap(1)
        cr.set_source_rgba(*cairo_rgba(self.bar.colors['line'], .7))
        cr.arc(w/2, h/2, r, 0, 2*math.pi)
        cr.stroke()
        if self.value > 0:
            cr.set_source_rgba(*cairo_rgba(WARN if self.warn else self.bar.accent))
            cr.arc(w/2, h/2, r, -math.pi/2, -math.pi/2 + 2*math.pi*self.value)
            cr.stroke()


class Radar(Gtk.DrawingArea):
    """Every window to scale, plus the frame you are looking through."""
    W, H = (44, 52) if TALL else (150, 32)

    def __init__(self, bar):
        super().__init__(content_width=self.W, content_height=self.H, valign=Gtk.Align.CENTER,
                         tooltip_text='Radar · click to fly there, scroll to zoom, right-click for the map')
        self.bar, self.hits, self.view = bar, [], (1, 0, 0)
        self.set_cursor(Gdk.Cursor.new_from_name('pointer'))
        self.set_draw_func(self.draw)
        on_press(self, 1, self.fly)
        on_press(self, 3, lambda *_: run(AWMW, 'toggle', 'map'))
        on_scroll(self, bar.zoom_step)

    def place(self, w, h):
        """Where everything goes: ([x, y, w, h, window], ...) and the viewport's frame."""
        st, wins = self.bar.st, self.bar.windows
        self.hits = []
        if not st:
            return [], None
        box = dl.view_box(st)
        world = box
        if wins:
            b = dl.bbox(wins)
            world = (min(b[0], box[0]), min(b[1], box[1]), max(b[2], box[2]), max(b[3], box[3]))
        t = self.view = dl.map_transform((0, 0, w, h), world, pad=4)
        boxes = []
        for win in sorted(wins, key=lambda q: bool(q.get('is_focused'))):
            ww, wh = win['size']
            x, y = dl.world_to_map(win['position'][0] - ww/2, win['position'][1] + wh/2, t)
            sw, sh = max(3, ww*t[0]), max(3, wh*t[0])
            self.hits.append((win['id'], x, y, sw, sh))
            boxes.append((x, y, sw, sh, win))
        x, y = dl.world_to_map(box[0], box[3], t)
        return boxes, (x, y, (box[2]-box[0])*t[0], (box[3]-box[1])*t[0])

    def draw(self, _a, cr, w, h):
        c = self.bar.colors
        boxes, frame = self.place(w, h)
        if self.bar.ascii:
            return
        rounded_rect(cr, .5, .5, w-1, h-1, 10)
        cr.set_source_rgba(*cairo_rgba(c['raised'], .55))
        cr.fill_preserve()
        cr.clip()
        if not frame:
            return
        for x, y, sw, sh, win in boxes:
            rounded_rect(cr, x, y, sw, sh, min(2, sw/3, sh/3))
            if win.get('is_focused'):
                cr.set_source_rgba(*cairo_rgba(self.bar.accent, .95))
            else:
                cr.set_source_rgba(*cairo_rgba(c['dim'], .25 if win.get('suspended') else .62))
            cr.fill()
        rounded_rect(cr, *frame, 3)
        cr.set_source_rgba(*cairo_rgba(c['text'], .10))
        cr.fill_preserve()
        cr.set_source_rgba(*cairo_rgba(c['text'], .9))
        cr.set_line_width(1.2)
        cr.stroke()

    def fly(self, x, y):
        for wid, wx, wy, w, h in reversed(self.hits):
            if wx-1 <= x <= wx+w+1 and wy-1 <= y <= wy+h+1:
                self.bar.go(wid)
                return
        cx, cy = dl.map_to_world(x, y, self.view)
        run(ASCIIWM, 'msg', 'camera', str(round(cx)), str(round(cy)))


class App(Gtk.Button):
    """One window: its icon over a dash that stretches when focused."""
    def __init__(self, bar, win):
        super().__init__(css_classes=['app'], valign=Gtk.Align.CENTER)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        image = Gtk.Image.new_from_gicon(bar.icon(win.get('app_id') or ''))
        image.set_pixel_size(20)
        box.append(image)
        box.append(Gtk.Box(css_classes=['dash'], halign=Gtk.Align.CENTER))
        self.set_child(box)
        self.connect('clicked', lambda *_: bar.go(win['id']))

    def update(self, win):
        self.set_css_classes(['app'] + ['focused']*bool(win.get('is_focused')) + ['asleep']*bool(win.get('suspended')))
        title = ' '.join((win.get('title') or win.get('app_id') or 'Window').split())
        self.set_tooltip_text(title[:90] + ' · suspended, click to relaunch' if win.get('suspended') else lang.own(title[:90]))


class Bar:
    def __init__(self):
        self.loop = GLib.MainLoop()
        self.st, self.windows, self.apps = {}, [], {}
        self.queued, self.lock = None, threading.Lock()
        self.icons, self.player, self.cpu = {}, None, None
        self.accent, self.scene = STILL[1], STILL[0]
        self.colors, self.palette_mtime = dl.shell_palette(), self.mtime()
        self.wake, self.link_wake = threading.Event(), threading.Event()
        self.stream = None
        self.hidden, self.half_days = dl.bar_hidden(), dl.clock_12()
        self.rings, self.cards, self.menus = [], {}, {}

        win = self.win = Gtk.Window(title='AsciiWm Bar', decorated=False, resizable=False)
        families = {f.get_name() for f in win.get_pango_context().list_families()}
        self.symbols = 'Material Symbols Rounded' in families
        self.theme = Gtk.IconTheme.get_for_display(win.get_display())
        LS.init_for_window(win)
        LS.set_namespace(win, NAME.replace('.', '-'))
        LS.set_layer(win, LS.Layer.TOP)
        LS.set_exclusive_zone(win, -1)  # float over the canvas, reserve no space
        edge = getattr(LS.Edge, SIDE.upper())
        LS.set_anchor(win, edge, True)  # one edge only: the rest stays clickable
        LS.set_margin(win, edge, MARGIN)
        LS.set_keyboard_mode(win, LS.KeyboardMode.NONE)
        win.connect('close-request', lambda *_: self.loop.quit())
        self.style = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(win.get_display(), self.style,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)
        self.wanted, self.fitted, self.drawn_date = {}, None, ()
        self.icons_shown, self.wide_date = ICONS, True
        self.monitor = self.monitor_watch = None
        win.connect('realize', self.shown_on)
        self.idle = ()  # shown, but with nothing to tell: these step aside first
        row = self.row = line(8)
        lib = skin.load(ROOT / 'bar-strip.so')
        self.ascii = bool(lib) and dl.bar_ascii()
        self.skin = bar_date.Skin(lib, SOCK, self.layout_items) if lib else None
        if self.skin:
            self.skin.origin = self.corner
            stack = Gtk.Overlay(child=self.skin)
            stack.add_overlay(row)
            stack.set_measure_overlay(row, True)
            win.set_child(stack)
            press = Gtk.GestureClick(button=0, propagation_phase=Gtk.PropagationPhase.CAPTURE)
            press.connect('pressed', lambda _g, _n, x, y: self.ascii and self.skin.ping(x, y))
            stack.add_controller(press)
        else:
            win.set_child(row)
        self.restyle()
        self.centre = self.middle()
        self.links = self.connections()
        self.tools = self.toolbox()
        self.islands = (self.left(), self.tools, self.centre, self.links, self.right())
        for island in self.islands:
            row.append(island)
        self.parts = {'radar': self.radar, 'title': self.focus_button, 'apps': self.strip, 'media': self.media,
                      'stats': self.stats, 'gpu': self.gpu, 'speed': self.speed, 'volume': self.volume, 'battery': self.battery,
                      'weather': self.weather, 'wifi': self.wifi, 'bluetooth': self.bluetooth, 'awake': self.awake,
                      'updates': self.updates, 'background': self.swatch, 'date': self.date, 'mic': self.mic,
                      'brightness': self.light, 'power': self.power, **self.kit}
        self.parts['tray'] = self.tray.box
        self.want(power=True, **dict.fromkeys(self.kit, True))
        self.dress()

    # ------------------------------------------------------------ layout
    def corner(self):
        """Where the bar starts on the screen."""
        (wide, high), w, h = self.screen(), self.skin.get_width(), self.skin.get_height()
        return ({'left': MARGIN, 'right': wide - w - MARGIN}.get(SIDE, (wide - w) / 2),
                {'top': MARGIN, 'bottom': high - h - MARGIN}.get(SIDE, (high - h) / 2))

    @staticmethod
    def island(*children, spacing=4):
        box = line(spacing, css_classes=['island'], valign=Gtk.Align.CENTER)
        for child in children:
            box.append(child)
        return box

    def left(self):
        self.zoom_ring = Ring(self, size=30)
        self.zoom_button = button(self.zoom_ring, 'Zoom · click for everything / back, scroll to zoom',
                                  lambda: run(ASCIIWM, 'msg', 'action', 'zoom-to-fit'))
        on_scroll(self.zoom_button, self.zoom_step)
        self.radar = Radar(self)
        return self.island(self.zoom_button, self.radar)

    def toolbox(self):
        self.kit = {}
        for name, glyph, word, tip, action in (
                ('launcher', 'apps', 'APPS', 'Apps · click again to close', lambda: self.menu('launcher', ROOT / 'launch', 'alt+d')),
                ('picker', 'widgets', 'ADD', 'All widgets · open or hide one', lambda: self.menu('picker', AWMW, 'pick')),
                ('snip', 'screenshot_region', 'SNIP', 'Screenshot · drag an area, right-click for the whole view',
                 lambda: start(AWM, 'snip')),
                ('record', 'videocam', 'REC', '', self.film),
                ('clipboard', 'content_paste', 'CLIP', 'Clipboard history', None),
                ('ocr', 'document_scanner', 'TEXT', 'Read text from the screen', None),
                ('colors', 'colorize', 'HUE', 'Pick colours from the screen', None),
                ('notes', 'edit_note', 'NOTE', 'Notes', None),
                ('calc', 'calculate', 'CALC', 'Calculator', None),
                ('zen', 'filter_center_focus', 'ZEN', 'Focus mode · dim every other window',
                 lambda: self.act(lambda: subprocess.run([AWM, 'zen'], env=dict(CHILD_ENV, ASCIIWM_SOCKET=SOCK), timeout=15,
                                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)))):
            text = label('glyph' if self.symbols else 'word', glyph if self.symbols else word)
            self.kit[name] = button(text, tip, action or self.card(name), 'tool')
            if action is None:
                self.cards[name] = self.kit[name]
        on_press(self.kit['snip'], 3, lambda *_: run(AWM, 'shot', '--copy'))
        self.pairs = Pairs(list(self.kit.values())) if TALL else None
        return self.island(*([self.pairs] if TALL else self.kit.values()), spacing=0)

    @staticmethod
    def card(name):
        return lambda: run(AWMW, 'toggle', name)

    def menu(self, name, *cmd):
        """A list that closes when its button is clicked again."""
        old = self.menus.pop(name, None)
        if old and old.poll() is None:
            try:
                os.killpg(old.pid, signal.SIGTERM)
            except OSError:
                pass
            return
        self.menus[name] = start(*cmd)

    def film(self):
        start(AWM, 'record')
        GLib.timeout_add(900, lambda: self.wake.set() or False)

    def middle(self):
        self.app_name, self.app_title = label('sub', chars=20), label('main', chars=20)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        text.append(self.app_name)
        text.append(self.app_title)
        self.focus_button = button(text, 'Fit the focused window', lambda: run(AWM, 'fit'))
        self.strip = line(2)
        self.more = button(label('main'), 'Every window · Mission Control',
                           lambda: run(AWMW, 'toggle', 'mission'))
        return self.island(self.focus_button, self.strip, self.more)

    def connections(self):
        toggle = self.card
        self.sky_glyph = label('glyph' if self.symbols else 'word')
        self.sky_text = label('main')
        sky = line(0 if TALL else 4)
        sky.append(self.sky_glyph)
        sky.append(self.sky_text)
        self.weather = button(sky, '', toggle('weather'))
        self.down, self.up = label('num'), label('num')
        speed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        for lab in (self.down, self.up):
            lab.set_width_chars(6)
            speed.append(lab)
        self.speed = button(speed, '', toggle('network'))
        self.wifi_ring = Ring(self, 'wifi', 'WIFI')
        self.wifi = button(self.wifi_ring, '', toggle('wifi'))
        self.bt_ring = Ring(self, 'bluetooth', 'BT')
        self.bluetooth = button(self.bt_ring, '', toggle('bluetooth'))
        self.awake_ring = Ring(self, 'coffee', 'WAKE')
        self.awake = button(self.awake_ring, '', lambda: self.act(self.flip_awake))
        self.up_ring = Ring(self)
        self.updates = button(self.up_ring, '', toggle('updates'))
        self.cards.update(weather=self.weather, network=self.speed, wifi=self.wifi, bluetooth=self.bluetooth,
                          updates=self.updates)
        self.tray = tray.Tray(self, line(1), SIDE)
        self.link_parts = (self.tray.box, self.weather, self.speed, self.wifi, self.bluetooth, self.awake, self.updates)
        for w in self.link_parts:
            w.set_visible(False)
        return self.island(*self.link_parts, spacing=2)

    @staticmethod
    def canvas_pid():
        try:
            return dl._peer_pid(Path(SOCK))
        except OSError:
            return None

    def flip_awake(self):
        dd.keep_awake(not dd.awake_pid(), self.canvas_pid())

    def right(self):
        self.media_ring = Ring(self, 'music_note', 'PLAY')
        self.media_text = label('main', chars=16)
        media = line(6)
        media.append(self.media_ring)
        if not TALL:
            media.append(self.media_text)
        self.media = button(media, '', lambda: self.play('play-pause'))
        on_press(self.media, 3, lambda *_: self.play('next'))
        self.media.set_visible(False)

        self.cpu_ring = Ring(self, 'memory', 'CPU')
        self.ram_ring = Ring(self, 'memory_alt', 'RAM')
        stats = line(2 if TALL else 5)
        stats.append(self.cpu_ring)
        stats.append(self.ram_ring)
        self.stats = button(stats, '', lambda: run(AWMW, 'toggle', 'sysmon'))
        self.gpu_ring = Ring(self, 'developer_board', 'GPU')
        self.gpu = button(self.gpu_ring, '', self.card('thermal'))
        self.gpu.set_visible(False)
        self.vol_ring = Ring(self, 'volume_up', 'VOL')
        self.volume = button(self.vol_ring, '', self.mute)
        on_scroll(self.volume, lambda up: self.act(lambda: dd.change('louder' if up else 'quieter')))
        self.volume.set_visible(False)
        self.mic_ring = Ring(self, 'mic', 'MIC')
        self.mic = button(self.mic_ring, '', self.mute_mic)
        self.light_ring = Ring(self, 'brightness_6', 'LUX')
        self.light = button(self.light_ring, '', self.card('quick'))
        on_scroll(self.light, lambda up: self.act(lambda: dd.change('brighter' if up else 'dimmer')))
        self.bat_ring = Ring(self, 'battery_full', 'BAT')
        self.battery = button(self.bat_ring, '', lambda: run(AWMW, 'toggle', 'thermal'))
        self.battery.set_visible(False)
        self.swatch = button(Gtk.Box(css_classes=['swatch'], valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER),
                             '', lambda: run(AWM, 'bg', 'cycle'))
        for w in (self.mic, self.light):
            w.set_visible(False)
        self.power = button(label('glyph' if self.symbols else 'word', 'power_settings_new' if self.symbols else 'OFF'),
                            'Lock, log out, sleep, restart, shut down', self.card('power'))
        self.time, self.date = label('clock'), label('sub')
        clock = line(2 if TALL else 7)
        clock.append(self.time)
        clock.append(self.date)
        gear = label('glyph' if self.symbols else 'main', 'tune' if self.symbols else '⚙')
        day = button(clock, 'Calendar', self.card('calendar'))
        gear = button(gear, 'Settings', self.card('settings'))
        self.cards.update(sysmon=self.stats, quick=self.light, thermal=self.battery, power=self.power,
                          calendar=day, settings=gear)
        return self.island(self.media, self.stats, self.gpu, self.volume, self.mic, self.light, self.battery, self.swatch,
                           day, gear, self.power, spacing=2)

    # ------------------------------------------------------------ actions
    def go(self, wid):
        win = next((w for w in self.windows if w['id'] == wid), None)
        if win and win.get('suspended'):
            run(ASCIIWM, 'msg', 'relaunch', '--id', wid)
        elif win:
            run(AWM, 'fit', '--id', wid)

    def zoom_step(self, closer):
        run(ASCIIWM, 'msg', 'action', 'zoom-in' if closer else 'zoom-out')

    def act(self, change):
        def work():
            change()
            self.wake.set()
            self.link_wake.set()
        threading.Thread(target=work, daemon=True).start()

    def play(self, action):
        self.act(lambda: dd.playback(self.player, action))

    def mute_mic(self):
        def flip():
            now = dd.audio(dd.MIC)
            if now:
                dd.change('mic', not now[1])
        self.act(flip)

    def mute(self):
        def flip():
            now = dd.audio(dd.SINK)
            if now:
                dd.change('speaker', not now[1])
        self.act(flip)

    # ------------------------------------------------------------ looks
    @staticmethod
    def mtime():
        try:
            return SHELL_COLORS.stat().st_mtime
        except OSError:
            return 0

    def restyle(self):
        self.style.load_from_string(css(self.colors, self.accent) +
                                    (ascii_css(self.colors, self.accent) if self.ascii else '') +
                                    (tall_css() if TALL else ''))
        if self.skin:
            c = self.colors
            self.skin.colours(self.accent, c['text'], c['dim'], c['line'], c['bg'], c['raised'])
            self.skin.touch()
        if hasattr(self, 'time'):
            for area in (self.radar, *(r.area for r in self.rings)):
                area.queue_draw()

    def dress(self):
        """Characters or the plain look, as chosen in Settings."""
        if self.skin:
            self.skin.switch(self.ascii)
        self.time.set_opacity(0 if self.ascii else 1)
        self.tell_time()
        self.restyle()

    def touch(self):
        if self.ascii:
            self.skin.touch()

    def layout_items(self, area):
        """Everything the character painter has to know, in its own coordinates."""
        Item, c = skin.Item, self.colors

        def bounds(w):
            ok, b = w.compute_bounds(area)
            return (b.get_x(), b.get_y(), b.get_width(), b.get_height()) if ok and w.get_mapped() else None

        found = skin.island_items(self.islands, area, lambda w: .12 if w is self.time or w is self.date and self.drawn_date else .20)
        for ring in self.rings:
            b = bounds(ring.area)
            if b:
                found.append(Item(skin.QUIET, 0, *b, .16))
                found.append(Item(skin.GAUGE, 0, *b, ring.value, skin.rgb(WARN if ring.warn else self.accent)))
        b = self.radar.get_visible() and bounds(self.radar)
        if b:
            found.append(Item(skin.QUIET, 0, *b, .45))
            boxes, frame = self.radar.place(b[2], b[3])
            for x, y, w, h, win in boxes:
                on, asleep = bool(win.get('is_focused')), bool(win.get('suspended'))
                found.append(Item(skin.BOX, on + 2*asleep, b[0]+x, b[1]+y, w, h, 0,
                                  skin.rgb(self.accent if on else c['dim'])))
            if frame:
                found.append(Item(skin.FRAME, 0, b[0]+frame[0], b[1]+frame[1], *frame[2:]))
        b = bounds(self.time)
        if b:
            lines = self.time.get_text().split('\n')  # hours over minutes where the bar stands
            for n, text in enumerate(lines):
                high = b[3] / len(lines)
                left = b[0] + (max(0, (b[2] - self.skin.lib.strip_clock_width(text.encode())) / 2 - 1) if TALL else 0)
                found.append(Item(skin.CLOCK, 0, left, b[1] + n*high, b[2], high, 0, skin.rgb(c['text']), text.encode()))
        b = self.drawn_date and bounds(self.date)
        found.extend(area.date_items(self.drawn_date, b, c['text'], self.accent))
        return found

    def icon(self, app_id):
        """The launcher's icon for a window: by desktop id, then WM class, then name."""
        key = app_id.lower()
        if key not in self.icons:
            found, best = None, 9
            for app in Gio.AppInfo.get_all():
                gicon, ident = app.get_icon(), (app.get_id() or '').lower().removesuffix('.desktop')
                if not gicon or not self.theme.has_gicon(gicon):
                    continue
                exe = os.path.basename(app.get_executable() or '').lower()
                line = (app.get_commandline() or '').lower()
                rank = (0 if ident == key else 1 if (app.get_startup_wm_class() or '').lower() == key else
                        2 if ident.rsplit('.', 1)[-1] == key else 3 if exe == key else
                        4 if key == 'terminal64.exe' and 'mt5.lnk' in line else
                        4 if key == 'metaeditor64.exe' and 'metaeditor.lnk' in line else 9)
                if rank < best:
                    found, best = gicon, rank
            self.icons[key] = found or Gio.ThemedIcon.new_from_names([key, 'application-x-executable'])
        return self.icons[key]

    # ------------------------------------------------------------ canvas state
    def follow(self):
        """Read pushed snapshots. Only the newest one waiting gets drawn."""
        env = dict(os.environ, ASCIIWM_SOCKET=SOCK)
        while Path(SOCK).is_socket():
            try:
                self.stream = subprocess.Popen([ASCIIWM, 'msg', '--json', 'subscribe'], env=env, text=True,
                                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL)
                for line in self.stream.stdout:
                    try:
                        st = json.loads(line)['State']
                    except (ValueError, KeyError, TypeError):
                        continue
                    with self.lock:
                        idle, self.queued = self.queued is None, st
                    if idle:
                        GLib.idle_add(self.newest)
                self.stream.wait()
            except OSError:
                pass
            time.sleep(1)
        GLib.idle_add(self.loop.quit)

    def newest(self):
        with self.lock:
            st, self.queued = self.queued, None
        if st:
            self.show(st)
        return False

    def show(self, st):
        self.st = st
        self.windows = sorted((w for w in st.get('windows', []) if not w.get('is_widget') and w.get('size')
                               and not (w.get('app_id') or '').startswith('awm-')), key=lambda w: w['id'])
        zoom = dl.zoom(st)
        # Log scale: each scroll step turns the ring by the same amount.
        self.zoom_ring.update(math.log(max(zoom, .03)/.03) / math.log(1/.03))
        self.zoom_ring.number(f'{zoom*100:.0f}')
        self.radar.queue_draw()
        self.scene, accent = next((SCENES[n] for n in st.get('layers', []) if n in SCENES), STILL)
        if accent != self.accent:
            self.accent = accent
            self.restyle()
        self.swatch.set_tooltip_text(f'Background · {self.scene} · click for the next one')

        open_now = {w.get('app_id') for w in st.get('windows', [])} | set(st.get('layers', []))
        for card, b in self.cards.items():
            lit(b, 'awm-' + card in open_now)
        lit(self.gpu, 'awm-thermal' in open_now)  # the battery opens the same card
        self.want(radar=True, title=not TALL, stats=True, apps=True, background=True, date=True)
        focused = next((w for w in self.windows if w.get('is_focused')), None)
        name = (focused.get('app_id') or 'Window') if focused else 'AsciiWm'
        self.app_name.set_text(lang.own(name.removesuffix('.exe').rsplit('.', 1)[-1]))
        self.app_title.set_text(lang.own(' '.join((focused.get('title') or name).split())) if focused else 'Canvas')

        shown = self.windows[:MOST_ICONS]
        if focused and focused not in shown:
            shown[-1] = focused
        ids = [w['id'] for w in shown]
        if ids != list(self.apps):
            for b in self.apps.values():
                self.strip.remove(b)
            self.apps = {w['id']: self.apps.get(w['id']) or App(self, w) for w in shown}
            for b in self.apps.values():
                self.strip.append(b)
        for w in shown:
            self.apps[w['id']].update(w)
        self.show_icons(self.icons_shown)
        self.touch()
        self.fit()

    # ------------------------------------------------------------ what fits
    def want(self, **parts):
        self.wanted.update((name, bool(on)) for name, on in parts.items())

    def show_icons(self, count):
        """The first windows, always with the focused one among them; the rest is a number."""
        self.icons_shown = count
        ids = list(self.apps)[:count]
        focused = next((w['id'] for w in self.windows if w.get('is_focused')), None)
        if ids and focused in self.apps and focused not in ids:
            ids[-1] = focused
        for wid, b in self.apps.items():
            b.set_visible(wid in ids)
        extra = len(self.windows) - len(ids)
        self.more.get_child().set_text(f'+{extra}')
        self.more.set_visible(extra > 0 and 'apps' not in self.hidden)

    def screen(self):
        """Size of the screen the bar hangs on. That need not be the one in use, and the canvas does not
        tell when it changes, so the monitor is asked."""
        if self.monitor and self.monitor.is_valid():
            at = self.monitor.get_geometry()
            if at.width > 0 and at.height > 0:
                return at.width, at.height
        return dl.viewport(self.st)

    def on_monitor(self, _surface, monitor):
        if self.monitor:
            self.monitor.disconnect(self.monitor_watch)
        self.monitor = monitor
        self.monitor_watch = monitor.connect('notify::geometry', lambda *_: self.fit())
        self.fit()

    def shown_on(self, *_):
        self.win.get_surface().connect('enter-monitor', self.on_monitor)

    def fit(self):
        """Show what is wanted, let the least important parts give way until the bar fits its screen,
        then fill what is left over with the best of those."""
        room = self.screen()[1 if TALL else 0] - 2*MARGIN
        wanted = {name for name, on in self.wanted.items() if on and name not in self.hidden}
        key = (room, frozenset(wanted), len(self.windows), self.date.get_text(), self.sky_text.get_text(), self.ascii,
               self.idle)
        self.touch()
        fits = lambda: self.row.measure(self.row.get_orientation(), -1)[1] <= room  # noqa: E731
        if key == self.fitted and fits():  # a longer title or speed can outgrow it too
            return
        self.fitted = key
        gone, most = [], min(len(self.apps), MOST_ICONS)
        self.arrange(wanted, gone)
        for step in making_room(self.idle):
            if fits():
                break
            if step not in gone and (step == 'wide date' or step in wanted or isinstance(step, int) and step < most):
                gone.append(step)
                self.arrange(wanted, gone)
        if gone and fits():
            for step in gone[-2::-1]:  # without the last one it did not fit
                trial = [g for g in gone if g != step]
                self.arrange(wanted, trial)
                if fits():
                    gone = trial
            self.arrange(wanted, gone)
        if 'apps' in wanted and self.icons_shown < most and not any(isinstance(g, int) for g in gone):
            while self.icons_shown < most and fits():
                self.show_icons(self.icons_shown + 1)
            if not fits():
                self.show_icons(self.icons_shown - 1)

    def arrange(self, wanted, gone):
        shown = wanted.difference(gone)
        self.draw_date(room='wide date' not in gone)
        self.show_icons(min([ICONS, *(g for g in gone if isinstance(g, int))]))
        for name, w in self.parts.items():
            w.set_visible(name in shown)
        self.strip.set_visible('apps' in shown and self.icons_shown > 0 and bool(self.apps))
        if self.pairs:
            self.pairs.arrange()
        self.links.set_visible(any(w.get_visible() for w in self.link_parts))
        self.tools.set_visible(any(w.get_visible() for w in self.kit.values()))
        self.centre.set_visible(any(w.get_visible() for w in (self.focus_button, self.strip, self.more)))

    # ------------------------------------------------------------ connections
    def refresh_stores(self):
        """Keep weather and the update count current, but only once their card has been used."""
        folder, now = dl.awm_state(), time.time()
        known = dl.read_json(folder / 'weather.json', {}) or {}
        if known.get('place') and 'weather' not in self.hidden and now - known.get('time', 0) > 1800:
            data = dd.forecast(known['place'])
            fresh = dl.read_json(folder / 'weather.json', {}) or {}
            if data and fresh.get('place') == known['place']:
                dl.write_json(folder / 'weather.json', {**fresh, 'data': data, 'time': int(now)})
        known = dl.read_json(folder / 'updates.json', {}) or {}
        if known.get('time') and 'updates' not in self.hidden and now - known['time'] > 6*3600:
            rows = gadgets.updates()
            if rows is not None:
                dl.write_json(folder / 'updates.json', {'time': int(now), 'rows': rows})

    def outside(self):
        """Slow, sometimes offline lookups, away from the three second poll."""
        while True:
            try:
                self.refresh_stores()
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
            time.sleep(300)

    def link_poll(self):
        turn, last, wifi, bt, cable = 0, None, None, None, False
        while True:
            if turn % 4 == 0:
                wifi, bt, cable = dd.wifi(), dd.bluetooth(), dd.wired()
                try:
                    dd.awake_again(self.canvas_pid())
                except OSError:
                    pass
            now, total = time.monotonic(), dd.traffic()
            speed = tuple(max(0, a-b)/(now-last[0]) for a, b in zip(total, last[1])) if last else (0, 0)
            last = now, total
            known = dl.read_json(dl.awm_state() / 'weather.json', {}) or {}
            pending = dl.read_json(dl.awm_state() / 'updates.json', {}) or {}
            waiting = (pending.get('rows') or []) if pending.get('time') else None
            GLib.idle_add(self.link_show, wifi, bt, cable, speed, known, waiting, bool(dd.awake_pid()))
            turn += 1
            self.link_wake.wait(3)
            self.link_wake.clear()

    def link_show(self, wifi, bt, cable, speed, known, waiting, awake):
        active = next((n for n in (wifi or {}).get('networks', []) if n['active']), None)
        self.want(wifi=wifi is not None or cable, bluetooth=bt is not None, speed=speed, weather=True,
                  awake=True, updates=CAN_UPDATE)
        if active and not cable:
            self.wifi_ring.symbol('wifi', 'WIFI')
            self.wifi_ring.update(active['signal']/100, active['signal'] < 25)
            self.wifi.set_tooltip_text(f'{active["ssid"]} · signal {active["signal"]}%')
        else:
            on = bool(wifi and wifi['on'])
            self.wifi_ring.symbol('lan' if cable else 'wifi_find' if on else 'wifi_off', 'LAN' if cable else 'OFF')
            self.wifi_ring.update(1 if cable else 0)
            self.wifi.set_tooltip_text('Wired network' if cable else 'Wi-Fi · not connected' if on else 'Wi-Fi is off')
        if bt is not None:
            live = [d for d in bt['devices'] if d['connected']]
            level = next((d['battery'] for d in live if d['battery'] is not None), None)
            self.bt_ring.symbol('bluetooth_connected' if live else 'bluetooth' if bt['on'] else 'bluetooth_disabled',
                                'BT' if bt['on'] else 'OFF')
            self.bt_ring.update(0 if not live else 1 if level is None else level/100, level is not None and level <= 20)
            self.bluetooth.set_tooltip_text(lang.own(' · '.join(
                d['name'] + (f' {d["battery"]}%' if d['battery'] is not None else '') for d in live)) or
                ('Bluetooth · nothing connected' if bt['on'] else 'Bluetooth is off'))
        if speed:
            self.down.set_text('↓ ' + dd.rate(speed[0]))
            self.up.set_text('↑ ' + dd.rate(speed[1]))
            self.speed.set_tooltip_text('Download and upload per second · click for the stability test')
        data = known.get('data')
        if data:
            now = data['now']
            text, glyph = dd.sky(now['code'], now['day'])
            self.sky_glyph.set_visible(self.symbols)
            self.sky_glyph.set_text(glyph)
            self.sky_text.set_text(dd.degrees(now['temp'], known.get('unit', 'C')))
            self.weather.set_tooltip_text(f'{text} · {known["place"]["name"]}')
        else:
            self.sky_glyph.set_visible(self.symbols)
            self.sky_glyph.set_text('partly_cloudy_day')
            self.sky_text.set_text('…' if known.get('place') else 'city?')
            self.weather.set_tooltip_text('Weather · waiting for the forecast' if known.get('place') else
                                          'Weather · click and type your city')
        self.idle = (() if data else ('weather',)) + (() if waiting else ('updates',))
        self.awake_ring.update(1 if awake else 0)
        self.awake.set_tooltip_text('Staying awake · click to allow sleep again' if awake else
                                    'Keep awake · click to hold off lock, screen-off and sleep')
        if waiting:
            self.up_ring.number(str(len(waiting)) if len(waiting) < 1000 else '1k')
            self.updates.set_tooltip_text(f'{len(waiting)} updates waiting')
        else:
            self.up_ring.text.set_css_classes(['glyph' if self.symbols else 'word'])
            self.up_ring.symbol('update' if waiting is None else 'check', 'NEW?' if waiting is None else 'OK')
            self.updates.set_tooltip_text('Updates · click to check for the first time' if waiting is None else
                                          'Everything is up to date')
        self.fit()
        return False

    # ------------------------------------------------------------ system
    def poll(self):
        media, light, turn, card = None, None, 0, dd.Graphics()
        while True:
            if turn % 2 == 0 or self.wake.is_set():
                media, light = dd.track(self.player), dd.backlight()
            self.wake.clear()
            GLib.idle_add(self.system, dd.cpu_times(), dd.memory(), dd.battery(), dd.audio(dd.SINK), media,
                          dd.audio(dd.MIC), light, dd.recording(), (RUNTIME / ZEN_MARK).exists(),
                          None if 'gpu' in self.hidden else card.look(time.monotonic()))
            turn += 1
            self.wake.wait(3)

    def system(self, cpu, ram, battery, audio, media, mic, light, filming, zen, gpu):
        self.want(mic=mic, brightness=light is not None)
        if mic:
            self.mic_ring.symbol('mic_off' if mic[1] else 'mic', 'OFF' if mic[1] else 'MIC')
            self.mic_ring.update(1 if mic[1] else mic[0]/100, mic[1])
            self.mic.set_tooltip_text('Microphone is muted · click to unmute' if mic[1] else
                                      f'Microphone is on, {mic[0]}% · click to mute')
        if light is not None:
            self.light_ring.update(light/100)
            self.light.set_tooltip_text(f'Brightness {light}% · scroll to change, click for more')
        lit(self.kit['record'], filming, 'hot')
        self.kit['record'].set_tooltip_text('Recording · click to stop and save' if filming else
                                            'Record the canvas · saved in Videos/AsciiWm, no sound')
        lit(self.kit['zen'], zen)
        if self.cpu and cpu and cpu[1] > self.cpu[1]:
            busy = 1 - (cpu[0]-self.cpu[0]) / (cpu[1]-self.cpu[1])
            self.cpu_ring.update(busy, busy > .9)
            self.stats.set_tooltip_text(f'CPU {busy*100:.0f}% · memory {(ram or 0)*100:.0f}%')
        self.cpu = cpu
        self.ram_ring.update(ram or 0, (ram or 0) > .9)
        self.want(gpu=gpu)
        if gpu:  # the ring is the busiest card; the words tell about every one
            self.gpu_ring.update(max(card['busy'] or 0 for card in gpu), any((card['heat'] or 0) >= 87 for card in gpu))
            self.gpu.set_tooltip_text('\n'.join(map(dd.gpu_text, gpu)))
        self.want(volume=audio)
        if audio:
            level, muted = audio
            self.vol_ring.symbol('volume_off' if muted else 'volume_down' if level < 40 else 'volume_up',
                                 'MUTE' if muted else 'VOL')
            self.vol_ring.update(0 if muted else level/100)
            self.volume.set_tooltip_text(f'Volume {level}%' + (' · muted' if muted else '') + ' · scroll, click to mute')
        self.want(battery=battery)
        if battery:
            pct, plugged = battery
            self.bat_ring.symbol('bolt' if plugged else 'battery_full', 'BAT')
            self.bat_ring.update(pct/100, pct <= 20 and not plugged)
            self.battery.set_tooltip_text(f'Battery {pct}%' + (' · plugged in' if plugged else ''))
        _, self.player, fields = media
        self.want(media=fields and fields[4])
        self.fit()
        if fields:
            playing, length = fields[0] == 'Playing', dd.duration(fields[2])
            self.media_ring.symbol('pause' if playing else 'play_arrow', 'STOP' if playing else 'PLAY')
            self.media_ring.update(dd.duration(fields[1])/length if length else 0)
            self.media_text.set_text(lang.own(fields[4]))
            self.media.set_tooltip_text(' · '.join(filter(None, [fields[4], fields[3]]))[:90] +
                                        '\nclick to play or pause, right-click for the next one')
        if self.mtime() != self.palette_mtime:
            self.colors, self.palette_mtime = dl.shell_palette(), self.mtime()
            self.restyle()
        return False

    # ------------------------------------------------------------ remembered session
    def move(self):
        """Another edge needs another shape. Same process, so whoever started the bar still knows it."""
        if self.stream and self.stream.poll() is None:
            self.stream.terminate()
        os.execve(sys.executable, [sys.executable] + sys.argv, CHILD_ENV)

    def prefs_changed(self, *_):
        if dl.bar_side() != SIDE:
            self.move()
        hidden, chosen = dl.bar_hidden(), bool(self.skin) and dl.bar_ascii()
        if chosen != self.ascii:
            self.ascii, self.fitted = chosen, None
            self.dress()
            self.fit()
        if dl.clock_12() != self.half_days:
            self.half_days = dl.clock_12()
            self.tell_time()
            self.fit()
        if hidden != self.hidden:
            self.hidden = hidden
            self.show(self.st)
            self.wake.set()
            self.link_wake.set()

    def spoken(self):
        """Another language: other widths, and texts made from parts."""
        self.fitted = None
        self.tell_time()
        self.show(self.st)
        self.wake.set()
        self.link_wake.set()

    def remember(self):
        """After AsciiWm restarts, bring widgets and the Alt+1-4 places back; then keep both on record."""
        try:
            marker = RUNTIME / 'awm' / f'session-{dl._peer_pid(Path(SOCK))}'
        except OSError:
            return
        saved = dl.read_json(dl.session_path(), {})
        saved = saved if isinstance(saved, dict) else {}
        if not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            if dl.prefs().get('reopen', True):
                self.reopen(saved)
        last = None
        while Path(SOCK).is_socket():
            marks = ((dl.canvas_json('bookmark') or {}).get('Ok') or {}).get('Bookmarks')
            if marks is not None:
                now = {'widgets': dl.session_widgets(self.st), 'places': marks}
                # Written only once it has settled, so a shutdown closing cards one by one is not recorded.
                if now == last and now != saved:
                    dl.write_json(dl.session_path(), now)
                    saved = now
                last = now
            time.sleep(4)

    def reopen(self, saved):
        env = dict(CHILD_ENV, ASCIIWM_SOCKET=SOCK)
        for name, at in (saved.get('places') or {}).items():
            if isinstance(at, list) and len(at) == 2:
                dl.canvas_msg('bookmark', str(name), str(at[0]), str(at[1]))
        for name, at in (saved.get('widgets') or {}).items():
            if name != 'hud' and name not in dl.WIDGET_NAMES:
                continue
            try:
                subprocess.run([AWMW, 'open', name], env=env, timeout=15, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                continue
            win = dl.widget_running(name)
            if win and at:
                dl.canvas_msg('move', '--id', str(win['id']), str(at[0]), str(at[1]))

    def tell_time(self):
        now = dl.clock_text()
        if TALL:
            now = now.replace(':', '\n').replace(' ', '\n')
        self.time.set_text(now)
        # Drawn from characters, the clock is bigger than the words it stands in for.
        lines = now.split('\n')  # hours over minutes, and AM or PM, where the bar stands
        wide = max(self.skin.lib.strip_clock_width(part.encode()) for part in lines) if self.ascii else 0
        self.time.set_size_request(round(wide) + 3 if wide else -1, 29*len(lines) if self.ascii and TALL else -1)
        self.date.set_text(lang.strftime('%a\n%d\n%b' if TALL else '%a %d %b'))
        self.draw_date()
        self.touch()

    def draw_date(self, room=None):
        """Characters for the date too, unless the bar is short of room or its letters are not among them."""
        room = self.wide_date = self.wide_date if room is None else room
        wide, self.drawn_date = 0, ()
        if self.ascii and room and not TALL:
            wide, self.drawn_date = bar_date.layout(self.skin.lib, self.date.get_text(), lang.now,
                                                    self.date.get_scale_factor())
        self.date.set_opacity(0 if wide else 1)
        self.date.set_size_request(round(wide) + 3 if wide else -1, -1)

    def tick(self):
        self.tell_time()
        self.fit()  # another day or minute can be wider
        GLib.timeout_add(int((60 - time.time() % 60) * 1000) + 40, self.tick)
        return False

    def run(self):
        try:
            from gi.repository import GLibUnix
            watch = GLibUnix.signal_add
        except (ImportError, AttributeError):
            watch = GLib.unix_signal_add
        watch(GLib.PRIORITY_HIGH, signal.SIGTERM, self.loop.quit)
        lang.changed(self.spoken)
        self.show(dl.state() or {})
        self.tick()
        self.win.present()
        self.prefs_file = Gio.File.new_for_path(str(dl.prefs_path())).monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
        self.prefs_file.connect('changed', self.prefs_changed)
        for work in (self.follow, self.poll, self.remember, self.link_poll, self.outside):
            threading.Thread(target=work, daemon=True).start()
        self.loop.run()
        if self.stream and self.stream.poll() is None:
            self.stream.terminate()


if __name__ == '__main__':
    GLib.set_prgname(NAME)
    Gtk.init()
    if not LS.is_supported():
        sys.exit('AsciiWm bar needs gtk4-layer-shell')
    lang.follow(mirror=False)
    Bar().run()
