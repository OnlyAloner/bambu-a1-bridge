#!/bin/sh
# Xvfb нужен только для картинки пластины (её показывает экран принтера); xvfb-run под PID 1 виснет
Xvfb :99 -screen 0 1280x1024x24 -nolisten tcp >/dev/null 2>&1 &
export DISPLAY=:99
for i in 1 2 3 4 5 6 7 8 9 10; do [ -e /tmp/.X11-unix/X99 ] && break; sleep 0.3; done
/opt/bambu/bin/bambu-studio "$@"
rc=$?
kill %1 2>/dev/null
exit $rc
