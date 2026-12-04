"""Manage explicitly adopted SmartLists; retain all unrelated list settings."""

import copy
import json
import uuid

import requests

from .config import boolean
from .logging import Log
from .state import fingerprint


def selector(data, kind):
    sets = data.get("ExpressionSets") or []
    if len(sets) != 1:
        return None
    member = {"performer": "People", "studio": "Studios"}[kind]
    matches = [
        index
        for index, expression in enumerate(sets[0].get("Expressions") or [])
        if expression.get("MemberName") == member and expression.get("Operator") == "Contains"
    ]
    return matches[0] if len(matches) == 1 else None


class SmartLists:
    def __init__(self, jellyfin, config, state):
        self.jellyfin, self.config, self.state = jellyfin, config, state
        self.log = Log(config)
        self._lists = None

    def enabled(self, kind):
        return boolean(self.config.values.get("smartlists_" + kind))

    def scope(self, kind, user):
        url, _ = self.jellyfin.credentials()
        return "smartlists:" + fingerprint([url.rstrip("/"), user.replace("-", "").lower(), kind])

    def reconciliation_targets(self, kind, entities):
        user = self.jellyfin.user_id(required=True)
        prefix = {"performer": "P-", "studio": "S-"}[kind]
        names = {item.get("Name") for item in self.lists() if self.owned(item, user)}
        bound = {
            row["key"]
            for row in self.state.db.execute(
                "SELECT key FROM kv WHERE scope=?", (self.scope(kind, user),)
            )
        }
        return [
            item
            for item in entities
            if item["favorite"] or prefix + item["name"] in names or str(item["id"]) in bound
        ]

    def request(self, method, suffix="", **kwargs):
        url, headers = self.jellyfin.credentials()
        return self.jellyfin.http.call(
            method, url + "/Plugins/SmartLists" + suffix, headers, **kwargs
        )

    def lists(self):
        if self._lists is None:
            self._lists = self.request("GET")
            if not isinstance(self._lists, list):
                raise ValueError("Invalid SmartLists response")
        return self._lists

    def read(self, list_id):
        uuid.UUID(list_id)
        try:
            value = self.request("GET", "/" + list_id)
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code == 404:
                return None
            raise
        if not isinstance(value, dict) or value.get("Id") != list_id:
            raise ValueError("Invalid SmartList details response")
        return value

    @staticmethod
    def owned(data, user):
        def normalize(value):
            return str(value or "").replace("-", "").lower()

        return (
            data.get("Type") == "Playlist"
            and normalize(data.get("CreatedByUserId")) == normalize(user)
            and not data.get("AllUsers")
            and any(
                normalize(item.get("UserId")) == normalize(user)
                for item in data.get("UserPlaylists", [])
            )
        )

    def sync(self, kind, entity):
        if not self.enabled(kind):
            return {"skipped": "SmartLists synchronization disabled"}
        user = self.jellyfin.user_id(required=True)
        scope = self.scope(kind, user)
        key = str(entity["id"])
        prefix = {"performer": "P-", "studio": "S-"}[kind]
        label = f"{kind} {entity['name']!r} (Stash ID={key})"
        mapping = self.state.get(scope, key)
        current = None
        if mapping:
            current = self.read(mapping["id"])
        if current is None:
            candidates = [
                item
                for item in self.lists()
                if self.owned(item, user) and item.get("Name") == prefix + entity["name"]
            ]
            if len(candidates) > 1:
                return self.conflict(label, "multiple lists with the same name")
            if candidates:
                current = self.read(candidates[0]["Id"])
                if current is None:
                    self._lists = None
                    raise RuntimeError("SmartList disappeared during adoption; retry")
                index = selector(current, kind)
                if (
                    index is None
                    or current["ExpressionSets"][0]["Expressions"][index].get("TargetValue")
                    != entity["name"]
                ):
                    return self.conflict(label, "existing list has different or ambiguous rules")
                mapping = {"id": current["Id"], "name": entity["name"]}
        if current is None and not entity["favorite"]:
            return {"skipped": "non-favorite has no managed list"}
        if current is None:
            # Stable IDs recover a successful POST whose response or queue checkpoint was lost.
            list_id = str(uuid.uuid5(uuid.NAMESPACE_URL, scope + ":" + key))
            if any(item.get("Id") == list_id for item in self.lists()):
                return self.conflict(label, "reserved list ID is already in use")
            data = {
                "Id": list_id,
                "Type": "Playlist",
                "Name": prefix + entity["name"],
                "FileName": "config.json",
                "CreatedByUserId": user,
                "Public": False,
                "AllUsers": False,
                "UserPlaylists": [{"UserId": user}],
                "ExpressionSets": [
                    {
                        "Expressions": [
                            {
                                "MemberName": "People" if kind == "performer" else "Studios",
                                "Operator": "Contains",
                                "TargetValue": entity["name"],
                            }
                        ],
                        "MaxItems": None,
                    }
                ],
                "MediaTypes": ["Movie"],
                "IncludeExtras": False,
                "Enabled": True,
                "MaxItems": 500,
                "MaxPlayTimeMinutes": 0,
                "Order": {"SortOptions": [{"SortBy": "DateCreated", "SortOrder": "Descending"}]},
                "AutoRefresh": "OnLibraryChanges",
                "Schedules": [{"Trigger": "Daily", "Time": "06:00:00"}],
            }
            if self.config.dry():
                self.log.info(f"SmartLists Testlauf: {label}; erstellen {data['Name']!r}")
                return {"planned": "create", "name": data["Name"]}
            self.request("POST", json=data)
            self._lists = None
            self.state.put(scope, key, {"id": list_id, "name": entity["name"]})
            self.log.info(f"SmartLists: {label}; erstellt; List ID={list_id}")
            return {"created": list_id}
        list_id = current["Id"]
        uuid.UUID(list_id)  # API path segments are always validated GUIDs.
        index = selector(current, kind)
        if (
            not self.owned(current, user)
            or index is None
            or current["ExpressionSets"][0]["Expressions"][index].get("TargetValue")
            not in {mapping["name"], entity["name"]}
        ):
            return self.conflict(label, "owner or managed selector changed")
        for row in self.state.db.execute(
            "SELECT key,value FROM kv WHERE scope=? AND key<>?", (scope, key)
        ):
            if json.loads(row["value"]).get("id") == list_id:
                return self.conflict(label, "list already belongs to another Stash ID")
        data = copy.deepcopy(current)
        data["Name"] = prefix + entity["name"]
        data["ExpressionSets"][0]["Expressions"][index]["TargetValue"] = entity["name"]
        data["Enabled"] = bool(entity["favorite"])
        if data != current:
            if self.config.dry():
                self.log.info(
                    f"SmartLists Testlauf: {label}; List ID={list_id}; aktualisieren; Enabled={data['Enabled']}"
                )
                return {"planned": "update", "id": list_id, "enabled": data["Enabled"]}
            self.state.put("smartlists_backup", list_id + ":" + fingerprint(current), current)
            # The full DTO retains IDs, user mappings, images, sort order, limits and schedules.
            self.request("PUT", "/" + list_id, json=data)
            self._lists = None
            self.log.info(
                f"SmartLists: {label}; aktualisiert; List ID={list_id}; Enabled={data['Enabled']}"
            )
        if not self.config.dry():
            self.state.put(scope, key, {"id": list_id, "name": entity["name"]})
        return {"updated" if data != current else "unchanged": list_id}

    def conflict(self, label, reason):
        self.log.warning(f"SmartLists: {label}; {reason}; keine Aenderung")
        return {"skipped": "SmartLists identity conflict"}
