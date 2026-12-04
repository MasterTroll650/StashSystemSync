"""Keep the user's encoding branches; replace destructive completion tails."""

import argparse
import copy
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build(source):
    flow = copy.deepcopy(source)
    flow["_id"] = "sss-tdarr-handover-local"
    flow["name"] = source["name"] + " - StashSystemSync handover"
    flow["description"] = (
        "Local draft: explicit Stash handover; original retained until adoption. Configure StashSystemSync and Tdarr global credentials first."
    )
    script = (ROOT / "tdarr/bridge.js").read_text(encoding="utf-8")
    medium_nodes = [item for item in flow["flowPlugins"] if item["pluginName"] == "checkFileMedium"]
    if len(medium_nodes) != 1:
        raise ValueError("Expected exactly one file-medium check")
    medium_nodes[0]["name"] = "Detect video from all streams"
    medium_nodes[0]["pluginName"] = "customFunction"
    medium_nodes[0]["inputsDB"] = {"code": (ROOT / "tdarr/media.js").read_text(encoding="utf-8-sig")}

    vr_code = (ROOT / "tdarr/vr.js").read_text(encoding="utf-8-sig")
    vr_nodes = [item for item in flow["flowPlugins"] if item["name"] == "Check Aspect Ratio"]
    if len(vr_nodes) != 1:
        raise ValueError("Expected exactly one VR aspect-ratio check")
    vr_nodes[0]["name"] = "Detect VR candidates (Full HD+)"
    vr_nodes[0]["inputsDB"] = {"code": vr_code}


    def node(identifier, name, action, x, y):
        return {
            "id": identifier,
            "name": name,
            "pluginName": "customFunction",
            "sourceRepo": "Community",
            "version": "1.0.0",
            "fpEnabled": True,
            "position": {"x": x, "y": y},
            "inputsDB": {
                "code": script + f"\nmodule.exports = async (args) => run(args, {action!r});\n"
            },
        }

    def edge(source_id, handle, target):
        return {
            "source": source_id,
            "sourceHandle": handle,
            "target": target,
            "targetHandle": None,
            "id": f"sss-{source_id}-{handle}-{target}",
        }

    # Both health-check success paths use the same safe publisher. Neither native
    # replaceOriginalFile nor the old _Transcoded rename/move path remains.
    positions = {item["id"]: item["position"] for item in source["flowPlugins"]}
    remove = {
        "ByfGjUYPh",
        "yDfHIywmL",
        "J7IzJ-2sQ",
        "kSo42kHLI",
        "XORRJgs3t",
        "QaU75VmBJ",
        "0KIg8tKZa",
        "XhTHjwMLU",
    }
    flow["flowPlugins"] = [item for item in flow["flowPlugins"] if item["id"] not in remove]
    flow["flowEdges"] = [
        item
        for item in flow["flowEdges"]
        if item["source"] not in remove and item["target"] not in remove
    ]
    for item in flow["flowEdges"]:
        if item["source"] == "lF8BA32jd" and item["sourceHandle"] == "1":
            item["target"] = "sss-guard"
        if item["target"] == "fh__tMH-w":
            item["target"] = "sss-prepare"
    flow["flowPlugins"] += [
        node(
            "sss-guard",
            "Skip owned Tdarr staging files",
            "guard",
            positions["lF8BA32jd"]["x"] + 280,
            positions["lF8BA32jd"]["y"],
        ),
        node(
            "sss-prepare",
            "Reserve Stash scene before encoding",
            "prepare",
            positions["fh__tMH-w"]["x"] - 280,
            positions["fh__tMH-w"]["y"],
        ),
        node(
            "sss-publish",
            "Adopt in Stash, then remove original",
            "publish",
            positions["QaU75VmBJ"]["x"],
            positions["QaU75VmBJ"]["y"],
        ),
    ]
    flow["flowEdges"] += [
        edge("sss-guard", "1", "RhBTCouNS"),
        edge("sss-prepare", "1", "fh__tMH-w"),
        edge("jVt98XJTx", "1", "sss-publish"),
        edge("QpX0BEuwg", "1", "sss-publish"),
    ]
    failures = [item for item in flow["flowPlugins"] if item["pluginName"] == "failFlow"]
    for failure in failures:
        identifier = "sss-cancel-" + failure["id"]
        for item in flow["flowEdges"]:
            if item["target"] == failure["id"]:
                item["target"] = identifier
        flow["flowPlugins"].append(
            node(
                identifier,
                "Release uncommitted reservation: " + failure["name"],
                "cancel",
                failure["position"]["x"] - 280,
                failure["position"]["y"],
            )
        )
        flow["flowEdges"] += [
            edge(identifier, "1", failure["id"]),
            edge(identifier, "err1", failure["id"]),
        ]
    cancel = "sss-cancel-4oHG4jySH"
    flow["flowEdges"] += [edge("sss-prepare", "err1", cancel), edge("sss-publish", "err1", cancel)]
    ids = {item["id"] for item in flow["flowPlugins"]}
    assert all(item["source"] in ids and item["target"] in ids for item in flow["flowEdges"])
    return flow


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "tdarr/NodeSwitcher-StashSystemSync.json"
    )
    args = parser.parse_args()
    result = build(json.loads(args.source.read_text(encoding="utf-8-sig")))
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(args.output)
