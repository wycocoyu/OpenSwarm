"""The plan contract and the deterministic projection: what the board shows, and why.

These run against the real files a swarm keeps (state.json, board.jsonl, plan.json, the
screenshots on disk) and call the reducer the board calls. Nothing here reimplements the
rules it checks.
"""

import json

import pytest

from openswarm import projection
from openswarm.store import Swarm

WORKER = {"role": "worker", "backend": "claude", "model": "", "state": "waiting", "turns": 1,
          "brief": "your piece", "error": "", "wake_mode": "mentions", "parent": "coordinator",
          "channels": ["main"], "last_read_seq": 0, "last_post_seq": 0}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


def make(work, **members):
    """A swarm whose workers start from WORKER plus whatever the test needs."""
    swarm = Swarm.create("demo", cwd=str(work))
    with swarm.edit() as state:
        for name, fields in members.items():
            state["members"][name] = {**WORKER, "cwd": str(work), **fields}
    return swarm


def shot(folder, name, body=b"\x89PNG\r\n\x1a\n" + b"0" * 40):
    path = folder / name
    path.write_bytes(body)
    return path


# ---- plan.json -------------------------------------------------------------

def test_plan_round_trips_and_normalizes(work):
    swarm = make(work, proto={}, webui={})
    body = {"status": "active", "goal": {"title": "Ship the view", "line": "Plan, then reduce."},
            "tasks": {"proto": "freeze the contract",
                      "webui": {"title": "Render it", "progress": {"done": 2, "total": 3}}},
            "threads": [{"id": "t1", "title": "Backend", "goal": "the reducer", "members": ["proto"]},
                        {"id": "t2", "title": "Frontend", "members": ["webui"]}]}
    plan, warn = projection.validate_plan(body, swarm.read_state()["members"])
    assert warn == []
    assert plan["version"] == projection.PLAN_VERSION and plan["status"] == "active"
    assert plan["tasks"]["proto"] == {"title": "freeze the contract", "progress": None}
    assert plan["tasks"]["webui"]["progress"] == {"done": 2, "total": 3}
    assert [t["members"] for t in plan["threads"]] == [["proto"], ["webui"]]

    out = projection.write_plan(swarm, body)
    assert out["status"] == "planned" and out["warnings"] == [] and out["threads"] == 2
    assert json.loads(projection.plan_path(swarm).read_text())["goal"]["title"] == "Ship the view"
    assert projection.read_plan(swarm) == (plan, [])


def test_plan_reports_everything_it_cannot_use(work):
    swarm = make(work, proto={}, webui={}, helper={"state": "killed"})
    plan, warn = projection.validate_plan(
        {"status": "parked", "version": 2, "goal": 7,
         "tasks": {"proto": {"title": "freeze", "progress": {"done": 5, "total": 2}},
                   "nobody": "a task for a stranger", "Bad Name": "x"},
         "threads": [{"id": "t1", "members": ["proto", "ghost"]},
                     {"id": "t1", "title": "Again", "members": ["proto"]},
                     {"id": "t3", "title": "Frontend", "members": ["webui", "coordinator"]}]},
        swarm.read_state()["members"])
    joined = "\n".join(warn)
    assert 'status \'parked\' is not one of active or closed' in joined
    assert "version 2 is not version 1" in joined
    assert "goal must be an object" in joined
    assert "progress 5/2 does not add up" in joined
    assert "belongs to no member" in joined and "not a member name" in joined
    assert "has no title" in joined  # t1 has no title, so it is shown by its id
    assert "names 'ghost', which is not a member" in joined
    assert "used twice" in joined
    assert "helper is live with no task" not in joined, "a killed member is not asked to carry a task"
    assert plan["status"] == "active" and plan["version"] == 1
    assert plan["goal"] == {"title": "", "line": ""}
    assert plan["tasks"]["proto"]["progress"] is None and "nobody" in plan["tasks"]
    assert plan["threads"][0]["title"] == "t1" and plan["threads"][0]["members"] == ["proto"]
    assert len(plan["threads"]) == 2


