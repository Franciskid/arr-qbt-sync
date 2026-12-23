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

		with mock.patch.object(arr_qbt_sync, "move_matching_sidecars") as move_sidecars, \
			mock.patch.object(arr_qbt_sync, "torrent_videos_on_disk", return_value=True), \
			mock.patch.object(arr_qbt_sync, "wait_for_torrent_paths", return_value=True):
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

		with mock.patch.object(arr_qbt_sync, "move_matching_sidecars") as move_sidecars, \
			mock.patch.object(arr_qbt_sync, "torrent_videos_on_disk", return_value=True), \
			mock.patch.object(arr_qbt_sync, "wait_for_torrent_paths", return_value=True):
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


class FakeQbt:
	"""Keeps torrents in memory and moves or deletes their files on disk like qBittorrent."""

	def __init__(self, root):
		self.root = Path(root)
		self.torrents = {}
		self.files = {}
		self.deleted = []

	def add(self, download_id, names, progress=1, on_disk=True, completion_on=1):
		self.torrents[download_id] = {
			"hash": download_id, "name": names[0], "progress": progress,
			"save_path": str(self.root), "completion_on": completion_on,
			"category": "radarr",
		}
		self.files[download_id] = list(names)
		for name in names if on_disk else []:
			path = self.root / name
			path.parent.mkdir(parents=True, exist_ok=True)
			path.write_text(download_id)

	def get_torrents(self):
		return list(self.torrents.values())

	def get_torrent(self, download_id):
		return self.torrents[download_id]

	def get_files(self, download_id):
		return [{"name": name} for name in self.files[download_id]]

	def _rename(self, download_id, pairs):
		for old, new in pairs:
			(self.root / new).parent.mkdir(parents=True, exist_ok=True)
			os.replace(self.root / old, self.root / new)
		self.files[download_id] = [new for _, new in pairs]
		return True

	def rename_file(self, download_id, old_path, new_path):
		return self._rename(download_id, [
			(name, new_path if name == old_path else name) for name in self.files[download_id]
		])

	def rename_folder(self, download_id, old_path, new_path):
		return self._rename(download_id, [
			(name, arr_qbt_sync.replace_relative_root(name, old_path, new_path))
			for name in self.files[download_id]
		])

	def delete_torrent(self, download_id, delete_files=False):
		self.deleted.append((download_id, delete_files))
		for name in self.files.pop(download_id) if delete_files else []:
			(self.root / name).unlink(missing_ok=True)
		self.torrents.pop(download_id)

	def set_category(self, download_id, category, _save_path):
		self.torrents[download_id]["category"] = category

	def recheck(self, _download_id):
		pass

	def resume(self, _download_id):
		pass

	def wait_for_recheck(self, download_id):
		return self.torrents[download_id]


