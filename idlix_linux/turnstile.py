"""Mint a Cloudflare Turnstile token with WebKitGTK.

Run as a script: python3 -m idlix_linux.turnstile <action>
Prints the token to stdout, or exits non-zero.

The app calls this as a subprocess so the nested Gtk.main() loop never
runs inside a worker thread.
"""

import os
import subprocess
import sys

SITE_KEY = "0x4AAAAAAB4OxS-c9fV6wteq"
PAGE = """<!doctype html><html><head><style>
html,body{margin:0;height:100%;background:#141414;color:#f5f5f7;
font-family:sans-serif;display:flex;flex-direction:column;align-items:center;
justify-content:center;gap:14px;}
.lbl{font-size:13px;color:#b3b3b3;}
</style></head><body><div class="lbl">Complete verification to start playback</div>
<div id="check"></div>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&onload=onloadCb"></script>
<script>
window.__token = null;
function onloadCb() {
  turnstile.render('#check', {
    sitekey: '__SITE_KEY__', action: '__ACTION__', theme: 'dark',
    callback: function (t) { window.__token = t; document.title = 'TOKEN'; },
    'error-callback': function (c) { document.title = 'ERR:' + c; return true; }
  });
}
</script></body></html>"""


def mint(action="play", timeout_ms=40000):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import GLib, Gtk, WebKit2

    result = {"token": None}

    GLib.set_prgname("idlix")
    GLib.set_application_name("IDLIX")

    win = Gtk.Window(title="IDLIX — Verification")
    try:
        win.set_wmclass("idlix", "idlix")
    except Exception:
        pass
    win.set_default_size(400, 220)
    win.set_position(Gtk.WindowPosition.CENTER)
    win.set_resizable(False)
    icon_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "assets",
        "idlix.png",
    )
    if os.path.exists(icon_path):
        try:
            Gtk.Window.set_default_icon_from_file(icon_path)
            win.set_icon_from_file(icon_path)
        except Exception:
            pass
    win.connect("delete-event", lambda *_: (Gtk.main_quit(), False)[1])
    view = WebKit2.WebView()
    win.add(view)
    win.show_all()
    html = PAGE.replace("__SITE_KEY__", SITE_KEY).replace("__ACTION__", action)
    view.load_html(html, "https://z4.idlixku.com/")

    def poll():
        view.run_javascript(
            "document.title + '|' + (window.__token || '')", None, on_js, None
        )
        return True

    def on_js(v, res, _data):
        try:
            value = v.run_javascript_finish(res).get_js_value().to_string()
        except Exception:
            return
        if value.startswith("TOKEN|"):
            result["token"] = value.split("|", 1)[1]
            Gtk.main_quit()
        elif value.startswith("ERR:"):
            Gtk.main_quit()

    GLib.timeout_add(400, poll)
    GLib.timeout_add(timeout_ms, Gtk.main_quit)
    Gtk.main()
    return result["token"]


def mint_subprocess(action="play", timeout=60):
    """Run the WebKitGTK minter in its own process and return the token."""
    proc = subprocess.run(
        [sys.executable, "-m", "idlix_linux.turnstile", action],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    token = proc.stdout.strip()
    return token or None


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "play"
    token = mint(action)
    if not token:
        sys.exit(1)
    sys.stdout.write(token)