def test_plan_warns_about_members_without_a_task_or_a_thread(work):
    swarm = make(work, proto={}, webui={})
    plan, warn = projection.validate_plan(
        {"goal": {"title": "g"}, "tasks": {"proto": "only one"}, "threads": [{"id": "t1", "title": "T"}]},
        swarm.read_state()["members"])
    joined = "\n".join(warn)
    assert "proto has a task but no thread" in joined
    assert "webui is live with no task" in joined
    assert "names no members" in joined
    assert plan["threads"][0]["members"] == []


def test_plan_refuses_only_a_body_that_is_not_a_plan(work):
    swarm = make(work, proto={})
    with pytest.raises(ValueError):
        projection.validate_plan(["not", "a", "plan"], swarm.read_state()["members"])
    assert projection.write_plan(swarm, {"goal": "just a sentence"})["tasks"] == 0


def test_a_plan_written_before_any_member_exists_is_rechecked_once_there_is_one(work):
    swarm = Swarm.create("demo", cwd=str(work), coordinator_backend=None)
    out = projection.write_plan(swarm, {"goal": {"title": "g"}, "tasks": {"proto": "x"}})
    assert not any("belongs to no member" in w for w in out["warnings"]), \
        "an empty roster has nothing to check a task name against yet"
    with swarm.edit() as state:
        state["members"]["web"] = {**WORKER, "cwd": str(work)}
    joined = "\n".join(projection.read_plan(swarm, state["members"])[1])
    assert "task 'proto' belongs to no member of this swarm" in joined
    assert "web is live with no task" in joined


def test_write_plan_is_atomic_and_reads_back(work):
    swarm = make(work, proto={})
    for index in range(20):
        projection.write_plan(swarm, {"goal": {"title": f"try {index}"}, "tasks": {"proto": "x"}})
    assert projection.read_plan(swarm)[0]["goal"]["title"] == "try 19"
    assert list(swarm.dir.glob("plan.json*")) == [projection.plan_path(swarm)]


def test_missing_or_broken_plan_is_a_warning_not_a_crash(work):
    swarm = make(work, proto={})
    assert projection.read_plan(swarm) == (None, [])
    assert projection.project(swarm)["plan"] == {"present": False, "status": "active", "warnings": []}

    projection.plan_path(swarm).write_text("{not json", encoding="utf-8")
    payload = projection.project(swarm)
    assert payload["plan"]["present"] is False and "not JSON" in payload["plan"]["warnings"][0]
    assert payload["closed"] is False and len(payload["members"]) == 2

    projection.plan_path(swarm).write_text('["a list"]', encoding="utf-8")
    payload = projection.project(swarm)
    assert payload["plan"]["present"] is False and "unusable" in payload["plan"]["warnings"][0]
    assert len(payload["members"]) == 2

    projection.plan_path(swarm).write_text("", encoding="utf-8")
    assert projection.read_plan(swarm) == (None, [])


# ---- the reducer -----------------------------------------------------------

def test_no_plan_projects_one_tasks_bucket(work):
    swarm = make(work, proto={}, webui={})
    swarm.post("coordinator", "@proto go")
    swarm.post("webui", "@coordinator I ran the tests")
    payload = projection.project(swarm)
    assert [t["id"] for t in payload["threads"]] == ["tasks"]
    assert payload["threads"][0]["title"] == "Tasks"
    assert payload["goal"] is None and payload["plan"]["present"] is False
    assert [t["member"] for t in payload["threads"][0]["tasks"]] == ["webui", "proto"], "a reported task outranks one that never started"
    assert [t["state"] for t in payload["threads"][0]["tasks"]] == ["review", "queued"]
    assert payload["threads"][0]["summary"]["queued"] == 1 and payload["threads"][0]["summary"]["review"] == 1


