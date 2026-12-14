"""The write side of the progress-poison fix: a radiance video status can
report ANY JSON value as `progress` — _gen_video_tail must not mark a
non-finite or non-number onto the record (a non-finite mark would blow
save_jobs' allow_nan=False door and fail the job). The load-side heal of an
already-poisoned store is covered in test_gen_jobs (load_jobs)."""

import asyncio
import base64
import json
import time
import zipfile

import pytest
from fastapi import HTTPException

import gen_jobs as g
import main

# ── /api/procs: the /proc-only top ────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (f"0::/docker/{'a' * 64}", "a" * 64),  # cgroupfs driver (v2)
        (f"0::/system.slice/docker-{'b' * 64}.scope", "b" * 64),  # systemd driver
        (f"4:pids:/docker/{'c' * 64}", "c" * 64),  # v1
        ("0::/user.slice/user-1000.slice/session-1.scope", None),  # a host process
        ("", None),
    ],
)
def test_container_id(text, want):
    assert main._container_id(text) == want


def _fake_stat(pid: int, comm: str, utime: int, stime: int, threads: int, starttime: int) -> str:
    # fields 3..23 after the comm; f[k] = field k+3 in /proc/<pid>/stat
    f = ["0"] * 21
    f[11] = str(utime)  # field 14
    f[12] = str(stime)  # field 15
    f[17] = str(threads)  # field 20
    f[19] = str(starttime)  # field 22
    return f"{pid} ({comm}) " + " ".join(f)


def test_proc_samples_parses_stat_statm_cgroup(tmp_path):
    # pins the field offsets of _proc_samples: comm with a space AND a close
    # paren (fields start after the LAST ')'), utime+stime, threads, starttime,
    # statm pages → MiB, the cgroup join — plus a non-pid dir (ignored) and an
    # unreadable pid (skipped, never raised)
    d = tmp_path / "4242"
    d.mkdir()
    (d / "stat").write_text(_fake_stat(4242, "weird ) comm", 300, 200, 8, 777))
    (d / "statm").write_text("4242 512 100 100 1 0 4\n")
    (d / "cgroup").write_text(f"0::/docker/{'a' * 64}\n")
    (tmp_path / "not-a-pid").mkdir()
    (tmp_path / "7").mkdir()  # no stat file → skipped
    before = time.monotonic()
    got = main._proc_samples(str(tmp_path))
    after = time.monotonic()
    assert len(got) == 1
    pid, name, jiffies, rss_mib, threads, cid, now, starttime = got[0]
    assert (pid, name, jiffies, threads, cid, starttime) == (4242, "weird ) comm", 500.0, 8, "a" * 64, 777)
    assert rss_mib == round(512 * main._PROC_PAGE_MIB)
    assert before <= now <= after


# (pid, name, jiffies, rss_mib, threads, cid, monotonic, starttime)
def test_proc_rows_delta_attribution_and_reuse():
    prev = {42: (100.0, 0.0, 10.0), 7: (500.0, 0.0, 20.0), 9: (50.0, 0.0, 30.0), 13: (200.0, 0.6, 40.0)}
    samples = [
        (42, "python3", 150.0, 512, 8, "cid1", 1.0, 10.0),  # same instance → 50 jiffies / 1 s at 100 Hz → 50 %
        (7, "nginx", 480.0, 256, 4, None, 1.0, 20.0),  # jiffies went backwards — a reused pid, not a negative rate
        (9, "sshd", 80.0, 16, 1, "cid2", 1.0, 31.0),  # jiffies rose but starttime changed — reused pid
        (11, "cron", 10.0, 16, 1, None, 1.0, 32.0),  # first sight → null, like every other rate
        (13, "bash", 210.0, 16, 1, None, 1.0, 40.0),  # dt 0.4 s — too small a window for a rate → null
    ]
    rows = {r["pid"]: r for r in main._proc_rows(samples, prev, {"cid1": "LLM TP2", "cid2": "SearXNG"})}
    assert rows[42]["cpu_pct"] == 50.0 and rows[42]["container"] == "LLM TP2"
    assert rows[7]["cpu_pct"] is None and rows[7]["container"] is None
    assert rows[9]["cpu_pct"] is None and rows[9]["container"] == "SearXNG"
    assert rows[11]["cpu_pct"] is None
    assert rows[13]["cpu_pct"] is None


def test_proc_container_join_is_on_the_short_id(monkeypatch):
    # docker ps IDs are 12-hex while /proc/<pid>/cgroup names the full 64 —
    # the join must be on the prefix or every container renders as a host proc
    monkeypatch.setattr(
        main,
        "containers_cached",
        lambda: [{"ID": "a1b2c3d4e5f6", "Names": "/gen-tp1a", "Labels": ""}],
    )
    main._proc_names_cache["data"] = None  # the name cache outlives the monkeypatch
    names = main._proc_container_names()
    cid = main._container_id(f"0::/docker/{'a1b2c3d4e5f6' + '0' * 52}")
    assert cid is not None and names.get(cid[:12]) == "gen-tp1a"


