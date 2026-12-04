import json
from pathlib import Path

from tools.build_tdarr_flow import build


def test_flow_preserves_encoding_and_review_logic_but_has_no_destructive_tail():
    original = json.loads(Path("tdarr/NodeSwitcher.original.json").read_text(encoding="utf-8-sig"))
    flow = build(original)
    nodes = {item["id"]: item for item in flow["flowPlugins"]}
    edges = flow["flowEdges"]
    assert all(item["source"] in nodes and item["target"] in nodes for item in edges)
    assert len({item["id"] for item in edges}) == len(edges)
    assert not any(
        item["pluginName"] in {"replaceOriginalFile", "moveToOriginalDirectory", "renameFile"}
        for item in nodes.values()
    )
    assert all(
        nodes[item["id"]] == item
        for item in original["flowPlugins"]
        if item["pluginName"] in {"runClassicTranscodePlugin", "runHealthCheck", "requireReview"}
    )
    for health in ["jVt98XJTx", "QpX0BEuwg"]:
        assert any(
            edge["source"] == health
            and edge["sourceHandle"] == "1"
            and edge["target"] == "sss-publish"
            for edge in edges
        )
    assert all(edge["source"] == "sss-prepare" for edge in edges if edge["target"] == "fh__tMH-w")
    for failure in [item for item in nodes.values() if item["pluginName"] == "failFlow"]:
        assert all(
            edge["source"] == "sss-cancel-" + failure["id"]
            for edge in edges
            if edge["target"] == failure["id"]
        )
    assert not any(edge["source"] == "sss-guard" and edge["sourceHandle"] == "2" for edge in edges)
    assert not any(
        edge["source"] == "sss-prepare" and edge["sourceHandle"] == "2" for edge in edges
    )
    assert (
        json.loads(Path("tdarr/NodeSwitcher-StashSystemSync.json").read_text(encoding="utf-8"))
        == flow
    )


def test_embedded_code_has_no_private_credentials_and_both_completion_paths_are_health_gated():
    flow = build(
        json.loads(Path("tdarr/NodeSwitcher.original.json").read_text(encoding="utf-8-sig"))
    )
    publish = next(node for node in flow["flowPlugins"] if node["id"] == "sss-publish")
    assert "stashApiKey" in publish["inputsDB"]["code"]
    assert "192.168." not in publish["inputsDB"]["code"]
    assert {edge["source"] for edge in flow["flowEdges"] if edge["target"] == "sss-publish"} == {
        "jVt98XJTx",
        "QpX0BEuwg",
    }


def test_flow_embeds_full_hd_vr_filter_without_changing_review_routes():
    flow = build(json.loads(Path("tdarr/NodeSwitcher.original.json").read_text(encoding="utf-8-sig")))
    check = next(node for node in flow["flowPlugins"] if node["name"] == "Detect VR candidates (Full HD+)")
    assert check["inputsDB"]["code"] == Path("tdarr/vr.js").read_text(encoding="utf-8-sig")
    assert "Math.max(width, height) < 1920" in check["inputsDB"]["code"]
    assert "Math.min(width, height) < 1080" in check["inputsDB"]["code"]


def test_flow_embeds_stream_based_video_detection():
    flow = build(json.loads(Path("tdarr/NodeSwitcher.original.json").read_text(encoding="utf-8-sig")))
    node = next(n for n in flow["flowPlugins"] if n["name"] == "Detect video from all streams")
    assert node["pluginName"] == "customFunction"
    assert node["inputsDB"]["code"] == Path("tdarr/media.js").read_text(encoding="utf-8-sig")
    assert {e["sourceHandle"] for e in flow["flowEdges"] if e["source"] == node["id"]} == {"1", "2", "3", "err1"}