def test_threads_follow_the_plan_and_unclaimed_members_are_falled_back(work):
    swarm = make(work, proto={}, webui={}, odd={})
    projection.write_plan(swarm, {"goal": "shape",
                                  "tasks": {"proto": "contract", "webui": {"title": "render",
                                                                           "progress": {"done": 1, "total": 4}}},
                                  "threads": [{"id": "t2", "title": "Surfaces", "members": ["webui"]},
                                              {"id": "t1", "title": "Contract", "members": ["proto"]}]})
    swarm.post("coordinator", "@proto go")
    swarm.post("proto", "@coordinator [done] contract frozen")
    swarm.post("webui", "@coordinator [waiting:@proto] which tokens?")
    payload = projection.project(swarm)
    by_id = {t["id"]: t for t in payload["threads"]}
    assert list(by_id) == ["t2", "unassigned", "t1"]  # the bucket with the worst task leads, then by that state
    assert by_id["t2"]["auto_expand"] and by_id["t2"]["state"] == "blocked"
    assert by_id["t2"]["tasks"][0]["progress"] == {"done": 1, "total": 4}
    assert by_id["t1"]["tasks"][0]["state"] == "done" and not by_id["t1"]["auto_expand"]
    assert [t["member"] for t in by_id["unassigned"]["tasks"]] == ["odd"]
    assert "add them to plan.threads" in by_id["unassigned"]["goal"]
    assert [a["kind"] for a in payload["attention"]] == ["waiting_on"]


def test_status_and_task_state_come_from_the_tags(work):
    swarm = make(work,
                 running={"state": "working", "turn_started": "10:00:00"},
                 reported={},
                 finished={},
                 waiting={"state": "killed"},
                 gone={"state": "killed", "error": "login expired"},
                 idle={"state": "waiting"})
    swarm.post("coordinator", "@reported review this")
    swarm.post("reported", "@coordinator here is my report, is it fine? " + "x" * 500)
    swarm.post("finished", "@coordinator [done] all green, exit 0")
    swarm.post("waiting", "@coordinator [done] shipped it")
    swarm.post("gone", "@coordinator almost, then the CLI broke")
    statuses = {m["name"]: m["status"] for m in projection.project(swarm)["members"]}
    states = {m["name"]: m["task"]["state"] for m in projection.project(swarm)["members"] if m["task"]}
    rows = {m["name"]: m for m in projection.project(swarm)["members"]}
    assert statuses["running"] == "working" and statuses["idle"] == "idle"
    assert statuses["reported"] == "idle", "a long post ending in a question is not a blocked worker"
    assert states["running"] == "active" and states["reported"] == "review", "review is never shown as running"
    assert states["finished"] == "done", "a worker's own [done] tag puts its task in"
    assert states["idle"] == "queued"
    assert statuses["waiting"] == statuses["gone"] == "retired"
    assert rows["waiting"]["task"] is None and rows["gone"]["task"] is None, \
        "a retired member the plan never named is not a piece of progress"
    assert swarm.read_state()["head"] == 5


def test_waiting_on_needs_an_explicit_tag_or_no_answer(work):
    swarm = make(work, asker={}, other={})
    swarm.post("asker", "@coordinator [waiting:@other] still need the schema")
    row = {m["name"]: m for m in projection.project(swarm)["members"]}["asker"]
    assert row["status"] == "waiting_on" and row["waiting_on"] == "other"
    assert row["task"]["state"] == "blocked"

    # once somebody answers it, it is no longer waiting on anyone
    swarm.post("other", "@asker here it is")
    row = {m["name"]: m for m in projection.project(swarm)["members"]}["asker"]
    assert row["status"] == "idle" and row["task"]["state"] == "review"

    # [blocked] with no target falls back to the member's boss
    swarm.post("asker", "@coordinator [blocked] the sandbox refused the write")
    row = {m["name"]: m for m in projection.project(swarm)["members"]}["asker"]
    assert row["status"] == "waiting_on" and row["waiting_on"] == "coordinator"

    # an unrelated post cannot clear a wait, not even one that would wake the asker
    swarm.update_member("asker", wake_mode="any")
    swarm.post("other", "a note that names nobody")
    row = {m["name"]: m for m in projection.project(swarm)["members"]}["asker"]
    assert row["status"] == "waiting_on" and row["task"]["state"] == "blocked"

    swarm.post("coordinator", "@asker use the schema in #3")
    row = {m["name"]: m for m in projection.project(swarm)["members"]}["asker"]
    assert row["status"] == "idle" and row["task"]["state"] == "review"


