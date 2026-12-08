#!/bin/sh
# Startup item for the OpenCreator plugin manager. The agent stays idle until paired.
# shellcheck source=bin/_python.sh
. "$(dirname "$0")/_python.sh"
exec "$PY" -m ocremote.agent
