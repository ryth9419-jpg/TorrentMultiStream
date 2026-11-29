#!/usr/bin/env python3
"""
Site-check window for Multi Torrent Search.

Loads a page in a real browser engine (WebKitGTK). If the site shows a
Cloudflare / "are you human" check, the window pops up so you can pass it,
then closes itself and hands the page back to the main app.
Cookies are kept, so you usually only need to pass a check once in a while.

Usage:  cf_helper.py URL USER_AGENT   -> prints the page HTML
        cf_helper.py --check          -> exit 0 if WebKitGTK is available
Exit codes: 0 ok, 1 bad usage, 2 closed / timed out, 3 WebKitGTK missing, 4 proxy failed
"""
import importlib
import json
import os
import sys
import time

import gi

DATA = os.path.join(os.path.expanduser("~/.local/share"), "multi-torrent-search", "webkit")
MSG = ("This site wants to check that you're human.\n"
       "Complete the check below — this window closes by itself once the page loads.")
SHOW_AFTER = 4      # seconds to try quietly before showing the window
GIVE_UP_AFTER = 240

JS = r"""(function(){
  var t = document.title || "";
  var u = location.href || "";
  var c = /just a moment|attention required|checking your browser|verify you are human|ddos-guard|captcha/i.test(t)
       || !!document.querySelector('#challenge-form,#challenge-running,#cf-challenge-running,.cf-turnstile,#turnstile-wrapper,iframe[src*="challenges.cloudflare.com"]')
       || u.indexOf("about:") === 0;
  var h = (!c && document.documentElement) ? document.documentElement.outerHTML : "";
  return JSON.stringify({c: c, r: document.readyState, h: h});
})()"""


def load_toolkit():
    for gtk_v, wk_ns, wk_v in (("4.0", "WebKit", "6.0"),
                               ("3.0", "WebKit2", "4.1"),
                               ("3.0", "WebKit2", "4.0")):
        try:
            gi.require_version(wk_ns, wk_v)
            gi.require_version("Gtk", gtk_v)
            from gi.repository import GLib, Gtk
            GLib.set_prgname("multi-torrent-search")
            wk = importlib.import_module("gi.repository." + wk_ns)
            return gtk_v, Gtk, GLib, wk
        except (ValueError, ImportError):
            continue
    return None


class Poller:
    def __init__(self, GLib, eval_js, show, quit):
        self.GLib, self.eval_js, self.show, self.quit = GLib, eval_js, show, quit
        self.t0 = time.monotonic()
        self.shown = self.done = False
        self.code, self.html = 2, ""

    def start(self):
        self.GLib.timeout_add(1000, self.tick)

    def tick(self):
        if self.done:
            return False
        elapsed = time.monotonic() - self.t0
        if elapsed > SHOW_AFTER and not self.shown:
            self.shown = True
            self.show()
        if elapsed > GIVE_UP_AFTER:
            self.finish(2)
            return False
        self.eval_js(JS, self.got)
        return True

    def got(self, s):
        if self.done or not s:
            return
        try:
            d = json.loads(s)
        except ValueError:
            return
        if d.get("c") or d.get("r") != "complete" or len(d.get("h", "")) < 200:
            return
        self.html = d["h"]
        self.finish(0)

    def finish(self, code):
        if self.done:
            return
        self.done, self.code = True, code
        self.quit()


class ProxyError(Exception):
    pass


def run_gtk4(Gtk, GLib, WK, url, ua, proxy=None):
    Gtk.init()
    session = WK.NetworkSession.new(os.path.join(DATA, "data"), os.path.join(DATA, "cache"))
    if proxy:
        try:
            session.set_proxy_settings(WK.NetworkProxyMode.CUSTOM, WK.NetworkProxySettings.new(proxy, None))
        except Exception as e:
            raise ProxyError(str(e))
    session.get_cookie_manager().set_persistent_storage(
        os.path.join(DATA, "cookies.sqlite"), WK.CookiePersistentStorage.SQLITE)
    view = WK.WebView(network_session=session)
    view.get_settings().set_user_agent(ua)
    view.set_vexpand(True)
    view.set_hexpand(True)

    win = Gtk.Window(title="Site check — Multi Torrent Search")
    win.set_default_size(900, 720)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    lbl = Gtk.Label(label=MSG)
    lbl.set_wrap(True)
    lbl.set_margin_top(8)
    lbl.set_margin_bottom(4)
    box.append(lbl)
    box.append(view)
    win.set_child(box)

    loop = GLib.MainLoop()

    def eval_js(js, cb):
        def done(v, res):
            try:
                cb(v.evaluate_javascript_finish(res).to_string())
            except Exception:
                cb(None)
        view.evaluate_javascript(js, -1, None, None, None, done)

    p = Poller(GLib, eval_js, win.present, loop.quit)

    def on_close(*_):
        p.finish(2)
        return False
    win.connect("close-request", on_close)
    view.load_uri(url)
    p.start()
    loop.run()
    win.destroy()
    return p