def test_closed_from_the_plan_or_the_coordinators_post(work):
    swarm = make(work, proto={})
    swarm.post("proto", "@coordinator [done] shipped")
    assert projection.project(swarm)["closed"] is False, "a worker's [done] does not end the swarm"
    swarm.post("coordinator", "[done] all merged, 140 tests green")
    payload = projection.project(swarm)
    assert payload["closed"] is True and payload["progress"] == {"done": 1, "total": 1}
    assert payload["threads"][0]["tasks"][0]["state"] == "done"

    other = make(work, proto={})
    other.post("proto", "@coordinator [done] shipped")
    other.post("coordinator", "[closed] stopped here for now")
    assert projection.project(other)["closed"] is True

    stuck = make(work, proto={})
    stuck.post("coordinator", "@proto go")
    stuck.post("openswarm", "@coordinator [error] proto's turn failed: exit 1")
    stuck.post("coordinator", "[done] wrapped up")
    assert projection.project(stuck)["closed"] is False, "an unanswered error keeps the swarm open"

    plan_closed = make(work, proto={})
    projection.write_plan(plan_closed, {"status": "closed", "tasks": {"proto": "x"}})
    payload = projection.project(plan_closed)
    assert payload["closed"] is True and payload["plan"]["status"] == "closed"
    assert payload["threads"][0]["tasks"][0]["state"] == "queued", "a task that never ran is not done"


def test_attention_is_ordered_and_anchored(work):
    swarm = make(work, asker={}, quotaed={}, slow={}, waiter={})
    swarm.post("openswarm", "@coordinator [stalled] slow has shown no output for 20m")
    swarm.post("waiter", "@coordinator [blocked] need the schema")
    swarm.post("openswarm", "@coordinator [quota] quotaed's turn failed: 429 Too Many Requests")
    swarm.post("asker", "@user which of the two do you want?")
    attention = projection.project(swarm)["attention"]
    assert [(a["kind"], a["member"]) for a in attention] == [
        ("needs_user", "asker"), ("quota", "quotaed"), ("stalled", "slow"), ("waiting_on", "waiter")]
    assert [a["source_seq"] for a in attention] == [4, 3, 1, 2]
    assert all(a["source_seq"] and a["member"] for a in attention)
    assert "429" in attention[1]["text"]
    assert attention[3]["waiting_on"] == "coordinator"


def test_error_and_quota_come_from_the_board_or_the_member(work):
    failed = make(work, proto={})
    failed.post("openswarm", "@coordinator [error] proto's turn failed: command not found: claude")
    payload = projection.project(failed)
    row = [m for m in payload["members"] if m["name"] == "proto"][0]
    assert row["status"] == "error" and row["task"]["state"] == "blocked"
    assert payload["attention"][0]["kind"] == "error" and payload["attention"][0]["source_seq"] == 1

    capped = make(work, proto={"error": "insufficient quota for this plan"})
    row = [m for m in projection.project(capped)["members"] if m["name"] == "proto"][0]
    assert row["status"] == "quota"

    # a turn running now outranks the failure it left behind
    again = make(work, proto={"state": "working", "error": "429 quota"})
    again.post("openswarm", "@coordinator [quota] proto's turn failed: 429")
    row = [m for m in projection.project(again)["members"] if m["name"] == "proto"][0]
    assert row["status"] == "working" and row["task"]["state"] == "active"


def test_stalled_member_is_blocked_from_the_state_field_alone(work):
    swarm = make(work, proto={"stalled_since": "11:02:19"})
    payload = projection.project(swarm)
    assert [m for m in payload["members"] if m["name"] == "proto"][0]["status"] == "stalled"
    assert payload["attention"][0]["kind"] == "stalled" and "quiet since" in payload["attention"][0]["text"]
    assert payload["closed"] is False


