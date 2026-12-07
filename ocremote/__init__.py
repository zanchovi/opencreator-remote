"""OpenCreator Remote agent. Must stay compatible with Python 3.8 (stdlib + vendored paho-mqtt)."""
import os
import sys

VERSION = "0.1.1"

_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)

# CA bundle shipped with the plugin (certifi), used when no system bundle is found.
BUNDLED_CA = os.path.join(_VENDOR, "certifi", "cacert.pem")
