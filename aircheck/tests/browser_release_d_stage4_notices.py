"""Chromium regressions for History notices on Django-rendered fixtures.

Pass the checkout, the render_release_d_corrections_artifact fixture directory,
a synthetic FLAC and an evidence JSON path. All HTTP requests are intercepted.
"""
import copy
import json
import mimetypes
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


def run(tree, render, audio, output):
    html = (render / "recording.html").read_bytes()
    overview = json.loads((render / "overview.json").read_text())
    identities = json.loads((render / "context.json").read_text())
    leg, other = identities["leg"], identities["other"]
    static_roots = list(tree.glob("*/static")) + [tree / "static"]
    site = "http://station.test"
    file_url = f"/recording/file/{leg}/"
    add_url = f"/api/recording/file/{leg}/library/"
    delete_url = f"/api/recording/file/{leg}/delete/"
    offered = {"add_to_library": True, "delete": True, "review_required": False}
    withheld = dict.fromkeys(offered, False)
    visible = {leg: {"url": file_url, "verify_url": None, "availability": "available", "actions": offered},
               other: {"url": None, "verify_url": f"/recording/file/{other}/", "availability": "unverified",
                       "actions": withheld}}
    retained = {"file": "retained", "cleanup": "retained_busy", "track_deleted": True}
    pending = dict(visible[leg], url=None, availability="deleting", actions=withheld,
                   deleted=retained, deletion_retry=True)
    removed = dict(pending, availability="deleted", deleted={"file": "removed"}, deletion_retry=False)

    def variant(changes, *, warning=None):
        state = copy.deepcopy(overview)
        state["upcoming_problem"] = warning
        for item in state["history"]:
            for file in item["files"]:
                file.update(changes.get(file["id"], {}))
        return state

    state = variant(visible)
    poll_count = 0
    delayed = []
    responses = {}
    refused = "Library registration is in progress. Try again when it finishes."
    checks = {}

    def send(route, status, data):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(data))

    def handle(route):
        nonlocal poll_count
        url = urlsplit(route.request.url)
        if url.netloc != "station.test":
            return route.fulfill(status=204)
        if url.path == "/recording/":
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if url.path.startswith("/static/"):
            path = url.path.removeprefix("/static/")
            for directory in static_roots:
                asset = directory / path
                if asset.is_file():
                    return route.fulfill(path=asset, content_type=mimetypes.guess_type(asset)[0])
            return route.fulfill(status=404)
        if url.path == "/api/recording/overview/":
            poll_count += 1
            return send(route, 200, state)
        if parse_qs(url.query).get("verify") == ["1"]:
            return send(route, 200, {"verified": True})
        if url.path in (add_url, delete_url):
            result = responses[url.path].pop(0)
            if result is None:
                delayed.append(route)
            else:
                send(route, *result)
            return
        if url.path == file_url:
            return route.fulfill(content_type="audio/flac", path=audio)
        return route.fulfill(status=204)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required",
                                           "--host-resolver-rules=MAP * ~NOTFOUND"])
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())
        page.route("**/*", handle)
        page.goto(site + "/recording/", wait_until="domcontentloaded")
        page.get_by_role("tab", name="History").click()
        row = page.locator(f'#list-history li[data-file="{leg}"]')
        notice = page.locator(f'#recNotice [data-file="{leg}"]')
        other_notice = page.locator(f'#recNotice [data-file="{other}"]')
        verify = page.locator(f'#list-history li[data-file="{other}"]').get_by_role("button", name="Verify file")
        delete = row.get_by_role("button", name=re.compile("^Delete "))
        player = row.locator("audio")
        player.evaluate("async el => {window.savedPlayer = el; await el.play()}")
        page.wait_for_function("window.savedPlayer.currentTime > 0")

        responses[add_url] = [None]
        responses[delete_url] = [(409, {"error": refused})]
        with page.expect_request(lambda request: urlsplit(request.url).path == add_url):
            row.get_by_role("button", name="Add to Library").click()
        delete.click()
        expect(notice).to_contain_text(refused)
        before = poll_count
        with page.expect_response(lambda response: response.url.endswith("/api/recording/overview/")):
            send(delayed.pop(), 200, {"ok": True, "library": "pending"})
        checks["old_add_cannot_replace_delete_refusal"] = refused in notice.inner_text()
        checks["old_add_still_reconciles_history"] = poll_count > before

        # An unrelated success expires while a refusal's Dismiss button holds focus.
        responses[delete_url] = [(409, {"error": refused})]
        delete.click()
        expect(notice).to_contain_text(refused)
        warning = "Upcoming recordings cannot be listed right now."
        state = variant(visible, warning=warning)
        verify.click()
        expect(other_notice).to_contain_text("File verified.")
        dismiss = notice.get_by_role("button", name=re.compile("^Dismiss"))
        dismiss.focus()
        dismiss.evaluate("el => {window.savedDismiss = el}")
        expect(page.locator("#recProblem")).to_have_text(warning)
        expect(other_notice).to_have_count(0, timeout=6500)
        checks["unrelated_expiry_preserves_focus"] = dismiss.evaluate(
            "el => el === window.savedDismiss && el === document.activeElement")
        checks["ongoing_poll_preserves_preview"] = player.evaluate("el => el === window.savedPlayer && !el.paused")
        dismiss.click()
        expect(notice).to_have_count(0)

        # A pending result stays visible before the overview catches up.
        responses[delete_url] = [(503, {"error": "Try again to finish deletion.", "pending": True})]
        delete.click()
        expect(notice).to_have_class(re.compile("n-pending"))
        state = variant(visible | {leg: pending})
        verify.click()
        finish = row.get_by_role("button", name=re.compile("^Finish deleting "))
        expect(finish).to_be_visible()
        expect(notice).to_contain_text("Try again to finish deletion.")
        expect(page.locator("#recProblem")).to_be_hidden()
        page.wait_for_function("""window.savedPlayer.paused && !window.savedPlayer.isConnected
                                  && !window.savedPlayer.hasAttribute('src')""")

        # Same action and same file. A delayed Finish error must not replace the newer terminal notice.
        responses[delete_url] = [None, (200, {"file": "retained", "message": "The file was kept."})]
        with page.expect_request(lambda request: urlsplit(request.url).path == delete_url):
            finish.click()
        finish.click()
        expect(notice).to_have_class(re.compile("n-warning"))
        with page.expect_response(lambda response: response.url.endswith("/api/recording/overview/")):
            send(delayed.pop(), 503, {"error": "Older finish is uncertain.", "pending": True})
        checks["old_finish_error_cannot_replace_new_result"] = "The file was kept." in notice.inner_text()

        # A subsequent successful Finish replaces the prior notice and expires normally.
        responses[delete_url] = [(200, {"file": "removed", "message": "File deleted."})]
        state = variant(visible | {leg: removed})
        finish.click()
        expect(notice).to_contain_text("File deleted.")
        expect(notice).to_have_count(0, timeout=6500)
        expect(finish).to_have_count(0)
        checks["pending_finish_dismiss_and_preview_revocation"] = True
        browser.close()
    assert not errors, errors
    output.write_text(json.dumps(checks, indent=2) + "\n")
    print(json.dumps(checks, indent=2))
    assert all(checks.values()), checks


if __name__ == "__main__":
    run(*map(Path, sys.argv[1:]))
