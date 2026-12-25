import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from openswarm import projection
from openswarm.store import Swarm
from openswarm.web import BRIEF_LIMIT, make_server


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture
def board():
    server = make_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get("Content-Type", ""), err.read()


def test_page_and_empty_list(board):
    status, ctype, body = fetch(board + "/")
    assert status == 200 and ctype.startswith("text/html")
    assert b"/api/swarm/" in body and b"<svg" in body

    status, ctype, body = fetch(board + "/api/swarms")
    assert status == 200 and ctype.startswith("application/json")
    assert json.loads(body)["swarms"] == []


def test_swarm_api(board, tmp_path):
    swarm = Swarm.create("Web demo", cwd=str(tmp_path))
    with swarm.edit() as state:
        state["members"]["parser"] = {
            "role": "worker", "backend": "claude", "model": "", "state": "working",
            "brief": "x" * (BRIEF_LIMIT + 500), "turns": 1, "wake_mode": "mentions", "error": "",
            "last_read_seq": 0, "last_post_seq": 0, "parent": "coordinator", "channels": ["main"],
        }
    swarm.post("coordinator", "@parser please parse; see #1 and cc @all")
    swarm.post("parser", "@coordinator [done] parsed")
    swarm.post("openswarm", "@coordinator [error] parser crashed. fyi @parser")

    status, _, body = fetch(board + "/api/swarms")
    assert status == 200
    swarms = json.loads(body)["swarms"]
    assert [s["id"] for s in swarms] == [swarm.id]
    assert swarms[0]["head"] == 3 and swarms[0]["live_workers"] == ["parser"]
    assert swarms[0]["working"] == ["parser"] and swarms[0]["workers"] == 1

    status, ctype, body = fetch(f"{board}/api/swarm/{swarm.id}?since=0")
    assert status == 200 and ctype.startswith("application/json")
    data = json.loads(body)
    assert data["state"]["id"] == swarm.id and data["state"]["head"] == 3
    assert data["harnesses"]["claude"] == "Claude Code"
    assert len(data["state"]["members"]["parser"]["brief"]) == BRIEF_LIMIT
    assert [m["seq"] for m in data["messages"]] == [1, 2, 3]
    assert data["messages"][0]["mentions"] == ["all", "parser"]
    assert data["messages"][1]["mentions"] == ["coordinator"]
    assert {"seq", "agent", "text", "time", "mentions"} <= set(data["messages"][2])
    assert data["messages"][2]["fyi"] == ["parser"] and "fyi" not in data["messages"][1]
    inbox = data["state"]["coordinator_inbox"]
    assert inbox["unread"] == [2, 3] and not inbox["waiting"] and inbox["oldest"]
    swarm.update_member("coordinator", last_read_seq=3, waiting_beat=time.time())
    inbox = json.loads(fetch(f"{board}/api/swarm/{swarm.id}?since=3")[2])["state"]["coordinator_inbox"]
    assert inbox == {"waiting": True, "unread": [], "oldest": None}
    swarm.update_member("parser", state="killed")  # a finished swarm: nothing to warn about
    assert "coordinator_inbox" not in json.loads(fetch(f"{board}/api/swarm/{swarm.id}")[2])["state"]

    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=2")
    assert status == 200 and [m["seq"] for m in json.loads(body)["messages"]] == [3]

    # a unique id prefix resolves like everywhere else
    status, _, body = fetch(f"{board}/api/swarm/{swarm.id[:15]}?since=3")
    assert status == 200 and json.loads(body)["messages"] == []

    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=abc")
    assert status == 400 and "error" in json.loads(body)


