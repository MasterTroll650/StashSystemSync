from pathlib import Path

import pytest

from workflow.client import Stash


def client(result):
    value = Stash.__new__(Stash)
    calls = []
    value.gql = lambda query, variables=None: calls.append((query, variables)) or result
    return value, calls


def test_targeted_scan_requires_job_confirmation():
    stash, calls = client({"metadataScan": "job-1"})
    assert stash.scan_file(Path("/media/Film.mp4")) == "job-1"
    assert calls[0][1] == {"input": {"paths": [str(Path("/media/Film.mp4"))], "rescan": True}}
    stash, _ = client({"metadataScan": None})
    with pytest.raises(RuntimeError):
        stash.scan_file(Path("/media/Film.mp4"))


def test_file_path_lookup_does_not_accept_case_variants_returned_by_stash():
    exact = {"id": "1", "files": [{"id": "10", "path": "/media/Film.mkv"}]}
    other = {"id": "2", "files": [{"id": "11", "path": "/media/film.mkv"}]}
    stash, _ = client({"findScenes": {"scenes": [exact, other]}})
    # Keep POSIX spelling exact even when the local test runner is Windows.
    assert stash.scenes_for_file("/media/Film.mkv") == [exact]


def test_merge_keeps_original_destination_without_overwriting_metadata():
    stash, calls = client({"sceneMerge": {"id": "1"}})
    stash.merge_scene("2", "1")
    assert calls[0][1] == {
        "input": {"source": ["2"], "destination": "1", "play_history": True, "o_history": True}
    }
    assert "sceneDestroy" not in calls[0][0]


def test_primary_and_delete_operations_target_individual_file_ids_only():
    stash, calls = client({"sceneUpdate": {"id": "1"}, "deleteFiles": True})
    stash.set_primary("1", "20")
    stash.delete_file("10")
    assert calls[0][1] == {"input": {"id": "1", "primary_file_id": "20"}}
    assert calls[1][1] == {"ids": ["10"]}
    assert "sceneDestroy" not in calls[1][0]
    stash, _ = client({"deleteFiles": False})
    with pytest.raises(RuntimeError):
        stash.delete_file("10")


@pytest.mark.parametrize("rows,expected", [
    (None, False), ([], False),
    ([{"description":"Scanning metadata"}], False),
    ([{"description":"Running plugin task: Stash System Sync"}], True),
])
def test_worker_queue_detection_handles_empty_and_unrelated_jobs(rows, expected):
    stash, calls = client({"jobQueue": rows})
    assert stash.worker_queued() is expected
    assert len(calls) == 1 and "jobQueue" in calls[0][0]