def test_proc_container_names_negative_cache(monkeypatch):
    # a failing docker must not re-spawn the sudo panel-do subprocess per procs
    # poll — the failure is cached for PROCS_NAMES_FAIL_TTL
    calls = []

    def boom():
        calls.append(1)
        raise HTTPException(500, "docker down")

    monkeypatch.setattr(main, "containers_cached", boom)
    monkeypatch.setitem(main._proc_names_cache, "data", None)
    monkeypatch.setitem(main._proc_names_cache, "ttl", main._PROCS_NAMES_TTL)
    assert main._proc_container_names() == {}
    assert main._proc_container_names() == {}  # cached failure — no second fetch
    assert len(calls) == 1
    assert main._proc_names_cache["ttl"] == main._PROCS_NAMES_FAIL_TTL


def test_proc_union_caps_both_sorts_and_dedupes():
    # 120 rows whose two metrics are anti-correlated, so the RSS top and the
    # CPU top are disjoint: the union is exactly 2×limit, the middle is out
    rows = [
        {"pid": i, "name": f"p{i}", "cpu_pct": float(119 - i), "rss_mib": float(i), "threads": 1, "container": None}
        for i in range(120)
    ]
    got = main._proc_union(rows, 50)
    pids = {r["pid"] for r in got}
    assert len(got) == 100
    assert {0, 119} <= pids  # one top of each sort
    assert not (set(range(50, 70)) & pids)  # neither top — out


def test_video_tail_refuses_junk_progress(tmp_path, monkeypatch):
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")  # the real update_job takes the store lock
    jid = g.create_job("M", "video", "prompt", False, {}, "u")["id"]
    g.update_job(jid, lambda j: j.update(radiance_video_id="vid"))  # skip the submit

    polls = iter([
        {"status": "in_progress", "progress": float("nan")},   # the poison
        {"status": "in_progress", "progress": float("inf")},   # the poison
        {"status": "in_progress", "progress": True},           # junk
        {"status": "in_progress", "progress": "57"},           # junk
        {"status": "in_progress", "progress": 57.0},           # the only markable one
        {"status": "completed", "progress": None},
    ])

    async def status(base, vid):
        return next(polls)

    async def content(base, vid):
        return (b"mp4", None)  # async like the real one, awaited through the real _gen_await_request

    marked = []
    real_mark = main._gen_mark

    async def mark(jid, **fields):
        if "progress" in fields:
            marked.append(fields["progress"])
        return await real_mark(jid, **fields)

    monkeypatch.setattr(main, "GEN_VIDEO_POLL_S", 0.0)
    monkeypatch.setattr(main, "_gen_video_status", status)
    monkeypatch.setattr(main, "_gen_mark", mark)
    monkeypatch.setattr(main, "_gen_video_content", content)
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", tmp_path / "art")

    asyncio.run(main._gen_video_tail(jid, "http://slot", "prompt"))

    assert marked == [57.0]  # only the finite number marked
    text = p.read_text()
    assert "NaN" not in text and "Infinity" not in text  # the file was never poisoned
    job = g.get_job(jid)
    assert job["state"] == g.COMPLETED
    assert job["progress"] == 57.0
    json.dumps(job, allow_nan=False)  # the poll serializer survives the record


def test_validate_params_seconds_refuses_non_finite():
    """A bare Infinity on the wire (json.loads accepts the token) would ride
    params into the store and 500 the allow_nan=False polls — refuse it at
    the door; NaN and -Infinity fail the same comparison, a finite number
    stands."""
    for v in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(HTTPException):
            main._gen_validate_params("video", {"seconds": v})
    assert main._gen_validate_params("video", {"seconds": 12})["seconds"] == 12.0


def test_validate_params_latent_upscale():
    """Shape only, as with seconds: a positive finite factor stands (2 = the
    toggle's), the model's own max factor is radiance's submit 400 — and the
    field is video-only (the image's allowed set refuses it by name)."""
    assert main._gen_validate_params("video", {"latent_upscale": 2})["latent_upscale"] == 2.0
    assert main._gen_validate_params("video", {"latent_upscale": 2.0})["latent_upscale"] == 2.0
    for v in (True, 0, -1, "2", float("nan"), float("inf")):
        with pytest.raises(HTTPException):
            main._gen_validate_params("video", {"latent_upscale": v})
    with pytest.raises(HTTPException):
        main._gen_validate_params("image", {"latent_upscale": 2})