def test_member_progress_api(board, tmp_path):
    swarm = Swarm.create("Progress", cwd=str(tmp_path))
    with swarm.edit() as state:
        state["members"]["w"] = {"role": "worker", "backend": "claude", "model": "", "state": "working",
                                 "turns": 0, "cwd": str(tmp_path), "brief": "b", "error": ""}
    (swarm.logs / "w.001.prompt").write_text("You are w")
    (swarm.logs / "w.001.out").write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}}]}}) + "\n")

    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}/member/w")
    data = json.loads(body)
    assert status == 200 and data["turn"]["running"] and data["turn"]["items"][0]["label"] == "ls"
    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=0")
    assert json.loads(body)["state"]["members"]["w"]["activity"]["last"]["kind"] == "run"
    assert fetch(f"{board}/api/swarm/{swarm.id}/member/nobody")[0] == 404
    assert fetch(f"{board}/api/swarm/{swarm.id}/member/coordinator")[0] == 404
    assert fetch(f"{board}/api/swarm/{swarm.id}/member/w?turn=x")[0] == 400


def test_unknown_and_bad_ids(board, tmp_path):
    Swarm.create("Other", cwd=str(tmp_path))
    for bad in ("no-such-swarm", "..%2F..%2Fetc", "%2Ftmp"):
        status, ctype, body = fetch(f"{board}/api/swarm/{bad}?since=0")
        assert status == 404, bad
        assert ctype.startswith("application/json") and "error" in json.loads(body)
    status, _, _ = fetch(board + "/nope")
    assert status == 404


def test_half_written_state_does_not_kill_server(board, tmp_path):
    swarm = Swarm.create("Broken", cwd=str(tmp_path))
    swarm.state_path.write_text("{not json", encoding="utf-8")
    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=0")
    assert status == 503 and "error" in json.loads(body)
    status, _, body = fetch(board + "/api/swarms")  # list_all skips the broken swarm
    assert status == 200 and json.loads(body)["swarms"] == []


