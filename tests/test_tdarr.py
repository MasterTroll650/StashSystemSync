import copy
import json
from pathlib import Path

import pytest

from workflow.config import Config
from workflow.engine import Engine
from workflow.state import State
from workflow.tdarr import Tdarr, TdarrPending, probe


class Stash:
    def __init__(self, source, separate=True):
        self.source = source
        self.separate = separate
        self.scenes = {
            "1": {
                "id": "1",
                "title": "Keep title",
                "details": "Keep details",
                "organized": True,
                "tags": [{"id": "t", "name": "Creampie"}],
                "stash_ids": [{"stash_id": "external", "endpoint": "stashdb.org"}],
                "performers": [{"id": "p", "name": "Person"}],
                "studio": {"id": "s"},
                "files": [{"id": "10", "path": str(source)}],
            }
        }
        self.events = []
        self.fail_delete_after = False
        self.fail_move_after = False
        self.fail_primary = False
        self.fail_scan = False
        self.collision_on_delete = None
        self.defer_scan = False
        self.state = None

    def find_scene(self, scene_id):
        return copy.deepcopy(self.scenes.get(str(scene_id)))

    def scenes_for_file(self, path):
        return [
            copy.deepcopy(s)
            for s in self.scenes.values()
            if any(f["path"] == str(path) for f in s["files"])
        ]

    def scan_file(self, path):
        self.events.append(("scan", str(path)))
        if self.fail_scan:
            raise RuntimeError("scan failed")
        if not self.defer_scan and ".__sss_tdarr_" in str(path) and not self.scenes_for_file(path):
            file = {"id": "20", "path": str(path)}
            if self.separate:
                self.scenes["2"] = {"id": "2", "title": "Generated title", "files": [file]}
            else:
                self.scenes["1"]["files"].append(file)
        return "scan-job"

    def merge_scene(self, source, destination):
        self.events.append(("merge", str(source), str(destination)))
        self.scenes[str(destination)]["files"] += self.scenes.pop(str(source))["files"]

    def set_primary(self, scene_id, file_id):
        self.events.append(("primary", str(file_id)))
        if not self.fail_primary:
            self.scenes[str(scene_id)]["files"].sort(key=lambda f: f["id"] != str(file_id))

    def delete_file(self, file_id):
        assert self.state.get("tdarr_ticket", self.token)["phase"] == "adopted"
        assert self.scenes["1"]["files"][0]["id"] != str(file_id)
        self.events.append(("delete", str(file_id)))
        for scene in self.scenes.values():
            for file in list(scene["files"]):
                if file["id"] == str(file_id):
                    Path(file["path"]).unlink()
                    scene["files"].remove(file)
        if self.collision_on_delete:
            self.collision_on_delete.write_bytes(b"other-file")
        if self.fail_delete_after:
            self.fail_delete_after = False
            raise RuntimeError("response lost after delete")

    def move(self, file_id, destination):
        self.events.append(("move", str(file_id)))
        assert not destination.exists()
        for scene in self.scenes.values():
            for file in scene["files"]:
                if file["id"] == str(file_id):
                    Path(file["path"]).rename(destination)
                    file["path"] = str(destination)
        if self.fail_move_after:
            self.fail_move_after = False
            raise RuntimeError("response lost after move")


def build(tmp_path, source_ext=".mkv", output_ext=".mp4", separate=True, **settings):
    root = tmp_path / "media"
    root.mkdir()
    source = root / ("Film" + source_ext)
    source.write_bytes(b"original-data")
    config = Config({"tdarr_enabled": True, "dry_run": False, **settings})
    state = State(tmp_path / "state")
    stash = Stash(source, separate)
    stash.state = state
    media = {"duration": 100, "width": 1920, "height": 1080, "audio": True}
    service = Tdarr(stash, config, state, [root], lambda path: copy.deepcopy(media))
    ticket = service.prepare(str(source), "job-1")
    stash.token = ticket["token"]
    stage = root / ("Film.__sss_tdarr_" + ticket["token"] + output_ext)
    stage.write_bytes(b"encoded-video")
    return service, stash, state, source, stage, media