def test_latent_upscale_travels_with_the_video_submit(monkeypatch):
    """The factor > 1 rides the radiance body; absent or 1 (the absence)
    sends no field at all — a model without an upscaler would 400 it."""
    sent = _stub_post(monkeypatch, {"id": "vid"})
    job = {"model": "V", "params": {"latent_upscale": 2.0}, "size": "1344x768"}
    asyncio.run(main._gen_video_submit("http://slot:8000", job, "a fox"))
    assert sent["body"]["latent_upscale"] == 2.0
    asyncio.run(main._gen_video_submit("http://slot:8000", {"model": "V", "params": {"latent_upscale": 1.0}}, "a fox"))
    assert "latent_upscale" not in sent["body"]
    asyncio.run(main._gen_video_submit("http://slot:8000", {"model": "V", "params": {}}, "a fox"))
    assert "latent_upscale" not in sent["body"]


def _seed_orphan(monkeypatch, tmp_path, state, **fields):
    """A store with one in-flight record and no live task — the orphan the
    boot reaper used to be the only healer of."""
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("M", "image", "prompt", False, {}, "u")["id"]
    g.update_job(jid, lambda j: j.update(state=state, slot="s1", **fields))
    return jid


def test_orphan_sweep_heals_without_restart(tmp_path, monkeypatch):
    jid = _seed_orphan(monkeypatch, tmp_path, "starting")
    main._gen_reconcile_orphans(frozenset())
    job = g.get_job(jid)
    # lossless arm: back to QUEUED, seat released, the reason says why
    assert (job["state"], job["slot"], job["started_at"]) == (g.QUEUED, None, None)
    assert "state write failed" in job["error"] and "re-queued" in job["error"]
    # RUNNING without a radiance id: failed, with the unseen-render say-so
    g.update_job(jid, lambda j: j.update(state="running", slot="s1"))
    main._gen_reconcile_orphans(frozenset())
    job = g.get_job(jid)
    assert job["state"] == g.FAILED
    assert "unseen" in job["error"]
    # a live task is spared (the predicate is the point, not the arms)
    g.update_job(jid, lambda j: j.update(state="starting", slot="s1"))
    main._gen_reconcile_orphans(frozenset({jid}))
    assert g.get_job(jid)["state"] == g.STARTING


def test_orphan_sweep_survives_its_own_write_failure(tmp_path, monkeypatch, capsys):
    """A store that stays unwritable: the sweep's own save raises, it prints
    (rate-limited) instead of killing the tick, and heals on the first tick
    the write succeeds again — no restart."""
    jid = _seed_orphan(monkeypatch, tmp_path, "loading")
    real_save = g.save_jobs

    def boom(state):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(g, "save_jobs", boom)
    monkeypatch.setattr(main, "_gen_orphan_log_at", None)  # never logged — the first failure must print
    main._gen_reconcile_orphans(frozenset())  # must not raise
    assert "gen orphan sweep failed" in capsys.readouterr().out
    main._gen_reconcile_orphans(frozenset())  # rate-limited: no second line within 60 s
    assert "gen orphan sweep failed" not in capsys.readouterr().out
    assert g.get_job(jid)["state"] == g.LOADING  # still orphaned while the store is dead
    # the transient clears — the next sweep heals the orphan
    monkeypatch.setattr(g, "save_jobs", real_save)
    main._gen_reconcile_orphans(frozenset())
    assert g.get_job(jid)["state"] == g.QUEUED


def test_reap_stale_boot_form(tmp_path, monkeypatch):
    """The boot reaper rides the shared policy: empty live set, the restart
    reasons (the reason strings are UI-visible — pin them)."""
    jid = _seed_orphan(monkeypatch, tmp_path, "loading")
    main._gen_reap_stale()
    job = g.get_job(jid)
    assert (job["state"], job["slot"]) == (g.QUEUED, None)
    assert job["error"] == "panel-api restarted before the gen request — re-queued"
    g.update_job(jid, lambda j: j.update(state="running", slot="s1"))
    main._gen_reap_stale()
    assert g.get_job(jid)["error"] == "panel-api restarted mid-job"


def test_overview_key_census():
    """The overview payload's keys are exactly the union of the two sets (the
    note on MACHINE_OVERVIEW_KEYS in main): a new payload key, or a stale
    name, fails here."""
    w = {
        "store": {"order": []},
        "jobs": {},
        "slots": {},
        "instances": {},
        "status": {},
        "enhance_target": {},
    }
    settings = {"purposes": {"image": "M"}, "enhance": {"enabled": False}, "negative": {}, "gc_days": 14}
    payload = main._gen_overview_payload(w, settings, None)
    m, a = set(main.MACHINE_OVERVIEW_KEYS), set(main.ADMIN_ONLY_OVERVIEW_KEYS)
    assert set(payload) == m | a  # every payload key is classified
    assert not (m & a)  # a key is machine-visible or admin-only, not both


