import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock


PROJECT_DIR = Path(__file__).resolve().parent
os.environ["ARR_QBT_SYNC_CONFIG"] = str(PROJECT_DIR / "config.json")
os.environ["ARR_QBT_SYNC_STATE_DIR"] = tempfile.mkdtemp()

spec = importlib.util.spec_from_file_location(
	"arr_qbt_sync", PROJECT_DIR / "arr_qbt_sync.py"
)
arr_qbt_sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(arr_qbt_sync)


def tracking_qbt(save_path, names):
	"""A qBittorrent mock whose file list follows the renames it accepts."""
	files = list(names)
	qbt = mock.Mock()
	qbt.get_torrent.return_value = {"save_path": save_path, "state": "stalledUP", "progress": 1}
	qbt.get_files.side_effect = lambda _download_id: [{"name": name} for name in files]

	def rename_folder(_download_id, old_path, new_path):
		files[:] = [arr_qbt_sync.replace_relative_root(name, old_path, new_path) for name in files]
		return True

	def rename_file(_download_id, old_path, new_path):
		files[files.index(old_path)] = new_path
		return True

	qbt.rename_folder.side_effect = rename_folder
	qbt.rename_file.side_effect = rename_file
	qbt.wait_for_recheck.return_value = {"progress": 1}
	return qbt


class FilesystemQbt:
	"""
	A qBittorrent stand-in that renames files on disk like libtorrent does.

	A rename onto an existing file is refused while the API still reports
	success, which is what qBittorrent does when Arr copied the file there.
	"""

	def __init__(self, root, file_names, save_path="/qbt/TV Shows"):
		self.root = Path(root)
		self.file_names = list(file_names)
		self.save_path = save_path
		self.rename_folder_calls = 0
		self.recheck_calls = 0
		self.resume_calls = 0

	def login(self):
		return None

	def get_files(self, _download_id):
		return [{"name": name} for name in self.file_names]

	def get_torrent(self, _download_id):
		return {"save_path": self.save_path, "state": "stalledUP", "progress": 1}

	def _move(self, old_name, new_name):
		old = self.root / old_name
		new = self.root / new_name
		if new.exists():
			return old_name
		new.parent.mkdir(parents=True, exist_ok=True)
		old.rename(new)
		return new_name

	def rename_file(self, _download_id, old_path, new_path):
		index = self.file_names.index(old_path)
		self.file_names[index] = self._move(old_path, new_path)
		return True

	def rename_folder(self, _download_id, old_path, new_path):
		self.rename_folder_calls += 1
		self.file_names = [
			self._move(name, arr_qbt_sync.replace_relative_root(name, old_path, new_path))
			for name in self.file_names
		]
		return True

	def stop(self, _download_id):
		return None

	def recheck(self, _download_id):
		self.recheck_calls += 1

	def wait_for_recheck(self, _download_id):
		missing = [name for name in self.file_names if not (self.root / name).is_file()]
		return {"progress": 0 if missing else 1}

	def resume(self, _download_id):
		self.resume_calls += 1


class PathMappingTests(unittest.TestCase):
	def test_longest_mapping_is_used(self):
		self.assertEqual(
			arr_qbt_sync.arr_to_qbt("/movies6/Smile (2022)/movie.mkv"),
			"/media6/Movies/Smile (2022)/movie.mkv",
		)

	def test_jellyfin_mapping_is_used(self):
		self.assertEqual(
			arr_qbt_sync.arr_to_jellyfin("/tv6/Clarkson's Farm"),
			"/media6:ro/TV Shows/Clarkson's Farm",
		)

	def test_video_extensions_come_from_config(self):
		self.assertTrue(arr_qbt_sync.is_video_file("movie.MKV"))
		self.assertFalse(arr_qbt_sync.is_video_file("poster.jpg"))

	def test_common_root_for_single_file_folder_torrent_is_folder(self):
		self.assertEqual(
			arr_qbt_sync.common_root(["Release.Name/movie.mkv"]),
			"Release.Name",
		)
		self.assertEqual(arr_qbt_sync.common_root(["movie.mkv"]), "")

	def test_sonarr_episode_count_excludes_featurette_videos(self):
		files = [
			{"name": f"Moon Knight S01/Moon Knight - S01E{episode:02d}.mkv"}
			for episode in range(1, 7)
		]
		files.extend([
			{"name": "Moon Knight S01/Featurettes/Deleted Scenes.mkv"},
			{"name": "Moon Knight S01/Featurettes/Gag Reel.mkv"},
			{"name": "Moon Knight S01/Featurettes/Making Of.mkv"},
			{"name": "Moon Knight S01/Featurettes/Egyptology.mkv"},
		])

		self.assertEqual(arr_qbt_sync.torrent_video_count(files), 10)
		self.assertEqual(arr_qbt_sync.sonarr_episode_video_count(files), 6)

	def test_sonarr_episode_count_supports_common_multi_episode_names(self):
		files = [
			{"name": "Show.S01E01E02.mkv"},
			{"name": "Show.1x03.mkv"},
			{"name": "Extras/Interview.mkv"},
		]
		self.assertEqual(arr_qbt_sync.sonarr_episode_video_count(files), 2)


class SonarrEventTests(unittest.TestCase):
	def test_collects_final_season_pack_event_with_authoritative_file_count(self):
		imported_paths = [
			f"/tv6/Moon Knight/Season 1/Moon Knight - S01E{episode:02d}.mkv"
			for episode in range(1, 7)
		]
		environment = {
			"sonarr_eventtype": "Download",
			"sonarr_download_client": "qBittorrent",
			"sonarr_download_id": "A1CD431CDB26C7F5B28D44031ED396A9A712B283",
			"sonarr_episodefile_count": "6",
			"sonarr_episodefile_paths": "|".join(imported_paths),
			"sonarr_sourcepath": "/tv6/Moon Knight Release",
			"sonarr_destinationpath": "/tv6/Moon Knight/Season 1",
			"sonarr_series_path": "/tv6/Moon Knight",
		}

		with mock.patch.dict(os.environ, environment, clear=True):
			event = arr_qbt_sync.collect_event("sonarr")

		self.assertTrue(event["completion_event"])
		self.assertEqual(event["expected_import_count"], 6)
		self.assertEqual(event["imported_paths_arr"], imported_paths)
		self.assertEqual(event["source_folder_arr"], "/tv6/Moon Knight Release")
		self.assertEqual(event["target_root_arr"], "/tv6/Moon Knight/Season 1")


