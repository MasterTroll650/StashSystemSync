import copy

import pytest

from plugin import run
from workflow.config import Config
from workflow.engine import Engine
from workflow.services import Whisparr
from workflow.state import State


def person(favorite=True):
    return {
        "id": "7",
        "name": "Example",
        "favorite": favorite,
        "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "uuid-7"}],
    }


@pytest.mark.parametrize("kind", ["performer", "studio"])
@pytest.mark.parametrize("favorite", [True, False])
def test_favorite_changes_monitoring_and_disables_backlog_search(tmp_path, kind, favorite):
    config = Config({"dry_run": False, "monitor_favorite_" + kind: True})
    state = State(tmp_path)
    service = Whisparr(config, state, [])
    entry = {
        "id": 99,
        "foreignId": "UUID-7",
        "monitored": not favorite,
        "moviesMonitored": True,
        "searchOnAdd": True,
        "whisparrMonitorNewItems": True,
        "qualityProfileId": 4,
        "tags": [3],
    }
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, copy.deepcopy(kwargs)))
        return [entry] if method == "GET" else kwargs["json"]

    service.request = request
    result = service.monitor_favorite(kind, person(favorite))
    assert result == {"updated": 99, "monitored": favorite}
    assert calls[-1] == (
        "PUT",
        kind + "/99",
        {"json": {**entry, "monitored": favorite, "searchOnAdd": False}},
    )
    state.close()


@pytest.mark.parametrize(
    "case", ["disabled", "master_disabled", "dry", "missing", "no_id", "ambiguous", "unchanged"]
)
def test_no_unsafe_writes(tmp_path, case):
    config = Config(
        {
            "dry_run": case == "dry",
            "monitor_favorite_studio": case != "disabled",
            "whisparr_enabled": case != "master_disabled",
        }
    )
    state = State(tmp_path)
    service = Whisparr(config, state, [])
    entries = [
        {
            "id": 9,
            "foreignId": "uuid-7",
            "monitored": case == "unchanged",
            "searchOnAdd": False if case == "unchanged" else True,
        }
    ]
    if case == "missing":
        entries = [{"id": 9, "title": "Example", "foreignId": "other", "monitored": False}]
    if case == "ambiguous":
        entries += [{"id": 10, "foreignId": "uuid-7", "monitored": False}]
    calls = []
    service.request = lambda method, path, **kwargs: calls.append(method) or entries
    data = person()
    if case == "no_id":
        data["stash_ids"] = []
    service.monitor_favorite("studio", data)
    assert "PUT" not in calls
    if case in {"disabled", "master_disabled", "no_id"}:
        assert not calls
    state.close()


@pytest.mark.parametrize("kind", ["performer", "studio"])
def test_hook_queues_independent_favorite_job(tmp_path, kind):
    class Stash:
        def configuration(self):
            return {"plugins": {"StashSystemSync": {"monitor_favorite_" + kind: True}}}

        def schedule(self):
            pass

    run(
        {
            "args": {
                "hookContext": {
                    "type": kind.title() + ".Update.Post",
                    "id": "7",
                    "inputFields": ["favorite"],
                }
            }
        },
        tmp_path,
        Stash(),
    )
    state = State(tmp_path)
    jobs = [(r["kind"], r["id"]) for r in state.db.execute("SELECT kind,id FROM jobs")]
    assert ("favorite_" + kind, "7") in jobs
    state.close()


def test_worker_reads_latest_favorite_independent_of_jellyfin(setup):
    stash, config, state, root = setup
    config.values["monitor_favorite_performer"] = True
    config.values["performer_enabled"] = False
    observed = []
    stash.gql = lambda query, variables: {"findPerformer": person(False)}
    engine = Engine(stash, config, state, [root])
    engine.whisparr.monitor_favorite = lambda kind, data: (
        observed.append((kind, data["favorite"])) or {"updated": 9}
    )
    assert engine.process({"kind": "favorite_performer", "id": "7"}) == {"updated": 9}
    assert observed == [("performer", False)]