def test_settings_body_carries_negative():
    """The endpoint's body model must forward every settings key to
    validate_settings — Pydantic drops undeclared keys, and the
    rebuild-from-body PUT would then silently wipe them from the file."""
    parsed = main.GenSettingsBody.model_validate(
        {"purposes": {"image": "M"}, "enhance": {"enabled": False},
         "negative": {"M": False, "V": True}, "gc_days": 14})
    clean, errors = g.validate_settings(
        parsed.model_dump(),
        {"s1": {"name": "s1", "models": {"M": "image", "V": "video"},
                "mlens": {"M": 8000, "V": 8000}, "running": True, "ip": "10.0.0.1"}},
        {"gpu-writer": {"llms": ["Writer"]}})
    assert errors == []
    assert clean["negative"] == {"M": False, "V": True}


def test_settings_patch_writes_only_what_it_sends(tmp_path, monkeypatch):
    """PATCH through the route: a partial body changes its own keys and
    leaves the stored document's rest alone, an unknown key is refused by
    name, and a patch that would validate badly applies nothing."""
    monkeypatch.setattr(g, "SETTINGS_PATH", tmp_path / "gen-settings.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-settings.lock")
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {"M": {"edits": False, "path": "", "at": 1.0}}})
    monkeypatch.setattr(
        main, "_gen_world",
        lambda: {"slots": {"s1": {"name": "s1", "models": {"M": "image"}, "mlens": {"M": 8000},
                                  "running": True, "ip": "10.0.0.1"}},
                 "instances": {"gpu-writer": {"llms": ["Writer"]}}})
    assert main.gen_settings_put(main.GenSettingsBody(purposes={"image": "M"}, gc_days=7), "admin")["settings"]["gc_days"] == 7

    got = main.gen_settings_patch({"gc_days": 30, "enhance": {"enabled": False}}, "admin")["settings"]
    assert (got["gc_days"], got["purposes"], got["enhance"]["enabled"]) == (30, {"image": "M"}, False)
    assert (got["enhance"]["instance"], got["enhance"]["model"]) == ("gpu-writer", "Writer")
    assert g.load_settings()["gc_days"] == 30  # on disk, not only in the reply

    with pytest.raises(HTTPException) as bad_key:
        main.gen_settings_patch({"gc_day": 30}, "admin")
    assert bad_key.value.status_code == 400 and "'gc_day'" in bad_key.value.detail
    with pytest.raises(HTTPException) as bad_value:
        main.gen_settings_patch({"purposes": {"image": "Nope"}}, "admin")
    assert bad_value.value.status_code == 400 and "unknown model" in bad_value.value.detail
    assert g.load_settings()["gc_days"] == 30  # neither refusal wrote


def test_fleet_defs_dev_reports_mounted_config(tmp_path, monkeypatch):
    # the dev defs carry the mounted config's basename (the service→config
    # mapping panel-do's gpu-fleet reports on the server) — slot discovery
    # reads it, and the service-name fallback is dead for seat-shared files.
    (tmp_path / "compose").mkdir()
    (tmp_path / "compose" / "docker-compose.yml").write_text(
        "services:\n"
        "  gpu-a:\n"
        "    labels:\n"
        "      - panel.manage=A\n"
        "      - gpu.cards=1\n"
        "      - gpu.private=true\n"
        "    volumes:\n"
        "      - ./gpu-configs/seat.yaml:/etc/radiance/radiance.yaml:ro\n"
        "  gpu-b:\n"
        "    labels:\n"
        "      - gpu.cards=2\n"
    )
    monkeypatch.chdir(tmp_path)
    defs = {d["name"]: d for d in main._fleet_defs_dev()}
    assert defs["gpu-a"]["config"] == "seat.yaml"  # a seat file, not the service name
    assert defs["gpu-b"]["config"] == ""  # no mount → the fallback upstream
    assert (defs["gpu-a"]["display"], defs["gpu-b"]["cards"]) == ("A", 2)
    assert (defs["gpu-a"]["private"], defs["gpu-b"]["private"]) == (True, False)


# ── the negative prompt → radiance's request ─────────────────────────────────


def _stub_post(monkeypatch, payload):
    """The gen client's post → captures the body, answers `payload`. `_gen_http`
    is built in the lifespan, so a test never has a real one."""
    sent = {}

    class Resp:
        status_code = 200
        text = ""

        def json(self):
            return payload

    class Client:
        @staticmethod
        async def post(url, headers=None, json=None, **kw):
            sent["url"] = url
            sent["body"] = json
            sent["data"] = kw.get("data")  # a form post (a conditioned video)
            sent["files"] = kw.get("files")
            return Resp()

    monkeypatch.setattr(main, "_gen_http", Client())
    return sent


_PIC = base64.b64encode(b"png-bytes").decode()


