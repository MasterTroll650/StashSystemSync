import copy
import uuid

import pytest

from plugin import run
from workflow.config import Config
from workflow.services import Jellyfin
from workflow.smartlists import SmartLists
from workflow.state import State

USER = "a" * 32
LIST_ID = str(uuid.UUID(int=42))


class HTTP:
    def __init__(self, lists=None):
        self.lists = copy.deepcopy(lists or [])
        self.writes = []
        self.fail = False

    def call(self, method, url, headers, **kwargs):
        assert 'Token="secret"' in headers["Authorization"]
        if url.endswith("/Users"):
            return [{"Id": USER, "Name": "Owner"}]
        if method == "GET":
            if url.endswith("/Plugins/SmartLists"):
                return copy.deepcopy(self.lists)
            return copy.deepcopy(
                next(item for item in self.lists if url.endswith("/" + item["Id"]))
            )
        if self.fail:
            raise RuntimeError("simulated failure")
        data = kwargs["json"]
        self.writes.append((method, url, copy.deepcopy(data)))
        if method == "POST":
            self.lists.append(copy.deepcopy(data))
        else:
            index = next(i for i, item in enumerate(self.lists) if item["Id"] == data["Id"])
            self.lists[index] = copy.deepcopy(data)
        return data


def existing(kind="performer", favorite=True):
    return {
        "Id": LIST_ID,
        "Type": "Playlist",
        "Name": ("P-" if kind == "performer" else "S-") + "Example",
        "CreatedByUserId": USER,
        "UserPlaylists": [{"UserId": USER, "JellyfinPlaylistId": "keep-me"}],
        "AllUsers": False,
        "Public": False,
        "Enabled": favorite,
        "MaxItems": 1500,
        "Order": {"SortOptions": [{"SortBy": "Random", "SortOrder": "Ascending"}]},
        "Schedules": [],
        "MediaTypes": ["Movie"],
        "DateCreated": "2020-01-01",
        "ExpressionSets": [
            {
                "Expressions": [
                    {
                        "MemberName": "People" if kind == "performer" else "Studios",
                        "Operator": "Contains",
                        "TargetValue": "Example",
                    },
                    {"MemberName": "Tags", "Operator": "NotContains", "TargetValue": "VR"},
                ],
                "MaxItems": None,
            }
        ],
    }


def setup_service(tmp_path, lists=None, **options):
    config = Config(
        {
            "dry_run": False,
            "jellyfin_url": "http://localhost",
            "jellyfin_api_key": "secret",
            "jellyfin_username": "Owner",
            "smartlists_performer": True,
            "smartlists_studio": True,
            **options,
        }
    )
    state = State(tmp_path)
    http = HTTP(lists)
    return SmartLists(Jellyfin(config, http), config, state), state, http


@pytest.mark.parametrize("kind", ["performer", "studio"])
def test_adopt_rename_disable_reenable_preserves_settings(tmp_path, kind):
    original = existing(kind)
    service, state, http = setup_service(tmp_path, [original])
    entity = {"id": "7", "name": "Example", "favorite": True}
    assert service.sync(kind, entity) == {"unchanged": LIST_ID}
    assert not http.writes
    renamed = {**entity, "name": "Renamed"}
    service.sync(kind, renamed)
    expected = copy.deepcopy(original)
    expected["Name"] = ("P-" if kind == "performer" else "S-") + "Renamed"
    expected["ExpressionSets"][0]["Expressions"][0]["TargetValue"] = "Renamed"
    assert http.lists == [expected]
    service.sync(kind, {**renamed, "favorite": False})
    expected["Enabled"] = False
    assert http.lists == [expected]
    service.sync(kind, renamed)
    expected["Enabled"] = True
    assert http.lists == [expected]
    count = len(http.writes)
    service.sync(kind, renamed)
    assert len(http.writes) == count
    assert (
        state.db.execute("SELECT count(*) FROM kv WHERE scope='smartlists_backup'").fetchone()[0]
        == 3
    )
    state.close()


@pytest.mark.parametrize("kind", ["performer", "studio"])
def test_create_once_and_recover_missing_checkpoint(tmp_path, kind):
    service, state, http = setup_service(tmp_path)
    entity = {"id": "7", "name": "Example", "favorite": True}
    service.sync(kind, entity)
    created = copy.deepcopy(http.lists[0])
    assert created["MaxItems"] == 500 and created["UserPlaylists"] == [{"UserId": USER}]
    assert uuid.UUID(created["Id"])
    state.db.execute("DELETE FROM kv")  # Simulate lost checkpoint after successful POST.
    service.sync(kind, entity)
    assert len(http.writes) == 1 and http.lists == [created]
    state.close()


