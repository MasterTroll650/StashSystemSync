# Stash System Sync

Local Tdarr handover integration and the adapted flow are documented in [tdarr/README.md](tdarr/README.md). The integration is disabled by default and has not been deployed with this draft.

One coordinated workflow for Stash file organization, Jellyfin and Whisparr.
Scene updates are coalesced, work is stored in SQLite, and completed stages are
remembered so repeated hooks do not repeat every operation.

## Install from the Stash plugin list

In **Settings → Plugins → Available Plugins → Add Source**, enter:

- Name: `Stash System Sync`
- Source URL: `https://raw.githubusercontent.com/MasterTroll650/StashSystemSync/refs/heads/main/index.yml`
- Local Path: `StashSystemSync`

Open the source, select **Stash System Sync**, and install it. Reload plugins.
Python 3.10 or newer must be available to Stash; Python 3.13 is recommended.
The first task installs missing Python dependencies privately in `data/python/`.
It needs HTTPS access to PyPI and a writable plugin data directory. No global
Python installation is modified. The package includes a verified pip wheel,
so system pip is not required.

**Dry run is enabled by default.** Configure your paths and services and inspect
the logs before enabling productive operation. Do not run the old individual
plugins alongside their replacements.

## Updates and existing data

Use **Settings → Plugins → Installed Plugins → Update** to install new versions.
Settings and `data/workflow.sqlite` remain in place. Version 0.2.1 removes the
completed one-time StashWorkflow migration task; it does not delete settings,
mappings, migration receipts or private backups. No task needs to be run after
updating. Migration from the older StashWorkflow name is available only in the
previous 0.2.0 release for installations that still need it.

## Features

- Rename and move video files and matching sidecars using Stash's native API.
- Export scene NFO, poster and fanart files and notify Jellyfin with translated paths.
- Sync performer details and images through Jellyfin's API; SVG is rendered to PNG.
- Sync favorites, skipping people absent from Jellyfin with an Info message.
- Sync Whisparr records and monitoring; conflicting identities are logged without automatic reassignment.
- Clean affected empty source directories and optionally run manual folder cleanup.
- Durable queue, bounded retries, status/progress logging and per-stage checkpoints.

There is no direct export into Jellyfin's People folder and no People mount is
needed. All Stash→Whisparr and Stash-performer→Jellyfin mappings are in
`data/workflow.sqlite`. Back up this database and your Stash configuration.

## Settings

Settings labels are English and ordered as General, Rename, Jellyfin connection,
Jellyfin export, Jellyfin SmartLists, Performer sync, Whisparr bridge, Folder cleanup and Tdarr handover.
Jellyfin URL, API key and username are entered once. The internal user ID is
resolved automatically. See [all settings](docs/SETTINGS.md).

Tasks operate only on what you request. **Queue all scenes** is an explicit
library-wide operation; installation and updates do not start it.

## Development and releases

Install `requirements-dev.txt`, then run:

```text
python -m ruff check workflow tests plugin.py tools
python -m pytest -q
python tools/build_package.py
```

The builder uses an explicit file allowlist: credentials, databases, private
mappings, backups, logs, virtual environments and test artifacts are excluded.
Release packages have a SHA-256 checksum in the Stash source index.
Push a matching `v<version>` tag after updating `release.json`, the manifest and
`workflow/logging.py` to run tests, publish the package and update `index.yml`.

See [THIRD_PARTY.md](THIRD_PARTY.md) for origins and license notices.
## Whisparr favorite monitoring

Two independent options under Whisparr bridge, both off by default:

- **Monitor Favorite Performer**
- **Monitor Favorite Studio**

When enabled, Stash create/update events reconcile the corresponding existing Whisparr entity: favorite means monitored, removing the favorite means unmonitored. The current Stash state is read when the queued job runs. These jobs are independent of Jellyfin performer/image synchronization and do not wait for scene Organized updates. Whisparr bridge must also be enabled; global dry run logs planned changes without writing.