def test_needs_user_clears_when_the_user_answers(work):
    swarm = make(work, proto={})
    swarm.post("proto", "@user which branch?")
    assert projection.project(swarm)["attention"][0]["kind"] == "needs_user"
    swarm.post("user", "the one in the worktree")
    assert projection.project(swarm)["attention"] == []
    swarm.post("proto", "@user and now this")
    assert [a["source_seq"] for a in projection.project(swarm)["attention"]] == [3]


def test_projection_is_deterministic_and_taggable(work):
    swarm = make(work, proto={})
    first = projection.project(swarm)
    assert projection.etag(first) == projection.etag(projection.project(swarm))
    assert projection.etag(first).startswith('W/"')
    assert projection.etag_matches(projection.etag(first), projection.etag(first))
    assert not projection.etag_matches('W/"deadbeef"', projection.etag(first))
    swarm.post("proto", "@coordinator [done] it works")
    changed = projection.project(swarm)
    assert projection.etag(changed) != projection.etag(first)
    assert changed["head"] == 1 and first["head"] == 0


def test_reel_keeps_recent_valid_screenshots(work):
    swarm = make(work, proto={}, webui={})
    good = shot(work, "before.png")
    later = shot(work, "after.png")
    outside = work.parent / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\nsmall")
    shot(work, "huge.png", b"0" * (projection.MEDIA_MAX_BYTES + 1))
    shot(work, "notes.txt", b"plain text")
    swarm.post("coordinator", "@proto screenshots please")
    swarm.post("proto", f"@coordinator before\nScreenshot: {good} | the old panel")
    swarm.post("proto", f"@coordinator big\nScreenshot: {work / 'huge.png'} | too heavy")
    swarm.post("webui", f"@coordinator sneaky\nScreenshot: {outside} | not ours\nScreenshot: nope.png | missing")
    swarm.post("webui", f"@coordinator text\nScreenshot: {work / 'notes.txt'} | not an image")
    swarm.post("webui", f"@coordinator after\nScreenshot: {later}")
    reel = projection.project(swarm)["reel"]
    assert [frame["member"] for frame in reel] == ["proto", "webui"]
    assert reel[0]["caption"] == "the old panel" and reel[0]["seq"] == 2
    assert reel[1]["caption"] == "" and reel[1]["path"] == str(later.resolve())
    assert all("/media?path=" in frame["media"] for frame in reel)
    outside.unlink()


def test_reel_keeps_the_newest_frame_of_a_path_and_caps_at_24(work):
    swarm = make(work, proto={})
    again = shot(work, "same.png")
    for index in range(projection.REEL_LIMIT + 6):
        swarm.post("proto", f"Screenshot: {shot(work, f'frame{index:02d}.png')} | frame {index}")
    swarm.post("proto", f"Screenshot: {again} | first caption")
    again.write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 40)
    swarm.post("proto", f"Screenshot: {again} | redrawn")
    reel = projection.project(swarm)["reel"]
    assert len(reel) == projection.REEL_LIMIT
    assert [frame["caption"] for frame in reel[:2]] == ["frame 7", "frame 8"], "the reel reads oldest to newest"
    assert reel[-1]["caption"] == "redrawn" and reel[-1]["seq"] == max(frame["seq"] for frame in reel)
    assert "frame 00" not in " ".join(frame["caption"] for frame in reel)


def test_resolve_media_refuses_escapes_and_oversize(work):
    swarm = make(work, proto={"cwd": str(work)})
    state = swarm.read_state()
    shot(work, "ok.png")
    good = work / "ok.png"
    assert projection.resolve_media(swarm, state, str(good)) == (good.resolve(), "")
    assert projection.resolve_media(swarm, state, "ok.png", str(work))[0] == good.resolve()
    reason = projection.resolve_media(swarm, state, str(work / "../../outside.png"))[1]
    assert reason == "outside the folders this swarm declared"
    assert projection.resolve_media(swarm, state, "/etc/passwd")[1] == "outside the folders this swarm declared"
    assert projection.resolve_media(swarm, state, str(work / "gone.png"))[1] == "no such file"
    assert projection.resolve_media(swarm, state, "ok.txt")[1] == "no such file", "a path that is not there is not an image"
    shot(work, "ok.txt", b"plain text")
    assert projection.resolve_media(swarm, state, "ok.txt")[1] == "not an image"
    assert projection.resolve_media(swarm, state, "")[1] == "no path"
    assert projection.resolve_media(swarm, state, "a\x00b.png")[1] == "no path"
    (work / "big.png").write_bytes(b"0" * (projection.MEDIA_MAX_BYTES + 1))
    assert projection.resolve_media(swarm, state, str(work / "big.png"))[1] == "over the size limit"
    assert projection.resolve_media(swarm, state, str(work / "gone.png"))[1] == "no such file"
    assert projection.resolve_media(swarm, state, str(work))[1] == "no such file"
    link = work / "link.png"
    link.symlink_to("/etc/hosts")
    assert projection.resolve_media(swarm, state, str(link))[1] == "outside the folders this swarm declared"


