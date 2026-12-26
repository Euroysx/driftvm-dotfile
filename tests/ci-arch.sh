#!/bin/bash
# Everything a new user does, on a clean Arch system. Runs as root in a throwaway
# container: installs what lib/deps.sh names, then builds and tests as a normal user.
set -euo pipefail
src=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
[[ $EUID == 0 && ( -n ${CI:-} || -n ${AWM_THROWAWAY:-} ) ]] || { echo 'For a throwaway container only' >&2; exit 1; }
mapfile -t need < <("$src/lib/deps.sh" list)
[[ ${#need[@]} -gt 20 ]] || { echo 'No package list' >&2; exit 1; }
pacman -Syu --noconfirm --needed --disable-download-timeout "${need[@]}" sway lua shellcheck wtype >/dev/null
pacman -Q libdisplay-info rust gtk4 sway
# Arch gives sway cap_sys_nice. A container without that right refuses to start it at
# all, and the tests need no realtime priority.
setcap -r /usr/bin/sway
useradd -m guest
echo 'guest:let me in' | chpasswd  # for the lock screen
install -d -o guest -m700 /run/guest
cp -r "$src" /home/guest/awm; chown -R guest: /home/guest/awm
cat > /home/guest/job.sh <<'JOB'
set -euo pipefail
cd ~/awm
root=$HOME/.local/share/asciiwm
shellcheck --severity=error ./*.sh tests/*.sh tools/*.sh lib/start lib/session lib/*.sh lib/eye/build.sh lib/greeter/{greeter,greeter.sh,run,begin}
shellcheck --severity=warning --exclude=SC3067 bin/awmfetch
/usr/bin/python3 -m unittest discover -s tests
lua tests/snip_route.lua
./setup.sh
"$root/awm" doctor
export PYTHONDONTWRITEBYTECODE=1
/usr/bin/python3 tests/headless/check.py --startup "$root/asciiwm"
/usr/bin/python3 tests/headless/check.py --hover "$root/asciiwm"
/usr/bin/python3 tests/headless/check.py "$root/asciiwm"
/usr/bin/python3 tests/headless/check.py --jump "$root/asciiwm"
/usr/bin/python3 tests/headless/fly.py "$root/asciiwm"
/usr/bin/python3 tests/headless/host.py "$root/asciiwm"
/usr/bin/python3 tests/headless/smooth.py "$root/asciiwm"
/usr/bin/python3 tests/headless/lock.py "$root/asciiwm"
/usr/bin/python3 tests/headless/login.py "$root/asciiwm"
/usr/bin/python3 tests/headless/bar.py "$root/asciiwm"
/usr/bin/python3 tests/headless/tray.py "$root/asciiwm"
/usr/bin/python3 tests/headless/dock.py "$root/asciiwm"
AWM_THROWAWAY=1 AWM_LOCK_REAL=1 /usr/bin/python3 tests/headless/lock.py "$root/asciiwm"
/usr/bin/python3 tests/headless/soak.py "$root/asciiwm" 40
# As the window manager: the login entry comes, stays when nobody is there to ask, and goes.
export AWM_SESSIONS_DIR=$HOME/sessions
mkdir "$AWM_SESSIONS_DIR"
./setup.sh --session
./setup.sh </dev/null
grep -qxF "Exec=$root/session" "$AWM_SESSIONS_DIR/asciiwm.desktop"
./setup.sh --window
[[ ! -e $AWM_SESSIONS_DIR/asciiwm.desktop ]]
./setup.sh --session
./uninstall.sh --check
./uninstall.sh
[[ ! -e $root && ! -e $AWM_SESSIONS_DIR/asciiwm.desktop ]]
echo 'clean Arch: install, tests and removal OK'
JOB
exec setpriv --reuid guest --regid guest --init-groups env -i HOME=/home/guest USER=guest PATH=/usr/bin:/bin \
  LANG=C.UTF-8 XDG_RUNTIME_DIR=/run/guest AWM_BUILD_JOBS="${AWM_BUILD_JOBS:-4}" bash /home/guest/job.sh
