"""Crate in its own window. Run: python desktop.py (needs pywebview), or build Crate.exe."""
import ctypes
import http.client
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

if getattr(sys, "frozen", False):
    # Keep the library beside Crate.exe, not in the temporary folder it unpacks to
    os.environ.setdefault("CRATE_DATA", str(Path(sys.executable).parent / "library.json"))
os.environ.setdefault("CRATE_PORT", "8767")
if sys.stderr is None:  # a windowed app has nowhere to print
    sys.stdout = sys.stderr = open(os.devnull, "w")

import webview

import app


def show_running_copy():
    """If Crate is already open, bring that window forward."""
    req = urllib.request.Request(f"http://127.0.0.1:{app.PORT}/api/focus", b"{}", {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as res:
            return json.load(res).get("app") == "crate"
    except (OSError, ValueError, http.client.HTTPException):
        return False


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows, reuse would let two copies share the port
    daemon_threads = True


def main():
    for app.PORT in range(app.PORT, app.PORT + 10):
        try:
            server = Server(("127.0.0.1", app.PORT), app.Handler)
            break
        except OSError:
            if show_running_copy():
                return
    else:
        ctypes.windll.user32.MessageBoxW(None, "Crate couldn't start. Restart your PC and try again.", "Crate", 0x10)
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    window = webview.create_window(
        "Crate", f"http://127.0.0.1:{app.PORT}/", width=1280, height=820, min_size=(760, 560),
        background_color="#12191f", text_select=False)

    def focus():
        window.restore()
        window.show()

    app.on_focus = focus
    webview.start()
    time.sleep(0.5)  # let the page's last save arrive
    with app._lock:  # let any save finish, but don't wait for searches still running
        os._exit(0)


if __name__ == "__main__":
    main()