def test_activity_is_only_read_for_a_running_turn(work):
    from openswarm import progress
    monkey = make(work, proto={"state": "working"}, idle={})
    # a turn in flight writes the log of the turn it is on: one finished turn means 002
    (monkey.logs / "proto.002.out").write_text(
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls -l"}}]}}) + "\n",
        encoding="utf-8")
    rows = {m["name"]: m for m in projection.project(monkey)["members"]}
    assert rows["proto"]["activity"]["last"]["kind"] == "run"
    assert "activity" not in rows["idle"]
    assert progress.current_activity(monkey.logs, "idle", {"state": "waiting"}) is None


def test_a_tag_inside_a_sentence_is_not_a_declaration(work):
    """A bracketed word in prose quotes somebody; it does not declare anything."""
    swarm = make(work, proto={})
    swarm.post("proto", "coordinator 之前贴了 [done]，可我这边测试还没跑完")
    row = [m for m in projection.project(swarm)["members"] if m["name"] == "proto"][0]
    assert row["last_tag"] == "", "a tag inside a sentence is a reference"
    assert row["task"]["state"] == "review"


def test_quoting_somebodys_done_does_not_close_the_swarm(work):
    swarm = make(work, proto={})
    swarm.post("proto", "@coordinator [done] shipped")
    swarm.post("coordinator", "proto 说 [done]，但我驳回了这个做法，重做")
    assert projection.project(swarm)["closed"] is False, "a quoted tag never closes a board"
    swarm.post("coordinator", "重做完成，收到 [done]")
    assert projection.project(swarm)["closed"] is True


def test_members_waiting_on_each_other_are_one_deadlock(work):
    swarm = make(work, a={}, b={})
    swarm.post("a", "@b [waiting] 等你的 diff")
    swarm.post("b", "@a [waiting] 等你的方案")
    rows = {m["name"]: m for m in projection.project(swarm)["members"]}
    assert rows["a"]["waiting_on"] == "b" and rows["b"]["waiting_on"] == "a"
    kinds = [item["kind"] for item in projection.project(swarm)["attention"]]
    assert "waiting_cycle" in kinds, "a wait that comes back around is one ask, not two"
    assert "waiting_on" not in kinds, "a member inside the cycle is not reported twice"
    cycle = [item for item in projection.project(swarm)["attention"] if item["kind"] == "waiting_cycle"][0]
    assert cycle["chain"] == ["a", "b", "a"] and cycle["member"] == "a"


def test_a_longer_wait_chain_is_caught_too(work):
    swarm = make(work, a={}, b={}, c={}, free={})
    swarm.post("a", "@b [waiting] first")
    swarm.post("b", "@c [waiting] then")
    swarm.post("c", "@a [waiting] back again")
    swarm.post("free", "@coordinator [waiting] 这个我卡住了")
    attention = projection.project(swarm)["attention"]
    assert [(item["kind"], item.get("chain")) for item in attention] == [
        ("waiting_cycle", ["a", "b", "c", "a"]), ("waiting_on", None)]


def test_a_resolved_wait_cycle_stops_being_reported(work):
    swarm = make(work, a={}, b={})
    swarm.post("a", "@b [waiting] 等你的 diff")
    swarm.post("b", "@a [waiting] 等你的方案")
    assert any(item["kind"] == "waiting_cycle" for item in projection.project(swarm)["attention"])
    swarm.post("b", "@a diff 已推到 branch x，可以直接看")
    assert projection.project(swarm)["attention"] == [], "an answered wait is not a deadlock"