def start(service, stage):
    token = service.state.get("tdarr_scene_lock", "1")
    service.complete(token, str(stage), True)
    with pytest.raises(TdarrPending):
        service.process(token)
    return token


@pytest.mark.parametrize("separate", [True, False])
@pytest.mark.parametrize("extensions", [(".mkv", ".mp4"), (".mp4", ".mp4")])
def test_end_to_end_preserves_scene_and_metadata_and_removes_only_adopted_original(
    tmp_path, separate, extensions
):
    service, stash, state, source, stage, _ = build(tmp_path, *extensions, separate=separate)
    old_meta = {k: v for k, v in stash.find_scene("1").items() if k != "files"}
    token = start(service, stage)
    assert source.exists() and stage.exists()
    assert not any(e[0] == "delete" for e in stash.events)
    result = service.process(token)
    final = source.with_suffix(stage.suffix)
    assert final.read_bytes() == b"encoded-video" and not stage.exists()
    assert stash.find_scene("2") is None
    current = stash.find_scene("1")
    assert {k: v for k, v in current.items() if k != "files"} == old_meta
    assert current["files"] == [{"id": "20", "path": str(final)}]
    assert result["scene_id"] == "1" and state.get("tdarr_scene_lock", "1") == token
    service.acknowledge(token)
    assert state.get("tdarr_scene_lock", "1") is None
    events = [e[0] for e in stash.events]
    assert events.index("primary") < events.index("delete") < events.index("move")
    assert service.process(token) == {"tdarr_done": token}
    assert service.complete(token, str(stage), True)["phase"] == "done"
    assert events == [e[0] for e in stash.events]
    state.close()