@pytest.mark.parametrize(
    ("job", "want"),
    [
        ({}, None),  # a job that never asked for a negative
        ({"negative_prompt": "blurry"}, "blurry"),
        ({"negative_prompt": ""}, None),  # blank sends no field at all
        ({"negative_prompt": None, "enhanced_negative": None}, None),
        # the enhance phase's split wins — the typed text is the fallback
        ({"negative_prompt": "blurry", "enhanced_negative": "text, watermark"}, "text, watermark"),
        ({"enhanced_negative": "text"}, "text"),
    ],
)
def test_gen_negative(job, want):
    assert main._gen_negative(job) == want


def test_negative_travels_with_the_image_request(monkeypatch):
    sent = _stub_post(monkeypatch, {"data": [{"b64_json": _PIC}]})
    job = {"model": "M", "params": {}, "negative_prompt": "blurry, text"}
    assert asyncio.run(main._gen_image_call("http://slot:8000", job, "a fox")) == b"png-bytes"
    assert sent["body"]["negative_prompt"] == "blurry, text"
    asyncio.run(main._gen_image_call("http://slot:8000", {**job, "negative_prompt": None}, "a fox"))
    assert "negative_prompt" not in sent["body"]  # a refused field must never be sent


def test_negative_travels_with_the_edit_request(monkeypatch):
    sent = _stub_post(monkeypatch, {"data": [{"b64_json": _PIC}]})
    job = {"model": "M", "params": {}, "negative_prompt": "blurry", "edit": {"images": []}}
    monkeypatch.setattr(main, "_gen_input_urls", lambda j: ["data:image/png;base64," + _PIC])
    asyncio.run(main._gen_image_call("http://slot:8000", job, "a fox"))
    assert sent["url"] == "http://slot:8000/v1/images/edits"
    assert sent["body"]["negative_prompt"] == "blurry"


def test_negative_travels_with_the_video_submit(monkeypatch):
    sent = _stub_post(monkeypatch, {"id": "vid"})
    job = {"model": "V", "params": {}, "enhanced_negative": "captions"}
    assert asyncio.run(main._gen_video_submit("http://slot:8000", job, "a fox")) == "vid"
    assert sent["body"]["negative_prompt"] == "captions"
    asyncio.run(main._gen_video_submit("http://slot:8000", {**job, "enhanced_negative": None}, "a fox"))
    assert "negative_prompt" not in sent["body"]


def test_plain_video_submit_is_json_with_no_task(monkeypatch):
    """t2v (no cond block) keeps the JSON request: no `task`, no file parts."""
    sent = _stub_post(monkeypatch, {"id": "vid"})
    asyncio.run(main._gen_video_submit("http://slot:8000", {"model": "V", "params": {"seconds": 5}}, "a fox"))
    assert sent["body"]["seconds"] == "5" and "task" not in sent["body"]
    assert sent["data"] is None and sent["files"] is None


def test_conditioned_video_posts_a_form_named_by_the_record(monkeypatch, tmp_path):
    """The media forces a form: the mode's radiance task and the scalar fields
    ride as form values, every file under the part its record names, in the
    record's order."""
    art = tmp_path / "gen"
    art.mkdir()
    (art / "job-1-in0.png").write_bytes(b"png-bytes")
    (art / "job-1-in1.mp4").write_bytes(b"mp4-bytes")
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    sent = _stub_post(monkeypatch, {"id": "vid"})
    job = {
        "model": "V",
        "params": {"seconds": 5.0, "size": "1344x768", "seed": 3, "latent_upscale": 2.0},
        "negative_prompt": "text",
        "cond": {
            "mode": "v2v",
            "parts": [
                {"part": "ref_image_1", "url": "/gen/job-1-in0.png", "mime": "image/png", "size": 9},
                {"part": "ref_video_1", "url": "/gen/job-1-in1.mp4", "mime": "video/mp4", "size": 9},
            ],
        },
    }
    assert asyncio.run(main._gen_video_submit("http://slot:8000", job, "a fox")) == "vid"
    assert sent["body"] is None and sent["data"]["task"] == "ref2va"
    assert sent["data"]["model"] == "V" and sent["data"]["negative_prompt"] == "text"
    assert sent["data"]["seconds"] == "5.0" and sent["data"]["seed"] == 3
    assert sent["data"]["latent_upscale"] == 2.0  # the factor > 1 still rides (the absence never does)
    assert [p[0] for p in sent["files"]] == ["ref_image_1", "ref_video_1"]
    assert sent["files"][1][1] == ("job-1-in1.mp4", b"mp4-bytes", "video/mp4")


