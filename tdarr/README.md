# Tdarr / StashSystemSync handover

The supplied Node Switcher flow keeps the original encoders, GPU selection, container rules, size checks, health checks and manual reviews. MKV stays MKV; other supported containers use the existing MP4 branches. Successful encodes use a restartable Stash handover instead of replaceOriginalFile or a permanent _Transcoded suffix.

## Input and VR detection

The media check inspects all streams, ignoring attached cover art. Audio-first WMV containers are recognized as video and receive the correct video stream index. Audio-only/unknown media follow the existing rejection routes.

Videos below Full HD (long edge below 1920 OR short edge below 1080) bypass the VR ratio check, including older 720x576 and 1440x1080 files. At Full HD and above, only landscape 2:1 within 2% is routed to the existing VR branch. Other ratios continue normally; invalid/missing dimensions still require review. This is a queue-filter heuristic: low-resolution VR can pass, and normal high-resolution 2:1 video can be a candidate.

## Safe handover

1. Reserve the exact original Stash scene/file before encoding. Busy organization is retried before encoding. Missing or ambiguous source scenes abort. Plugin dry run blocks preparation before an encoder starts.
2. Encode into the normal Tdarr working directory and pass existing size/review and health-check steps.
3. Publish an exclusive copy beside the original: Film.__sss_tdarr_<ticket>.mp4 or .mkv. The intermediate copy uses .partial. The bridge never deletes the original or Tdarr cache.
4. StashSystemSync validates paths, unchanged files, ffprobe duration/video/audio and final-name collisions. A targeted Stash scan registers the new file.
5. If a separate scene was created, merge only that exact single-file scene into the original. Preserve destination metadata, ID, markers and history. No fuzzy/global duplicate search is used.
6. Confirm the new file belongs to the original scene and is primary. Persist this adoption checkpoint in workflow.sqlite BEFORE deleting the original through Stash deleteFiles. No sceneDestroy is used.
7. Move the adopted file through Stash to the normal final filename. Same-container encodes use the same safe order. No permanent marker remains.
8. Tdarr verifies its final worker path and acknowledges completion. Only then release organization. A follow-up scene job refreshes normal services and requests only RescanMovie for an existing Whisparr mapping, never a search. Organized gating still applies to normal synchronization.

Only the selected original video is removed. Other versions, scripts, sidecars and unrelated scenes are not swept up. Existing _Transcoded files are not automatically processed.

## Configuration

The integration is off by default and requires ffprobe in the Stash container PATH.

In StashSystemSync, configure Tdarr handover | Enabled and Tdarr handover | Path mappings. Use one worker/server source=Stash destination per line; destinations must be within Stash media roots. Example:

```text
/mnt/media=/downloads/media
Z:\media=/downloads/media
```

In Tdarr Tools > Global Variables set stashGraphqlUrl (reachable from each worker) and stashApiKey. Exports contain variable names only.

Import NodeSwitcher-StashSystemSync.json as a separate flow. Install/configure the matching plugin first and test a selected backed-up scene before library assignment. NodeSwitcher.original.json preserves the supplied export and is excluded from the plugin package.

## Failures and recovery

workflow.sqlite stores tickets/snapshots under tdarr_ticket and tdarr_merge_backup, and reservations under tdarr_scene_lock. Show Tdarr transfers displays phases/errors.

A failed scan, invalid duration/audio, changed source, shared original, extra files on a duplicate scene or collision prevents original deletion. Published files/tickets remain available for retry. Cancellation is allowed only before publication and never deletes files. Reservations do not expire automatically while an encoder may be using the original.

After original deletion the verified replacement remains adopted in the original scene. Retry completes its move without deleting it again; lost move responses are recovered from the actual registered path.

Active token-status polls recover a lost/coalesced Stash worker wakeup. If a scheduling lease exists but no Stash System Sync task remains queued, polling schedules existing jobs again. It does not retry failures, restart encoding or schedule terminal/dry-run transfers. Task-list status remains read-only.

If Tdarr goes offline after server completion, the scene stays reserved until tdarr_ack. This prevents organization from renaming it before Tdarr checks the final path. Authenticated runPluginOperation handles prepare/complete/status/cancel/ack; no additional HTTP listener is exposed.

## Verification and rebuilding

```text
python -m pytest -q
node --test tdarr/bridge.test.js
python tools/build_tdarr_flow.py --source tdarr/NodeSwitcher.original.json
```

The builder embeds bridge.js, media.js and vr.js. Rebuild whenever one changes. Tests use temporary files/local API simulations; with ffmpeg/ffprobe available they also generate synthetic test videos. Native Tdarr/server tests require a separately selected and backed-up real scene.

Windows return paths use forward slashes in both _id and file so Tdarr can translate them back to server paths. No Windows-only catalog keys should be created.