class RootLinkCleanupTests(unittest.TestCase):
	def test_removes_only_same_inode_root_link(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "movie.mkv"
			imported = root / "Movie (2026)" / "movie.mkv"
			imported.parent.mkdir()
			source.write_bytes(b"movie")
			os.link(source, imported)

			with mock.patch.object(
				arr_qbt_sync, "is_arr_root_path", side_effect=lambda path: Path(path) == root
			):
				arr_qbt_sync.remove_root_level_source_links(
					str(root),
					[{
						"source_path_arr": str(source),
						"imported_path_arr": str(imported),
					}],
				)

			self.assertFalse(source.exists())
			self.assertEqual(imported.read_bytes(), b"movie")

	def test_keeps_different_files(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "movie.mkv"
			imported = root / "Movie (2026)" / "movie.mkv"
			imported.parent.mkdir()
			source.write_bytes(b"source")
			imported.write_bytes(b"imported")

			with mock.patch.object(
				arr_qbt_sync, "is_arr_root_path", side_effect=lambda path: Path(path) == root
			):
				arr_qbt_sync.remove_root_level_source_links(
					str(root),
					[{
						"source_path_arr": str(source),
						"imported_path_arr": str(imported),
					}],
				)

			self.assertTrue(source.exists())


class RootLevelRepointTests(unittest.TestCase):
	def _mapping(self, root, source_name, imported_name):
		return {
			"source_path_arr": str(root / source_name),
			"source_path_qbt": f"/media6/TV Shows/{source_name}",
			"imported_path_arr": str(root / "The Walking Dead - Dead City" / "Season 3" / imported_name),
			"imported_path_qbt": f"/media6/TV Shows/The Walking Dead - Dead City/Season 3/{imported_name}",
		}

	def test_replaces_identical_imported_copy_with_qbittorrent_file(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source_name = "The.Walking.Dead.Dead.City.S03E01.1080p.WEB.h264-ETHEL[EZTVx.to].mkv"
			imported_name = "The Walking Dead Dead City S03E01 1080p WEB h264-ETHEL.mkv"
			source = root / source_name
			imported = root / "The Walking Dead - Dead City" / "Season 3" / imported_name
			imported.parent.mkdir(parents=True)
			source.write_bytes(b"walking-dead-city")
			imported.write_bytes(source.read_bytes())
			mapping = self._mapping(root, source_name, imported_name)
			qbt = mock.Mock()

			def rename_file(_download_id, _current_rel, _desired_rel):
				source.rename(imported)
				return True

			qbt.rename_file.side_effect = rename_file

			result = arr_qbt_sync.repoint_root_level_file(
				qbt,
				"f01940f14e5b7300caf464d07fe1481af512cfd7",
				source_name,
				f"The Walking Dead - Dead City/Season 3/{imported_name}",
				mapping,
			)

			self.assertTrue(result)
			self.assertFalse(source.exists())
			self.assertEqual(imported.read_bytes(), b"walking-dead-city")
			self.assertEqual(list(imported.parent.glob(".*.arr-qbt-sync-*.bak")), [])
			qbt.stop.assert_called_once_with("f01940f14e5b7300caf464d07fe1481af512cfd7")

	def test_root_level_repoint_restores_copy_when_qbittorrent_rejects(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source_name = "The.Walking.Dead.Dead.City.S03E01.1080p.WEB.h264-ETHEL[EZTVx.to].mkv"
			imported_name = "The Walking Dead Dead City S03E01 1080p WEB h264-ETHEL.mkv"
			source = root / source_name
			imported = root / "The Walking Dead - Dead City" / "Season 3" / imported_name
			imported.parent.mkdir(parents=True)
			source.write_bytes(b"same-video")
			imported.write_bytes(source.read_bytes())
			mapping = self._mapping(root, source_name, imported_name)
			qbt = mock.Mock()
			qbt.rename_file.return_value = False

			result = arr_qbt_sync.repoint_root_level_file(
				qbt, "hash", source_name, f"The Walking Dead - Dead City/Season 3/{imported_name}", mapping
			)

			self.assertFalse(result)
			self.assertEqual(source.read_bytes(), b"same-video")
			self.assertEqual(imported.read_bytes(), b"same-video")
			self.assertEqual(list(imported.parent.glob(".*.arr-qbt-sync-*.bak")), [])

	def test_root_level_repoint_refuses_different_imported_copy(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source_name = "The.Walking.Dead.Dead.City.S03E01.1080p.WEB.h264-ETHEL[EZTVx.to].mkv"
			imported_name = "The Walking Dead Dead City S03E01 1080p WEB h264-ETHEL.mkv"
			source = root / source_name
			imported = root / "The Walking Dead - Dead City" / "Season 3" / imported_name
			imported.parent.mkdir(parents=True)
			source.write_bytes(b"source-video")
			imported.write_bytes(b"different-video")
			mapping = self._mapping(root, source_name, imported_name)
			qbt = mock.Mock()

			result = arr_qbt_sync.repoint_root_level_file(
				qbt, "hash", source_name, f"The Walking Dead - Dead City/Season 3/{imported_name}", mapping
			)

			self.assertFalse(result)
			self.assertTrue(source.exists())
			self.assertTrue(imported.exists())
			qbt.stop.assert_not_called()

	def test_root_level_repoint_rejects_ack_without_physical_move(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source_name = "The.Walking.Dead.Dead.City.S03E01.1080p.WEB.h264-ETHEL[EZTVx.to].mkv"
			imported_name = "The Walking Dead Dead City S03E01 1080p WEB h264-ETHEL.mkv"
			source = root / source_name
			imported = root / "The Walking Dead - Dead City" / "Season 3" / imported_name
			imported.parent.mkdir(parents=True)
			source.write_bytes(b"same-video")
			imported.write_bytes(source.read_bytes())
			mapping = self._mapping(root, source_name, imported_name)
			qbt = mock.Mock()
			qbt.rename_file.return_value = True

			with mock.patch.object(arr_qbt_sync, "ROOT_LEVEL_RENAME_TIMEOUT_SECONDS", 0):
				result = arr_qbt_sync.repoint_root_level_file(
					qbt, "hash", source_name, f"The Walking Dead - Dead City/Season 3/{imported_name}", mapping
				)

			self.assertFalse(result)
			self.assertTrue(source.exists())
			self.assertTrue(imported.exists())
			self.assertEqual(list(imported.parent.glob(".*.arr-qbt-sync-*.bak")), [])


class SidecarMoveTests(unittest.TestCase):
	def test_moves_matching_root_sidecars_only(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "source"
			target = root / "Movie (2026)"
			source.mkdir()
			target.mkdir()
			(source / "movie-poster.jpg").write_bytes(b"poster")
			(source / "movie.eng.srt").write_bytes(b"subtitle")
			(source / "movie.nfo").write_bytes(b"nfo")
			(source / "other-poster.jpg").write_bytes(b"other")
			(source / "movie.mkv").write_bytes(b"video")

			moved = arr_qbt_sync.move_matching_sidecars(
				str(source),
				str(target),
				"movie.mkv",
			)

			self.assertEqual(
				sorted(Path(path).name for path in moved),
				["movie-poster.jpg", "movie.eng.srt", "movie.nfo"],
			)
			self.assertEqual((target / "movie-poster.jpg").read_bytes(), b"poster")
			self.assertEqual((target / "movie.eng.srt").read_bytes(), b"subtitle")
			self.assertEqual((target / "movie.nfo").read_bytes(), b"nfo")
			self.assertTrue((source / "other-poster.jpg").exists())
			self.assertTrue((source / "movie.mkv").exists())

	def test_keeps_sidecar_when_destination_exists(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "source"
			target = root / "Movie (2026)"
			source.mkdir()
			target.mkdir()
			(source / "movie.eng.srt").write_bytes(b"source")
			(target / "movie.eng.srt").write_bytes(b"target")

			moved = arr_qbt_sync.move_matching_sidecars(
				str(source),
				str(target),
				"movie.mkv",
			)

			self.assertEqual(moved, [])
			self.assertEqual((source / "movie.eng.srt").read_bytes(), b"source")
			self.assertEqual((target / "movie.eng.srt").read_bytes(), b"target")


class SourceCleanupGuardTests(unittest.TestCase):
	def test_move_remaining_blocks_conflicting_video_destination(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "source"
			target = root / "target"
			source.mkdir()
			target.mkdir()
			(source / "movie.mkv").write_bytes(b"source")
			(target / "movie.mkv").write_bytes(b"target")

			result = arr_qbt_sync.move_remaining_source_items(str(source), str(target))

			self.assertFalse(result)
			self.assertEqual((source / "movie.mkv").read_bytes(), b"source")
			self.assertEqual((target / "movie.mkv").read_bytes(), b"target")

	def test_remove_source_folder_refuses_unique_video(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "release"
			source.mkdir()
			(source / "movie.mkv").write_bytes(b"source")

			result = arr_qbt_sync.remove_source_folder(str(source), [])

			self.assertFalse(result)
			self.assertTrue(source.exists())
			self.assertTrue((source / "movie.mkv").exists())

	def test_remove_source_folder_allows_samefile_imported_video(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "release"
			target = root / "Movie (2026)"
			source.mkdir()
			target.mkdir()
			source_file = source / "movie.mkv"
			target_file = target / "movie.mkv"
			source_file.write_bytes(b"movie")
			os.link(source_file, target_file)

			result = arr_qbt_sync.remove_source_folder(
				str(source),
				[{
					"source_path_arr": str(source_file),
					"imported_path_arr": str(target_file),
				}],
			)

			self.assertTrue(result)
			self.assertFalse(source.exists())
			self.assertEqual(target_file.read_bytes(), b"movie")

	def test_remove_source_folder_allows_expected_renamed_imported_copy(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "renamed"
			target = root / "Movie (2026)"
			source.mkdir()
			target.mkdir()
			source_file = source / "movie.mkv"
			target_file = target / "movie.mkv"
			source_file.write_bytes(b"movie")
			target_file.write_bytes(b"movie")

			result = arr_qbt_sync.remove_source_folder(
				str(source),
				[{
					"source_path_arr": str(root / "old" / "movie.mkv"),
					"imported_path_arr": str(target_file),
				}],
				allow_imported_copies=True,
				target_folder=str(target),
			)

			self.assertTrue(result)
			self.assertFalse(source.exists())
			self.assertEqual(target_file.read_bytes(), b"movie")

	def test_remove_source_folder_blocks_unmapped_video_copy(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "release"
			target = root / "Movie (2026)"
			source.mkdir()
			target.mkdir()
			(source / "other.mkv").write_bytes(b"movie")
			target_file = target / "movie.mkv"
			target_file.write_bytes(b"movie")

			result = arr_qbt_sync.remove_source_folder(
				str(source),
				[{
					"source_path_arr": str(root / "old" / "movie.mkv"),
					"imported_path_arr": str(target_file),
				}],
				allow_imported_copies=True,
				target_folder=str(target),
			)

			self.assertFalse(result)
			self.assertTrue(source.exists())

	def test_remove_source_folder_blocks_same_name_copy_in_unexpected_path(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "release"
			target = root / "Movie (2026)"
			(source / "extra").mkdir(parents=True)
			target.mkdir()
			(source / "extra" / "movie.mkv").write_bytes(b"movie")
			target_file = target / "movie.mkv"
			target_file.write_bytes(b"movie")

			result = arr_qbt_sync.remove_source_folder(
				str(source),
				[{
					"source_path_arr": str(root / "old" / "movie.mkv"),
					"imported_path_arr": str(target_file),
				}],
				allow_imported_copies=True,
				target_folder=str(target),
			)

			self.assertFalse(result)
			self.assertTrue(source.exists())

	def test_cleanup_finished_requires_all_source_folders_gone(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "source"
			renamed = root / "renamed"
			source.mkdir()

			self.assertFalse(arr_qbt_sync.cleanup_finished(str(source), str(renamed)))
			source.rmdir()
			self.assertTrue(arr_qbt_sync.cleanup_finished(str(source), str(renamed)))


class RecheckTests(unittest.TestCase):
	@mock.patch.object(arr_qbt_sync.time, "sleep")
	def test_waits_for_delayed_check_to_finish(self, _sleep):
		client = object.__new__(arr_qbt_sync.QBittorrentClient)
		states = iter([
			{"state": "stalledUP"},
			{"state": "queuedForChecking"},
			{"state": "checkingUP"},
			{"state": "stalledUP", "progress": 1},
		])
		client.get_torrent = lambda _download_id: next(states)

		result = client.wait_for_recheck("hash", timeout_seconds=20)

		self.assertEqual(result["progress"], 1)

	@mock.patch.object(arr_qbt_sync.time, "sleep")
	def test_wait_for_location_settle_waits_until_move_finishes(self, _sleep):
		client = object.__new__(arr_qbt_sync.QBittorrentClient)
		states = iter([
			{"save_path": "/old", "state": "movingUP"},
			{"save_path": "/new", "state": "movingUP"},
			{"save_path": "/new", "state": "stoppedUP"},
		])
		client.get_torrent = lambda _download_id: next(states)

		result = client.wait_for_location_settle("hash", "/new", timeout_seconds=20)

		self.assertEqual(result["save_path"], "/new")
		self.assertEqual(result["state"], "stoppedUP")


class QbtLoginTests(unittest.TestCase):
	def make_client(self):
		with mock.patch.dict(os.environ, {"ARR_QBT_USERNAME": "user", "ARR_QBT_PASSWORD": "pass"}):
			return arr_qbt_sync.QBittorrentClient()

	def test_accepts_ok_body_from_qbittorrent_5_1(self):
		client = self.make_client()
		with mock.patch.object(client, "_request", return_value=b"Ok."):
			client.login()

	def test_accepts_empty_body_from_qbittorrent_5_2(self):
		client = self.make_client()
		with mock.patch.object(client, "_request", return_value=b""):
			client.login()

	def test_rejects_fails_body_from_qbittorrent_5_1(self):
		client = self.make_client()
		with mock.patch.object(client, "_request", return_value=b"Fails."):
			with self.assertRaises(SystemExit):
				client.login()

	def test_rejects_401_from_qbittorrent_5_2(self):
		client = self.make_client()
		error = urllib.error.HTTPError("http://qbt/api/v2/auth/login", 401, "Unauthorized", {}, None)
		with mock.patch.object(client, "_request", side_effect=error):
			with self.assertRaises(SystemExit):
				client.login()


class RenameResilienceTests(unittest.TestCase):
	def _client(self):
		return object.__new__(arr_qbt_sync.QBittorrentClient)

	def test_rename_folder_returns_true_on_success(self):
		client = self._client()
		client._request = mock.Mock(return_value=b"")
		self.assertTrue(client.rename_folder("hash", "old", "new"))

	def test_rename_folder_soft_fails_on_conflict(self):
		client = self._client()
		client._request = mock.Mock(
			side_effect=urllib.error.HTTPError("url", 409, "Conflict", {}, None)
		)
		# Must not raise: a 409 (destination already in use) means Arr already
		# placed the file, so finalize should be able to skip cleanup safely.
		self.assertFalse(client.rename_folder("hash", "old", "new"))

	def test_rename_file_soft_fails_on_conflict(self):
		client = self._client()
		client._request = mock.Mock(
			side_effect=urllib.error.HTTPError("url", 409, "Conflict", {}, None)
		)
		self.assertFalse(client.rename_file("hash", "old", "new"))

	def test_stop_uses_qbittorrent_v5_endpoint(self):
		client = self._client()
		client._post_with_fallback = mock.Mock()

		client.stop("hash")

		client._post_with_fallback.assert_called_once_with(
			["/api/v2/torrents/stop", "/api/v2/torrents/pause"],
			data={"hashes": "hash"},
		)


class DeleteEventTests(unittest.TestCase):
	def test_upgrade_delete_removes_matching_torrent_and_untracked_files(self):
		qbt = mock.Mock()
		qbt.get_torrents.return_value = [{
			"hash": "hash",
			"save_path": "/Media/TV Shows",
			"content_path": "/Media/TV Shows/Show/Season 1/old.mkv",
		}]
		qbt.get_files.return_value = [{
			"name": "Show/Season 1/old.mkv",
		}]

		with mock.patch.dict(os.environ, {
			"sonarr_delete_reason": "Upgrade",
			"sonarr_episodefile_path": "/tv1/Show/Season 1/old.mkv",
		}, clear=False), \
			mock.patch.object(arr_qbt_sync.Path, "exists", return_value=True), \
			mock.patch.object(arr_qbt_sync, "path_is_currently_tracked", return_value=False):
			arr_qbt_sync.handle_delete_event("sonarr", qbt)

		qbt.delete_torrent.assert_called_once_with("hash", delete_files=True)

	def test_upgrade_delete_keeps_files_when_path_is_still_tracked(self):
		qbt = mock.Mock()
		qbt.get_torrents.return_value = [{
			"hash": "hash",
			"save_path": "/Media/TV Shows",
			"content_path": "/Media/TV Shows/Show/Season 1/current.mkv",
		}]
		qbt.get_files.return_value = [{
			"name": "Show/Season 1/current.mkv",
		}]

		with mock.patch.dict(os.environ, {
			"sonarr_delete_reason": "Upgrade",
			"sonarr_episodefile_path": "/tv1/Show/Season 1/current.mkv",
		}, clear=False), \
			mock.patch.object(arr_qbt_sync.Path, "exists", return_value=True), \
			mock.patch.object(arr_qbt_sync, "path_is_currently_tracked", return_value=True):
			arr_qbt_sync.handle_delete_event("sonarr", qbt)

		qbt.delete_torrent.assert_called_once_with("hash", delete_files=False)

	def test_non_upgrade_delete_is_ignored(self):
		qbt = mock.Mock()

		with mock.patch.dict(os.environ, {
			"sonarr_delete_reason": "Manual",
			"sonarr_episodefile_path": "/tv1/Show/Season 1/old.mkv",
		}, clear=False):
			arr_qbt_sync.handle_delete_event("sonarr", qbt)

		qbt.get_torrents.assert_not_called()
		qbt.delete_torrent.assert_not_called()


class RadarrRecoveryTests(unittest.TestCase):
	def _db(self):
		temp_dir = tempfile.TemporaryDirectory()
		path = Path(temp_dir.name) / "radarr.db"
		connection = sqlite3.connect(path)
		connection.executescript(
			"""
			create table MovieMetadata (
				Id integer primary key,
				Title text not null,
				Year integer
			);
			create table Movies (
				Id integer primary key,
				Path text not null,
				MovieFileId integer not null,
				MovieMetadataId integer not null
			);
			create table History (
				Id integer primary key,
				SourceTitle text not null,
				Date text not null,
				Quality text not null default '{}',
				Data text not null default '{}',
				EventType integer,
				DownloadId text,
				MovieId integer not null,
				Languages text not null default '[]'
			);
			"""
		)
		connection.executemany(
			"insert into MovieMetadata (Id, Title, Year) values (?, ?, ?)",
			[
				(1, "The Accountant", 2016),
				(2, "The Accountant²", 2025),
			],
		)
		connection.executemany(
			"insert into Movies (Id, Path, MovieFileId, MovieMetadataId) values (?, ?, ?, ?)",
			[
				(638, "/movies6/The Accountant (2016)", 0, 1),
				(639, "/movies6/The Accountant² (2025)", 0, 2),
			],
		)
		connection.executemany(
			"""
			insert into History
				(Id, SourceTitle, Date, EventType, DownloadId, MovieId)
			values (?, ?, ?, ?, ?, ?)
			""",
			[
				(1, "Mr.Wolff.2016.MULTI.VFF.1080p.BluRay.AC3.5.1.x265-Winks", "2026-07-03", 1, "430D73033DA61EA00E046FC30D8E71147D5DA889", 638),
				(2, "Mr.Wolff.2.2025.MULTI.VF2.1080p.BluRay.HDR10.EAC3.5.1.x265-KTH", "2026-07-03", 1, "46AE373C4E609F9ECBC6A36011AB67C7070C587F", 639),
			],
		)
		connection.commit()
		connection.close()
		self.addCleanup(temp_dir.cleanup)
		return path

	def test_recovers_completed_accountant_downloads_from_radarr_history(self):
		db_path = self._db()
		qbt = mock.Mock()
		qbt.get_torrents.return_value = [
			{
				"hash": "430d73033da61ea00e046fc30d8e71147d5da889",
				"name": "The.Accountant.2016.MULTi.VFF.1080p.BluRay.AC3.x265-Winks.mkv",
				"progress": 1,
				"save_path": "/media6/Movies",
			},
			{
				"hash": "46ae373c4e609f9ecbc6a36011ab67c7070c587f",
				"name": "The.Accountant.2.2025.MULTi.VF2.1080p.10bit.BluRay.x265.DDP.5.1-KTH",
				"progress": 1,
				"save_path": "/media6/Movies",
			},
		]
		qbt.get_files.side_effect = [
			[{"name": "The.Accountant.2016.MULTi.VFF.1080p.BluRay.AC3.x265-Winks.mkv"}],
			[{"name": "The.Accountant.2.2025.MULTi.VF2.1080p.10bit.BluRay.x265.DDP.5.1-KTH/The.Accountant.2.2025.MULTi.VF2.1080p.10bit.BluRay.x265.DDP.5.1-KTH.mkv"}],
		]
		qbt.rename_file.return_value = True
		qbt.rename_folder.return_value = True
		qbt.wait_for_recheck.return_value = {"progress": 1}

		with mock.patch.object(arr_qbt_sync, "move_matching_sidecars") as move_sidecars:
			recovered = arr_qbt_sync.recover_missing_radarr_downloads(qbt, db_path)

		self.assertEqual(recovered, [638, 639])
		qbt.rename_file.assert_called_once_with(
			"430d73033da61ea00e046fc30d8e71147d5da889",
			"The.Accountant.2016.MULTi.VFF.1080p.BluRay.AC3.x265-Winks.mkv",
			"The Accountant (2016)/The.Accountant.2016.MULTi.VFF.1080p.BluRay.AC3.x265-Winks.mkv",
		)
		qbt.rename_folder.assert_called_once_with(
			"46ae373c4e609f9ecbc6a36011ab67c7070c587f",
			"The.Accountant.2.2025.MULTi.VF2.1080p.10bit.BluRay.x265.DDP.5.1-KTH",
			"The Accountant² (2025)",
		)
		self.assertEqual(qbt.recheck.call_count, 2)
		self.assertEqual(qbt.resume.call_count, 2)
		qbt.set_location.assert_not_called()
		move_sidecars.assert_called_once_with(
			"/movies6",
			"/movies6/The Accountant (2016)",
			"The.Accountant.2016.MULTi.VFF.1080p.BluRay.AC3.x265-Winks.mkv",
		)

	def test_recovery_moves_cross_drive_torrent_to_movie_root(self):
		db_path = self._db()
		connection = sqlite3.connect(db_path)
		connection.execute(
			"insert into MovieMetadata (Id, Title, Year) values (?, ?, ?)",
			(3, "GOAT", 2026),
		)
		connection.execute(
			"insert into Movies (Id, Path, MovieFileId, MovieMetadataId) values (?, ?, ?, ?)",
			(511, "/movies3/GOAT (2026)", 0, 3),
		)
		connection.execute(
			"""
			insert into History
				(Id, SourceTitle, Date, EventType, DownloadId, MovieId)
			values (?, ?, ?, ?, ?, ?)
			""",
			(3, "Goat.2026.MULTI.VF2.2160p.WEBRip.iT.DV.HDR10+.x265", "2026-07-03", 1, "38D2F4CD2E6B5D9108D9E37DA7F12F6E905124CE", 511),
		)
		connection.commit()
		connection.close()

		qbt = mock.Mock()
		qbt.get_torrents.return_value = [{
			"hash": "38d2f4cd2e6b5d9108d9e37da7f12f6e905124ce",
			"name": "Goat.2026.MULTI.VF2.2160p.WEBRip.iT.DV.HDR10+.x265.mkv",
			"progress": 1,
			"save_path": "/media6/Movies",
		}]
		qbt.get_files.return_value = [{
			"name": "Goat.2026.MULTI.VF2.2160p.WEBRip.iT.DV.HDR10+.x265.mkv",
		}]
		qbt.rename_file.return_value = True
		qbt.wait_for_location_settle.return_value = {"save_path": "/media3/Movies"}
		qbt.wait_for_recheck.return_value = {"progress": 1}

		with mock.patch.object(arr_qbt_sync, "move_matching_sidecars") as move_sidecars:
			recovered = arr_qbt_sync.recover_missing_radarr_downloads(qbt, db_path)

		self.assertEqual(recovered, [511])
		qbt.rename_file.assert_called_once_with(
			"38d2f4cd2e6b5d9108d9e37da7f12f6e905124ce",
			"Goat.2026.MULTI.VF2.2160p.WEBRip.iT.DV.HDR10+.x265.mkv",
			"GOAT (2026)/Goat.2026.MULTI.VF2.2160p.WEBRip.iT.DV.HDR10+.x265.mkv",
		)
		qbt.stop.assert_called_once_with("38d2f4cd2e6b5d9108d9e37da7f12f6e905124ce")
		qbt.set_location.assert_called_once_with(
			"38d2f4cd2e6b5d9108d9e37da7f12f6e905124ce",
			"/media3/Movies",
		)
		qbt.wait_for_location_settle.assert_called_once_with(
			"38d2f4cd2e6b5d9108d9e37da7f12f6e905124ce",
			"/media3/Movies",
		)
		move_sidecars.assert_called_once_with(
			"/movies6",
			"/movies3/GOAT (2026)",
			"Goat.2026.MULTI.VF2.2160p.WEBRip.iT.DV.HDR10+.x265.mkv",
		)

	def test_recovery_skips_torrents_without_radarr_history(self):
		db_path = self._db()
		qbt = mock.Mock()
		qbt.get_torrents.return_value = [{
			"hash": "not-in-history",
			"name": "The.Accountant.2016.mkv",
			"progress": 1,
		}]

		recovered = arr_qbt_sync.recover_missing_radarr_downloads(qbt, db_path)

		self.assertEqual(recovered, [])
		qbt.get_files.assert_not_called()
		qbt.rename_file.assert_not_called()
		qbt.rename_folder.assert_not_called()

	def test_recovery_skips_incomplete_or_multi_video_torrents(self):
		db_path = self._db()
		qbt = mock.Mock()
		qbt.get_torrents.return_value = [
			{
				"hash": "430d73033da61ea00e046fc30d8e71147d5da889",
				"name": "incomplete",
				"progress": 0.5,
			},
			{
				"hash": "46ae373c4e609f9ecbc6a36011ab67c7070c587f",
				"name": "multi",
				"progress": 1,
			},
		]
		qbt.get_files.return_value = [
			{"name": "multi/movie-a.mkv"},
			{"name": "multi/movie-b.mkv"},
		]

		recovered = arr_qbt_sync.recover_missing_radarr_downloads(qbt, db_path)

		self.assertEqual(recovered, [])
		qbt.rename_file.assert_not_called()
		qbt.rename_folder.assert_not_called()

	def test_radarr_rescan_uses_one_command_per_movie(self):
		requests = []

		class Response:
			def __enter__(self):
				return self

			def __exit__(self, *_args):
				return False

		def capture(request, timeout):
			requests.append(request)
			self.assertEqual(timeout, 30)
			return Response()

		with mock.patch.object(arr_qbt_sync.urllib.request, "urlopen", side_effect=capture):
			result = arr_qbt_sync.trigger_radarr_rescan(
				[639, 638, 639],
				config={"url": "http://radarr", "api_key": "secret"},
			)

		self.assertTrue(result)
		self.assertEqual(len(requests), 2)
		self.assertEqual(
			[json.loads(request.data.decode()) for request in requests],
			[
				{"name": "RescanMovie", "movieId": 638},
				{"name": "RescanMovie", "movieId": 639},
			],
		)
		self.assertTrue(all(request.full_url == "http://radarr/api/v3/command" for request in requests))
		self.assertTrue(all(request.get_method() == "POST" for request in requests))


class FakeArr:
	"""Answers the Arr API calls and keeps the commands it was sent."""

	def __init__(self, history, candidates):
		self.history = history
		self.candidates = candidates
		self.paths = []
		self.commands = []

	def __call__(self, _config, path, payload=None):
		self.paths.append(path)
		if path.startswith("history?"):
			return {"records": self.history}
		if path.startswith("manualimport?"):
			return self.candidates
		if path == "command":
			self.commands.append(payload)
			return {"id": 1}
		raise AssertionError(f"unexpected API call: {path}")


class BlockedImportTests(unittest.TestCase):
	"""
	Sonarr grabbed "Harry Potter And The Philosophers Stone" for the series
	"Harry Potter" by ID, then refused to import it because the names differ.
	"""

	RELEASE = "Harry.Potter.And.The.Philosophers.Stone.S01E01.PROPER.MULTi.HDR.DV.2160p.WEB.H265-SUPPLY"
	DOWNLOAD_ID = "BD4AF5BB6FCAA7F394EA89F886E38C174BB5CBB6"

	def sonarr_env(self, **changes):
		env = {
			"sonarr_eventtype": "ManualInteractionRequired",
			"sonarr_series_id": "341",
			"sonarr_download_client": "qBittorrent",
			"sonarr_download_id": self.DOWNLOAD_ID,
			"sonarr_download_title": self.RELEASE,
		}
		env.update(changes)
		return env

	def grab(self, match_type="Id", series_id=341):
		return {
			"eventType": "grabbed",
			"seriesId": series_id,
			"data": {"seriesMatchType": match_type, "releaseSource": "Rss"},
		}

	def candidate(self, name=None, series_id=341, episodes=(24302,), rejections=()):
		name = name or self.RELEASE
		return {
			"path": f"/tv6/{self.RELEASE}/{name}.mkv",
			"folderName": self.RELEASE,
			"series": {"id": series_id} if series_id else None,
			"episodes": [{"id": episode} for episode in episodes],
			"quality": {"quality": {"id": 18}, "revision": {"version": 2}},
			"languages": [{"id": 2, "name": "French"}],
			"releaseGroup": "SUPPLY",
			"indexerFlags": 1,
			"releaseType": "singleEpisode",
			"rejections": [{"reason": reason} for reason in rejections],
		}

	def run_main(self, env, arr):
		with (
			mock.patch.dict(os.environ, env, clear=True),
			mock.patch.object(arr_qbt_sync, "arr_api_config", return_value={"url": "", "api_key": "k"}),
			mock.patch.object(arr_qbt_sync, "arr_api_request", side_effect=arr),
			mock.patch.object(arr_qbt_sync, "QBittorrentClient") as qbt,
		):
			arr_qbt_sync.main()
		qbt.assert_not_called()

	def test_sonarr_download_blocked_on_id_match_is_imported(self):
		arr = FakeArr([self.grab()], [self.candidate()])
		self.run_main(self.sonarr_env(), arr)
		self.assertEqual(arr.commands, [{
			"name": "ManualImport",
			"importMode": "auto",
			"files": [{
				"path": f"/tv6/{self.RELEASE}/{self.RELEASE}.mkv",
				"folderName": self.RELEASE,
				"seriesId": 341,
				"episodeIds": [24302],
				"quality": {"quality": {"id": 18}, "revision": {"version": 2}},
				"languages": [{"id": 2, "name": "French"}],
				"releaseGroup": "SUPPLY",
				"indexerFlags": 1,
				"releaseType": "singleEpisode",
				"downloadId": self.DOWNLOAD_ID,
			}],
		}])

	def test_season_pack_blocked_on_id_match_imports_every_episode(self):
		arr = FakeArr([self.grab()], [
			self.candidate(f"Inspecteur.Barnaby.S20E0{number}", episodes=(number,))
			for number in range(1, 5)
		])
		self.run_main(self.sonarr_env(), arr)
		self.assertEqual([item["episodeIds"] for item in arr.commands[0]["files"]], [[1], [2], [3], [4]])

	def test_radarr_download_blocked_on_id_match_is_imported(self):
		arr = FakeArr(
			[{"eventType": "grabbed", "movieId": 12, "data": {"movieMatchType": "Id"}}],
			[{
				"path": "/movies6/The.Further.Mis-Adventures.Of.Cliff.Booth.2026.mkv",
				"movie": {"id": 12},
				"rejections": [],
			}],
		)
		self.run_main({
			"radarr_eventtype": "ManualInteractionRequired",
			"radarr_movie_id": "12",
			"radarr_download_client": "qBittorrent",
			"radarr_download_id": "337D03E224079FB7C5EBA25D3CB49B75427B445E",
		}, arr)
		imported = arr.commands[0]["files"][0]
		self.assertEqual(imported["movieId"], 12)
		self.assertNotIn("episodeIds", imported)

	def test_other_blocked_imports_are_left_alone(self):
		cases = {
			"matched by name": [self.grab(match_type="Title")],
			"grabbed for another series": [self.grab(series_id=99)],
			"never grabbed": [],
		}
		for name, history in cases.items():
			with self.subTest(name):
				arr = FakeArr(history, [self.candidate()])
				self.run_main(self.sonarr_env(), arr)
				self.assertEqual(arr.commands, [])

	def test_latest_grab_decides(self):
		arr = FakeArr([self.grab(match_type="Title"), self.grab()], [self.candidate()])
		self.run_main(self.sonarr_env(), arr)
		self.assertEqual(arr.commands, [])

	def test_only_files_sonarr_accepts_are_imported(self):
		arr = FakeArr([self.grab()], [
			self.candidate("good"),
			self.candidate("sample", rejections=["Sample"]),
			self.candidate("other-series", series_id=99),
			self.candidate("no-series", series_id=None),
			self.candidate("no-episode", episodes=()),
		])
		self.run_main(self.sonarr_env(), arr)
		self.assertEqual(
			[Path(item["path"]).stem for item in arr.commands[0]["files"]],
			["good"],
		)

	def test_nothing_is_sent_when_every_file_is_refused(self):
		arr = FakeArr([self.grab()], [self.candidate(rejections=["Not an upgrade"])])
		self.run_main(self.sonarr_env(), arr)
		self.assertEqual(arr.commands, [])

	def test_unknown_series_is_left_alone(self):
		arr = FakeArr([self.grab()], [self.candidate()])
		self.run_main(self.sonarr_env(sonarr_series_id=""), arr)
		self.assertEqual(arr.paths, [])

	def test_other_download_clients_are_ignored(self):
		arr = FakeArr([self.grab()], [self.candidate()])
		with self.assertRaises(SystemExit) as stopped:
			self.run_main(self.sonarr_env(sonarr_download_client="SABnzbd"), arr)
		self.assertEqual(stopped.exception.code, 0)
		self.assertEqual(arr.paths, [])

	def test_api_failure_exits_with_an_error(self):
		def refuse(*_args, **_kwargs):
			raise urllib.error.URLError("refused")

		with self.assertRaises(SystemExit) as stopped:
			self.run_main(self.sonarr_env(), refuse)
		self.assertEqual(stopped.exception.code, 1)

	def test_api_config_uses_port_and_url_base(self):
		with tempfile.TemporaryDirectory() as folder:
			path = Path(folder) / "config.xml"
			path.write_text("<Config><ApiKey>k</ApiKey><UrlBase>/sonarr</UrlBase></Config>")
			self.assertEqual(
				arr_qbt_sync.arr_api_config("sonarr", path),
				{"url": "http://127.0.0.1:8989/sonarr", "api_key": "k"},
			)


class FinalizeRepointTests(unittest.TestCase):
	def _state(self):
		return {
			"source_folder_arr": "/movies6/Movie.RELEASE",
			"target_root_arr": "/movies6/Movie (2026)",
			"target_root_qbt": "/media6/Movies/Movie (2026)",
			"library_root_qbt": "/media6/Movies",
			"library_item_root_arr": "/movies6/Movie (2026)",
			"mappings": [
				arr_qbt_sync.build_mapping(
					"/movies6/Movie.RELEASE/Movie.RELEASE.mkv",
					"/movies6/Movie (2026)/Movie.RELEASE.mkv",
				)
			],
		}

	def test_failed_renamefolder_skips_source_removal(self):
		qbt = mock.Mock()
		qbt.get_torrent.return_value = {"save_path": "/media6/Movies", "state": "stalledUP", "progress": 1}
		qbt.get_files.return_value = [
			{"name": "Movie.RELEASE/Movie.RELEASE.mkv"},
			{"name": "Movie.RELEASE/poster.jpg"},
		]
		qbt.rename_folder.return_value = False  # qBittorrent rejects the rename
		qbt.wait_for_recheck.return_value = {"progress": 1}

		with mock.patch.object(arr_qbt_sync, "remove_source_folder") as remove_source, \
			mock.patch.object(arr_qbt_sync, "move_remaining_source_items") as move_remaining, \
			mock.patch.object(arr_qbt_sync, "clear_state") as clear_state:
			arr_qbt_sync.finalize_transfer("radarr", qbt, "hash", self._state())

		# The whole point of the fix: never delete the source folder or wipe
		# state when qBittorrent kept its original paths.
		remove_source.assert_not_called()
		move_remaining.assert_not_called()
		clear_state.assert_not_called()
		qbt.recheck.assert_called_once()

	def test_sonarr_source_file_is_renamed_before_folder_repoint(self):
		old_root = "www.UIndex.org    -    Notes from the Last Row S01E01 Episode 1 1080p NF WEB-DL DUAL DDP5 1 Atmos H 264-Kitsune"
		source_name = "Notes from the Last Row S01E01 Episode 1 1080p NF WEB-DL DUAL DDP5 1 Atmos H 264-Kitsune.mkv"
		imported_name = "Notes from the Last Row S01E01 Episode 1 1080p NF WEB-DL DUAL DDP5 1 Atmos.mkv"
		state = {
			"source_folder_arr": f"/tv6/{old_root}",
			"target_root_arr": "/tv6/Notes from the Last Row/Season 1",
			"target_root_qbt": "/media6/TV Shows/Notes from the Last Row/Season 1",
			"library_root_qbt": "/media6/TV Shows",
			"library_item_root_arr": "/tv6/Notes from the Last Row",
			"mappings": [
				arr_qbt_sync.build_mapping(
					f"/tv6/{old_root}/{source_name}",
					f"/tv6/Notes from the Last Row/Season 1/{imported_name}",
				)
			],
		}
		qbt = tracking_qbt(
			"/media6/TV Shows",
			[f"{old_root}/{source_name}", f"{old_root}/{source_name}.nfo"],
		)

		with mock.patch.object(arr_qbt_sync, "move_remaining_source_items", return_value=True), \
			mock.patch.object(arr_qbt_sync, "remove_source_folder", return_value=True), \
			mock.patch.object(arr_qbt_sync, "imported_videos_are_present", return_value=True), \
			mock.patch.object(arr_qbt_sync, "clear_state"), \
			mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan"):
			arr_qbt_sync.finalize_transfer("sonarr", qbt, "hash", state)

		qbt.rename_file.assert_called_once_with(
			"hash",
			f"{old_root}/{source_name}",
			f"{old_root}/{imported_name}",
		)
		self.assertLess(
			qbt.method_calls.index(mock.call.rename_file("hash", f"{old_root}/{source_name}", f"{old_root}/{imported_name}")),
			qbt.method_calls.index(mock.call.rename_folder("hash", old_root, "Notes from the Last Row/Season 1")),
		)

	def test_failed_pre_folder_rename_does_not_rename_folder_or_location(self):
		state = {
			"source_folder_arr": "/tv6/Release.S01",
			"target_root_arr": "/tv1/Show/Season 1",
			"target_root_qbt": "/Media/TV Shows/Show/Season 1",
			"library_root_qbt": "/Media/TV Shows",
			"library_item_root_arr": "/tv1/Show",
			"mappings": [
				arr_qbt_sync.build_mapping(
					"/tv6/Release.S01/source-name.mkv",
					"/tv1/Show/Season 1/imported-name.mkv",
				)
			],
		}
		qbt = mock.Mock()
		qbt.get_torrent.return_value = {"save_path": "/media6/TV Shows", "state": "stalledUP", "progress": 1}
		qbt.get_files.return_value = [
			{"name": "Release.S01/source-name.mkv"},
			{"name": "Release.S01/source-name.nfo"},
		]
		qbt.rename_file.return_value = False
		qbt.wait_for_recheck.return_value = {"progress": 1}

		with mock.patch.object(arr_qbt_sync, "move_remaining_source_items") as move_remaining, \
			mock.patch.object(arr_qbt_sync, "remove_source_folder") as remove_source, \
			mock.patch.object(arr_qbt_sync, "clear_state") as clear_state:
			arr_qbt_sync.finalize_transfer("sonarr", qbt, "hash", state)

		qbt.rename_file.assert_called_once_with(
			"hash",
			"Release.S01/source-name.mkv",
			"Release.S01/imported-name.mkv",
		)
		qbt.rename_folder.assert_not_called()
		qbt.set_location.assert_not_called()
		move_remaining.assert_not_called()
		remove_source.assert_not_called()
		clear_state.assert_not_called()

	def test_successful_finalize_triggers_jellyfin_scan_after_clearing_state(self):
		qbt = tracking_qbt(
			"/media6/Movies",
			["Movie.RELEASE/Movie.RELEASE.mkv", "Movie.RELEASE/poster.jpg"],
		)

		with mock.patch.object(arr_qbt_sync, "move_remaining_source_items", return_value=True), \
			mock.patch.object(arr_qbt_sync, "remove_source_folder", return_value=True), \
			mock.patch.object(arr_qbt_sync, "imported_videos_are_present", return_value=True), \
			mock.patch.object(arr_qbt_sync, "clear_state") as clear_state, \
			mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan") as trigger_scan:
			arr_qbt_sync.finalize_transfer("radarr", qbt, "hash", self._state())

		clear_state.assert_called_once_with("radarr", "hash")
		trigger_scan.assert_called_once_with("/movies6/Movie (2026)")

	def test_root_level_finalize_moves_matching_sidecars_with_video(self):
		state = {
			"source_folder_arr": "/movies6",
			"target_root_arr": "/movies6/Movie (2026)",
			"target_root_qbt": "/media6/Movies/Movie (2026)",
			"library_root_qbt": "/media6/Movies",
			"library_item_root_arr": "/movies6/Movie (2026)",
			"mappings": [
				arr_qbt_sync.build_mapping(
					"/movies6/movie.mkv",
					"/movies6/Movie (2026)/movie.mkv",
				)
			],
		}
		qbt = tracking_qbt("/media6/Movies", ["movie.mkv"])

		def repoint(qbt, download_id, current_rel, desired_rel, _mapping):
			return qbt.rename_file(download_id, current_rel, desired_rel)

		with mock.patch.object(arr_qbt_sync, "repoint_root_level_file", side_effect=repoint) as repoint_root_level, \
			mock.patch.object(arr_qbt_sync, "move_matching_sidecars") as move_sidecars, \
			mock.patch.object(arr_qbt_sync, "move_remaining_source_items", return_value=True), \
			mock.patch.object(arr_qbt_sync, "remove_source_folder", return_value=True), \
			mock.patch.object(arr_qbt_sync, "imported_videos_are_present", return_value=True), \
			mock.patch.object(arr_qbt_sync, "clear_state"), \
			mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan"):
			arr_qbt_sync.finalize_transfer("radarr", qbt, "hash", state)

		repoint_root_level.assert_called_once_with(
			qbt,
			"hash",
			"movie.mkv",
			"Movie (2026)/movie.mkv",
			state["mappings"][0],
		)
		move_sidecars.assert_called_once_with(
			"/movies6",
			"/movies6/Movie (2026)",
			"movie.mkv",
		)

	def test_sonarr_walking_dead_root_level_copy_is_replaced_and_source_removed(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source_name = "The.Walking.Dead.Dead.City.S03E01.1080p.WEB.h264-ETHEL[EZTVx.to].mkv"
			imported_name = "The Walking Dead Dead City S03E01 1080p WEB h264-ETHEL.mkv"
			source = root / source_name
			imported = root / "The Walking Dead - Dead City" / "Season 3" / imported_name
			imported.parent.mkdir(parents=True)
			source.write_bytes(b"walking-dead-city")
			imported.write_bytes(source.read_bytes())

			state = {
				"source_folder_arr": str(root),
				"target_root_arr": str(imported.parent),
				"target_root_qbt": "/qbt/TV Shows/The Walking Dead - Dead City/Season 3",
				"library_root_qbt": "/qbt/TV Shows",
				"library_item_root_arr": str(imported.parent.parent),
				"mappings": [
					{
						"source_path_arr": str(source),
						"source_path_qbt": "/qbt/TV Shows/" + source_name,
						"imported_path_arr": str(imported),
						"imported_path_qbt": "/qbt/TV Shows/The Walking Dead - Dead City/Season 3/" + imported_name,
					}
				],
			}
			qbt = mock.Mock()
			qbt.get_torrent.return_value = {
				"save_path": "/qbt/TV Shows",
				"state": "stalledUP",
				"progress": 1,
			}
			torrent_files = [source_name]
			qbt.get_files.side_effect = lambda _download_id: [{"name": name} for name in torrent_files]

			def rename_file(_download_id, current_rel, desired_rel):
				self.assertEqual(current_rel, source_name)
				self.assertEqual(
					desired_rel,
					"The Walking Dead - Dead City/Season 3/" + imported_name,
				)
				source.rename(imported)
				torrent_files[torrent_files.index(current_rel)] = desired_rel
				return True

			qbt.rename_file.side_effect = rename_file
			qbt.wait_for_recheck.return_value = {"progress": 1}

			with mock.patch.dict(
				arr_qbt_sync.ARR_TO_QBT_PATHS,
				{str(root): "/qbt/TV Shows"},
				clear=True,
			), mock.patch.object(arr_qbt_sync, "clear_state") as clear_state, \
				mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan") as trigger_scan:
				arr_qbt_sync.finalize_transfer(
					"sonarr",
					qbt,
					"f01940f14e5b7300caf464d07fe1481af512cfd7",
					state,
				)

			self.assertFalse(source.exists())
			self.assertEqual(imported.read_bytes(), b"walking-dead-city")
			self.assertEqual(list(imported.parent.glob(".*.arr-qbt-sync-*.bak")), [])
			qbt.stop.assert_called_once_with("f01940f14e5b7300caf464d07fe1481af512cfd7")
			qbt.recheck.assert_called_once_with("f01940f14e5b7300caf464d07fe1481af512cfd7")
			qbt.resume.assert_called_once_with("f01940f14e5b7300caf464d07fe1481af512cfd7")
			clear_state.assert_called_once_with("sonarr", "f01940f14e5b7300caf464d07fe1481af512cfd7")
			trigger_scan.assert_called_once_with(str(imported.parent.parent))

	def test_moon_knight_season_pack_workflow_moves_extras_and_removes_release_folder(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir) / "TV Shows"
			source = root / "Moon Knight (2022) Season 1 S01 (1080p BluRay x265 Silence)"
			target = root / "Moon Knight" / "Season 1"
			source.mkdir(parents=True)
			target.mkdir(parents=True)
			episode_names = [
				f"Moon Knight (2022) - S01E{episode:02d} - Episode {episode}.mkv"
				for episode in range(1, 7)
			]
			extra_names = [
				"Featurettes/Assembled - The Making of Moon Knight.mkv",
				"Featurettes/Deleted Scenes.mkv",
				"Featurettes/Egyptolog.mkv",
				"Featurettes/Gag Reel.mkv",
			]
			for index, name in enumerate(episode_names + extra_names, start=1):
				path = source / name
				path.parent.mkdir(parents=True, exist_ok=True)
				path.write_bytes(f"moon-knight-video-{index}".encode())

			old_root = source.name

			qbt = FilesystemQbt(root, [f"{old_root}/{name}" for name in episode_names + extra_names])
			state_root = Path(temp_dir) / "state"

			def state_dir(app_name):
				path = state_root / app_name
				path.mkdir(parents=True, exist_ok=True)
				return path

			base_env = {
				"sonarr_eventtype": "Download",
				"sonarr_download_client": "qBittorrent",
				"sonarr_download_id": "A1CD431CDB26C7F5B28D44031ED396A9A712B283",
				"sonarr_episodefile_sourcefolder": str(source),
				"sonarr_series_path": str(root / "Moon Knight"),
			}
			with mock.patch.dict(
				arr_qbt_sync.ARR_TO_QBT_PATHS,
				{str(root): "/qbt/TV Shows"},
				clear=True,
			), mock.patch.object(
				arr_qbt_sync, "QBittorrentClient", return_value=qbt
			), mock.patch.object(
				arr_qbt_sync, "ensure_state_dir", side_effect=state_dir
			), mock.patch.object(
				arr_qbt_sync, "trigger_jellyfin_scan"
			) as trigger_scan:
				for index, name in enumerate(episode_names, start=1):
					imported = target / name
					imported.write_bytes((source / name).read_bytes())
					event_env = {
						**base_env,
						"sonarr_episodefile_sourcepath": str(source / name),
						"sonarr_episodefile_path": str(imported),
					}
					with mock.patch.dict(os.environ, event_env, clear=False):
						arr_qbt_sync.main()
					if index < 6:
						self.assertTrue(source.exists())
						self.assertEqual(qbt.rename_folder_calls, 0)

			self.assertFalse(source.exists())
			for name in episode_names + extra_names:
				self.assertTrue((target / name).is_file(), name)
			self.assertEqual(qbt.rename_folder_calls, 1)
			self.assertEqual(qbt.recheck_calls, 1)
			self.assertEqual(qbt.resume_calls, 1)
			self.assertFalse(
				(state_root / "sonarr" / "a1cd431cdb26c7f5b28d44031ed396a9a712b283.json").exists()
			)
			trigger_scan.assert_called_once_with(str(root / "Moon Knight"))

	def _same_drive_copy_import(self, temp_dir, qbt_class=FilesystemQbt):
		root = Path(temp_dir) / "TV Shows"
		old_root = "Stan.Lees.Lucky.Man.S01.FRENCH.1080p.AMZN.WEBRip.x264-FRATERNiTY"
		source = root / old_root
		target = root / "Stan Lee's Lucky Man" / "Season 1"
		source.mkdir(parents=True)
		target.mkdir(parents=True)
		names = [
			f"Stan.Lees.Lucky.Man.S01E{episode:02d}.FRENCH.1080p.AMZN.WEBRip.x264-FRATERNiTY.mkv"
			for episode in range(1, 4)
		]
		mappings = []
		for index, name in enumerate(names, start=1):
			(source / name).write_bytes(f"lucky-man-{index}".encode())
			# Sonarr with hardlinks disabled copies the file on the same drive.
			shutil.copy2(source / name, target / name)
			mappings.append(arr_qbt_sync.build_mapping(str(source / name), str(target / name)))
		(source / "folder.jpg").write_bytes(b"artwork")
		state = {
			"source_folder_arr": str(source),
			"source_folder_qbt": arr_qbt_sync.arr_to_qbt(str(source)),
			"target_root_arr": str(target),
			"target_root_qbt": arr_qbt_sync.arr_to_qbt(str(target)),
			"library_root_qbt": "/qbt/TV Shows",
			"library_item_root_arr": str(target.parent),
			"mappings": mappings,
		}
		qbt = qbt_class(root, [f"{old_root}/{name}" for name in names])
		return root, source, target, names, state, qbt

	def test_same_drive_copied_season_pack_is_repointed_and_release_folder_removed(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir) / "TV Shows"
			with mock.patch.dict(arr_qbt_sync.ARR_TO_QBT_PATHS, {str(root): "/qbt/TV Shows"}, clear=True):
				_, source, target, names, state, qbt = self._same_drive_copy_import(temp_dir)
				with mock.patch.object(arr_qbt_sync, "clear_state") as clear_state, \
					mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan"):
					arr_qbt_sync.finalize_transfer("sonarr", qbt, "hash", state)

			self.assertFalse(source.exists())
			self.assertEqual(
				qbt.file_names,
				[f"Stan Lee's Lucky Man/Season 1/{name}" for name in names],
			)
			for index, name in enumerate(names, start=1):
				self.assertEqual((target / name).read_bytes(), f"lucky-man-{index}".encode())
			self.assertTrue((target / "folder.jpg").is_file())
			self.assertEqual(list(target.glob(".*.arr-qbt-sync-*.bak")), [])
			clear_state.assert_called_once_with("sonarr", "hash")

	def test_ignored_rename_restores_staged_copies_and_keeps_release_folder(self):
		class IgnoringQbt(FilesystemQbt):
			def _move(self, old_name, new_name):
				return old_name

		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir) / "TV Shows"
			with mock.patch.dict(arr_qbt_sync.ARR_TO_QBT_PATHS, {str(root): "/qbt/TV Shows"}, clear=True):
				_, source, target, names, state, qbt = self._same_drive_copy_import(temp_dir, IgnoringQbt)
				with mock.patch.object(arr_qbt_sync, "ROOT_LEVEL_RENAME_TIMEOUT_SECONDS", 0), \
					mock.patch.object(arr_qbt_sync, "clear_state") as clear_state, \
					mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan") as trigger_scan:
					arr_qbt_sync.finalize_transfer("sonarr", qbt, "hash", state)

			for name in names:
				self.assertTrue((source / name).is_file())
				self.assertTrue((target / name).is_file())
			self.assertTrue((source / "folder.jpg").is_file())
			self.assertEqual(list(target.glob(".*.arr-qbt-sync-*.bak")), [])
			clear_state.assert_not_called()
			trigger_scan.assert_not_called()

	def test_staging_refuses_imported_copy_of_different_size(self):
		with tempfile.TemporaryDirectory() as temp_dir:
			root = Path(temp_dir)
			source = root / "release" / "episode.mkv"
			imported = root / "Show" / "Season 1" / "episode.mkv"
			source.parent.mkdir(parents=True)
			imported.parent.mkdir(parents=True)
			source.write_bytes(b"torrent-video")
			imported.write_bytes(b"other")
			mappings = [{"source_path_arr": str(source), "imported_path_arr": str(imported)}]

			self.assertIsNone(arr_qbt_sync.stage_imported_copies(mappings, "hash"))
			self.assertEqual(imported.read_bytes(), b"other")
			self.assertEqual(list(imported.parent.glob(".*.bak")), [])

	def test_cleanup_warning_does_not_preserve_state_when_source_is_gone(self):
		qbt = tracking_qbt(
			"/media6/Movies",
			["Movie.RELEASE/Movie.RELEASE.mkv", "Movie.RELEASE/poster.jpg"],
		)

		with mock.patch.object(arr_qbt_sync, "move_remaining_source_items", return_value=False), \
			mock.patch.object(arr_qbt_sync, "remove_source_folder", return_value=True), \
			mock.patch.object(arr_qbt_sync, "cleanup_finished", return_value=True), \
			mock.patch.object(arr_qbt_sync, "imported_videos_are_present", return_value=True), \
			mock.patch.object(arr_qbt_sync, "clear_state") as clear_state, \
			mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan") as trigger_scan:
			arr_qbt_sync.finalize_transfer("radarr", qbt, "hash", self._state())

		clear_state.assert_called_once_with("radarr", "hash")
		trigger_scan.assert_called_once_with("/movies6/Movie (2026)")

	def test_cross_drive_finalize_stops_before_set_location(self):
		state = self._state()
		state["target_root_arr"] = "/movies1/Movie (2026)"
		state["target_root_qbt"] = "/Media/Movies/Movie (2026)"
		state["library_root_qbt"] = "/Media/Movies"
		state["library_item_root_arr"] = "/movies1/Movie (2026)"
		state["mappings"] = [
			arr_qbt_sync.build_mapping(
				"/movies6/Movie.RELEASE/Movie.RELEASE.mkv",
				"/movies1/Movie (2026)/Movie.RELEASE.mkv",
			)
		]
		qbt = tracking_qbt(
			"/media6/Movies",
			["Movie.RELEASE/Movie.RELEASE.mkv", "Movie.RELEASE/poster.jpg"],
		)
		qbt.wait_for_location_settle.return_value = {"save_path": "/Media/Movies", "state": "stoppedUP"}
		qbt.wait_for_recheck.return_value = {"progress": 1}

		with mock.patch.object(arr_qbt_sync, "move_remaining_source_items", return_value=True), \
			mock.patch.object(arr_qbt_sync, "remove_source_folder", return_value=True), \
			mock.patch.object(arr_qbt_sync, "imported_videos_are_present", return_value=True), \
			mock.patch.object(arr_qbt_sync, "clear_state"), \
			mock.patch.object(arr_qbt_sync, "trigger_jellyfin_scan"):
			arr_qbt_sync.finalize_transfer("radarr", qbt, "hash", state)

		self.assertLess(qbt.method_calls.index(mock.call.stop("hash")), qbt.method_calls.index(mock.call.set_location("hash", "/Media/Movies")))


if __name__ == "__main__":
	unittest.main()
