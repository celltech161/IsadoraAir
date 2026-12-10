"""r0157 (roadmap 1.29) real-browser qualification: versioned static assets and Console polling isolation.

Not a Django test module: it runs on a host with Playwright's Chromium, OUTSIDE the validation sandbox,
against pages and the published STATIC_ROOT that library.tests.render_r0157_static_artifact produced
(extracted into <site>/: <NAME>-G1.html, <NAME>-G2.html, GENERATIONS.json, staticfiles/), optionally the
same pages rendered from the r0156 baseline (<baseline>/), and the r0155 Aircheck script bytes:

    <python with playwright> -I library/tests/browser_r0157_static_check.py <site> <baseline-site> \
        <r0155 manual_console.js> <r0156 manual_console.js> <evidence.json>

Every request is intercepted: /static/ is answered from the published tree (404 when absent) or from a
simulated CDN edge that still holds the r0155 script at the old unversioned URL; every API is stubbed.
Exit status 0 only if every check passes.
"""
import functools
import http.server
import json
import mimetypes
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

BASE = "http://localhost"            # a secure context (AudioWorklet), never contacted: all routed
UNVERSIONED_SCRIPT = "/static/aircheck/manual_console.js"
results = []


def check(name, ok, detail=""):
    results.append({"check": name, "pass": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name + (f" -- {detail}" if detail else ""))


def queue_item(item_id, title, eta):
    return {"item_id": item_id, "track_id": item_id + 1000, "artist": f"Artist {item_id}", "title": title,
            "category": "Rock", "fill_color": "#283c78", "duration": 240.0, "intro_until_seconds": 12.0,
            "eta_seconds": eta}


class Station:
    """Stubbed engine + Aircheck recorder status + static origin + CDN edge."""

    def __init__(self, static_root, *, stale_edge=None, versioned_override=None):
        self.static_root = static_root
        self.stale_edge = stale_edge                  # bytes the edge serves at UNVERSIONED_SCRIPT
        self.versioned_override = versioned_override  # bytes forced at the versioned script URL too
        self.seq = 0
        self.status_mode = "ok"                       # ok | hang
        self.aircheck_mode = "ok"                     # ok | abort
        self.queue = [queue_item(904, "Upcoming One", 60), queue_item(905, "Upcoming Two", 300)]
        self.status_requests = 0
        self.aircheck_requests = 0
        self.commands = []
        self.static_requests = []                     # (path, status)
        self.held = []

    def engine_status(self):
        self.seq += 1
        return {"transport": "PLAYING", "decks": {"A": None, "B": None}, "queue": self.queue, "fx_fires": [],
                "log_id": 77, "timestamp": 1_800_000_000 + self.seq, "engine_session_id": "eng-1",
                "state_revision": {"instance": "eng-1", "seq": self.seq},
                "remote_dj_configured": True, "remote_dj_connected": False, "remote_dj_live": False,
                "remote_dj_owner_supported": True, "manual_mode": False, "mic_live": False}

    @staticmethod
    def aircheck_status():
        return {"available": True, "enabled": True, "ready": True, "state": "idle", "authority_uncertain": False,
                "intent": None, "timeline": None, "latest": None, "last_published": None, "scheduled": [],
                "pending_finalization": False, "control": None, "receipt": None}

    def serve_static(self, route, path):
        if self.stale_edge is not None and path == UNVERSIONED_SCRIPT:
            self.static_requests.append((path, "edge-stale"))
            return route.fulfill(status=200, content_type="application/javascript", body=self.stale_edge)
        if self.versioned_override is not None and path.endswith("/aircheck/manual_console.js"):
            self.static_requests.append((path, "forced-stale"))
            return route.fulfill(status=200, content_type="application/javascript", body=self.versioned_override)
        relative = path[len("/static/"):]
        target = (self.static_root / relative).resolve()
        if not str(target).startswith(str(self.static_root.resolve()) + "/") or not target.is_file():
            self.static_requests.append((path, 404))
            return route.fulfill(status=404, body="not found")
        self.static_requests.append((path, 200))
        kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix == ".js":
            kind = "application/javascript"
        return route.fulfill(status=200, content_type=kind, body=target.read_bytes(),
                             headers={"Cache-Control": "max-age=3600"})

    def handle(self, route, request, html, page_path):
        url = urlsplit(request.url)
        path = url.path
        if url.netloc != "localhost":
            return route.fulfill(status=204, body="")
        if path == page_path and request.resource_type == "document":
            return route.fulfill(status=200, content_type="text/html", body=html)
        if path.startswith("/static/"):
            return self.serve_static(route, path)
        if path == "/api/engine/status/":
            self.status_requests += 1
            if self.status_mode == "hang":
                self.held.append(route)
                return None
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(self.engine_status()))
        if path.startswith("/api/aircheck/manual/") or path.startswith("/api/aircheck/"):
            if request.method == "POST":
                self.commands.append(path)
                return route.fulfill(status=503, content_type="application/json", body="{}")
            self.aircheck_requests += 1
            if self.aircheck_mode == "abort":
                return route.abort()
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(self.aircheck_status()))
        if path.startswith("/media/"):
            return route.fulfill(status=404, body="")
        return route.fulfill(status=200, content_type="application/json", body="{}")


