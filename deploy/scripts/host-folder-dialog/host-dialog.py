#!/usr/bin/python3
"""Host-side folder dialog for the containerised Open Design daemon.

The daemon runs inside the `open-design` Docker container, where the native
folder picker cannot work (Alpine image, no zenity, no X11, no DISPLAY). The
container instead runs a shim at /usr/local/bin/zenity that POSTs to this
helper over host loopback (the container uses network_mode: host), so the real
GTK dialog opens in the host's X session and the chosen path is returned to the
daemon exactly like real zenity would.

Endpoints (HTTP, 127.0.0.1 only):
  GET  /health            -> {"ok":true,"roots":[...],"port":N}
  POST /pick   {"title"}  -> {"path":"/abs/dir"} | {"canceled":true} | {"error":"..."}
  POST /validate {"path"} -> {"ok":bool,"reason":"..."}

Configuration: ~/.config/od-folder-dialog.json
  {"port": 7458, "roots": ["/mnt/mega/fun", "/home/pontiac/somewhere"]}

`roots` are the host directories that are bind-mounted into the container at
the same absolute path. A folder outside them cannot be linked, because the
daemon would not see it; the picker says so and re-opens instead of returning a
useless path.

Installation and troubleshooting: deploy/README.md, "Linux: the folder picker
inside the container". Runtime state (helper.log, last-dir) lives in
~/.local/state/od-folder-dialog/.
"""

import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG_PATH = Path.home() / ".config" / "od-folder-dialog.json"
STATE_DIR = Path.home() / ".local" / "state" / "od-folder-dialog"
LOG_PATH = STATE_DIR / "helper.log"
LAST_DIR_PATH = STATE_DIR / "last-dir"
DEFAULT_PORT = 7458
DEFAULT_ROOTS = ["/mnt/mega/fun"]
MAX_PICK_ATTEMPTS = 5


def load_config():
    config = {"port": DEFAULT_PORT, "roots": list(DEFAULT_ROOTS)}
    try:
        loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return config
    except (OSError, json.JSONDecodeError) as err:
        log(f"ignoring unreadable {CONFIG_PATH}: {err}")
        return config
    if isinstance(loaded.get("port"), int):
        config["port"] = loaded["port"]
    roots = loaded.get("roots")
    if isinstance(roots, list) and all(isinstance(r, str) and r.startswith("/") for r in roots):
        config["roots"] = roots
    return config


def log(message):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {message}\n")
    except OSError:
        pass


def zenity_env():
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    xauthority = Path.home() / ".Xauthority"
    if xauthority.exists():
        env.setdefault("XAUTHORITY", str(xauthority))
    return env


def run_zenity(args, timeout):
    """Run real zenity; never raise on a non-zero exit."""
    try:
        completed = subprocess.run(
            ["zenity", *args],
            capture_output=True,
            text=True,
            env=zenity_env(),
            timeout=timeout,
        )
    except FileNotFoundError:
        return 2, "", "zenity is not installed on the host"
    except subprocess.TimeoutExpired:
        return 5, "", "timed out"
    return completed.returncode, completed.stdout, completed.stderr


def under_roots(path, roots):
    resolved = Path(path)
    for root in roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def validate(path, roots):
    if not isinstance(path, str) or not path.strip():
        return False, "path is empty"
    if not path.startswith("/"):
        return False, "path must be absolute"
    resolved = os.path.normpath(path)
    if ".." in Path(path).parts:
        return False, "path must not contain .."
    if not os.path.isdir(resolved):
        return False, f"{resolved} is not a directory on the host"
    if not under_roots(resolved, roots):
        return False, (
            f"{resolved} is not mounted into Open Design (available: "
            + ", ".join(roots)
            + "). Add a bind mount for it in deploy/docker-compose.override.yml."
        )
    return True, resolved


def last_dir(roots):
    try:
        remembered = LAST_DIR_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return roots[0] if roots else None
    return remembered if remembered and os.path.isdir(remembered) else (roots[0] if roots else None)


def remember(path):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        LAST_DIR_PATH.write_text(path + "\n", encoding="utf-8")
    except OSError as err:
        log(f"could not remember {path}: {err}")


def pick_folder(title, roots, timeout_seconds, auto_close_seconds=None):
    """Open the picker until the user cancels or picks a linkable folder."""
    start = last_dir(roots)
    for attempt in range(MAX_PICK_ATTEMPTS):
        args = ["--file-selection", "--directory", f"--title={title}"]
        if start:
            args.append(f"--filename={start.rstrip('/')}/")
        if auto_close_seconds:
            # Only forwarded when the caller asked for zenity's own --timeout
            # (smoke tests); a real pick should wait for the human.
            args.append(f"--timeout={auto_close_seconds}")
        code, stdout, stderr = run_zenity(args, timeout_seconds)
        if code == 0:
            raw = stdout.strip()
            ok, detail = validate(raw, roots)
            if ok:
                remember(detail)
                log(f"picked {detail}")
                return {"path": detail}
            log(f"rejected {raw!r}: {detail}")
            run_zenity(
                ["--error", "--title=Open Design", f"--text={detail}"],
                timeout_seconds,
            )
            continue
        if code in (1, 5):
            log(f"picker closed (zenity exit {code})")
            return {"canceled": True}
        log(f"zenity failed (exit {code}): {stderr.strip()}")
        return {"error": stderr.strip() or f"zenity exited with {code}"}
    return {"canceled": True}


def make_handler(roots, port):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, fmt, *args):  # quieter than the default logger
            log("http " + (fmt % args))

        def _send(self, payload, status=200):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except (json.JSONDecodeError, ValueError):
                return {}

        def do_GET(self):
            if self.path != "/health":
                self._send({"error": "not found"}, 404)
                return
            self._send({"ok": True, "roots": roots, "port": port})

        def do_POST(self):
            body = self._body()
            if self.path == "/validate":
                ok, detail = validate(body.get("path"), roots)
                self._send({"ok": ok, "reason": "" if ok else detail})
                return
            if self.path != "/pick":
                self._send({"error": "not found"}, 404)
                return
            title = body.get("title")
            if not isinstance(title, str) or not title.strip():
                title = "Select a folder to link"
            timeout = body.get("timeoutSeconds")
            timeout_seconds = timeout if isinstance(timeout, (int, float)) and timeout > 0 else 120
            auto_close = body.get("zenityTimeout")
            auto_close_seconds = auto_close if isinstance(auto_close, (int, float)) and auto_close > 0 else None
            if auto_close_seconds:
                timeout_seconds = max(timeout_seconds, auto_close_seconds + 5)
            try:
                self._send(pick_folder(title, roots, timeout_seconds, auto_close_seconds))
            except Exception as err:  # keep the daemon's call from hanging
                log(f"pick failed: {err}")
                self._send({"error": str(err)}, 500)

    return Handler


def main():
    config = load_config()
    roots = [os.path.normpath(root) for root in config["roots"]]
    port = config["port"]
    if not roots:
        print("od-folder-dialog: no roots configured", file=sys.stderr)
        return 2
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log(f"listening on 127.0.0.1:{port}, roots={roots}")
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(roots, port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
