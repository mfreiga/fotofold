"""/web: the local page. Actions are tested by calling them directly (as the page would through
the server); one test goes through real HTTP for the safety checks."""

import http.client
import io
import json
import shutil
import threading
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image

from conftest import file_hashes
from photosorter.executor import apply, resume
from photosorter.planner import apply_edits, build_plan
from photosorter.planner import analyze as analyze_folder
from photosorter.webui import THUMB, Preview, WebSession


def preview_session(srt, dump) -> WebSession:
    items, ignored = analyze_folder(dump, srt.lib)
    plan = build_plan(dump, items, ignored, srt.lib, srt.s, srt.places)
    plan.assign_names()
    return WebSession(srt.lib, srt.s, lambda: srt.places, Preview(plan, items, []))


def library_session(srt) -> WebSession:
    return WebSession(srt.lib, srt.s, lambda: srt.places)


def folders(plan) -> list[str]:
    return sorted(t.rel_dir(plan.settings) for t in plan.trips)


def test_http_only_with_secret_and_right_host(dump, sorter):
    sess = preview_session(sorter(), dump)
    ready = threading.Event()
    seen: dict = {}
    errors: list = []

    def client() -> None:
        try:
            ready.wait(10)
            url = urlparse(sess.url)
            port = url.port
            token = sess.token

            def get(path, headers=None):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                c.request("GET", path, headers=headers or {})
                r = c.getresponse()
                return r.status, r.getheader("Content-Type"), r.read()

            def post(action, data, headers):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
                c.request("POST", f"/api/{action}", body=json.dumps(data),
                          headers={"Content-Type": "application/json", **headers})
                r = c.getresponse()
                return r.status, r.read()

            seen["no_token"] = get("/")[0]
            seen["wrong_token"] = get("/?t=nope")[0]
            seen["page"] = get(f"/?t={token}")
            seen["wrong_host"] = get(f"/?t={token}", {"Host": f"evil.example:{port}"})[0]
            seen["state_no_header"] = get("/api/state")[0]
            seen["state"] = json.loads(get("/api/state", {"X-Fotofold": token})[2])
            seen["thumb"] = get(f"/thumb/0?t={token}")
            seen["thumb_no_token"] = get("/thumb/0")[0]
            seen["post_no_header"] = post("rename", {"number": 1, "name": "x"}, {})[0]
            status, body = post("rename", {"number": 1, "name": "tenerife"}, {"X-Fotofold": token})
            seen["rename"] = (status, json.loads(body))
            seen["close"] = json.loads(post("close", {}, {"X-Fotofold": token})[1])
        except Exception as e:  # reported below, in the test's thread
            errors.append(e)
            sess.closed.set()

    t = threading.Thread(target=client)
    t.start()
    sess.serve(open_browser=False, on_ready=lambda url: ready.set())
    t.join(30)
    assert not errors, errors
    assert sess.url.startswith("http://127.0.0.1:")
    assert seen["no_token"] == seen["wrong_token"] == seen["wrong_host"] == 403
    assert seen["state_no_header"] == seen["thumb_no_token"] == seen["post_no_header"] == 403
    status, ctype, body = seen["page"]
    assert status == 200 and ctype.startswith("text/html") and b"Fotofold" in body
    assert seen["state"]["mode"] == "preview" and len(seen["state"]["preview"]["trips"]) == 5
    status, ctype, body = seen["thumb"]
    assert status == 200 and ctype == "image/jpeg" and body[:2] == b"\xff\xd8"
    status, answer = seen["rename"]
    assert status == 200 and answer["ok"], answer
    assert any("tenerife" in t["folder"] for t in answer["state"]["preview"]["trips"])
    assert seen["close"]["ok"] and sess.closed.is_set()


def test_preview_changes_are_replayed_like_the_terminal(dump, sorter):
    """Rename, merge and split from the page are remembered, so the terminal can make the plan
    again after a setting change and get the same trips."""
    srt = sorter()
    sess = preview_session(srt, dump)
    plan = sess.preview.plan
    by_folder = {t.rel_dir(srt.s): t.number for t in plan.trips}
    r = sess.call("merge", {"a": by_folder["mallorca_2025"], "b": by_folder["barcelona_2025"], "name": "spain"})
    assert r["ok"], r
    spain = next(t for t in plan.trips if t.rel_dir(srt.s) == "spain_2025")
    r = sess.call("split", {"number": spain.number, "day": "2025-07-19", "name": ""})
    assert r["ok"], r
    rome = next(t for t in plan.trips if t.rel_dir(srt.s) == "rome_2026")
    assert sess.call("rename", {"number": rome.number, "name": "roma"})["ok"]
    assert "roma_2026" in folders(plan) and "spain_2025" in folders(plan) and "barcelona_2025" in folders(plan)

    again = build_plan(dump, sess.preview.scanned, plan.ignored_files, srt.lib, srt.s, srt.places)
    assert apply_edits(again, sess.preview.edits, srt.places) == 0
    again.assign_names()
    assert folders(again) == folders(plan)


def test_preview_refusals(dump, sorter):
    sess = preview_session(sorter(), dump)
    assert not sess.call("rename", {"number": 99, "name": "x"})["ok"]
    assert not sess.call("rename", {"number": 1, "name": "  "})["ok"]
    event = next(t for t in sess.preview.plan.trips if t.kind == "event")
    r = sess.call("split", {"number": event.number, "day": event.start.isoformat()})
    assert not r["ok"] and "event" in r["error"]
    r = sess.call("library", {})
    assert not r["ok"], "the library view waits until the preview is copied"
    assert not sess.call("nonsense", {})["ok"]