class Page:
    def __init__(self, browser, html, station, path="/"):
        self.station = station
        self.context = browser.new_context(viewport={"width": 1366, "height": 900})
        self.page = self.context.new_page()
        self.errors, self.console_errors = [], []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("console", lambda m: self.console_errors.append(m.text) if m.type == "error" else None)
        self.page.route("**/*", lambda route, request: station.handle(route, request, html, path))
        self.page.goto(f"{BASE}{path}")

    def js(self, expression):
        return self.page.evaluate(expression)

    def wait(self, ms):
        self.page.wait_for_timeout(ms)

    def queue_rows(self):
        return self.js("document.querySelectorAll('#queueList tr[data-item-id]').length")

    def close(self):
        for route in self.station.held:
            try:
                route.abort()
            except Exception:
                pass
        self.context.close()


def iportal_worklet(browser, html, tree):
    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] == "/iportal/":
                body = html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not self.path.startswith("/static/"):
                self.send_error(404)
                return
            self.path = self.path[len("/static"):]
            super().do_GET()

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(tree)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    context = browser.new_context()
    try:
        page = context.new_page()
        page.route("**/api/**", lambda route: route.fulfill(status=200, content_type="application/json", body="{}"))
        page.goto(f"http://127.0.0.1:{server.server_address[1]}/iportal/")
        worklet = page.evaluate("window.IPORTAL_WORKLET_URL")
        loaded = page.evaluate("""(async () => {
            const context = new OfflineAudioContext(1, 128, 48000);
            try { await context.audioWorklet.addModule(window.IPORTAL_WORKLET_URL); return 'loaded'; }
            catch (error) { return String(error); } })()""")
        return worklet, loaded
    finally:
        context.close()
        server.shutdown()
        server.server_close()


def console_html(site, name):
    return (site / f"{name}.html").read_text()