def test_latest_user_metadata_edits_are_retained(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    token = start(service, stage)
    stash.scenes["1"]["title"] = "User changed title during encode"
    service.process(token)
    assert stash.find_scene("1")["title"] == "User changed title during encode"
    state.close()


@pytest.mark.parametrize(
    "failure",
    [
        "duration",
        "audio",
        "changed_source",
        "changed_output",
        "collision",
        "primary",
        "scan",
        "extra_file",
    ],
)
def test_failures_never_delete_original_before_verified_adoption(tmp_path, failure):
    service, stash, state, source, stage, media = build(tmp_path)
    token = stash.token
    service.complete(token, str(stage), True)
    if failure == "duration":
        media["duration"] = 30
    if failure == "audio":
        media["audio"] = False
    if failure == "changed_source":
        source.write_bytes(b"changed source")
    if failure == "changed_output":
        stage.write_bytes(b"changed output")
    if failure == "collision":
        source.with_suffix(".mp4").write_bytes(b"existing destination")
    if failure == "primary":
        stash.fail_primary = True
    if failure == "scan":
        stash.fail_scan = True
    if failure in {"primary", "extra_file"}:
        with pytest.raises(TdarrPending):
            service.process(token)
        if failure == "extra_file":
            stash.scenes["2"]["files"].append(
                {"id": "unrelated", "path": str(source.parent / "other.mp4")}
            )
    with pytest.raises((ValueError, RuntimeError)):
        service.process(token)
    assert source.exists() and stage.exists()
    assert not any(e[0] == "delete" for e in stash.events)
    state.close()


@pytest.mark.parametrize("failure", ["delete", "move", "final_scan"])
def test_crash_recovery_does_not_delete_adopted_file_or_repeat_destructive_steps(tmp_path, failure):
    service, stash, state, source, stage, _ = build(tmp_path, source_ext=".mp4")
    token = start(service, stage)
    if failure == "delete":
        stash.fail_delete_after = True
    if failure == "move":
        stash.fail_move_after = True
    if failure == "final_scan":
        stash.fail_scan = True
    with pytest.raises(RuntimeError):
        service.process(token)
    assert state.get("tdarr_ticket", token)["phase"] in {"adopted", "original_deleted"}
    stash.fail_scan = False
    directory = state.directory
    state.close()
    state = State(directory)
    stash.state = state
    service = Tdarr(stash, service.config, state, [source.parent], service.probe)
    service.process(token)
    assert source.read_bytes() == b"encoded-video"
    assert sum(e[0] == "delete" for e in stash.events) == 1
    assert sum(e[0] == "move" for e in stash.events) == 1
    assert state.get("tdarr_ticket", token)["phase"] == "done"
    state.close()


def test_collision_after_adoption_keeps_primary_staged_file_for_recovery(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    token = start(service, stage)
    final = source.with_suffix(".mp4")
    stash.collision_on_delete = final
    with pytest.raises(ValueError, match="collision"):
        service.process(token)
    assert stage.read_bytes() == b"encoded-video" and final.read_bytes() == b"other-file"
    assert state.get("tdarr_ticket", token)["phase"] == "original_deleted"
    final.unlink()
    service.process(token)
    assert final.read_bytes() == b"encoded-video"
    state.close()


def test_prepare_duplicate_lock_cancel_and_path_boundaries(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    assert service.prepare(str(source), "job-1")["token"] == stash.token
    with pytest.raises(ValueError, match="reserved"):
        service.prepare(str(source), "different-job")
    with pytest.raises(ValueError):
        service.prepare(str(source.parent / ".." / "outside.mkv"), "x")
    with pytest.raises(ValueError):
        service.path(str(source.parent.parent / "outside.mkv"))
    with pytest.raises(ValueError):
        service.complete(stash.token, str(stage.parent / "other.mp4"), True)
    with pytest.raises(ValueError):
        service.complete(stash.token, str(stage), "true")
    service.cancel(stash.token)
    assert source.exists() and state.get("tdarr_scene_lock", "1") is None
    state.close()


def test_pending_scan_does_not_delete_and_times_out_safely(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    stash.defer_scan = True
    token = start(service, stage)
    with pytest.raises(TdarrPending):
        service.process(token)
    state.clock = lambda: service.load(token)["published"] + 1201
    with pytest.raises(ValueError, match="timed out"):
        service.process(token)
    assert source.exists() and not any(e[0] == "delete" for e in stash.events)
    state.close()


def test_global_dry_run_never_reserves_or_deletes(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    token = stash.token
    service.config.values["dry_run"] = True
    assert service.complete(token, str(stage), True)["dry_run"]
    assert source.exists() and state.get("tdarr_ticket", token)["phase"] == "prepared"
    service.cancel(token)
    assert service.prepare(str(source), "new-key")["dry_run"]
    assert state.get("tdarr_scene_lock", "1") is None
    state.close()


def test_engine_wait_yields_scan_without_spending_retries(setup):
    stash, config, state, root = setup
    engine = Engine(stash, config, state, [root])
    state.enqueue("tdarr", "token")
    engine.tdarr.process = lambda token: (_ for _ in ()).throw(TdarrPending())
    result = engine.drain(wait=False)
    row = state.db.execute("SELECT attempts,failed FROM jobs WHERE kind='tdarr'").fetchone()
    assert row["attempts"] == 0 and row["failed"] == 0 and result["pending"]


def test_engine_does_not_rename_scene_reserved_by_tdarr(setup):
    stash, config, state, root = setup
    state.put("tdarr_scene_lock", "1", "ticket")
    assert Engine(stash, config, state, [root]).scene("1")["deferred"]
    assert not stash.moves


def test_ffprobe_uses_fixed_arguments_and_rejects_invalid_media(monkeypatch, tmp_path):
    import workflow.tdarr as module

    calls = []

    class Result:
        stdout = json.dumps(
            {
                "streams": [
                    {"codec_type": "video", "width": 1920, "height": 1080},
                    {"codec_type": "audio"},
                ],
                "format": {"duration": "100"},
            }
        )

    def execute(args, **kwargs):
        calls.append((args, kwargs))
        return Result()

    monkeypatch.setattr(module.subprocess, "run", execute)
    path = tmp_path / "quoted name.mkv"
    assert probe(path)["audio"] is True
    assert calls[0][0][-2:] == ["-i", str(path)] and "shell" not in calls[0][1]
    Result.stdout = "{}"
    with pytest.raises(ValueError):
        probe(path)


def test_worker_path_mapping_is_explicit_and_bounded(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    service.config.values["tdarr_path_mappings"] = (
        "Z:\\Media=" + str(source.parent) + "\n/mnt/media=" + str(source.parent)
    )
    assert service.path("z:\\media\\Film.mkv") == source
    assert service.path("/mnt/media/Film.mkv") == source
    for path in ["Z:\\MediaOther\\Film.mkv", "/mnt/media-other/Film.mkv", "/mnt/media/../Film.mkv"]:
        with pytest.raises(ValueError):
            service.path(path)
    state.close()


def test_ack_is_required_before_normal_scene_work_and_does_not_repeat_followup(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    token = start(service, stage)
    service.process(token)
    assert state.get("tdarr_scene_lock", "1") == token
    assert state.db.execute("SELECT 1 FROM jobs WHERE kind='scene'").fetchone() is None
    service.acknowledge(token)
    revision = state.db.execute("SELECT rev FROM jobs WHERE kind='scene'").fetchone()[0]
    service.acknowledge(token)
    assert state.db.execute("SELECT rev FROM jobs WHERE kind='scene'").fetchone()[0] == revision
    assert state.get("tdarr_scene_lock", "1") is None
    state.close()


def test_empty_and_hardlinked_outputs_cannot_replace_original(tmp_path):
    import os

    service, stash, state, source, stage, _ = build(tmp_path)
    stage.write_bytes(b"")
    with pytest.raises(ValueError):
        service.complete(stash.token, str(stage), True)
    stage.unlink()
    os.link(source, stage)
    with pytest.raises(ValueError):
        service.complete(stash.token, str(stage), True)
    assert source.read_bytes() == b"original-data"
    state.close()


def test_raw_interface_queues_handover_and_never_scene_delete(tmp_path, monkeypatch):
    import workflow.tdarr as module
    from plugin import run

    service, stash, state, source, stage, media = build(tmp_path)
    service.cancel(stash.token)
    state.close()
    stash.configuration = lambda: {
        "plugins": {"StashSystemSync": {"tdarr_enabled": True, "dry_run": False}},
        "general": {"stashes": [{"path": str(source.parent)}]},
    }
    stash.schedule = lambda: None
    monkeypatch.setattr(module, "probe", lambda path: media)
    data = tmp_path / "raw-state"
    prepared = run(
        {"args": {"mode": "tdarr_prepare", "original_path": str(source), "job_key": "raw-test"}},
        data,
        stash,
    )
    output = source.with_name(source.stem + ".__sss_tdarr_" + prepared["token"] + ".mp4")
    output.write_bytes(b"encoded")
    run(
        {
            "args": {
                "mode": "tdarr_complete",
                "token": prepared["token"],
                "output_path": str(output),
                "health_ok": True,
            }
        },
        data,
        stash,
    )
    db = State(data)
    assert [(row["kind"], row["id"]) for row in db.db.execute("SELECT kind,id FROM jobs")] == [
        ("tdarr", prepared["token"])
    ]
    assert source.exists()
    db.close()


def test_prepare_waits_for_active_organizer_and_leaves_files_untouched(tmp_path):
    service, stash, state, source, stage, _ = build(tmp_path)
    service.cancel(stash.token)
    with state.worker_lock() as acquired:
        assert acquired
        assert service.prepare(str(source), "later-job") == {"busy": True}
    assert source.exists() and state.get("tdarr_scene_lock", "1") is None
    state.close()


def test_whisparr_refresh_is_a_scoped_rescan_never_a_search(tmp_path):
    from workflow.services import Whisparr

    state = State(tmp_path)
    state.put("whisparr_mapping", "1", 123)
    service = Whisparr(Config({"dry_run": False}), state, [])
    calls = []
    service.request = lambda method, path, **kwargs: calls.append((method, path, kwargs))
    assert service.rescan("1") == {"rescanned": 123}
    assert calls == [("POST", "command", {"json": {"name": "RescanMovie", "movieId": 123}})]
    assert service.rescan("missing")["skipped"] and len(calls) == 1
    state.close()


@pytest.mark.parametrize("extension", [".mkv", ".mp4"])
def test_real_ffmpeg_ffprobe_handover_with_generated_test_video(tmp_path, extension):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Real-media test requires local FFmpeg and ffprobe")
    root = tmp_path / "media"
    root.mkdir()
    source = root / ("Film" + extension)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x96:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-t",
            "2",
            "-c:v",
            "mpeg4",
            "-q:v",
            "5",
            "-c:a",
            "aac",
            "-shortest",
            str(source),
        ],
        check=True,
        timeout=60,
    )
    state = State(tmp_path / "data")
    stash = Stash(source)
    stash.state = state
    service = Tdarr(stash, Config({"tdarr_enabled": True, "dry_run": False}), state, [root])
    token = service.prepare(str(source), "real-media")["token"]
    stash.token = token
    staged = root / ("Film.__sss_tdarr_" + token + ".mp4")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(source),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "30",
            "-c:a",
            "copy",
            str(staged),
        ],
        check=True,
        timeout=60,
    )
    assert probe(staged)["audio"] is True
    assert start(service, staged) == token
    assert source.exists()
    service.process(token)
    service.acknowledge(token)
    final = source.with_suffix(".mp4")
    assert probe(final)["width"] == 128 and probe(final)["audio"] is True
    assert stash.find_scene("1")["id"] == "1" and not staged.exists()
    assert len(stash.find_scene("1")["files"]) == 1
    state.close()


def test_status_poll_recovers_a_lost_worker_wakeup_without_restarting_transfer(tmp_path):
    from plugin import run

    service, stash, state, source, stage, _ = build(tmp_path)
    service.complete(stash.token, str(stage), True)
    data = state.directory
    stash.configuration = lambda: {
        "plugins": {"StashSystemSync": {"tdarr_enabled": True, "dry_run": False}},
        "general": {"stashes": [{"path": str(source.parent)}]},
    }
    scheduled = []
    queued = [True]
    stash.worker_queued = lambda: queued[0]
    def schedule():
        scheduled.append(True)
        queued[0] = True
    stash.schedule = schedule
    state.put("worker", "scheduled_until", state.clock() + 120)
    state.close()
    payload = {"args": {"mode": "tdarr_status", "token": stash.token}}
    assert run(payload, data, stash)["phase"] == "ready"
    assert not scheduled
    # The queued worker disappeared while its lease remains: recover immediately.
    queued[0] = False
    assert run(payload, data, stash)["phase"] == "ready"
    assert scheduled == [True]
    run(payload, data, stash)
    run({"args": {"mode": "tdarr_status"}}, data, stash)
    assert scheduled == [True]
    state = State(data)
    row = dict(state.db.execute("SELECT * FROM jobs WHERE kind='tdarr'").fetchone())
    assert row["id"] == stash.token and row["attempts"] == 0
    assert source.exists() and stage.exists() and not stash.events
    state.close()


@pytest.mark.parametrize("phase,failed,dry", [("prepared", False, False), ("done", False, False),
    ("cancelled", False, False), ("ready", True, False), ("ready", False, True)])
def test_status_poll_does_not_schedule_terminal_failed_or_dry_transfers(tmp_path, phase, failed, dry):
    from plugin import run

    service, stash, state, source, stage, _ = build(tmp_path)
    service.complete(stash.token, str(stage), True)
    ticket = state.get("tdarr_ticket", stash.token)
    ticket["phase"] = phase
    state.put("tdarr_ticket", stash.token, ticket)
    if failed:
        state.db.execute("UPDATE jobs SET failed=1 WHERE kind='tdarr'")
    data = state.directory
    state.close()
    stash.configuration = lambda: {
        "plugins": {"StashSystemSync": {"tdarr_enabled": True, "dry_run": dry}},
        "general": {"stashes": [{"path": str(source.parent)}]},
    }
    scheduled = []
    stash.schedule = lambda: scheduled.append(True)
    assert run({"args": {"mode": "tdarr_status", "token": stash.token}}, data, stash)["phase"] == phase
    assert not scheduled and source.exists() and stage.exists()
