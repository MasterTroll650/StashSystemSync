"""Explicit, restartable Tdarr handover. Never infer identity from a suffix."""

import json
import os
import re
import subprocess
import uuid
from pathlib import Path

from .config import boolean
from .logging import Log
from .state import fingerprint


class TdarrPending(RuntimeError):
    pass


def signature(path):
    value = Path(path).stat()
    return [value.st_size, value.st_mtime_ns, value.st_dev, value.st_ino]


def metadata(scene):
    return {
        key: value
        for key, value in scene.items()
        if key not in {"files", "paths", "created_at", "updated_at", "interactive"}
    }


def probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", "-i", str(path)],
        capture_output=True,
        timeout=60,
        check=True,
    )
    data = json.loads(result.stdout)
    video = next(
        (stream for stream in data.get("streams", []) if stream.get("codec_type") == "video"), None
    )
    if not video or not video.get("width") or not video.get("height"):
        raise ValueError("Tdarr file has no valid video stream")
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise ValueError("Tdarr file has no valid duration")
    return {
        "duration": duration,
        "width": video["width"],
        "height": video["height"],
        "audio": any(stream.get("codec_type") == "audio" for stream in data.get("streams", [])),
    }


class Tdarr:
    def __init__(self, stash, config, state, roots, media_probe=None):
        self.stash, self.config, self.state = stash, config, state
        self.roots = [Path(root).resolve() for root in roots]
        self.probe = media_probe or probe
        self.log = Log(config)

    def enabled(self):
        if not boolean(self.config.values.get("tdarr_enabled")):
            raise ValueError("Tdarr integration is disabled")

    def path(self, value):
        if not isinstance(value, str) or not value or re.search(r"[\x00-\x1f]", value):
            raise ValueError("Invalid Tdarr path")
        value = value.replace("\\", "/")
        if ".." in value.split("/"):
            raise ValueError("Relative Tdarr path components are not allowed")
        mappings = []
        for line in str(self.config.values.get("tdarr_path_mappings") or "").splitlines():
            if not line.strip():
                continue
            source, separator, target = line.partition("=")
            if not separator or not source.strip() or not target.strip():
                raise ValueError("Tdarr mappings must use source=destination")
            mappings.append((source.strip().replace("\\", "/").rstrip("/"), target.strip()))
        for source, target in sorted(mappings, key=lambda pair: len(pair[0]), reverse=True):
            candidate = value.casefold() if re.match(r"^[A-Za-z]:", source) else value
            prefix = source.casefold() if re.match(r"^[A-Za-z]:", source) else source
            if candidate == prefix or candidate.startswith(prefix + "/"):
                value = target.rstrip("/\\") + value[len(source) :]
                break
        path = Path(value)
        if not path.is_absolute() or not any(path.is_relative_to(root) for root in self.roots):
            raise ValueError("Tdarr path is outside Stash media roots")
        if path.is_symlink():
            raise ValueError("Tdarr path must be absolute and not a symlink")
        path = path.resolve()
        if not any(path.is_relative_to(root) for root in self.roots):
            raise ValueError("Tdarr path is outside Stash media roots")
        return path

    def save(self, ticket):
        self.state.put("tdarr_ticket", ticket["token"], ticket)

    def load(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("Invalid Tdarr ticket")
        value = self.state.get("tdarr_ticket", token)
        if not value:
            raise ValueError("Unknown Tdarr ticket")
        return value

    def prepare(self, original_path, job_key):
        self.enabled()
        # A reservation cannot race an already-running organizer. Return a
        # transient busy result so Tdarr retries BEFORE starting its encoder.
        with self.state.worker_lock() as acquired:
            if not acquired:
                return {"busy": True}
            return self._prepare(original_path, job_key)

    def _prepare(self, original_path, job_key):
        self.enabled()
        if not isinstance(job_key, str) or not 1 <= len(job_key) <= 200:
            raise ValueError("Tdarr job key is required")
        source = self.path(original_path)
        request = fingerprint([str(source), job_key])
        previous = self.state.get("tdarr_request", request)
        if previous:
            ticket = self.load(previous)
            if ticket["phase"] != "cancelled":
                return self.status(previous)
        owners = self.stash.scenes_for_file(source)
        if len(owners) != 1:
            raise ValueError("Original file does not have one unambiguous Stash scene")
        scene = owners[0]
        files = [file for file in scene["files"] if self.path(file["path"]) == source]
        if len(files) != 1 or not source.is_file():
            raise ValueError("Original file missing or ambiguous")
        original_signature = signature(source)
        media = self.probe(source)
        if signature(source) != original_signature:
            raise ValueError("Original changed during media probing")
        if self.config.dry():
            return {"dry_run": True, "scene_id": scene["id"], "original_path": str(source)}
        token = uuid.uuid4().hex
        ticket = {
            "token": token,
            "phase": "prepared",
            "scene_id": str(scene["id"]),
            "original_id": str(files[0]["id"]),
            "original_path": str(source),
            "original_signature": original_signature,
            "original_media": media,
            "scene_before": scene,
            "created": self.state.clock(),
        }
        with self.state.transaction():
            if self.state.get("tdarr_scene_lock", scene["id"]):
                raise ValueError("Scene already reserved by another Tdarr job")
            self.save(ticket)
            self.state.put("tdarr_scene_lock", scene["id"], token)
            self.state.put("tdarr_request", request, token)
        self.log.info(
            f"Tdarr: Szene {scene['id']} reserviert; Ticket={token}; Original bleibt erhalten"
        )
        return self.status(token)

    def complete(self, token, output_path, health_ok):
        self.enabled()
        ticket = self.load(token)
        output = self.path(output_path)
        source = self.path(ticket["original_path"])
        expected = source.with_name(source.stem + ".__sss_tdarr_" + token + output.suffix)
        if output.suffix.lower() not in {".mp4", ".mkv"} or output != expected:
            raise ValueError("Output path does not belong to this Tdarr ticket")
        if health_ok is not True:
            raise ValueError("Successful Tdarr health check is required")
        if ticket.get("output_path") and ticket["output_path"] != str(output):
            raise ValueError("Ticket output cannot be changed")
        if ticket["phase"] in {"done", "cancelled"}:
            return self.status(token)
        if self.config.dry():
            return {"dry_run": True, "token": token}
        if ticket["phase"] == "prepared":
            if (
                not output.is_file()
                or output.stat().st_size == 0
                or os.path.samefile(source, output)
            ):
                raise ValueError("Output missing, empty or identical to original")
            ticket.update(
                phase="ready",
                output_path=str(output),
                output_signature=signature(output),
                published=self.state.clock(),
            )
            self.save(ticket)
        self.state.enqueue("tdarr", token)
        return self.status(token)

    def cancel(self, token):
        ticket = self.load(token)
        if ticket["phase"] == "cancelled":
            return self.status(token)
        if ticket["phase"] != "prepared":
            raise ValueError("Published transfers must be resumed, not cancelled")
        ticket["phase"] = "cancelled"
        with self.state.transaction():
            self.save(ticket)
            self.state.remove("tdarr_scene_lock", ticket["scene_id"])
        return self.status(token)

    def status(self, token):
        ticket = self.load(token)
        row = self.state.db.execute(
            "SELECT failed,error FROM jobs WHERE kind='tdarr' AND id=?", (token,)
        ).fetchone()
        return {
            key: ticket.get(key)
            for key in ["token", "phase", "scene_id", "original_path", "final_path"]
        } | {
            "failed": bool(row and row["failed"]),
            "error": self.config.scrub(row["error"]) if row and row["error"] else None,
        }

    def acknowledge(self, token):
        ticket = self.load(token)
        if ticket["phase"] != "done":
            raise ValueError("Tdarr transfer is not complete")
        if not ticket.get("acknowledged"):
            scene = self.stash.find_scene(ticket["scene_id"])
            final = self.path(ticket["final_path"])
            if (
                not final.is_file()
                or not scene
                or str(scene["files"][0]["id"]) != ticket["output_id"]
                or self.path(scene["files"][0]["path"]) != final
            ):
                raise ValueError("Final adopted file is not available for acknowledgement")
            # Tdarr has checked the final worker path. Only now release ordinary
            # organization, so it cannot rename the file while Tdarr is polling.
            self.state.enqueue("scene", ticket["scene_id"], delay=5, force=True)
            self.state.put("tdarr_rescan", ticket["scene_id"], token)
            ticket["acknowledged"] = True
            with self.state.transaction():
                self.save(ticket)
                self.state.remove("tdarr_scene_lock", ticket["scene_id"])
        return self.status(token)

    def locked(self, scene):
        if self.state.get("tdarr_scene_lock", scene["id"]):
            return True
        for file in scene.get("files", []):
            match = re.search(r"\.__sss_tdarr_([a-f0-9]{32})\.", Path(file["path"]).name)
            if match:
                ticket = self.state.get("tdarr_ticket", match[1])
                if ticket and ticket["phase"] not in {"done", "cancelled"}:
                    return True
        return False

    def process(self, token):
        self.enabled()
        ticket = self.load(token)
        if ticket["phase"] == "done":
            return {"tdarr_done": token}
        if ticket["phase"] not in {"ready", "scan_requested", "adopted", "original_deleted"}:
            raise ValueError("Tdarr output has not been published")
        if self.config.dry():
            return {"planned": token}
        source = self.path(ticket["original_path"])
        output = self.path(ticket["output_path"])
        final = source.with_suffix(output.suffix)
        scene = self.stash.find_scene(ticket["scene_id"])
        if not scene:
            raise ValueError("Original Stash scene no longer exists")
        if ticket["phase"] in {"ready", "scan_requested"}:
            if (
                signature(source) != ticket["original_signature"]
                or signature(output) != ticket["output_signature"]
            ):
                raise ValueError("Original or output changed after handover")
            if final != source and final.exists():
                raise ValueError("Final target already exists; no overwrite")
            if ticket["phase"] == "ready":
                media = self.probe(output)
                original = ticket["original_media"]
                if abs(media["duration"] - original["duration"]) > max(
                    2, original["duration"] * 0.01
                ):
                    raise ValueError("Transcoded duration differs from original")
                if original["audio"] and not media["audio"]:
                    raise ValueError("Transcoded audio stream is missing")
                self.stash.scan_file(output)
                ticket["phase"] = "scan_requested"
                self.save(ticket)
                raise TdarrPending("Waiting for targeted Stash scan")
            owners = self.stash.scenes_for_file(output)
            if len(owners) > 1:
                raise ValueError("Output file belongs to multiple scenes")
            if len(owners) != 1:
                if self.state.clock() - ticket["published"] > 1200:
                    raise ValueError("Output scan timed out or has ambiguous ownership")
                raise TdarrPending("Waiting for output file registration")
            owner = owners[0]
            files = [file for file in owner["files"] if self.path(file["path"]) == output]
            if len(files) != 1:
                raise ValueError("Scanned output is ambiguous")
            new_id = str(files[0]["id"])
            preserved = metadata(self.stash.find_scene(ticket["scene_id"]))
            if str(owner["id"]) != ticket["scene_id"]:
                if len(owner["files"]) != 1:
                    raise ValueError("Output scene contains unrelated files; cannot merge")
                self.state.put("tdarr_merge_backup", token, owner)
                self.stash.merge_scene(owner["id"], ticket["scene_id"])
                self.state.remove("whisparr_mapping", owner["id"])
            before = self.stash.find_scene(ticket["scene_id"])
            if new_id not in {str(file["id"]) for file in before["files"]}:
                raise ValueError("New file not adopted into original scene")
            self.stash.set_primary(ticket["scene_id"], new_id)
            adopted = self.stash.find_scene(ticket["scene_id"])
            if not adopted or str(adopted["files"][0]["id"]) != new_id:
                raise ValueError("New file is not the primary file; original retained")
            if metadata(adopted) != preserved:
                raise ValueError("Scene metadata changed during adoption; original retained")
            ticket.update(phase="adopted", output_id=new_id, scene_after_adoption=adopted)
            self.save(ticket)  # Durable proof of adoption BEFORE deleting anything.
        if ticket["phase"] == "adopted":
            scene = self.stash.find_scene(ticket["scene_id"])
            if not output.is_file() or signature(output) != ticket["output_signature"]:
                raise ValueError("Adopted output changed; original retained")
            if not scene or str(scene["files"][0]["id"]) != ticket["output_id"]:
                raise ValueError("Primary file changed; original retained")
            if source.exists():
                if signature(source) != ticket["original_signature"]:
                    raise ValueError("Original changed; refusing deletion")
                owners = self.stash.scenes_for_file(source)
                if len(owners) != 1 or str(owners[0]["id"]) != ticket["scene_id"]:
                    raise ValueError("Original shared or reassigned; refusing deletion")
                if final != source and final.exists():
                    raise ValueError("Final target collision; original retained")
                self.stash.delete_file(ticket["original_id"])
                if source.exists():
                    raise ValueError("Original deletion not confirmed")
            ticket["phase"] = "original_deleted"
            self.save(ticket)
        if ticket["phase"] == "original_deleted":
            scene = self.stash.find_scene(ticket["scene_id"])
            new_file = next(
                (file for file in scene["files"] if str(file["id"]) == ticket["output_id"]), None
            )
            if not new_file:
                raise ValueError("Adopted file is missing from original scene")
            current = self.path(new_file["path"])
            if current != final:
                if final.exists():
                    raise ValueError("Final target collision; adopted staged file retained")
                if current != output or signature(output) != ticket["output_signature"]:
                    raise ValueError("Adopted staged file changed")
                self.stash.move(ticket["output_id"], final)
            if not final.is_file():
                raise ValueError("Final file move not confirmed")
            scene = self.stash.find_scene(ticket["scene_id"])
            if (
                not scene
                or str(scene["files"][0]["id"]) != ticket["output_id"]
                or self.path(scene["files"][0]["path"]) != final
            ):
                raise ValueError("Final Stash file association not confirmed")
            self.stash.scan_file(final)
            ticket.update(phase="done", final_path=str(final))
            with self.state.transaction():
                self.save(ticket)
            self.log.info(
                f"Tdarr: Szene {ticket['scene_id']} uebernommen; Ticket={token}; Original entfernt; {final}"
            )
        return {"tdarr_done": token, "scene_id": ticket["scene_id"]}
