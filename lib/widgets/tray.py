"""StatusNotifier tray for the bar. Stay on the bus selected by launch.

A login may already have a watcher (e.g. kded); the private canvas usually
has none. Join the existing one as a host, or supply the watcher ourselves.
Nothing here needs an app to have a window or the bar to know its PID.
"""
import os
from pathlib import Path

from gi.repository import Gdk, Gio, GLib, Gtk, Pango

import lang

WATCHER = 'org.kde.StatusNotifierWatcher'
PATH = '/StatusNotifierWatcher'
ITEM = 'org.kde.StatusNotifierItem'
MENU = 'com.canonical.dbusmenu'
PROPS = 'org.freedesktop.DBus.Properties'
REGISTERED = 'RegisteredStatusNotifierItems'
V = GLib.Variant
INFO = Gio.DBusNodeInfo.new_for_xml('''
<node><interface name="org.kde.StatusNotifierWatcher">
  <method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
  <method name="RegisterStatusNotifierHost"><arg type="s" direction="in"/></method>
  <property name="RegisteredStatusNotifierItems" type="as" access="read"/>
  <property name="IsStatusNotifierHostRegistered" type="b" access="read"/>
  <property name="ProtocolVersion" type="i" access="read"/>
  <signal name="StatusNotifierItemRegistered"><arg type="s"/></signal>
  <signal name="StatusNotifierItemUnregistered"><arg type="s"/></signal>
  <signal name="StatusNotifierHostRegistered"/>
</interface></node>''')


def call(bus, name, path, interface, method, args=None, done=None, reply=None):
    """An unresponsive or disappearing application must never stall the bar."""
    def finish(conn, result):
        try:
            value = conn.call_finish(result)
        except GLib.Error:
            value = None
        if done:
            done(value)
    bus.call(name, path, interface, method, args, GLib.VariantType.new(reply) if reply else None,
             Gio.DBusCallFlags.NO_AUTO_START, 2000, None, finish)


def address(service, sender=''):
    # AppIndicators give just their path; Qt typically gives just a bus name.
    name, _, suffix = service.partition('/')
    name = name or sender
    path = '/' + suffix if '/' in service else '/StatusNotifierItem'
    if Gio.dbus_is_name(name) and GLib.Variant.is_object_path(path):
        return name + path


class Watcher:
    """The watcher always has at least one host: this bar."""
    def __init__(self, bus):
        self.bus, self.names = bus, {}
        self.obj = bus.register_object(PATH, INFO.interfaces[0], self.register, self.get, None)
        bus.emit_signal(None, PATH, WATCHER, 'StatusNotifierHostRegistered', None)

    def get(self, _bus, _sender, _path, _iface, key):
        return {REGISTERED: V('as', list(self.names)), 'IsStatusNotifierHostRegistered': V('b', True),
                'ProtocolVersion': V('i', 0)}[key]

    def changed(self, key, action):
        self.bus.emit_signal(None, PATH, WATCHER, 'StatusNotifierItem' + action, V('(s)', (key,)))
        self.bus.emit_signal(None, PATH, PROPS, 'PropertiesChanged',
                             V('(sa{sv}as)', (WATCHER, {REGISTERED: V('as', list(self.names))}, [])))

    def register(self, bus, sender, _path, _iface, method, args, invocation):
        if method == 'RegisterStatusNotifierHost':
            invocation.return_value(None)
            return
        key = address(args[0], sender)
        if not key:
            invocation.return_dbus_error('org.freedesktop.DBus.Error.InvalidArgs', 'Invalid tray address')
            return
        name = key.split('/')[0]

        def owner(result):
            if not result or result[0] != sender:
                invocation.return_dbus_error('org.freedesktop.DBus.Error.AccessDenied', 'Not the item owner')
                return
            if key not in self.names:
                self.names[key] = Gio.bus_watch_name_on_connection(bus, name, Gio.BusNameWatcherFlags.NONE,
                                                                   None, lambda *_: self.remove(key))
                self.changed(key, 'Registered')
            invocation.return_value(None)
        call(bus, 'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
             'GetNameOwner', V('(s)', (name,)), owner, '(s)')

    def remove(self, key):
        if key in self.names:
            Gio.bus_unwatch_name(self.names.pop(key))
            self.changed(key, 'Unregistered')


def pixmap(images):
    """SNI sends network-order ARGB. Keep pixel data out of Python lists."""
    choices = []
    for n in range(min(64, images.n_children())):
        entry = images.get_child_value(n)
        w, h = entry[0], entry[1]
        data = entry.get_child_value(2)
        if 0 < w <= 1024 and 0 < h <= 1024 and data.get_size() == 4*w*h:
            choices.append((w, h, data))
    if choices:
        w, h, data = min(choices, key=lambda e: abs(e[0] - 36))
        return Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.A8R8G8B8, data.get_data_as_bytes(), 4*w)