def test_media_door_reads_images_by_the_kind(tmp_path):
    """The same `images` field means two things: an image model's pictures are
    its edit's sources (the mode table never gates them), a video model's are
    its conditioning. A mode, clip or mask on the wrong kind is refused."""
    pic = "data:image/png;base64," + _PIC
    clip = "data:video/mp4;base64," + base64.b64encode(b"\0\0\0 ftypmp42").decode()
    body = lambda **kw: main.GenJobBody(model="m", prompt="a fox", **kw)  # noqa: E731
    # an edit's pictures are not video conditioning: no parts, no refusal
    assert main._gen_media_door("image", "NoctQ-V4", body(images=[pic] * 3)) == ("t2v", [])
    assert main._gen_media_door("video", "Minimax", body()) == ("t2v", [])
    assert main._gen_media_door("video", "Minimax", body(mode="v2v", images=[pic], clips=[clip])) == (
        "v2v",
        ["ref_image_1", "ref_video_1"],
    )
    # up to three source clips, in order
    assert main._gen_media_door("video", "Minimax", body(mode="v2v", clips=[clip] * 3)) == (
        "v2v",
        ["ref_video_1", "ref_video_2", "ref_video_3"],
    )
    with pytest.raises(ValueError, match="a mode conditions a video"):
        main._gen_media_door("image", "NoctQ-V4", body(mode="i2v", images=[pic]))
    with pytest.raises(ValueError, match="a source clip goes to a video"):
        main._gen_media_door("image", "NoctQ-V4", body(images=[pic], clips=[clip]))
    with pytest.raises(ValueError, match="image edit.s first picture"):
        main._gen_media_door("video", "Minimax", body(mode="i2v", images=[pic], mask=pic))
    with pytest.raises(ValueError, match="not a video mode"):
        main._gen_media_door("video", "Minimax", body(mode="l2v"))
    with pytest.raises(ValueError, match="takes no pictures"):
        main._gen_media_door("video", "Minimax", body(images=[pic]))  # the mode left at t2v
    with pytest.raises(ValueError, match="1–3 clips"):
        main._gen_media_door("video", "Minimax", body(mode="v2v", clips=[clip] * 4))  # past radiance's kMaxRefVideos


def test_missing_video_media_fails_rather_than_drops_it(monkeypatch, tmp_path):
    """A cond file the age GC took fails the job — the request must not go out
    without it."""
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", tmp_path)
    job = {
        "cond": {
            "mode": "i2v",
            "parts": [{"part": "first_frame", "url": "/gen/job-9-in0.png", "mime": "image/png"}],
        }
    }
    with pytest.raises(main._GenError, match="job-9-in0.png is gone"):
        main._gen_cond_parts(job)


def test_conditioning_pictures_exclude_the_clip():
    """The media that rides to the enhance rewriter (the vision parts) is the
    job's pictures — never its clip."""
    pic, clip = {"part": "ref_image_1", "mime": "image/png"}, {"part": "ref_video_1", "mime": "video/mp4"}
    assert main._gen_pics({"cond": {"mode": "v2v", "parts": [pic, clip]}}) == [pic]
    assert main._gen_pics({"edit": {"images": [pic]}}) == [pic]
    assert main._gen_pics({}) == []


def test_delete_takes_the_conditioning_files(tmp_path, monkeypatch):
    """One rule drops a job's files: the record's delete reaches the mode's
    media exactly like an edit's pictures (they share the -inN naming)."""
    art = tmp_path / "gen"
    art.mkdir()
    for name in ("job-2.png", "job-2-in0.png", "job-2-in1.mp4", "job-2-in2.png"):
        (art / name).write_bytes(b"x")
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    main._gen_delete_artifacts(
        {
            "artifact": {"url": "/gen/job-2.png"},
            "cond": {
                "mode": "v2v",
                "parts": [
                    {"part": "ref_image_1", "url": "/gen/job-2-in0.png"},
                    {"part": "ref_video_1", "url": "/gen/job-2-in1.mp4"},
                    {"part": "ref_image_2", "url": "/gen/job-2-in2.png"},
                ],
            },
        }
    )
    assert sorted(p.name for p in art.iterdir()) == []


def test_enhance_call_splits_the_json_reply(monkeypatch):
    sent = _stub_post(monkeypatch, {"choices": [{"message": {"content": '{"positive": "a fox", "negative": "blurry"}'}}]})
    got = asyncio.run(main._gen_enhance_call("http://w:8000", "Writer", "a fox", "answer in JSON", None, True))
    assert got == ("a fox", "blurry")
    assert sent["body"]["messages"][0]["content"] == "answer in JSON"
    plain = asyncio.run(main._gen_enhance_call("http://w:8000", "Writer", "a fox", "rewrite", None, False))
    assert plain == ('{"positive": "a fox", "negative": "blurry"}', None)  # no flag: the reply IS the prompt
    _stub_post(monkeypatch, {"choices": [{"message": {"content": "a red fox, in prose"}}]})
    with pytest.raises(main._GenError, match="not the"):
        asyncio.run(main._gen_enhance_call("http://w:8000", "Writer", "a fox", "x", None, True))