class MissedImportTests(unittest.TestCase):
	OLD = "Film.2026.MULTi.1080p.WEB.H265-AAA"
	NEW = "Film.2026.PROPER.MULTi.1080p.WEB.x264-BBB"

	def setUp(self):
		temp_dir = tempfile.TemporaryDirectory()
		self.addCleanup(temp_dir.cleanup)
		self.root = Path(temp_dir.name).resolve() / "Movies"
		self.root.mkdir()
		self.movie_dir = self.root / "Film (2026)"
		self.db_path = Path(temp_dir.name) / "radarr.db"
		connection = sqlite3.connect(self.db_path)
		connection.executescript(
			"""
			create table MovieMetadata (Id integer primary key, Title text, Year integer);
			create table QualityProfiles (Id integer primary key, UpgradeAllowed integer);
			create table Movies (
				Id integer primary key, Path text, MovieFileId integer,
				MovieMetadataId integer, QualityProfileId integer
			);
			create table History (
				Id integer primary key, Date text, Data text, EventType integer,
				DownloadId text, MovieId integer
			);
			insert into MovieMetadata values (1, 'Film', 2026);
			insert into QualityProfiles values (1, 0);
			"""
		)
		connection.execute("insert into Movies values (7, ?, 0, 1, 1)", (str(self.movie_dir),))
		connection.commit()
		connection.close()
		paths = mock.patch.dict(
			arr_qbt_sync.ARR_TO_QBT_PATHS, {str(self.root): str(self.root)}, clear=True
		)
		paths.start()
		self.addCleanup(paths.stop)
		rescan = mock.patch.object(arr_qbt_sync, "trigger_radarr_rescan")
		self.rescan = rescan.start()
		self.addCleanup(rescan.stop)
		self.qbt = FakeQbt(self.root)

	def sql(self, statement, params=()):
		connection = sqlite3.connect(self.db_path)
		connection.execute(statement, params)
		connection.commit()
		connection.close()

	def grab(self, download_id, date, source="Rss"):
		self.sql(
			"insert into History (Date, Data, EventType, DownloadId, MovieId) values (?, ?, 1, ?, 7)",
			(date, json.dumps({"releaseSource": source}), download_id.upper()),
		)

	def two_downloads(self, new_progress=1):
		self.qbt.add("old", [f"{self.OLD}.mkv"])
		(self.root / f"{self.OLD}.nfo").write_text("nfo")
		self.qbt.add("new", [f"{self.NEW}/{self.NEW}.mkv"], progress=new_progress)
		(self.root / self.NEW / "folder.jpg").write_text("art")
		self.grab("old", "2026-12-23 08:39")
		self.grab("new", "2026-12-23 13:44")

	def recover(self, **kwargs):
		return arr_qbt_sync.recover_missing_radarr_downloads(self.qbt, self.db_path, **kwargs)

	def guard(self, download_id="new"):
		with mock.patch.object(arr_qbt_sync, "RELEASE_SOURCE_TIMEOUT_SECONDS", 0):
			return arr_qbt_sync.guard_radarr_grab(self.qbt, 7, download_id, self.db_path)

	def tree(self):
		return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*") if path.is_file())

	def test_recovery_keeps_newest_and_does_not_mix_older_copy_in(self):
		self.two_downloads()
		self.assertEqual(self.recover(), [7])
		self.assertEqual(self.tree(), sorted([
			f"Film (2026)/{self.NEW}.mkv", "Film (2026)/folder.jpg",
			f"{self.OLD}.mkv", f"{self.OLD}.nfo",
		]))
		self.assertFalse((self.root / self.NEW).exists())
		self.assertEqual(self.qbt.deleted, [])
		self.assertEqual(self.qbt.torrents["new"]["category"], arr_qbt_sync.RECOVERED_CATEGORY)

	def test_recovery_deletes_older_copy_and_its_sidecars_on_request(self):
		self.two_downloads()
		(self.root / "Other.2026.nfo").write_text("other movie")
		self.recover(delete_superseded=True)
		self.assertEqual(self.tree(), sorted([
			f"Film (2026)/{self.NEW}.mkv", "Film (2026)/folder.jpg", "Other.2026.nfo",
		]))
		self.assertEqual(self.qbt.deleted, [("old", True)])

	def test_nothing_is_deleted_when_the_kept_copy_fails_its_recheck(self):
		self.two_downloads()
		self.qbt.wait_for_recheck = lambda _download_id: {"progress": 0.4}
		self.assertEqual(self.recover(delete_superseded=True), [])
		self.assertEqual(self.qbt.deleted, [])

	def test_recovery_falls_back_when_the_newest_video_is_gone(self):
		self.two_downloads()
		(self.root / self.NEW / f"{self.NEW}.mkv").unlink()
		self.assertEqual(self.recover(), [7])
		self.assertTrue((self.movie_dir / f"{self.OLD}.mkv").is_file())

	def test_recovery_stops_when_qbittorrent_ignores_the_rename(self):
		self.qbt.add("old", [f"{self.OLD}.mkv"])
		self.grab("old", "2026-12-23 08:39")
		self.qbt.rename_file = lambda *_args: True
		with mock.patch.object(arr_qbt_sync, "ROOT_LEVEL_RENAME_TIMEOUT_SECONDS", 0):
			self.assertEqual(self.recover(), [])
		self.assertEqual(self.tree(), [f"{self.OLD}.mkv"])

	def test_recovery_accepts_a_movie_split_in_parts(self):
		self.qbt.add("old", ["Film/Film.1080p.part 1.mkv", "Film/Film.1080p.part 2.mkv"])
		self.grab("old", "2026-12-23 08:39")
		self.assertEqual(self.recover(), [7])
		self.assertEqual(self.tree(), [
			"Film (2026)/Film.1080p.part 1.mkv", "Film (2026)/Film.1080p.part 2.mkv",
		])

	def test_shared_file_survives_duplicate_removal(self):
		self.qbt.add("old", [f"{self.OLD}.mkv"])
		self.qbt.add("new", [f"{self.OLD}.mkv"])
		kept = arr_qbt_sync.torrent_file_paths(
			self.qbt.get_torrent("old"), self.qbt.get_files("old")
		)
		arr_qbt_sync.remove_duplicate_torrent(self.qbt, self.qbt.get_torrent("new"), kept)
		self.assertEqual(self.qbt.deleted, [("new", False)])
		self.assertEqual(self.tree(), [f"{self.OLD}.mkv"])

	def test_automatic_second_grab_is_cancelled_and_first_copy_registered(self):
		self.two_downloads(new_progress=0.01)
		self.assertTrue(self.guard())
		self.assertEqual(self.qbt.deleted, [("new", True)])
		self.assertEqual(self.tree(), sorted([
			f"Film (2026)/{self.OLD}.mkv", f"Film (2026)/{self.OLD}.nfo",
		]))
		self.rescan.assert_called_once_with([7])

	def test_manual_or_unknown_grab_is_never_cancelled(self):
		for source in ("InteractiveSearch", "UserInvokedSearch", ""):
			with self.subTest(source=source):
				self.sql("delete from History")
				self.two_downloads(new_progress=0.01)
				self.sql(
					"update History set Data = ? where DownloadId = 'NEW'",
					(json.dumps({"releaseSource": source}),),
				)
				self.assertFalse(self.guard())
				self.assertEqual(self.qbt.deleted, [])

	def test_grab_is_kept_when_profile_allows_upgrades(self):
		self.two_downloads(new_progress=0.01)
		self.sql("update QualityProfiles set UpgradeAllowed = 1")
		self.assertTrue(self.guard())
		self.assertEqual(self.qbt.deleted, [])
		self.assertTrue((self.movie_dir / f"{self.OLD}.mkv").is_file())

	def test_grab_is_kept_when_there_is_no_usable_first_copy(self):
		self.two_downloads(new_progress=0.01)
		(self.root / f"{self.OLD}.mkv").unlink()
		self.assertFalse(self.guard())
		self.assertEqual(self.qbt.deleted, [])

	def test_grab_is_ignored_once_radarr_has_the_movie(self):
		self.two_downloads(new_progress=0.01)
		self.sql("update Movies set MovieFileId = 12")
		self.assertFalse(self.guard())
		self.assertEqual(self.qbt.deleted, [])

	def test_guard_leaves_a_fresh_download_for_radarr_to_import(self):
		self.two_downloads(new_progress=0.01)
		self.qbt.torrents["old"]["completion_on"] = arr_qbt_sync.time.time() - 30
		self.assertTrue(self.guard())
		self.assertEqual(self.qbt.deleted, [("new", True)])
		self.assertTrue((self.root / f"{self.OLD}.mkv").is_file())
		self.rescan.assert_not_called()

	def test_grab_hook_returns_to_radarr_at_once(self):
		with mock.patch.dict(os.environ, {
			"radarr_eventtype": "Grab", "radarr_movie_id": "7", "radarr_download_id": "NEW",
		}, clear=False), \
			mock.patch.object(arr_qbt_sync.subprocess, "Popen") as popen, \
			mock.patch.object(arr_qbt_sync, "QBittorrentClient") as client:
			arr_qbt_sync.main()
		client.assert_not_called()
		self.assertEqual(popen.call_args.kwargs["env"]["ARR_QBT_BACKGROUND"], "1")
		self.assertTrue(popen.call_args.kwargs["start_new_session"])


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