def icon(image, props, prefix):
    name = props.lookup_value(prefix + 'Name', GLib.VariantType.new('s'))
    if name and name.get_string():
        name = name.get_string()
        folder = props.lookup_value('IconThemePath', GLib.VariantType.new('s'))
        if name.startswith('/'):
            files = [Path(name)]
        elif folder and folder.get_string().startswith('/') and '/' not in name:
            files = [Path(folder.get_string()) / (name + ext) for ext in ('', '.png', '.svg')]
        else:
            files = []
        for path in files:
            try:
                if path.is_file() and path.stat().st_size <= 4*1024*1024:
                    image.set_from_file(str(path))
                    return True
            except OSError:
                pass
        if Gtk.IconTheme.get_for_display(image.get_display()).has_icon(name):
            image.set_from_icon_name(name)
            return True
    images = props.lookup_value(prefix + 'Pixmap', GLib.VariantType.new('a(iiay)'))
    texture = pixmap(images) if images is not None else None
    if texture:
        image.set_from_paintable(texture)
        return True
    return False


class Item:
    def __init__(self, tray, key):
        self.tray, self.bus = tray, tray.bus
        self.name, self.path = key.split('/', 1)
        self.path = '/' + self.path
        self.image = Gtk.Image(pixel_size=18)
        self.button = Gtk.Button(child=self.image, valign=Gtk.Align.CENTER, css_classes=['tool'])
        self.button.connect('clicked', lambda *_: self.activate())
        for number, action in ((3, self.context), (2, lambda: self.send('SecondaryActivate'))):
            gesture = Gtk.GestureClick(button=number, propagation_phase=Gtk.PropagationPhase.CAPTURE)
            gesture.connect('released', lambda *_, fn=action: fn())
            self.button.add_controller(gesture)
        self.menu, self.popup, self.only_menu = None, None, False
        self.ready = self.pending = self.dirty = False
        self.sub = self.bus.signal_subscribe(self.name, None, None, self.path, None,
                                             Gio.DBusSignalFlags.NONE, self.signal)
        self.refresh()

    def close(self):
        self.bus.signal_unsubscribe(self.sub)
        self.sub = None
        if self.popup:
            self.popup.popdown()
        self.tray.box.remove(self.button)

    def signal(self, _bus, _name, _path, iface, member, _args):
        if iface == ITEM and member.startswith('New') or iface == PROPS and member == 'PropertiesChanged':
            self.refresh()

    def refresh(self):
        if self.pending:
            self.dirty = True
            return
        self.pending = True
        call(self.bus, self.name, self.path, PROPS, 'GetAll', V('(s)', (ITEM,)), self.update, '(a{sv})')

    def update(self, reply):
        self.pending = False
        if self.sub is None:
            return
        if self.dirty:
            self.dirty = False
            self.refresh()
        if reply is None:
            return
        props = reply.get_child_value(0)

        def get(key, kind='s'):
            v = props.lookup_value(key, GLib.VariantType.new(kind))
            return v.unpack() if v is not None else None
        self.menu = get('Menu', 'o')
        self.only_menu = get('ItemIsMenu', 'b')
        title = get('Title') or get('Id') or self.name
        # Electron often supplies an implementation ID instead of a title.
        app, marker, number = title.rpartition('_status_icon_')
        if app and marker and number.isdecimal():
            title = app[:1].upper() + app[1:]
        self.title = lang.own(title[:100])
        if not self.popup:
            self.button.set_tooltip_text(self.title)
        attention = get('Status') == 'NeedsAttention'
        self.button.set_css_classes(['tool', 'hot'] if attention else ['tool'])
        if not (attention and icon(self.image, props, 'AttentionIcon') or icon(self.image, props, 'Icon')):
            self.image.set_from_gicon(self.tray.bar.icon(get('Id') or title))
        if not self.ready:
            self.ready = True
            self.tray.arrange()

    def send(self, method, done=None):
        call(self.bus, self.name, self.path, ITEM, method, V('(ii)', (0, 0)), done)

    def activate(self):
        if self.only_menu:
            self.context()
        else:
            self.send('Activate', lambda reply: self.context() if reply is None and self.sub else None)

    def context(self):
        if not self.menu or self.menu == '/':
            self.send('ContextMenu')
            return
        if self.popup:
            self.popup.popdown()
            return
        pop = self.popup = Gtk.Popover(position=self.tray.position, has_arrow=False)
        # A delayed hover tip would otherwise cover the first menu action.
        self.button.set_tooltip_text(None)
        pop.set_parent(self.button)
        pop.connect('closed', self.closed)
        self.page(pop, self.menu, [0])

    def closed(self, pop):
        if pop is self.popup:
            self.popup = None
            if self.sub:
                self.button.set_tooltip_text(self.title)
        pop.unparent()

    def page(self, pop, path, trail):
        # Query one level at a time, including lazy submenus. Only the app
        # decides what Quit means; never signal a process by name or PID.
        def layout(reply):
            if not self.sub or self.popup is not pop:
                return
            if reply is None or not reply[1][2]:
                self.closed(pop)
                self.send('ContextMenu')
                return
            rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            if len(trail) > 1:
                back = Gtk.Button(icon_name='go-previous-symbolic')
                back.connect('clicked', lambda *_: self.page(pop, path, trail[:-1]))
                rows.append(back)
            for ident, props, _ in reply[1][2]:
                if not props.get('visible', True):
                    continue
                if props.get('type') == 'separator':
                    rows.append(Gtk.Separator())
                    continue
                text = props.get('label', '')
                if not isinstance(text, str) or not text:
                    continue
                text = text.replace('__', '\0').replace('_', '').replace('\0', '_')
                sub = props.get('children-display') == 'submenu'
                text = ('✓ ' if props.get('toggle-state') == 1 else '') + text + ('  ›' if sub else '')
                label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)
                label.set_text(lang.own(text))
                row = Gtk.Button(child=label, sensitive=bool(props.get('enabled', True)))
                row.connect('clicked', choose, ident, sub)
                rows.append(row)
            scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                        width_request=228, max_content_height=360, child=rows)
            pop.set_child(scroll)
            pop.popup()

        def choose(_button, ident, sub):
            if sub:
                self.page(pop, path, trail + [ident])
            else:
                pop.popdown()
                call(self.bus, self.name, path, MENU, 'Event',
                     V('(isvu)', (ident, 'clicked', V('i', 0), (GLib.get_monotonic_time() // 1000) & 0xffffffff)))

        def fetch(_reply):
            keys = ['type', 'label', 'visible', 'enabled', 'toggle-state', 'children-display']
            call(self.bus, self.name, path, MENU, 'GetLayout', V('(iias)', (trail[-1], 1, keys)),
                 layout, '(u(ia{sv}av))')
        call(self.bus, self.name, path, MENU, 'AboutToShow', V('(i)', (trail[-1],)), fetch)


class Tray:
    def __init__(self, bar, box, side):
        self.bar, self.box, self.items = bar, box, {}
        self.position = {'top': Gtk.PositionType.BOTTOM, 'bottom': Gtk.PositionType.TOP,
                         'left': Gtk.PositionType.RIGHT, 'right': Gtk.PositionType.LEFT}[side]
        self.limit, self.offset = (2 if side in ('left', 'right') else 4), 0
        self.more = Gtk.Button(css_classes=['tool'], visible=False, valign=Gtk.Align.CENTER)
        self.more.connect('clicked', self.next)
        box.append(self.more)
        self.owner, self.watcher = None, None
        self.host = 'org.kde.StatusNotifierHost-' + str(os.getpid())
        Gio.bus_get(Gio.BusType.SESSION, None, self.connected)

    def connected(self, _source, result):
        try:
            self.bus = Gio.bus_get_finish(result)
        except GLib.Error:
            return
        flags = Gio.BusNameOwnerFlags.NONE
        Gio.bus_own_name_on_connection(self.bus, self.host, flags, self.start, None)

    def start(self, bus, _name):
        # Queue, never replace an existing watcher. Take over if it goes away.
        Gio.bus_own_name_on_connection(bus, WATCHER, Gio.BusNameOwnerFlags.NONE, self.acquired, None)
        bus.signal_subscribe(WATCHER, WATCHER, None, PATH, None, Gio.DBusSignalFlags.NONE, self.signal)
        Gio.bus_watch_name_on_connection(bus, WATCHER, Gio.BusNameWatcherFlags.NONE, self.found, self.lost)

    def acquired(self, bus, _name):
        self.watcher = Watcher(bus)

    def found(self, bus, _name, owner):
        self.owner = owner
        call(bus, owner, PATH, WATCHER, 'RegisterStatusNotifierHost', V('(s)', (self.host,)))
        self.sync()

    def lost(self, *_):
        self.owner = None
        self.replace([])

    def signal(self, _bus, sender, _path, _iface, member, _args):
        if sender == self.owner and member in ('StatusNotifierItemRegistered', 'StatusNotifierItemUnregistered'):
            self.sync()

    def sync(self):
        owner = self.owner

        def received(reply):
            if owner == self.owner and reply is not None:
                values = reply.get_child_value(0).get_variant()
                if values.get_type_string() == 'as':
                    self.replace(values.unpack())
        call(self.bus, owner, PATH, PROPS, 'Get', V('(ss)', (WATCHER, REGISTERED)), received, '(v)')

    def replace(self, services):
        keys = [key for s in services if (key := address(s))]
        for key in set(self.items).difference(keys):
            self.items.pop(key).close()
        for key in keys:
            if key not in self.items:
                item = self.items[key] = Item(self, key)
                self.box.insert_child_after(item.button, self.more.get_prev_sibling())
                item.button.set_visible(False)
        self.arrange()

    def next(self, *_):
        self.offset += self.limit
        self.arrange()

    def arrange(self):
        ready = [i for i in self.items.values() if i.ready]
        if self.offset >= len(ready) or len(ready) <= self.limit:
            self.offset = 0
        page = ready[self.offset:self.offset + self.limit]
        for item in ready:
            item.button.set_visible(item in page)
        self.more.set_visible(len(page) < len(ready))
        self.more.set_label('+' + str(len(ready) - len(page)))
        self.more.set_tooltip_text('System tray')
        self.bar.want(tray=bool(ready))
        self.bar.fitted = None
        self.bar.fit()