# ── the gen polls' conditional reply ────────────────────────────────────────


def test_conditional_304s_on_an_equivalent_tag():
    """Weak comparison: the W/ marker is not part of the tag's identity, so a
    weak candidate for the body we issued is equivalent — and a list of
    candidates works the same: any one of them may match. `*` matches too:
    the precondition is "no current representation", and there always is one.
    Nor may a tag for a different body 304 — that reply would be wrong, not
    merely unhelpful."""
    payload = {"jobs": [], "next": None}
    first = main._gen_conditional(None, payload)
    etag = first.headers["etag"]
    assert etag.startswith('"') and not etag.startswith('W/'), "the tag must be strong"
    # every poll revalidates: no-cache on the reply, or a proxy serves stale
    assert first.headers["cache-control"] == "no-cache"

    for cand in (etag, f"W/{etag}", f'"other", {etag}', "*", 'W/"other", *'):
        hit = main._gen_conditional(cand, payload)
        assert hit.status_code == 304 and hit.body == b"", cand

    for cand in ('"' + "0" * 64 + '"', etag.strip('"'), "", None):
        assert main._gen_conditional(cand, payload).status_code == 200, cand


def test_a_progress_tick_leaves_the_page_tag_alone(tmp_path, monkeypatch):
    """The page's body IS its etag, so a card field that moves WITHIN a state
    re-sends the whole page on every tick of a long render — which is why
    progress is hidden (gen_jobs.JOB_CARD_HIDDEN) and the bar reads the
    overview's live set. A percentage alone must leave the tag alone; a real
    transition must move it (an etag that never moves would be a bug too).
    The record keeps progress — it is dropped from the WIRE, not from the
    store."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("Vid", "video", "a fox runs", False, {}, "u")["id"]
    g.update_job(jid, lambda j: j.update(state="running", progress=10.0))

    page = main.gen_jobs_list(limit=50, cursor=0, q="", filter="all", who="admin", if_none_match=None)
    assert "progress" not in json.loads(page.body)["jobs"][0]  # the card drops it
    etag = page.headers["etag"]

    for pct in (25.0, 60.0, 60.0):  # the render's ticks — including a repeat
        g.update_job(jid, lambda j, p=pct: j.update(progress=p))
        assert main.gen_jobs_list(limit=50, who="admin", if_none_match=etag).status_code == 304
    assert g.get_job(jid)["progress"] == 60.0

    g.update_job(jid, lambda j: j.update(state="completed", finished_at=1.0))
    moved = main.gen_jobs_list(limit=50, who="admin", if_none_match=etag)
    assert moved.status_code == 200 and moved.headers["etag"] != etag


def test_the_machine_row_keeps_progress(tmp_path, monkeypatch):
    """The wire budget is the page's problem (gen_jobs' note); the machine
    door rarely polls and gets the simpler record — its row keeps progress."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("Vid", "video", "a fox runs", False, {}, "machine")["id"]
    g.update_job(jid, lambda j: j.update(state="running", progress=40.0))
    page = json.loads(main.gen_jobs_list(limit=50, who="machine", if_none_match=None).body)
    assert page["jobs"][0]["progress"] == 40.0


# ── the negative on the read side: the card, the search, the manifest ────────


def test_card_clips_the_negative_like_the_prompt():
    job = {
        "id": "job-000001", "model": "M", "kind": "image", "prompt": "a fox",
        "negative_prompt": "x" * 500, "enhance": False, "enhance_variant": None,
        "user": "u", "state": "queued", "slot": None, "progress": None, "error": None,
        "artifact": None, "edit": None, "created_at": 0.0, "started_at": None,
        "finished_at": None, "params": {}, "radiance_video_id": None,
        "enhanced_prompt": "ep", "enhanced_negative": "en",
    }
    card = main._gen_card(job)
    assert card["negative_prompt"] == "x" * (main.GEN_CARD_TEXT_CHARS - 1) + "…"
    assert "enhanced_negative" not in card  # the rewrite is the modal's, as before


def test_search_matches_the_negatives(tmp_path, monkeypatch):
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    typed = g.create_job("M", "image", "a fox", False, {}, "u", None, "blurry, watermark")["id"]
    split = g.create_job("M", "image", "a fox, again", False, {}, "u")["id"]
    # the split rides the FULL record only — the card never carries it
    g.update_job(split, lambda j: j.update(state="completed", enhanced_negative="watermark, captions"))
    plain = g.create_job("M", "image", "a fox, no negative", False, {}, "u")["id"]

    def ids(q: str) -> list[str]:
        page = json.loads(main.gen_jobs_list(limit=50, cursor=0, q=q, filter="all", who="admin", if_none_match=None).body)
        return [j["id"] for j in page["jobs"]]

    assert set(ids("WATERMARK")) == {typed, split}  # either negative, any case
    assert ids("blurry") == [typed]  # the typed one
    assert ids("captions") == [split]  # the split one
    assert ids("no negative") == [plain]  # the prompt still counts
    assert ids("nothing matches this") == []


