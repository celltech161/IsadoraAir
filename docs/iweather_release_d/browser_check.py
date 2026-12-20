"""Host-side browser check for iWeather Release D (real headless Chromium, no server, no database).

1. Render the artifacts inside the test sandbox (see weather/tests/render_release_d_artifact.py) into a log.
2. python browser_check.py <that log> <output directory>

The pages and the real replies of the upload and Browse Server endpoints come from the log; Chromium runs the
pages' own JavaScript against them. Fails on any page error, console error or failed static request."""
import base64
import json
import mimetypes
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[2]
ORIGIN = "https://wx.test"


def artifacts(log):
    found = {}
    for name, blob in re.findall(r"^ARTIFACT (\S+) (\S+)$", Path(log).read_text(), re.M):
        found[name] = base64.b64decode(blob)
    return found


def static_roots():
    import django
    roots = [Path(django.__file__).parent / "contrib" / "admin" / "static"]
    roots += sorted(p for p in REPO.glob("*/static") if p.is_dir())
    for site in sorted((Path(sys.executable).parents[1] / "lib").glob("python3*/site-packages")):
        roots += sorted(p for p in site.glob("*/static") if p.is_dir())            # third-party admin add-ons
    return roots


def main(log, out):
    data, out = artifacts(log), Path(out)
    out.mkdir(parents=True, exist_ok=True)
    pages = {"/admin/weather/weatherconfig/1/change/": data["config.html"],
             "/admin/weather/weatheralerttype/": data["alerttypes.html"],
             "/admin/rbds/rbdsmessage/add/": data["rbds_add.html"]}
    refused, ok = json.loads(data["upload_refused.json"]), json.loads(data["upload_ok.json"])
    browse = json.loads(data["browse_root.json"])
    regen = json.loads(data["regenerate_status.json"])
    roots, problems, seen = static_roots(), [], {"upload": []}

    def handle(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.startswith("/static/"):
            for root in roots:
                candidate = root / path[len("/static/"):]
                if candidate.is_file():
                    return route.fulfill(status=200, body=candidate.read_bytes(),
                                         content_type=mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")
            problems.append(f"404 {request.url}")
            return route.fulfill(status=404, body="")
        if path == ok["url"] and request.method == "POST":
            body = request.post_data_buffer or b""
            seen["upload"].append("notes.mp3" if b"notes.mp3" in body else "bed.flac")
            reply = refused if b"notes.mp3" in body else ok
            return route.fulfill(status=reply["status"], content_type="application/json", body=json.dumps(reply["body"]))
        if path == browse["url"]:
            return route.fulfill(status=browse["status"], content_type="application/json", body=json.dumps(browse["body"]))
        if path.endswith("/jsi18n/"):
            return route.fulfill(status=200, content_type="text/javascript", body=data["jsi18n.js"])
        if "/regenerate-forecast/" in path:
            return route.fulfill(status=regen["status"], content_type="application/json", body=json.dumps(regen["body"]))
        if path in pages:
            return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=pages[path])
        problems.append(f"unexpected request {request.method} {request.url}")
        route.fulfill(status=404, body="")

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        context = browser.new_context(viewport={"width": 1280, "height": 1100}, ignore_https_errors=True)
        page = context.new_page()
        page.on("pageerror", lambda error: problems.append(f"page error: {error}"))
        expected = [f"the server responded with a status of {refused['status']}"]    # the deliberately refused upload

        def console(message):
            if message.type == "error":
                if expected and expected[0] in message.text:
                    expected.pop(0)                                      # the browser's own note of that refusal
                else:
                    problems.append(f"console error: {message.text}")

        page.on("console", console)
        page.route("**/*", handle)

        page.goto(ORIGIN + "/admin/weather/weatherconfig/1/change/")
        page.get_by_text("Weather RadioText (RBDS)").first.wait_for(timeout=20000)
        assert page.locator("#id_rbds_weather_mode").input_value() == "split"
        page.locator("#id_rbds_weather_mode").select_option("combined")
        text = page.locator(".field-rbds_radiotext_status").inner_text()
        assert "Salina: 61F | Wind NW 10 mph | Humidity 40%" in text, text
        assert "characters" in text and "Alert" in text, text
        page.locator(".field-rbds_radiotext_status").screenshot(path=str(out / "radiotext-preview.png"))
        for selector in ("#id_forecast_music_bed_enabled", "#id_forecast_music_bed_path", "#id_forecast_music_bed_gain_db",
                         "#fxBrowsePanel ~ *", "#wxBedUpload", "#wxBedPick"):
            assert page.locator(selector).count() >= 1, selector
        assert page.get_by_role("button", name="Browse Server").is_visible()
        assert page.get_by_role("button", name="Upload file…").is_visible()
        # A dropped file the server refuses: the reason is shown and the path stays empty.
        page.evaluate("""() => {const d = new DataTransfer(); d.items.add(new File(['this is not audio'], 'notes.mp3'));
            document.getElementById('wxBedUpload').dispatchEvent(new DragEvent('drop', {dataTransfer: d, bubbles: true, cancelable: true}));}""")
        page.locator("#wxBedStatus").filter(has_text="Not uploaded:").wait_for(timeout=10000)
        assert page.locator("#id_forecast_music_bed_path").input_value() == ""
        # A good file chosen with the button: the path fills in and Save is asked for.
        page.locator("#wxBedFile").set_input_files({"name": "bed.flac", "mimeType": "audio/flac", "buffer": b"fLaC" + bytes(2048)})
        page.locator("#wxBedStatus").filter(has_text="Uploaded bed.flac").wait_for(timeout=10000)
        assert page.locator("#id_forecast_music_bed_path").input_value() == ok["body"]["path"]
        assert "Save" in page.locator("#wxBedStatus").inner_text()
        page.locator("#wxBedUpload").screenshot(path=str(out / "music-bed-upload.png"))
        # Browse Server still opens, over the same field.
        page.get_by_role("button", name="Browse Server").click()
        page.locator("#fxBrowsePanel").wait_for(state="visible", timeout=10000)
        page.wait_for_function("document.getElementById('fxBrowseRoot').options.length > 0", timeout=10000)
        page.locator("#fxBrowsePanel").screenshot(path=str(out / "browse-server.png"))
        page.screenshot(path=str(out / "weather-config-full.png"), full_page=True)

        page.goto(ORIGIN + "/admin/weather/weatheralerttype/")
        page.get_by_role("columnheader", name=re.compile("radiotext", re.I)).first.wait_for(timeout=10000)
        page.screenshot(path=str(out / "alert-types.png"))
        page.goto(ORIGIN + "/admin/rbds/rbdsmessage/add/")
        option = page.locator("#id_source_type option[value='wx']")
        option.wait_for(state="attached", timeout=10000)
        assert "iWeather" in option.inner_text(), option.inner_text()
        page.screenshot(path=str(out / "rbds-message-add.png"))
    print("uploads seen by the stub endpoint:", seen["upload"])
    for line in problems:
        print("PROBLEM", line)
    print("BROWSER CHECK", "PASSED" if not problems else "FAILED")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