def run(site, baseline, r0155_js, r0156_js, evidence):
    generations = json.loads((site / "GENERATIONS.json").read_text().strip().rstrip("."))
    tree = site / "staticfiles"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # A. The r0156 incident, reproduced on the unmodified r0156 Console: the CDN edge still holds the
        #    r0155 script at the unversioned URL the r0156 page names.
        station = Station(baseline / "staticfiles", stale_edge=r0155_js)
        page = Page(browser, console_html(baseline, "CONSOLE-G1"), station)
        page.wait(3500)
        check("A r0156 page + stale r0155 script: incident reproduced (no queue rows rendered)",
              page.queue_rows() == 0 and any("null" in e or "Cannot" in e for e in page.errors),
              f"rows={page.queue_rows()} errors={page.errors[:2]}")
        page.close()

        # B. Control: the r0156 page with its own script renders the queue.
        station = Station(baseline / "staticfiles", stale_edge=r0156_js)
        page = Page(browser, console_html(baseline, "CONSOLE-G1"), station)
        page.wait(2500)
        check("B r0156 page + r0156 script renders the queue (control)", page.queue_rows() == 2,
              f"rows={page.queue_rows()} errors={page.errors[:2]}")
        page.close()

        # C. r0157: the same stale edge entry can no longer be reached -- the page names a versioned URL.
        station = Station(tree, stale_edge=r0155_js)
        page = Page(browser, console_html(site, "CONSOLE-G2"), station)
        page.wait(3500)
        script_requests = [entry for entry in station.static_requests if entry[0].endswith("manual_console.js")]
        caption = page.js("document.getElementById('manualAircheckState')?.textContent || ''")
        check("C r0157 page loads the versioned script, never the stale edge copy",
              script_requests == [(f"/static/versions/{generations[-1]}/aircheck/manual_console.js", 200)],
              str(script_requests))
        check("C r0157 Console renders queue and Aircheck with a stale edge present",
              page.queue_rows() == 2 and "Ready" in caption and not page.errors,
              f"rows={page.queue_rows()} caption={caption!r} errors={page.errors[:2]}")
        check("C no static request failed", all(status == 200 for _, status in station.static_requests),
              str([e for e in station.static_requests if e[1] != 200]))
        page.close()

        # D. Worst case: an incompatible r0155 script delivered even at the versioned URL. Critical polling
        #    continues; the stale control can neither break it nor send a command.
        station = Station(tree, versioned_override=r0155_js)
        page = Page(browser, console_html(site, "CONSOLE-G2"), station)
        page.wait(2500)
        before = station.status_requests
        station.queue = station.queue + [queue_item(906, "Upcoming Three", 540)]
        page.wait(2500)
        check("D stale r0155 script cannot stop engine polling or queue rendering",
              page.queue_rows() == 3 and station.status_requests > before and not page.errors,
              f"rows={page.queue_rows()} polls={before}->{station.status_requests} errors={page.errors[:2]}")
        page.js("document.getElementById('manualAircheckBtn').click()")
        page.wait(1500)
        check("D the stale control sends no command", station.commands == [], str(station.commands))
        page.close()

        # E. Injected Aircheck render exceptions: contained, control disabled, diagnostics rate-limited,
        #    queue keeps updating, and the control recovers when rendering works again.
        station = Station(tree)
        page = Page(browser, console_html(site, "CONSOLE-G2"), station)
        page.wait(2000)
        page.js("""(() => {
            const node = document.getElementById('manualAircheckTime');
            window.__restoreTime = () => delete node.textContent;
            Object.defineProperty(node, 'textContent', {configurable: true, get() { return 'x'; },
                set() { throw new Error('injected Aircheck render failure'); }});
        })()""")
        page.wait(1500)
        faulted = page.js("[document.getElementById('manualAircheckBtn').disabled,"
                          " document.getElementById('manualAircheckBtn').dataset.fault]")
        before = station.status_requests
        station.queue = [queue_item(907, "After Fault", 30)] + station.queue
        page.wait(5000)
        aircheck_errors = [e for e in page.console_errors if "Aircheck control" in e]
        check("E render failure disables the control and is reported", faulted == [True, "render"], str(faulted))
        check("E engine polling and queue rendering continue during the fault",
              page.queue_rows() == 3 and station.status_requests >= before + 4 and not page.errors,
              f"rows={page.queue_rows()} polls={before}->{station.status_requests} errors={page.errors[:2]}")
        check("E diagnostics are rate-limited", 1 <= len(aircheck_errors) <= 2, f"{len(aircheck_errors)} errors")
        page.js("window.__restoreTime()")
        page.wait(1500)
        recovered = page.js("[document.getElementById('manualAircheckBtn').disabled,"
                            " document.getElementById('manualAircheckBtn').dataset.fault || '']")
        check("E the control recovers once rendering works", recovered == [False, ""], str(recovered))
        # Rejected Aircheck status requests are contained too.
        station.aircheck_mode = "abort"
        page.wait(4000)
        check("E rejected Aircheck requests raise no uncaught error", not page.errors, str(page.errors[:2]))
        # The stale-connection fence still runs: hang engine status and expect the stale marker.
        station.status_mode = "hang"
        page.js("""(() => { const node = document.getElementById('manualAircheckTime');
            Object.defineProperty(node, 'textContent', {configurable: true, get() { return 'x'; },
                set() { throw new Error('injected Aircheck render failure'); }}); })()""")
        stale = False
        for _ in range(30):
            page.wait(1000)
            if page.js("document.getElementById('consoleRoot')?.classList.contains('connection-stale')"):
                stale = True
                break
        check("E stale-connection fence still fires while Aircheck is faulted", stale)
        page.close()

        # H. Optional display elements missing (an older or customised page): the control still works.
        html = console_html(site, "CONSOLE-G2")
        for element in ('id="manualAircheckState"', 'id="manualAircheckBackground"', 'id="manualAircheckTime"'):
            html = html.replace(element, element.replace("id=", "data-removed-id="))
        station = Station(tree)
        page = Page(browser, html, station)
        page.wait(3000)
        state = page.js("document.getElementById('manualAircheckBtn').dataset.state")
        check("H missing optional elements: control renders, queue renders, no errors",
              state == "ready" and page.queue_rows() == 2 and not page.errors,
              f"state={state} rows={page.queue_rows()} errors={page.errors[:2]}")
        page.close()

        # I. Required wiring missing: the control stays disabled, never polls or sends.
        html = console_html(site, "CONSOLE-G2").replace("data-command-url=", "data-missing-command-url=")
        station = Station(tree)
        page = Page(browser, html, station)
        page.wait(3000)
        disabled = page.js("document.getElementById('manualAircheckBtn').disabled")
        check("I missing command endpoint: control disabled, no Aircheck requests, queue renders",
              disabled and station.aircheck_requests == 0 and page.queue_rows() == 2 and not page.errors,
              f"disabled={disabled} aircheck_requests={station.aircheck_requests} rows={page.queue_rows()}")
        page.close()

        # J. An earlier browser session / cached HTML: the G1 page after G2 was published still loads every
        #    asset from its own retained generation.
        station = Station(tree)
        page = Page(browser, console_html(site, "CONSOLE-G1"), station)
        page.wait(2500)
        prefixes = {path.split("/")[3] for path, _ in station.static_requests if path.startswith("/static/versions/")}
        check("J previously loaded G1 page keeps working from its retained generation",
              prefixes == {generations[0]} and all(s == 200 for _, s in station.static_requests)
              and page.queue_rows() == 2 and not page.errors,
              f"generations={prefixes} rows={page.queue_rows()} errors={page.errors[:2]}")
        page.close()

        # K. Every other consumer: no failed static request, every static URL versioned to the current
        #    generation, Admin/adminsortable2 dependencies resolved inside it.
        for name in ("REMOTE_DJ", "MONITORING", "SCHEDULE", "RECORDING", "LOGIN", "ADMIN_INDEX", "ADMIN_ENCODER_ADD",
                     "ADMIN_AUDIO_PIPELINE", "ADMIN_RBDS", "ADMIN_AIRCHECK_CONFIG", "ADMIN_WEATHER_CONFIG",
                     "ADMIN_ROTATION_ADD", "ADMIN_NAVMENU", "IPORTAL"):
            station = Station(tree)
            page = Page(browser, console_html(site, f"{name}-G2"), station)
            page.wait(2000)
            failed = [entry for entry in station.static_requests if entry[1] != 200]
            unversioned = [path for path, _ in station.static_requests
                           if not path.startswith(f"/static/versions/{generations[-1]}/")]
            check(f"K {name}: every static asset loads from the current generation",
                  station.static_requests and not failed and not unversioned,
                  f"{len(station.static_requests)} assets failed={failed[:3]} unversioned={unversioned[:3]}")
            if name in ("ADMIN_INDEX", "ADMIN_ROTATION_ADD", "ADMIN_NAVMENU"):
                css = [p for p, _ in station.static_requests if p.endswith(".css")]
                check(f"K {name}: Admin stylesheet dependencies (@import, images) requested and served",
                      any(p.endswith("/admin/css/base.css") for p in css), str(css[:6]))
            if name in ("ADMIN_ROTATION_ADD", "ADMIN_NAVMENU"):
                check(f"K {name}: adminsortable2 assets served from the generation",
                      any("/adminsortable2/" in p for p, _ in station.static_requests),
                      str([p for p, _ in station.static_requests if "sortable" in p][:3]))
            if name == "REMOTE_DJ":
                check("K REMOTE_DJ: queue rendered, no page errors", page.queue_rows() >= 1 and not page.errors,
                      f"rows={page.queue_rows()} errors={page.errors[:2]}")
            if name == "MONITORING":
                page.js("(() => { window.pollManualAircheckMonitor = () => { throw new Error('injected monitor failure'); }; })()")
                page.wait(3500)
                check("K MONITORING: an Aircheck card failure raises no uncaught error",
                      not [e for e in page.errors if "injected" in e], str(page.errors[:2]))
            page.close()
            if name == "IPORTAL":
                # Worklet module fetches bypass Playwright routing: serve this page and the published tree
                # from a real loopback HTTP server (127.0.0.1 is a secure context).
                worklet, loaded = iportal_worklet(browser, console_html(site, "IPORTAL-G2"), tree)
                check("K IPORTAL: AudioWorklet module loads from the versioned URL",
                      worklet.startswith(f"/static/versions/{generations[-1]}/") and loaded == "loaded",
                      f"url={worklet} result={loaded}")
        browser.close()
    Path(evidence).write_text(json.dumps({"generations": generations, "results": results}, indent=1))
    failed = [r for r in results if not r["pass"]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    site, baseline, old_js, mid_js, evidence = sys.argv[1:6]
    sys.exit(run(Path(site), Path(baseline), Path(old_js).read_bytes(), Path(mid_js).read_bytes(), evidence))
