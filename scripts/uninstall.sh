#!/bin/sh
# Plugin uninstall hook. Best effort throughout; always exits 0.
: "${OC_PLUGIN_DIR:=$(cd "$(dirname "$0")/.." && pwd)}"
: "${OC_CONFIG_DIR:=/usr/data/opencreator/klipper/config}"
: "${OC_PLUGIN_DATA:=$(dirname "$OC_PLUGIN_DIR")/.data/remote}"

if command -v timeout >/dev/null 2>&1; then
    timeout 20 "$OC_PLUGIN_DIR/bin/oc-remote" unpair || echo "remote: unpair did not complete"
else
    "$OC_PLUGIN_DIR/bin/oc-remote" unpair || echo "remote: unpair did not complete"
fi

rm -f "$OC_PLUGIN_DATA/credentials.json"

LINK=/opt/bin/oc-remote
if [ -L "$LINK" ]; then
    case $(readlink "$LINK") in
        "$OC_PLUGIN_DIR"/*) rm -f "$LINK" ;;
    esac
fi

echo "remote: left $OC_CONFIG_DIR/remote.conf in place; you can delete it."
exit 0