def post(url, data, headers=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_lessons_api(board):
    from openswarm import lessons
    status, _, body = fetch(board + "/api/lessons")
    assert status == 200 and json.loads(body) == {"text": "", "limit": lessons.LIMIT, "editable": True}
    # another site's page cannot add the header, so it cannot write
    assert post(board + "/api/lessons", {"text": "- injected"})[0] == 403
    status, data = post(board + "/api/lessons", {"text": "- split by files\n"}, {"X-OpenSwarm": "1"})
    assert status == 200 and data["text"] == "- split by files" and lessons.read() == "- split by files\n"
    status, data = post(board + "/api/lessons", {"text": "x" * (lessons.LIMIT + 1)}, {"X-OpenSwarm": "1"})
    assert status == 400 and "under" in data["error"]
    assert post(board + "/api/lessons", {"nope": 1}, {"X-OpenSwarm": "1"})[0] == 400
    assert json.loads(fetch(board + "/api/lessons")[2])["text"] == "- split by files"


def test_user_post_api(board, tmp_path, monkeypatch):
    from openswarm import user
    started = []
    monkeypatch.setattr(user, "ensure_daemon", lambda swarm: started.append(swarm.id))
    swarm = Swarm.create("Join in", cwd=str(tmp_path))
    with swarm.edit() as state:
        state["members"]["parser"] = {"role": "worker", "backend": "claude", "model": "", "state": "waiting",
                                      "turns": 1, "last_read_seq": 0, "last_post_seq": 0, "channels": []}
    url = f"{board}/api/swarm/{swarm.id}"
    assert post(url + "/post", {"text": "@parser go"})[0] == 403  # no header: another site's page
    status, data = post(url + "/preview", {"text": "@parser go. fyi @coordinator @nobody"}, {"X-OpenSwarm": "1"})
    assert status == 200 and data == {"wakes": ["parser"], "fyi": ["coordinator"], "unknown": ["nobody"]}
    assert swarm.read_state()["head"] == 0  # a preview posts nothing
    status, data = post(url + "/post", {"text": "@parser go"}, {"X-OpenSwarm": "1"})
    assert status == 200 and data["seq"] == 1 and data["wakes"] == ["parser"] and started == [swarm.id]
    msgs = json.loads(fetch(url + "?since=0")[2])["messages"]
    assert msgs[0]["agent"] == "user" and msgs[0]["mentions"] == ["parser"]
    assert post(url + "/post", {"text": "  "}, {"X-OpenSwarm": "1"})[0] == 400
    assert post(url + "/post", {"text": "hi", "channel": "nope"}, {"X-OpenSwarm": "1"})[0] == 400
    assert post(f"{board}/api/swarm/nope-123/post", {"text": "hi"}, {"X-OpenSwarm": "1"})[0] == 404
    assert post(url + "/post", {"nope": 1}, {"X-OpenSwarm": "1"})[0] == 400


# ---- the deterministic views (projection, history, media, stream) ---------

def request(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def live(name="w", **fields):
    member = {"role": "worker", "backend": "claude", "model": "", "state": "waiting", "turns": 1,
              "brief": "b", "error": "", "wake_mode": "mentions", "parent": "coordinator",
              "channels": ["main"], "last_read_seq": 0, "last_post_seq": 0}
    member.update(fields)
    return name, member


def make_board_swarm(tmp_path, title="View", **member_fields):
    swarm = Swarm.create(title, cwd=str(tmp_path))
    with swarm.edit() as state:
        name, member = live(**member_fields)
        state["members"][name] = member
    return swarm


def test_projection_endpoint_caches_by_etag(board, tmp_path):
    swarm = make_board_swarm(tmp_path, state="working")
    url = f"{board}/api/swarm/{swarm.id}/projection"
    status, headers, body = request(url)
    tag = headers["ETag"]
    data = json.loads(body)
    assert status == 200 and tag.startswith('W/"') and headers["Content-Type"].startswith("application/json")
    assert headers["Cache-Control"] == "no-store"
    assert data["swarm_id"] == swarm.id and data["plan"]["present"] is False and data["closed"] is False
    assert [m["name"] for m in data["members"]] == ["coordinator", "w"], "the coordinator leads the rows"
    assert [m for m in data["members"] if m["name"] == "coordinator"][0]["task"] is None
    assert data["counts"]["working"] == 1
    assert data["threads"][0]["tasks"][0]["state"] == "active", "a turn in flight is the only running task"
    assert [m for m in data["members"] if m["name"] == "w"][0]["activity"] is not None

    cached = request(url, {"If-None-Match": tag})
    assert cached[:1] == (304,) and cached[2] == b"" and cached[1]["ETag"] == tag
    assert request(url, {"If-None-Match": '*'})[0] == 304
    swarm.update_member("w", state="waiting")
    swarm.post("w", "@coordinator [done] shipped")
    changed = request(url, {"If-None-Match": tag})
    assert changed[0] == 200 and changed[1]["ETag"] != tag
    assert json.loads(changed[2])["threads"][0]["tasks"][0]["state"] == "done"
    assert request(f"{board}/api/swarm/nope-999/projection")[0] == 404

    broken = Swarm.create("Half written", cwd=str(tmp_path))
    broken.state_path.write_text("{not json", encoding="utf-8")
    assert request(f"{board}/api/swarm/{broken.id}/projection")[0] == 503


def test_projection_names_a_live_member_with_no_task(board, tmp_path):
    """The warnings a coordinator has to act on must reach a viewer, not only the write path."""
    swarm = make_board_swarm(tmp_path, "Gaps")
    projection.write_plan(swarm, {"goal": {"title": "Ship the view"}, "tasks": {}})
    data = json.loads(request(f"{board}/api/swarm/{swarm.id}/projection")[2])
    assert data["plan"]["present"] is True
    assert [m["name"] for m in data["members"] if m["role"] == "worker"] == ["w"]
    assert any(note.startswith("w is live with no task") for note in data["plan"]["warnings"])


def test_messages_endpoint_pages_backwards(board, tmp_path):
    swarm = make_board_swarm(tmp_path, "History")
    for index in range(25):
        swarm.post("w", f"@coordinator note {index}")
    url = f"{board}/api/swarm/{swarm.id}/messages"
    everything = json.loads(request(url)[2])
    assert everything["total_count"] == 25 and everything["has_earlier"] is False
    assert [m["seq"] for m in everything["messages"]] == list(range(1, 26))
    assert everything["messages"][0]["mentions"] == ["coordinator"]

    first = json.loads(request(f"{url}?limit=10")[2])
    assert [m["seq"] for m in first["messages"]] == list(range(16, 26))
    assert first["has_earlier"] is True and first["next_before"] == 16
    second = json.loads(request(f"{url}?limit=10&before={first['next_before']}")[2])
    assert [m["seq"] for m in second["messages"]] == list(range(6, 16))
    assert json.loads(request(f"{url}?before=3")[2])["messages"][-1]["seq"] == 2
    assert json.loads(request(f"{url}?limit=0")[2])["messages"][-1]["seq"] == 25
    assert len(json.loads(request(f"{url}?limit=99999")[2])["messages"]) == 25
    tail = json.loads(request(f"{url}?limit=200")[2])["messages"]
    legacy = json.loads(request(f"{board}/api/swarm/{swarm.id}?since=0")[2])["messages"]
    assert [m["seq"] for m in tail] == [m["seq"] for m in legacy]

    assert request(f"{url}?before=x")[0] == 400 and request(f"{url}?limit=x")[0] == 400
    assert request(f"{board}/api/swarm/nope-999/messages")[0] == 404


def test_media_endpoint_only_serves_what_the_swarm_declared(board, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    swarm = Swarm.create("Shots", cwd=str(work))
    with swarm.edit() as state:
        name, member = live(cwd=str(work))
        state["members"][name] = member
    png = work / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 40)
    url = f"{board}/api/swarm/{swarm.id}/media"
    status, headers, body = request(f"{url}?path={urllib.parse.quote(str(png))}")
    assert status == 200 and headers["Content-Type"] == "image/png" and body == png.read_bytes()
    (tmp_path / "elsewhere.png").write_bytes(b"\x89PNG\r\n\x1a\nsmall")
    for path, expected in ((str(tmp_path / "elsewhere.png"), 403), (str(work / "../elsewhere.png"), 403),
                           ("/etc/passwd", 403), ("", 404), (str(work / "gone.png"), 404), (str(work), 404)):
        assert request(f"{url}?path={urllib.parse.quote(path)}")[0] == expected, path
    (work / "note.txt").write_text("plain", encoding="utf-8")
    assert request(f"{url}?path={urllib.parse.quote(str(work / 'note.txt'))}")[0] == 404
    (work / "big.png").write_bytes(b"0" * (8 * 1024 * 1024 + 1))
    assert request(f"{url}?path={urllib.parse.quote(str(work / 'big.png'))}")[0] == 413
    assert request(f"{board}/api/swarm/nope-999/media?path={urllib.parse.quote(str(png))}")[0] == 404


def read_frames(fp, count):
    """The next ``count`` SSE frames off an open stream, as ``(event, data)``."""
    out = []
    while len(out) < count:
        line = fp.readline().decode("utf-8")
        if not line.startswith("event: "):
            continue
        data = fp.readline().decode("utf-8")
        fp.readline()  # the blank line that closes a frame
        out.append((line[len("event: "):].strip(), data.split(":", 1)[1].strip()))
    return out


def test_events_stream_pushes_the_view_and_new_posts(board, tmp_path):
    swarm = make_board_swarm(tmp_path, "Stream")
    parts = urllib.parse.urlsplit(board)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=6)
    conn.request("GET", f"/api/swarm/{swarm.id}/events")
    resp = conn.getresponse()
    assert resp.status == 200 and resp.getheader("Content-Type") == "text/event-stream"
    try:
        opening = read_frames(resp.fp, 1)
        assert opening[0][0] == "projection"
        assert json.loads(opening[0][1])["head"] == 0 and json.loads(opening[0][1])["progress"] == {"done": 0, "total": 1}
        swarm.post("user", "@w look at this")
        arrived = read_frames(resp.fp, 2)
        assert [name for name, _ in arrived] == ["message", "projection"]
        assert json.loads(arrived[0][1])["seq"] == 1 and json.loads(arrived[0][1])["agent"] == "user"
        assert json.loads(arrived[1][1])["head"] == 1
    finally:
        conn.close()
    assert fetch(f"{board}/api/swarm/{swarm.id}/projection")[0] == 200, "the board still answers"
    assert fetch(f"{board}/api/swarm/nope-999/events")[0] == 404


def test_the_board_starts_swarms_and_manages_agents(board, tmp_path, monkeypatch):
    from openswarm.harnesses import BACKENDS
    for be in BACKENDS.values():
        monkeypatch.setattr(be, "available", lambda: True)
        monkeypatch.setattr(be, "models", lambda: [])
    h = {"X-OpenSwarm": "1"}
    status, _, body = fetch(board + "/api/harnesses")
    info = json.loads(body)
    assert status == 200 and {r["backend"] for r in info["harnesses"]} == set(BACKENDS) and info["access"]
    assert any(r.get("efforts") for r in info["harnesses"]) and info["folders"] == []

    agent = {"name": "chat", "backend": "claude", "effort": "high"}
    assert post(board + "/api/swarms", {"cwd": str(tmp_path), "agent": agent})[0] == 403
    assert post(board + "/api/swarms", {"cwd": str(tmp_path / "nowhere"), "agent": agent}, h)[0] == 400
    assert post(board + "/api/swarms", {"cwd": str(tmp_path), "agent": {"name": "chat"}}, h)[0] == 400
    assert post(board + "/api/swarms", {"cwd": str(tmp_path), "agent": "chat"}, h)[0] == 400
    status, made = post(board + "/api/swarms", {"title": "", "cwd": str(tmp_path), "agent": agent}, h)
    assert status == 200 and made["workers"][0]["name"] == "chat"
    sid = made["swarm_id"]
    assert json.loads(fetch(board + "/api/harnesses")[2])["folders"] == [str(tmp_path)]

    url = f"{board}/api/swarm/{sid}"
    status, data = post(url + "/add", {"name": "helper", "backend": "codex", "brief": "read the docs"}, h)
    assert status == 200 and data["workers"][0]["name"] == "helper"
    assert post(url + "/add", {"name": "helper", "backend": "codex"}, h)[0] == 400
    assert post(url + "/add", {"name": "x", "backend": "codex", "model": 5}, h)[0] == 400
    assert post(url + "/stop", {"name": "chat"}, h) == (200, {"stopped": False})
    assert post(url + "/kill", {"name": "helper"}, h)[0] == 200
    assert post(url + "/kill", {"name": "helper"}, h)[0] == 404
    assert post(url + "/kill", {}, h)[0] == 400
    members = json.loads(fetch(url)[2])["state"]["members"]
    assert members["helper"]["state"] == "killed" and "coordinator" not in members
    assert post(url + "/revive", {"name": "chat"}, h)[0] == 404  # not ended
    assert post(url + "/revive", {"name": "helper"}, h) == (200, {"revived": ["helper"], "fresh": ["helper"]})
    assert post(url + "/end", {}, h)[1]["ended"] == ["chat", "helper"]
    assert post(url + "/end", {}, h)[0] == 400  # nobody live
    assert post(url + "/revive", {"name": "all"}, h)[1]["revived"] == ["chat", "helper"]
    assert json.loads(fetch(url)[2])["state"]["members"]["chat"]["state"] == "waiting"

    assert post(f"{board}/api/swarm/{sid[:12]}/delete", {}, h)[0] == 404, "writes need the exact id"
    assert post(url + "/delete", {}, h)[0] == 200
    assert fetch(url)[0] == 404 and json.loads(fetch(board + "/api/swarms")[2])["swarms"] == []
    assert post(url + "/delete", {}, h)[0] == 404
    assert post(board + "/api/swarm/x/nope", {}, h)[0] == 404