def run_gtk3(Gtk, GLib, WK, url, ua, proxy=None):
    try:
        dm = WK.WebsiteDataManager(base_data_directory=os.path.join(DATA, "data"),
                                   base_cache_directory=os.path.join(DATA, "cache"))
        ctx = WK.WebContext.new_with_website_data_manager(dm)
        ctx.get_cookie_manager().set_persistent_storage(
            os.path.join(DATA, "cookies.sqlite"), WK.CookiePersistentStorage.SQLITE)
    except Exception:
        dm, ctx = None, WK.WebContext.get_default()
    if proxy:
        settings = WK.NetworkProxySettings.new(proxy, None)
        done = False
        for obj in (dm, ctx):
            if obj is not None and hasattr(obj, "set_network_proxy_settings"):
                try:
                    obj.set_network_proxy_settings(WK.NetworkProxyMode.CUSTOM, settings)
                    done = True
                    break
                except Exception:
                    pass
        if not done:
            raise ProxyError("this WebKitGTK can't use a proxy")
    view = WK.WebView.new_with_context(ctx)
    view.get_settings().set_user_agent(ua)

    win = Gtk.Window(title="Site check — Multi Torrent Search")
    win.set_default_size(900, 720)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    lbl = Gtk.Label(label=MSG)
    lbl.set_line_wrap(True)
    box.pack_start(lbl, False, False, 6)
    box.pack_start(view, True, True, 0)
    win.add(box)

    def eval_js(js, cb):
        if hasattr(view, "evaluate_javascript"):
            def done(v, res):
                try:
                    cb(v.evaluate_javascript_finish(res).to_string())
                except Exception:
                    cb(None)
            view.evaluate_javascript(js, -1, None, None, None, done)
        else:
            def done_old(v, res):
                try:
                    cb(v.run_javascript_finish(res).get_js_value().to_string())
                except Exception:
                    cb(None)
            view.run_javascript(js, None, done_old)

    p = Poller(GLib, eval_js, win.show_all, Gtk.main_quit)

    def on_close(*_):
        p.finish(2)
        return False
    win.connect("delete-event", on_close)
    view.load_uri(url)
    p.start()
    Gtk.main()
    win.destroy()
    return p


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--check":
        tk = load_toolkit()
        if tk:
            print(f"WebKitGTK found ({tk[3].__name__.split('.')[-1]}, GTK {tk[0]})")
        sys.exit(0 if tk else 3)
    if len(sys.argv) < 3:
        print(__doc__, file=sys.stderr)
        sys.exit(1)
    url, ua = sys.argv[1], sys.argv[2]
    proxy = sys.argv[3] if len(sys.argv) > 3 else None
    tk = load_toolkit()
    if not tk:
        print("WebKitGTK not found", file=sys.stderr)
        sys.exit(3)
    gtk_v, Gtk, GLib, WK = tk
    os.makedirs(DATA, exist_ok=True)
    runner = run_gtk4 if gtk_v == "4.0" else run_gtk3
    try:
        p = runner(Gtk, GLib, WK, url, ua, proxy)
    except ProxyError as e:
        # Never fall back to a direct connection when Tor was asked for
        print(f"couldn't route the check window through Tor: {e}", file=sys.stderr)
        sys.exit(4)
    if p.code == 0:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.write(p.html)
        sys.stdout.flush()
    sys.exit(p.code)


if __name__ == "__main__":
    main()