def test_since_windows_the_history_by_queue_time(tmp_path, monkeypatch):
    """`since` is the recency filter the apps page by: an epoch-seconds lower
    bound on created_at (the unit the card is already in), composing with
    filter/q/cursor rather than replacing them. It bounds the QUEUE's line, so
    a job still rendering counts by when it was queued, not when it finished."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    old = g.create_job("M", "image", "last month", False, {}, "u")["id"]
    g.update_job(old, lambda j: j.update(state="completed", created_at=1000.0, finished_at=1000.0))
    mid = g.create_job("M", "image", "last week", False, {}, "u")["id"]
    g.update_job(mid, lambda j: j.update(state="completed", created_at=5000.0, finished_at=9000.0))
    fresh = g.create_job("Vid", "video", "just now", False, {}, "u")["id"]
    g.update_job(fresh, lambda j: j.update(state="running", created_at=9000.0))

    def ids(**kw) -> list[str]:
        page = json.loads(main.gen_jobs_list(who="admin", if_none_match=None, **kw).body)
        return [j["id"] for j in page["jobs"]]

    assert ids() == [fresh, mid, old]  # omitted = all history, newest first
    assert ids(since=5000.0) == [fresh, mid]  # the bound is inclusive
    assert ids(since=5000.1) == [fresh]  # and exclusive just above it
    assert ids(since=0.0) == [fresh, mid, old]
    # a window composes with the tabs and the search, and walks the cursor
    assert ids(since=5000.0, filter="video") == [fresh]
    assert ids(since=5000.0, q="just") == [fresh]
    page = json.loads(main.gen_jobs_list(limit=1, since=5000.0, who="admin", if_none_match=None).body)
    assert [j["id"] for j in page["jobs"]] == [fresh] and page["next"] == int(fresh.rsplit("-", 1)[1])
    older = json.loads(
        main.gen_jobs_list(limit=1, cursor=page["next"], since=5000.0, who="admin", if_none_match=None).body
    )
    assert [j["id"] for j in older["jobs"]] == [mid] and older["next"] is None


def test_since_skips_a_record_with_no_readable_created_at(tmp_path, monkeypatch):
    """A hand-edited store can hold a created_at that isn't a number (a string,
    null) — the recency line can't place it, so a window drops it (the same
    treatment a seq-less id gets) instead of guessing it in or out."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    real = g.create_job("M", "image", "a fox", False, {}, "u")["id"]
    g.update_job(real, lambda j: j.update(created_at=9000.0))
    junk = g.create_job("M", "image", "a fox, no clock", False, {}, "u")["id"]

    def listed(**kw) -> list[str]:
        page = json.loads(main.gen_jobs_list(who="admin", if_none_match=None, **kw).body)
        return [j["id"] for j in page["jobs"]]

    for bad in (None, "9000", True):
        g.update_job(junk, lambda j, b=bad: j.update(created_at=b))
        assert listed(since=0.0) == [real]  # the window can't place it
        assert listed() == [junk, real]  # but the unbounded page still shows it


def test_archive_manifest_carries_the_negatives(tmp_path, monkeypatch):
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    art = tmp_path / "art"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)

    def done(jid: str, **fields) -> None:
        g.update_job(jid, lambda j: j.update(state="completed", **fields))
        (art / f"{jid}.png").write_bytes(b"png")

    typed = g.create_job("M", "image", "a fox", False, {}, "u", None, "blurry, text")["id"]
    done(typed, enhanced_prompt="a better fox", enhanced_negative="watermark",
         artifact={"url": f"/gen/{typed}.png", "mime": "image/png", "size": 4})
    bare = g.create_job("M", "image", "a fox, bare", False, {}, "u")["id"]
    done(bare, artifact={"url": f"/gen/{bare}.png", "mime": "image/png", "size": 4})

    resp = main.gen_jobs_archive(main.GenBatchBody(ids=[typed, bare]), "admin")
    with zipfile.ZipFile(resp.path) as zf:
        manifest = zf.read("prompts.txt").decode()
    typed_block = manifest.split(f"[{typed}]")[1].split("[")[0]
    bare_block = manifest.split(f"[{bare}]")[1].split("[")[0]
    assert "  prompt:   a fox\n" in typed_block
    assert "  negative: blurry, text\n" in typed_block
    assert "  enhanced: a better fox\n" in typed_block
    assert "  enhanced negative: watermark\n" in typed_block
    assert "negative" not in bare_block  # no field, no line
