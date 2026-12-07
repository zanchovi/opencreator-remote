#!/bin/sh
# Plugin install/update hook. Idempotent; never overwrites the user's remote.conf.
set -e
: "${OC_PLUGIN_DIR:=$(cd "$(dirname "$0")/.." && pwd)}"
: "${OC_CONFIG_DIR:=/usr/data/opencreator/klipper/config}"
: "${OC_PLUGIN_DATA:=$(dirname "$OC_PLUGIN_DIR")/.data/remote}"

mkdir -p "$OC_CONFIG_DIR"
if [ ! -e "$OC_CONFIG_DIR/remote.conf" ]; then
    cp "$OC_PLUGIN_DIR/remote.conf.example" "$OC_CONFIG_DIR/remote.conf"
    echo "remote: wrote $OC_CONFIG_DIR/remote.conf (agent disabled)"
fi

chmod 0755 "$OC_PLUGIN_DIR"/bin/*

mkdir -p "$OC_PLUGIN_DATA"
chmod 0700 "$OC_PLUGIN_DATA"

CLI=$OC_PLUGIN_DIR/bin/oc-remote
if [ -d /opt/bin ]; then
    ln -sf "$CLI" /opt/bin/oc-remote
    CLI=/opt/bin/oc-remote
fi

echo "remote: CLI is $CLI"
echo "remote: off until you pair it. In Mainsail/Fluidd set hub_url and enabled: true in remote.conf (or run: oc-remote pair https://<your hub>); the printer then shows a code to enter in the hub."