def test_a_deadlock_ranks_below_a_question_for_the_user(work):
    swarm = make(work, a={}, b={}, asker={})
    swarm.post("a", "@b [waiting] yours")
    swarm.post("b", "@a [waiting] yours")
    swarm.post("asker", "@user 这两个方案要哪个?")
    assert [item["kind"] for item in projection.project(swarm)["attention"]] == ["needs_user", "waiting_cycle"]


def test_plan_fields_the_contract_has_no_room_for_are_named(work):
    swarm = make(work, proto={})
    plan, warn = projection.validate_plan(
        {"goal": {"title": "ship"},
         "tasks": {"proto": {"title": "x", "state": "done", "owner": "boss"}}},
        swarm.read_state()["members"])
    joined = "\n".join(warn)
    assert "state" in joined and "owner" in joined, "an unused field is reported, not dropped in silence"
    assert plan["tasks"]["proto"]["title"] == "x"


def test_thread_states_stay_inside_the_contract(work):
    swarm = make(work, proto={}, webui={})
    projection.write_plan(swarm, {"goal": {"title": "g"},
                                  "tasks": {"proto": "contract", "webui": "docs"},
                                  "threads": [{"id": "t1", "title": "Backend", "members": ["proto"]},
                                              {"id": "t2", "title": "Docs", "members": ["webui"]},
                                              {"id": "t3", "title": "Parked", "members": []}]})
    swarm.post("webui", "@coordinator [done] docs shipped")
    threads = projection.project(swarm)["threads"]
    assert [(t["id"], t["state"]) for t in threads] == [("t3", "queued"), ("t1", "queued"), ("t2", "done")], \
        "an empty thread still leads, and says queued rather than a state the contract lacks"
    assert all(t["state"] in projection.THREAD_STATES for t in threads)
    parked = threads[0]
    assert parked["tasks"] == [] and parked["summary"] == {state: 0 for state in projection.TASK_STATES}


def test_a_retired_member_with_no_task_is_not_counted_as_work(work):
    swarm = make(work, proto={}, ghost={"state": "killed"})
    projection.write_plan(swarm, {"goal": {"title": "g"}, "tasks": {"proto": "contract"},
                                  "threads": [{"id": "t1", "title": "Backend", "members": ["proto"]}]})
    view = projection.project(swarm)
    assert [task["member"] for thread in view["threads"] for task in thread["tasks"]] == ["proto"]
    assert view["progress"] == {"done": 0, "total": 1}
    ghost = [m for m in view["members"] if m["name"] == "ghost"][0]
    assert ghost["status"] == "retired" and ghost["task"] is None, "a member that never had a task is not progress"


def test_a_retired_member_that_had_a_task_still_counts(work):
    swarm = make(work, proto={}, ghost={"state": "killed"})
    projection.write_plan(swarm, {"goal": {"title": "g"},
                                  "tasks": {"proto": "contract", "ghost": "the piece it finished"},
                                  "threads": [{"id": "t1", "title": "Backend", "members": ["proto", "ghost"]}]})
    view = projection.project(swarm)
    assert view["progress"] == {"done": 0, "total": 2}
    assert [task["state"] for task in view["threads"][0]["tasks"]] == ["queued", "stopped"]


def test_one_projection_walks_the_media_folders_once(work, monkeypatch):
    calls = []
    real = projection.media_roots

    def counting(target, state):
        calls.append(1)
        return real(target, state)

    monkeypatch.setattr(projection, "media_roots", counting)
    swarm = make(work, proto={})
    for index in range(12):
        swarm.post("proto", f"frame {index}\nScreenshot: gone-{index}.png | nothing there")
    assert projection.project(swarm)["reel"] == []
    assert len(calls) <= 1, f"{len(calls)} scans of the same folders for one projection"