def test_initial_task_includes_nonfavorites_only_for_enabled_group(tmp_path, monkeypatch):
    monkeypatch.setattr(Whisparr, "favorite_targets", lambda self, kind, items: items)

    class Stash:
        def configuration(self):
            return {"plugins": {"StashSystemSync": {"monitor_favorite_studio": True}}}

        def gql(self, query):
            assert "allStudios" in query
            return {"allStudios": [{"id": "1"}, {"id": "2"}]}

        def schedule(self):
            pass

    run({"args": {"mode": "whisparr_favorites"}}, tmp_path, Stash())
    state = State(tmp_path)
    assert {(r["kind"], r["id"]) for r in state.db.execute("SELECT kind,id FROM jobs")} == {
        ("favorite_studio", "1"),
        ("favorite_studio", "2"),
    }
    state.close()


def test_disabled_studio_hook_queues_nothing(tmp_path):
    class Stash:
        def configuration(self):
            return {"plugins": {}}

        def schedule(self):
            pass

    run({"args": {"hookContext": {"type": "Studio.Update.Post", "id": "1"}}}, tmp_path, Stash())
    state = State(tmp_path)
    assert state.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    state.close()


def test_initial_selection_includes_favorites_and_monitored_nonfavorites_only(tmp_path):
    state = State(tmp_path)
    service = Whisparr(Config(), state, [])
    service.request = lambda *args: [
        {"foreignId": "uuid-7", "monitored": True},
        {"foreignId": "other", "monitored": False},
    ]
    entities = [
        person(False),
        {**person(), "id": "8", "stash_ids": []},
        {**person(False), "id": "9", "stash_ids": []},
    ]
    assert [item["id"] for item in service.favorite_targets("performer", entities)] == ["7", "8"]
    state.close()


@pytest.mark.parametrize("kind", ["performer", "studio"])
@pytest.mark.parametrize("favorite", [True, False])
def test_search_on_add_is_disabled_even_when_monitoring_already_matches(tmp_path, kind, favorite):
    state = State(tmp_path)
    service = Whisparr(Config({"dry_run": False, "monitor_favorite_" + kind: True}), state, [])
    entry = {
        "id": 99,
        "foreignId": "uuid-7",
        "monitored": favorite,
        "searchOnAdd": True,
        "whisparrMonitorNewItems": True,
        "moviesMonitored": False,
        "tags": [3],
    }
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, copy.deepcopy(kwargs)))
        if method == "GET":
            return [copy.deepcopy(entry)]
        assert method == "PUT" and path == kind + "/99"
        entry.update(kwargs["json"])
        return entry

    service.request = request
    assert service.monitor_favorite(kind, person(favorite)) == {
        "updated": 99,
        "monitored": favorite,
    }
    assert entry["searchOnAdd"] is False
    assert entry["monitored"] is favorite and entry["whisparrMonitorNewItems"] is True
    assert service.monitor_favorite(kind, person(favorite)) == {"unchanged": 99}
    assert sum(method == "PUT" for method, _, _ in calls) == 1
    assert all(path in {kind, kind + "/99"} for _, path, _ in calls)
    state.close()


@pytest.mark.parametrize("kind", ["performer", "studio"])
def test_dry_run_does_not_clear_search_flag_on_server(tmp_path, kind):
    state = State(tmp_path)
    service = Whisparr(Config({"dry_run": True, "monitor_favorite_" + kind: True}), state, [])
    entry = {
        "id": 99,
        "foreignId": "uuid-7",
        "monitored": True,
        "searchOnAdd": True,
        "whisparrMonitorNewItems": True,
    }
    calls = []
    service.request = lambda method, path, **kwargs: calls.append(method) or [entry]
    assert service.monitor_favorite(kind, person()) == {"planned": 99, "monitored": True}
    assert calls == ["GET"] and entry["searchOnAdd"] is True
    state.close()
