"""`oc-remote pair|unpair|status` (PROTOCOL.md 1.3, 1.4, 7). Run as `python -m ocremote.cli ...`.

`pair` does not talk to the hub itself: the agent daemon opens the claim and shows the code. The CLI only
sets remote.conf, restarts the agent, and shows what the agent writes to pairing.json and credentials.json."""
import argparse
import os
import subprocess
import sys
import time

import ocremote  # noqa: F401  (vendor path)
from ocremote import config, hubclient
from ocremote.hubclient import HubClient, HubError, Unauthorized, _clean

EXIT_OK, EXIT_ERROR, EXIT_ABORTED = 0, 1, 2
CODE_WAIT_S = 60.0          # for the agent to open a claim and write pairing.json
PAIR_WAIT_S = 15 * 60.0     # for the user to enter the code in the hub
TICK_S = 1.0

_now = time.monotonic       # patched by tests
_sleep = time.sleep


def _err(msg):
    sys.stderr.write("error: %s\n" % msg)


def _say(text):
    try:
        sys.stdout.write(text + "\n")
    except UnicodeEncodeError:   # a C locale with an ASCII stdout
        sys.stdout.write(text.replace("\u2014", "-") + "\n")
    sys.stdout.flush()


def _restart_agent():
    """Best effort: make the running agent pick up the change now instead of within 30 s."""
    try:
        subprocess.run(["oc-plugin", "restart", "remote"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, check=False)
    except Exception:
        pass


def _load():
    try:
        return config.load()
    except config.ConfigError as e:
        _err(str(e))
        return None


def _paired_creds(cfg, hub_url):
    """credentials.json if it was issued by hub_url, else None."""
    creds = config.load_credentials(cfg)
    if creds is None or (creds.get("hub_url") or "").rstrip("/") != hub_url:
        return None
    return creds


def cmd_pair(args):
    cfg = _load()
    if cfg is None:
        return EXIT_ERROR
    hub_url = (args.hub_url or cfg.hub_url or "").strip().rstrip("/")
    if not hub_url:
        _err("no hub_url in remote.conf; run oc-remote pair https://<your hub>")
        return EXIT_ERROR
    allow_http = args.allow_http or (not args.hub_url and cfg.allow_insecure_http)
    try:
        HubClient(hub_url, cfg.ca_bundle(), allow_http=allow_http)   # validates the URL and the CA bundle
    except HubError as e:
        _err("%s (pass --allow-http for a plain http hub on a trusted network)" % e
             if e.code == "insecure_url" else str(e))
        return EXIT_ERROR
    except OSError as e:
        _err("cannot load the CA bundle %s: %s" % (cfg.ca_bundle(), e))
        return EXIT_ERROR
    creds = _paired_creds(cfg, hub_url)
    if creds is not None and cfg.enabled and cfg.hub_url == hub_url:
        _say("Already paired with %s as %s. Run oc-remote unpair first to pair again." % (
            _clean(hub_url), _clean(creds["device_id"], 64)))
        return EXIT_OK
    keys = {"enabled": "true", "hub_url": hub_url}
    if args.allow_http:
        keys["allow_insecure_http"] = "true"
    try:
        os.makedirs(cfg.config_dir, exist_ok=True)
        config.set_keys(cfg.path, keys)
    except OSError as e:
        _err("cannot update %s: %s" % (cfg.path, e))
        return EXIT_ERROR
    _restart_agent()
    try:
        return _wait_for_pairing(cfg, hub_url)
    except KeyboardInterrupt:
        _say("\nStopped waiting. The printer keeps showing its code; oc-remote status shows it too.")
        return EXIT_ABORTED


def _wait_for_pairing(cfg, hub_url):
    """Show the agent's code (again whenever it changes) until credentials for hub_url appear."""
    code_deadline = _now() + CODE_WAIT_S
    pair_deadline = None
    shown = None
    while True:
        creds = _paired_creds(cfg, hub_url)
        if creds is not None:
            workspace = hubclient.clean_workspace(creds.get("workspace"))
            _say("Paired. This printer is now in %s." % (workspace or "your hub"))
            return EXIT_OK
        p = hubclient.load_pairing(cfg)
        if p is not None and p["expires_at"] > time.time() and (p["code"], p["claim_id"]) != shown:
            shown = (p["code"], p["claim_id"])
            _say("Pairing code: %s \u2014 enter it at %s" % (
                p["code"], p["add_url"] or hubclient.clean_add_url(hub_url) or "your hub under Add printer"))
            if pair_deadline is None:
                _say("Waiting for you to enter it (up to 15 minutes, Ctrl-C to stop waiting)...")
                pair_deadline = _now() + PAIR_WAIT_S
        now = _now()
        if pair_deadline is None and now >= code_deadline:
            _err("the agent did not show a pairing code within %d s; check: oc-plugin logs remote agent"
                 % CODE_WAIT_S)
            return EXIT_ABORTED
        if pair_deadline is not None and now >= pair_deadline:
            _err("not paired after 15 minutes; the printer keeps showing a code, run oc-remote pair to wait again")
            return EXIT_ABORTED
        _sleep(TICK_S)


def cmd_unpair(args):
    cfg = _load()
    if cfg is None:
        return EXIT_ERROR
    creds = config.load_credentials(cfg)
    if creds is None:
        sys.stdout.write("Not paired.\n")
    else:
        try:
            HubClient(creds.get("hub_url") or cfg.hub_url, cfg.ca_bundle(),
                      allow_http=cfg.allow_insecure_http).unpair(creds["device_id"], creds["device_secret"])
        except Unauthorized:
            pass   # already revoked on the hub
        except (HubError, OSError) as e:
            sys.stderr.write("warning: could not tell the hub (%s); remove the printer in the dashboard\n" % e)
    try:
        config.delete_credentials(cfg)
        hubclient.delete_pairing(cfg)
        os.makedirs(cfg.config_dir, exist_ok=True)
        config.set_keys(cfg.path, {"enabled": "false"})
    except OSError as e:
        _err("cannot remove the pairing: %s" % e)
        return EXIT_ERROR
    _restart_agent()
    if creds is not None:
        sys.stdout.write("Unpaired %s. Remote access is disabled.\n" % creds["device_id"])
    return EXIT_OK


def cmd_status(args):
    cfg = _load()
    if cfg is None:
        return EXIT_ERROR
    creds = config.load_credentials(cfg)
    out = sys.stdout
    out.write("enabled: %s\n" % ("true" if cfg.enabled else "false"))
    out.write("hub_url: %s\n" % (cfg.hub_url or "(not set)"))
    out.write("device_id: %s\n" % (creds["device_id"] if creds else "not paired"))
    p = hubclient.load_pairing(cfg) if creds is None else None
    if p is not None and p["expires_at"] > time.time():
        out.write("pairing: code %s (expires in %ds)\n" % (p["code"], int(p["expires_at"] - time.time())))
    out.write("ca_bundle: %s\n" % cfg.ca_bundle())
    if not args.check:
        return EXIT_OK
    if creds is None:
        _err("not paired")
        return EXIT_ERROR
    try:
        hub = HubClient(creds.get("hub_url") or cfg.hub_url, cfg.ca_bundle(), allow_http=cfg.allow_insecure_http)
        tok = hub.token(creds["device_id"], creds["device_secret"])
    except Unauthorized:
        _err("unpaired or revoked (the hub rejected the device credentials)")
        return EXIT_ERROR
    except (HubError, OSError) as e:
        _err("token request failed: %s" % e)
        return EXIT_ERROR
    out.write("hub: credentials accepted\n")
    out.write("clock offset: %+.1f s (hub minus local)\n" % tok["hub_offset_s"])
    return EXIT_OK


def build_parser():
    p = argparse.ArgumentParser(prog="oc-remote", description="OpenCreator Remote pairing and status.")
    sub = p.add_subparsers(dest="command")
    sub.required = True
    pp = sub.add_parser("pair", help="pair this printer with a hub: shows a code to enter in the hub")
    pp.add_argument("hub_url", metavar="HUB_URL", nargs="?",
                    help="your hub, e.g. https://hub.example.com (default: hub_url in remote.conf)")
    pp.add_argument("--allow-http", action="store_true", help="allow a plain http:// hub (trusted networks only)")
    pp.set_defaults(func=cmd_pair)
    pu = sub.add_parser("unpair", help="remove the pairing and disable remote access")
    pu.set_defaults(func=cmd_unpair)
    ps = sub.add_parser("status", help="show the configuration")
    ps.add_argument("--check", action="store_true", help="also ask the hub for a token")
    ps.set_defaults(func=cmd_status)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