Use **Sync favorite performers and studios to Whisparr** once to reconcile existing entries after enabling an option. It includes non-favorites so previously monitored entries can be unmonitored. Disabling an option stops synchronization without undoing previous changes. Whisparr entries without a matching Stash entity are untouched. Matching uses configured StashDB IDs only; missing entries are logged as info, ambiguous identities as warnings. No entries are automatically created and no download searches are started. The entity's `monitored` field follows its Stash favorite status, and `searchOnAdd` is always set to `false`, including when monitoring already matches. This prevents automatic backlog searches when the performer/studio refresh discovers additional scenes. RSS processing and `whisparrMonitorNewItems` are preserved. Individual scene monitoring is handled by the separate existing scene option.

## Jellyfin SmartLists

**Sync Favorite Performer Playlists** and **Sync Favorite Studio Playlists** are independent, off-by-default options. They use the existing shared Jellyfin URL, API key and username; the username is resolved to the target user ID internally. SmartLists requires an elevated Jellyfin API identity. Requests use the existing complete MediaBrowser Authorization header (X-Emby-Token alone is not accepted by the checked Jellyfin server).

Enable the desired options and run **Sync favorite SmartLists to Jellyfin** for the initial adoption. Subsequent performer/studio create and update hooks queue independent SmartList jobs. Neither Jellyfin image synchronization nor the Whisparr bridge needs to be enabled. Global dry run reports planned changes without modifying Jellyfin or saving adoption mappings. No bulk task is started automatically by enabling an option.

- Performer lists use `P-name` with `People Contains name`; studio lists use `S-name` with `Studios Contains name`.
- Existing playlists are adopted only when their name, selector, creator and target user match. Additional rules in the same expression group are retained. Ambiguous lists, changed selectors and lists already bound to another Stash ID are skipped with a warning.
- The Stash-ID-to-SmartList-ID mapping is stored in `workflow.sqlite`, scoped to the server, user and entity kind. Renames update the name and managed selector in place. Unrelated settings, sort options, limits, schedules and uploaded images are preserved. Other lists and unresolved old names are untouched.
- Favorite removal disables the SmartList; restoring the favorite re-enables it. **SmartLists itself removes the visible Jellyfin playlist when disabling**, retaining its SmartList configuration and ID. Re-enabling may create a new underlying Jellyfin playlist ID. Active adopted playlists keep their current IDs. No media is deleted.
- Before an update, the complete previous configuration is saved in SQLite under `smartlists_backup`. New lists use stable IDs for retry recovery, are private, contain movies, have a 500-item limit, sort newest first and refresh on library changes plus a daily 06:00 schedule.
- Retries read current list details before changing them. Repeated reconciliation does not create duplicates or rewrite unchanged lists. Disabling a sync option stops managing that group without removing existing lists.

The API contract was checked against [SmartLists v12.2.1.0](https://github.com/jyourstone/jellyfin-smartlists-plugin/blob/v12.2.1.0/Jellyfin.Plugin.SmartLists/Api/Controllers/SmartListController.cs). Local tests and a simulation using read-only live snapshots cover adoption, setting preservation, rename, favorite removal/restoration, conflicts, failures and repeat runs.

## Tdarr handover

See [Tdarr setup and recovery](tdarr/README.md). The matching importable flow is included in the plugin package under `tdarr/NodeSwitcher-StashSystemSync.json` and is also a separate [release download](https://github.com/MasterTroll650/StashSystemSync/releases/latest/download/NodeSwitcher-StashSystemSync.json). Updating the Stash plugin does not automatically change or assign a Tdarr flow.

The handover preserves the original scene ID, metadata and history and removes the original video only after verified adoption. The flow keeps existing encoder/container rules, bypasses the VR ratio check below Full HD and recognizes audio-first video containers. Windows paths are returned in a form Tdarr can translate back to server paths. Existing settings and SQLite state are retained during plugin updates; no scene-wide run is started.