def test_copy_through_the_page_matches_go(dump, sorter):
    a, b = sorter("web"), sorter("terminal")
    sess = preview_session(a, dump)
    r = sess.call("go", {})
    assert r["ok"], r
    assert r["state"]["done"]["copied"] == 129 and r["state"]["busy"] == ""
    assert apply(b.plan(dump), b.lib)["copied"] == 129
    assert a.tree() == b.tree()
    assert a.trips() == b.trips()
    # The library view is open now; the preview is gone.
    assert sess.call("library", {})["ok"]
    assert not sess.call("go", {})["ok"]


def test_stop_button_then_resume(dump, sorter):
    a, b = sorter("web"), sorter("terminal")
    sess = preview_session(a, dump)
    progress = sess._progress

    def press_stop_at_40(label, done, total):
        if done >= 40:
            sess.stop_requested = True
        progress(label, done, total)

    sess._progress = press_stop_at_40
    r = sess.call("go", {})
    assert not r["ok"] and r["state"]["stopped"]["reason"] == "you stopped it"
    assert not sess.closed.is_set(), "Stop on the page keeps the page open"
    assert a.lib.unfinished_run() is not None
    assert sess.call("library", {})["ok"]
    assert sess.state()["library"]["unfinished"]
    r = sess.call("rename", {"folder": "mallorca_2025", "name": "x"})
    assert not r["ok"] and "/resume" in r["error"]

    assert resume(a.lib, a.s)["copied"] > 0
    apply(b.plan(dump), b.lib)
    assert a.tree() == b.tree()


def test_library_changes_and_undo(dump, sorter):
    srt = sorter()
    apply(srt.plan(dump), srt.lib)
    before = file_hashes(srt.out)
    sess = library_session(srt)
    trips = {t["folder"] for t in sess.state()["library"]["trips"]}
    assert {"mallorca_2025", "barcelona_2025", "rome_2026"} <= trips

    r = sess.call("rename", {"folder": "mallorca_2025", "name": "ibiza"})
    assert r["ok"], r
    assert (srt.out / "ibiza_2025").is_dir() and not (srt.out / "mallorca_2025").exists()
    assert r["state"]["library"]["last"]["kind"] == "edit"
    r = sess.call("merge", {"a": "ibiza_2025", "b": "barcelona_2025", "name": ""})
    assert r["ok"], r
    detail = sess.call("detail", {"what": "libtrip", "folder": "ibiza_2025"})
    assert sum(len(d["thumbs"]) for d in detail["days"]) == 35  # 26 + 9

    assert sess.call("undo", {})["ok"]
    assert sess.call("undo", {})["ok"]
    assert file_hashes(srt.out) == before


def test_duplicates_keep_and_delete(dump, sorter, monkeypatch, tmp_path):
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr("send2trash.send2trash", lambda p: shutil.move(p, trash / Path(p).name))
    srt = sorter()
    apply(srt.plan(dump), srt.lib)
    sess = library_session(srt)
    groups = sess.state()["library"]["groups"]
    assert len(groups) == 2
    first, second = groups

    r = sess.call("review", {"group": first["id"], "delete": []})
    assert r["ok"], r
    assert len(r["state"]["library"]["groups"]) == 1
    assert list(trash.iterdir()) == []

    doomed = next(f for f in second["files"] if not f["kept"])
    r = sess.call("review", {"group": second["id"], "delete": [doomed["id"]]})
    assert r["ok"], r
    assert r["state"]["library"]["groups"] == []
    assert [p.name for p in trash.iterdir()] == [doomed["name"]]
    assert not sess.call("review", {"group": second["id"], "delete": []})["ok"], "already done"


def test_thumbnails(dump, sorter):
    sess = preview_session(sorter(), dump)
    photo = next(it for it in sess.preview.plan.items if it.kind == "photo")
    video = next(it for it in sess.preview.plan.items if it.kind == "video")
    for item in (photo, video):
        data = sess.thumbnail(sess._thumb_id(item.path, item.kind), big=False)
        with Image.open(io.BytesIO(data)) as img:
            assert img.format == "JPEG" and max(img.size) <= THUMB
    assert sess.thumbnail(10_000_000, big=False) is None


def test_web_command_picks_preview_or_library(dump, sorter, monkeypatch, tmp_path):
    from photosorter.tui import App

    opened: list = []

    def fake_serve(self, open_browser=True, on_ready=None):
        opened.append(self.preview is not None)

    monkeypatch.setattr(WebSession, "serve", fake_serve)
    srt = sorter()
    app = App()
    app.s.output_folder = str(srt.out)
    app._places = srt.places
    app.ask = lambda label: "2" if "into" in label else "/cancel"  # into your library, then cancel

    monkeypatch.chdir(dump)
    app.handle("/web")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)
    app.handle("/web")
    monkeypatch.chdir(Path.home())
    app.handle("/web")
    monkeypatch.chdir(empty)
    app.handle(f"/web {dump}")
    assert opened == [True, False, False, True]
    assert srt.tree() == [], "nothing was copied"
