#!/usr/bin/python3
"""Exercise an installed bar and a windowless app on a private bus and display.

    /usr/bin/python3 tests/headless/tray.py ASCIIWM
"""
import json
import os
from pathlib import Path
import socket
import subprocess as sp
import sys
import tempfile
import time

HERE = Path(__file__).resolve()
WATCHER = 'org.kde.StatusNotifierWatcher'


def app(folder):
    """Small StatusNotifier application with a pixmap and a real DBusMenu Quit action."""
    from gi.repository import Gio, GLib
    V = GLib.Variant
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    loop = GLib.MainLoop()
    info = Gio.DBusNodeInfo.new_for_xml('''<node>
      <interface name="org.kde.StatusNotifierItem">
        <property name="Title" type="s" access="read"/>
        <property name="IconPixmap" type="a(iiay)" access="read"/>
        <property name="Menu" type="o" access="read"/>
        <method name="Activate"><arg type="i"/><arg type="i"/></method>
      </interface>
      <interface name="com.canonical.dbusmenu">
        <method name="AboutToShow"><arg type="i"/><arg type="b" direction="out"/></method>
        <method name="GetLayout"><arg type="i"/><arg type="i"/><arg type="as"/>
          <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/></method>
        <method name="Event"><arg type="i"/><arg type="s"/><arg type="v"/><arg type="u"/></method>
      </interface></node>''')
    props = {'Title': V('s', 'Tray test'), 'Menu': V('o', '/Menu'),
             'IconPixmap': V('a(iiay)', [(16, 16, bytes([255, 23, 192, 212])*256)])}

    def method(_bus, _sender, _path, _iface, name, args, inv):
        reply = None
        if name == 'Activate':
            (folder/'activated').touch()
        elif name == 'AboutToShow':
            reply = V('(b)', (True,))
        elif name == 'GetLayout':
            quit_item = V('(ia{sv}av)', (17, {'label': V('s', '_Quit')}, []))
            reply = V('(u(ia{sv}av))', (1, (0, {}, [quit_item])))
        elif name == 'Event' and args[0] == 17 and args[1] == 'clicked':
            (folder/'quit').touch()
            loop.quit()
        inv.return_value(reply)

    bus.register_object('/Test', info.interfaces[0], method, lambda *a: props[a[-1]], None)
    bus.register_object('/Menu', info.interfaces[1], method, None, None)
    for _ in range(2):  # repeated registration must not duplicate the icon
        bus.call_sync(WATCHER, '/StatusNotifierWatcher', WATCHER, 'RegisterStatusNotifierItem',
                      V('(s)', ('/Test',)), None, Gio.DBusCallFlags.NONE, 3000, None)
    loop.run()


def probe(out):
    path = Path(os.environ['AWM_ROOT'])/'widgets/bar.py'
    g = {'__name__': 'bar', '__file__': str(path)}
    exec(compile(path.read_text(), str(path), 'exec'), g)
    g['Gtk'].init()
    g['lang'].follow(mirror=False)
    bar = g['Bar']()

    def note():
        x, y = bar.corner()
        data = {'count': len(bar.tray.items), 'watching': bool(bar.tray.owner)}
        for item in bar.tray.items.values():
            if not item.button.get_mapped():
                continue
            _, r = item.button.compute_bounds(bar.win)
            data['at'] = [round(x + r.get_x() + r.get_width()/2), round(y + r.get_y() + r.get_height()/2)]
            data['icon'] = item.image.get_paintable() is not None
            pop = item.popup
            if pop and pop.get_mapped() and pop.get_child():
                surface = pop.get_surface()
                row = pop.get_child().get_child().get_child().get_first_child()
                _, b = row.compute_bounds(pop)
                data['readable'] = (b.get_width() >= 100 and not row.get_child().get_layout().is_ellipsized()
                                    and not item.button.get_tooltip_text())
                data['quit'] = [round(x + surface.get_position_x() + b.get_x() + b.get_width()/2),
                                round(y + surface.get_position_y() + b.get_y() + b.get_height()/2)]
        out.with_suffix('.new').write_text(json.dumps(data))
        out.with_suffix('.new').replace(out)
        return True
    g['GLib'].timeout_add(100, note)
    bar.run()


def main(binary):
    from check import child, until, verify_peer
    from rig import Stage, quiet_config
    with tempfile.TemporaryDirectory(prefix='tray.', ignore_cleanup_errors=True) as folder, open(folder+'/log', 'w+') as log:
        tmp = Path(folder)
        s = Stage(tmp, Path(binary).resolve(), log, size=(1440, 944))
        s.install(quiet_config)
        for mode, name in (('client-header', 'seat.h'), ('private-code', 'seat.c')):
            s.run('wayland-scanner', mode, HERE.parent/'seat.xml', name)
        s.run('cc', '-I.', HERE.parent/'drag.c', 'seat.c', '-I/usr/include/wayland', '-lwayland-client', '-o', 'drag')
        out = tmp/'bar.json'

        def state():
            return json.loads(out.read_text()) if out.exists() else {}

        def click(what, pos):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(str(s.rt/'wayland-1'))
                verify_peer(sock, s.sway.pid)
                sp.run([tmp/'drag', str(sock.fileno()), '%s:%d,%d' % (what, *pos)], env=s.env,
                       pass_fds=(sock.fileno(),), check=True, timeout=10)

        addr = 'unix:path=' + str(s.rt/'test.bus')
        try:
            with s.up(), child(['dbus-daemon', '--session', '--nofork', '--address='+addr], s.env, log):
                until((s.rt/'test.bus').is_socket, 'private bus')
                env = s.inner(DBUS_SESSION_BUS_ADDRESS=addr)
                with child(['/usr/bin/python3', HERE, 'probe', out], dict(env, LD_PRELOAD='libgtk4-layer-shell.so.0'), log):
                    until(lambda: state().get('watching'), 'watcher')
                    assert state()['count'] == 0
                    with child(['/usr/bin/python3', HERE, 'app', tmp], env, log) as client:
                        until(lambda: state().get('at'), 'tray icon')
                        time.sleep(.6)
                        assert state()['count'] == 1 and state()['icon'], state()
                        click('click', state()['at'])
                        until((tmp/'activated').exists, 'Activate')
                        click('menu', state()['at'])
                        until(lambda: state().get('quit'), 'app menu')
                        time.sleep(.4)
                        assert state()['readable'], state()
                        click('click', state()['quit'])
                        until((tmp/'quit').exists, 'Quit')
                        assert client.wait(timeout=4) == 0
                        until(lambda: state()['count'] == 0, 'remove icon after app exit')
            print('Tray: registration, pixmap, activation, right-click, Quit and cleanup OK')
        except Exception:
            log.seek(0)
            print(state(), log.read()[-3000:])
            raise


if __name__ == '__main__':
    if len(sys.argv) == 3:
        {'app': app, 'probe': probe}[sys.argv[1]](Path(sys.argv[2]))
    else:
        main(sys.argv[1])
