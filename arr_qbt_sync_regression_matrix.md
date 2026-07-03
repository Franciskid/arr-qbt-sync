# arr-qbt-sync Regression Matrix

This file documents production failures that must stay covered by tests.

## Production Incidents

| Incident | Failure mode | Test coverage |
| --- | --- | --- |
| `Le Garcon du dernier rang` / `Notes from the Last Row` | Sonarr imported a shorter filename, then qBittorrent moved the original release-name file into the season folder, producing duplicate episodes. | `test_sonarr_source_file_is_renamed_before_folder_repoint`, `test_failed_pre_folder_rename_does_not_rename_folder_or_location` |
| `The Accountant` / `The Accountant²` | Radarr sent downloads to qBittorrent and history had exact movie ids, but no import hook fired; completed torrents stayed at the movie root or release folder and Radarr showed the movies as missing. | `test_recovers_completed_accountant_downloads_from_radarr_history`, `test_recovery_skips_torrents_without_radarr_history`, `test_recovery_skips_incomplete_or_multi_video_torrents` |
| Bulk Radarr recovery rescan | Radarr accepted a bulk-looking `RescanMovie` payload but only rescanned one movie, leaving other recovered files present on disk but still missing in Radarr. | `test_radarr_rescan_uses_one_command_per_movie` |
| Cross-drive Radarr recovery | A recovered torrent could be renamed into the correct relative movie folder while still saved under the wrong qBittorrent library root, so Radarr could not see the file. | `test_recovery_moves_cross_drive_torrent_to_movie_root` |
| Root-level sidecar metadata loss | qBittorrent `renameFile` moved only the video, leaving release-matched NFO, artwork, and subtitle sidecars at the library root where Jellyfin could no longer associate them with the movie. | `SidecarMoveTests`, `test_root_level_finalize_moves_matching_sidecars_with_video`, `test_recovers_completed_accountant_downloads_from_radarr_history`, `test_recovery_moves_cross_drive_torrent_to_movie_root` |
| Cross-drive imports | qBittorrent paths could be partially renamed, then moved between drives before all file paths were valid. | `test_cross_drive_finalize_stops_before_set_location`, `test_failed_pre_folder_rename_does_not_rename_folder_or_location` |
| Destination conflicts | qBittorrent can reject `renameFolder` or `renameFile` when Arr already populated the destination. | `test_failed_renamefolder_skips_source_removal`, `test_rename_folder_soft_fails_on_conflict`, `test_rename_file_soft_fails_on_conflict` |
| Source cleanup data loss risk | Cleanup must not delete unique videos or conflicting destination files. | `SourceCleanupGuardTests` |
| Root-level library source files | Downloads at the movie root must not make the hook move or delete the whole library root. | `RootLinkCleanupTests`, root-level checks in `collect_event`, `test_common_root_for_single_file_folder_torrent_is_folder` |
| Upgrade deletion | Replaced torrent files should be deleted only when Arr no longer tracks that exact file path. | `DeleteEventTests` |

## End-to-End Scenarios

The test suite now covers these full workflows with qBittorrent/Radarr/Sonarr collaborators mocked at the API boundary:

- Sonarr season/single-episode re-point where source and imported basenames differ.
- Radarr completed-download recovery from history for both a root-level single-file torrent and a release-folder torrent.
- Radarr recovery rescan fan-out where each recovered movie gets its own `RescanMovie` command.
- Radarr completed-download recovery that also moves the qBittorrent save path to the correct movie library root.
- Root-level video re-pointing that carries exact release-matched sidecars into the movie folder and skips destination conflicts.
- Cross-drive finalized import with `stop` before `setLocation`.
- Failed pre-rename and failed qBittorrent rename paths that preserve state and skip cleanup.
- Cleanup and delete-event guardrails around source folders, hardlinks, unique videos, and Arr tracking.

## Rules For Future Changes

- A new production incident must add a test that fails before the fix.
- Any qBittorrent path mutation must have a test for the success path and the rejection path.
- Any source deletion or move must be guarded by a test proving unique video files are preserved.
- Any recovery behavior must match on stable Arr state, such as Radarr history download id, rather than fuzzy title matching.