def test_a_member_waiting_on_itself_waits_on_nobody(work):
    """``[waiting:@itself]`` is a slip of the pen, not a one-node deadlock."""
    swarm = make(work, a={}, b={})
    swarm.post("a", "@coordinator [waiting:@a] 我把自己绕住了")
    view = projection.project(swarm)
    row = [m for m in view["members"] if m["name"] == "a"][0]
    assert row["waiting_on"] == "coordinator", "a self-reference names nobody who can unblock it"
    assert [item["kind"] for item in view["attention"]] == ["waiting_on"]


def test_a_retired_member_that_posted_without_a_task_is_still_not_progress(work):
    swarm = make(work, proto={}, gone={"state": "killed"})
    projection.write_plan(swarm, {"goal": {"title": "g"}, "tasks": {"proto": "contract"},
                                  "threads": [{"id": "t1", "title": "Backend", "members": ["proto"]}]})
    swarm.post("gone", "@coordinator 改到一半，剩下的交给别人")
    view = projection.project(swarm)
    row = [m for m in view["members"] if m["name"] == "gone"][0]
    assert row["status"] == "retired" and row["task"] is None
    assert view["progress"] == {"done": 0, "total": 1}
    assert [task["member"] for thread in view["threads"] for task in thread["tasks"]] == ["proto"]


def test_a_retired_member_is_done_only_when_it_said_so(work):
    swarm = make(work, mid={"state": "killed"}, shipped={"state": "killed"})
    projection.write_plan(swarm, {"goal": {"title": "g"},
                                  "tasks": {"mid": "the part it never finished",
                                            "shipped": "the part it did"},
                                  "threads": [{"id": "t1", "title": "Backend", "members": ["mid", "shipped"]}]})
    swarm.post("mid", "@coordinator 改到一半被 kill 了")
    swarm.post("shipped", "@coordinator [done] exit 0, all green")
    states = {task["member"]: task["state"] for thread in projection.project(swarm)["threads"]
              for task in thread["tasks"]}
    assert states == {"mid": "stopped", "shipped": "done"}, "only the member's own tag says it shipped"


# ---- the plan action, on the seam a coordinator actually uses --------------

def test_the_plan_action_saves_answers_and_stays_closed_to_workers(work, monkeypatch):
    import asyncio
    from openswarm import server as server_mod
    monkeypatch.setattr(server_mod, "ensure_daemon", lambda swarm: None)
    swarm = make(work, proto={}, webui={})
    mcp = server_mod.build_server()

    def plan(**args):
        result = asyncio.run(mcp.call_tool("swarm", {"action": "plan", "swarm_id": swarm.id, **args}))
        blocks = result[0] if isinstance(result, tuple) else result
        return json.loads(blocks[0].text)

    saved = plan(plan={"goal": {"title": "Ship the view", "line": "plan, then reduce"},
                       "tasks": {"proto": "freeze the contract"},
                       "threads": [{"id": "t1", "title": "Backend", "members": ["proto"]}]})
    assert saved["status"] == "planned" and saved["tasks"] == 1 and saved["threads"] == 1
    assert any("webui is live with no task" in note for note in saved["warnings"])

    back = plan()
    assert back["plan"]["goal"]["title"] == "Ship the view"
    assert back["plan"]["tasks"]["proto"]["title"] == "freeze the contract"
    assert back["plan"]["threads"][0]["title"] == "Backend"
    assert any("no threads" in note for note in plan(plan={"goal": "one line", "tasks": {"proto": "x"}})["warnings"])
    assert projection.read_plan(swarm)[0]["goal"]["title"] == "one line"

    with pytest.raises(Exception, match="Input should be a valid dictionary"):
        plan(plan=["not", "a", "plan"])  # the tool's own schema refuses it, so nothing is written
    assert projection.read_plan(swarm)[0]["goal"]["title"] == "one line", "a refused body keeps the plan"

    monkeypatch.setenv("OPENSWARM_DIR", str(swarm.dir))
    monkeypatch.setenv("OPENSWARM_MEMBER", "proto")
    worker = server_mod.build_server()
    worker.is_worker = True
    with pytest.raises(Exception, match="coordinator"):
        asyncio.run(worker.call_tool("swarm", {"action": "plan"}))
