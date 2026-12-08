# Sourced by run-agent.sh and oc-remote: sets PY and PYTHONPATH, or exits 1.
# Resolve the real location of the calling script (it may be a symlink in /opt/bin).
SELF=$0
while [ -L "$SELF" ]; do
    LINK=$(readlink "$SELF")
    case $LINK in
        /*) SELF=$LINK ;;
        *)  SELF=$(dirname "$SELF")/$LINK ;;
    esac
done
PLUGIN_DIR=$(cd "$(dirname "$SELF")/.." && pwd)
PYTHONPATH=$PLUGIN_DIR
export PYTHONPATH
# The plugin manager sets these for startup items; give the same values when run by hand (oc-remote over SSH).
PLUGINS_DIR=$(dirname "$PLUGIN_DIR")
: "${OC_PLUGIN_DATA:=$PLUGINS_DIR/.data/remote}"
if [ -z "$OC_CONFIG_DIR" ]; then
    if [ -d /usr/data/opencreator/klipper/config ]; then
        OC_CONFIG_DIR=/usr/data/opencreator/klipper/config
    else
        OC_CONFIG_DIR=$HOME/printer_data/config
    fi
fi
if [ -z "$OC_MOONRAKER_URL" ] && [ -s "$PLUGINS_DIR/.moonraker-url" ]; then
    OC_MOONRAKER_URL=$(head -n 1 "$PLUGINS_DIR/.moonraker-url")
fi
: "${OC_MOONRAKER_URL:=http://127.0.0.1:7125}"
export OC_PLUGIN_DATA OC_CONFIG_DIR OC_MOONRAKER_URL
export PATH="$PATH:/opt/bin"
PY=
for py in /usr/data/python-hf/bin/python3 /usr/data/opencreator/klipper/klippy-env/bin/python python3; do
    if command -v "$py" >/dev/null 2>&1; then
        PY=$py
        break
    fi
done
# Tunneled printers have only the printer's own Python, which needs its own, OpenSSL's and
# libffi's library folders.
if [ -z "$PY" ] && [ -x /usr/prog/Python-3.8.2/bin/python3 ]; then
    PY=/usr/prog/Python-3.8.2/bin/python3
    LD_LIBRARY_PATH=/usr/prog/Python-3.8.2/lib:/usr/prog/openssl-1.0.2d/lib:/usr/prog/libffi-3.4.4/lib
    export LD_LIBRARY_PATH
fi
if [ -z "$PY" ]; then
    echo "oc-remote: no Python found" >&2
    exit 1
fi