@pytest.mark.parametrize(
    "case",
    [
        "multiple",
        "selector",
        "multiple_sets",
        "wrong_owner",
        "collection",
        "other_list",
        "disabled",
        "dry",
    ],
)
def test_safety_and_dry_run(tmp_path, case):
    data = existing()
    lists = [data]
    if case == "multiple":
        lists.append({**data, "Id": str(uuid.UUID(int=43))})
    if case == "selector":
        data["ExpressionSets"][0]["Expressions"][0]["TargetValue"] = "Someone else"
    if case == "multiple_sets":
        data["ExpressionSets"] *= 2
    if case == "wrong_owner":
        data["CreatedByUserId"] = "b" * 32
    if case == "collection":
        data["Type"] = "Collection"
    if case == "other_list":
        data["Name"] = "1-Interactive Scenes"
    service, state, http = setup_service(
        tmp_path, lists, dry_run=case == "dry", smartlists_performer=case != "disabled"
    )
    # No creation or mutation for a non-favorite without an eligible managed list.
    service.sync("performer", {"id": "7", "name": "Example", "favorite": False})
    assert not http.writes
    assert not list(state.db.execute("SELECT * FROM kv WHERE scope='smartlists_backup'"))
    state.close()


def test_dry_create_never_saves_mapping(tmp_path):
    service, state, http = setup_service(tmp_path, dry_run=True)
    assert (
        service.sync("performer", {"id": "7", "name": "Example", "favorite": True})["planned"]
        == "create"
    )
    assert not http.writes and not list(state.db.execute("SELECT * FROM kv"))
    state.close()


def test_failure_backups_and_retries_without_marking_success(tmp_path):
    service, state, http = setup_service(tmp_path, [existing()])
    http.fail = True
    with pytest.raises(RuntimeError):
        service.sync("performer", {"id": "7", "name": "Example", "favorite": False})
    assert len(list(state.db.execute("SELECT * FROM kv WHERE scope='smartlists_backup'"))) == 1
    assert not list(state.db.execute("SELECT * FROM kv WHERE scope LIKE 'smartlists:%'"))
    http.fail = False
    service.sync("performer", {"id": "7", "name": "Example", "favorite": False})
    assert http.lists[0]["Enabled"] is False
    state.close()


def test_external_edits_and_conflicting_stash_ids_are_not_overwritten(tmp_path):
    service, state, http = setup_service(tmp_path, [existing()])
    entity = {"id": "7", "name": "Example", "favorite": True}
    service.sync("performer", entity)
    assert (
        service.sync("performer", {**entity, "id": "8", "favorite": False})["skipped"]
        == "SmartLists identity conflict"
    )
    http.lists[0]["ExpressionSets"][0]["Expressions"][0]["TargetValue"] = "Manual edit"
    assert (
        service.sync("performer", {**entity, "favorite": False})["skipped"]
        == "SmartLists identity conflict"
    )
    assert not http.writes
    state.close()


def test_rename_recovers_when_remote_update_succeeded_but_checkpoint_was_lost(tmp_path):
    service, state, http = setup_service(tmp_path, [existing()])
    entity = {"id": "7", "name": "Example", "favorite": True}
    service.sync("performer", entity)
    http.lists[0]["Name"] = "P-Renamed"
    http.lists[0]["ExpressionSets"][0]["Expressions"][0]["TargetValue"] = "Renamed"
    assert service.sync("performer", {**entity, "name": "Renamed"}) == {"unchanged": LIST_ID}
    assert not http.writes
    state.close()


def test_manual_task_only_queues_enabled_group(tmp_path, monkeypatch):
    monkeypatch.setattr(SmartLists, "reconciliation_targets", lambda self, kind, items: items)

    class Stash:
        def configuration(self):
            return {"plugins": {"StashSystemSync": {"smartlists_studio": True}}}

        def gql(self, query):
            assert "allStudios" in query
            return {"allStudios": [{"id": "1"}, {"id": "2"}]}

        def schedule(self):
            pass

    run({"args": {"mode": "smartlists"}}, tmp_path, Stash())
    state = State(tmp_path)
    assert {(row["kind"], row["id"]) for row in state.db.execute("SELECT kind,id FROM jobs")} == {
        ("smartlist_studio", "1"),
        ("smartlist_studio", "2"),
    }
    state.close()


def test_initial_selection_preserves_existing_and_bound_nonfavorites(tmp_path):
    service, state, http = setup_service(tmp_path, [existing()])
    state.put(service.scope("performer", USER), "3", {"id": LIST_ID, "name": "Old name"})
    entities = [
        {"id": "1", "name": "Example", "favorite": False},
        {"id": "2", "name": "New favorite", "favorite": True},
        {"id": "3", "name": "Renamed bound", "favorite": False},
        {"id": "4", "name": "Irrelevant nonfavorite", "favorite": False},
    ]
    assert [item["id"] for item in service.reconciliation_targets("performer", entities)] == [
        "1",
        "2",
        "3",
    ]
    state.close()


@pytest.mark.parametrize("kind", ["performer", "studio"])
def test_hooks_queue_smartlists_independent_of_other_services(tmp_path, kind):
    class Stash:
        def configuration(self):
            return {
                "plugins": {
                    "StashSystemSync": {
                        "smartlists_" + kind: True,
                        "whisparr_enabled": False,
                        "performer_enabled": False,
                    }
                }
            }

        def schedule(self):
            pass

    run(
        {"args": {"hookContext": {"type": kind.title() + ".Update.Post", "id": "7"}}},
        tmp_path,
        Stash(),
    )
    state = State(tmp_path)
    assert (
        state.db.execute(
            "SELECT count(*) FROM jobs WHERE kind=?", ("smartlist_" + kind,)
        ).fetchone()[0]
        == 1
    )
    state.close()
