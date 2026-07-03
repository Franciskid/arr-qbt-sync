# arr-qbt-sync Notes from the Last Row Fix

## Incident

The problematic download was the series shown in Sonarr as `Notes from the Last Row`, which corresponds to `Le Garcon du dernier rang`.

The hook log showed three single-episode qBittorrent imports on 2026-07-01:

- `S01E01`
- `S01E04`
- `S01E05`

For each of those imports, Sonarr created an imported file whose filename dropped the release suffix `H 264-Kitsune`, while the qBittorrent source file kept that suffix. The hook renamed the torrent folder into `Notes from the Last Row/Season 1` first, then tried to find a torrent file matching Sonarr's shorter imported filename. That lookup failed with:

`Unable to uniquely match torrent file for desired path`

At that point the original release-name file had already been moved into the season folder beside Sonarr's imported file. The remote filesystem confirmed two `.mkv` files for each of episodes 1, 4, and 5: one Sonarr-renamed file and one original `H 264-Kitsune` file. Sonarr's database also showed only episodes 1, 4, and 5 present; episodes 2, 3, and 6 were not imported by this torrent set.

## Existing Safety Harnesses

These guards are intentional and should remain in place:

- Path mapping validation refuses to run unless Arr-to-qBittorrent paths and video extensions are configured, preventing path mutations outside known media roots.
- Longest-prefix path mapping makes multi-drive libraries deterministic when roots overlap.
- Root-level source handling refuses to mutate an entire Arr library root, except for the narrow root-level single-file case.
- Sonarr season-pack normalization only canonicalizes season-pack imports and preserves an existing season-folder naming convention.
- Per-download JSON state waits until all qBittorrent video files have Sonarr import mappings before finalizing season packs.
- `renameFolder` and `renameFile` treat qBittorrent conflicts as soft failures so cleanup is not attempted after a partial re-point.
- `repoint_complete` prevents source removal and state clearing when qBittorrent did not fully move to the final library paths.
- Recheck must pass before cleanup.
- Imported video files must still exist and be non-empty before cleanup.
- Source cleanup refuses to delete unique videos and only removes source folders when mapped imports are safely present.
- Root-level hardlink cleanup only removes a root-level source file when it is the same inode as the imported file.
- Delete-event cleanup only deletes upgraded torrent files after checking whether Arr still tracks the path.

## Code Changes

Changed `arr-hooks/arr_qbt_sync.py`:

- Added `posixpath` for qBittorrent relative paths. qBittorrent paths are POSIX-style even when tests run on macOS.
- Added `qbt_relative_path()` to safely compute qBittorrent-relative paths and reject paths outside the expected base.
- Added `replace_relative_root()` to centralize the existing root-replacement behavior.
- Added `pre_rename_files_with_imported_names()` to rename torrent files inside their original torrent folder to Sonarr's imported basename before the torrent folder is renamed into the final season folder.
- Changed `finalize_transfer()` so pre-folder file renames happen before `renameFolder`.
- Changed `finalize_transfer()` so if a pre-folder file rename fails, the hook skips the later folder/file re-point work.
- Changed `finalize_transfer()` so qBittorrent `setLocation` is skipped when the file re-point is incomplete.

Changed `arr-hooks/test_arr_qbt_sync.py`:

- Added a regression test for the `Notes from the Last Row` shape: source filename includes `H 264-Kitsune`, imported filename does not, and the torrent has sidecar files so qBittorrent treats it as a folder torrent.
- Added a guard test proving that a failed pre-folder file rename does not rename the folder, does not change location, does not clean source files, and does not clear state.
- Adjusted the cross-drive finalize fixture to include a sidecar file so it represents a folder torrent, matching the behavior that test intends to verify.

## Impact Reasoning

The change is intentionally narrow:

- If source and imported filenames already match, the pre-folder rename helper is a no-op.
- If qBittorrent has no common folder root, the helper is a no-op.
- If the source path is not present in qBittorrent's file list under the detected old root, the helper is a no-op.
- If the desired filename already exists inside the torrent, the helper fails closed and prevents later folder/location mutation.
- No cleanup rules were loosened. Deletion still requires a successful recheck and imported-file presence checks.
- Cross-drive behavior is stricter: `setLocation` now runs only after the file/folder re-point is complete.
- Existing failed-renaming behavior remains conservative: state is preserved for retry and source folders are left in place.

This prevents the observed duplicate-file failure without expanding cleanup authority or deleting any existing media.

## Verification

Ran:

`python3 -m unittest arr-hooks/test_arr_qbt_sync.py`

Result:

`Ran 27 tests ... OK`

## Existing Media Cleanup Performed

This code change prevents the duplicate pattern on future imports. The already-created duplicate `H 264-Kitsune` `.mkv` files for episodes 1, 4, and 5 were repaired separately on 2026-07-03.

Cleanup method:

- Verified each duplicate pair byte-for-byte before changing anything.
- Confirmed qBittorrent was tracking the `H 264-Kitsune` paths while Sonarr was tracking the shorter imported paths.
- Temporarily moved the shorter Sonarr-path duplicate aside.
- Used qBittorrent's `renameFile` API to move the seeded original file into Sonarr's shorter path.
- Confirmed qBittorrent then tracked the shorter path at `progress=1`.
- Removed the temporary duplicate backup only after the qBittorrent path update and file comparison succeeded.
- Requested a Jellyfin library scan after the repair.

Final verified state:

- `S01E01`, `S01E04`, and `S01E05` each have exactly one `.mkv` file in `Notes from the Last Row/Season 1`.
- qBittorrent tracks those same three shorter Sonarr paths.
- The temporary `.arr-qbt-sync-duplicate-backup` directory was removed.
