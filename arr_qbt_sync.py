#!/usr/bin/env python3

import filecmp
import json
import logging
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.getenv("ARR_QBT_SYNC_CONFIG", SCRIPT_DIR / "config.json"))
LOG_DIR = Path(os.getenv("ARR_QBT_SYNC_STATE_DIR", "/config/arr-qbt-sync"))
LOG_DIR.mkdir(parents=True, exist_ok=True)
RECHECK_TIMEOUT_SECONDS = int(os.getenv("ARR_QBT_RECHECK_TIMEOUT_SECONDS", "1800"))
LOCATION_SETTLE_TIMEOUT_SECONDS = int(os.getenv("ARR_QBT_LOCATION_SETTLE_TIMEOUT_SECONDS", "300"))
ROOT_LEVEL_RENAME_TIMEOUT_SECONDS = int(os.getenv("ARR_QBT_ROOT_LEVEL_RENAME_TIMEOUT_SECONDS", "120"))

# Recovered torrents leave Radarr's category, otherwise Radarr would keep trying
# to import a file that already sits in the movie folder.
RECOVERED_CATEGORY = os.getenv("ARR_QBT_RECOVERED_CATEGORY", "radarr-recovered")
RELEASE_SOURCE_TIMEOUT_SECONDS = int(os.getenv("ARR_QBT_RELEASE_SOURCE_TIMEOUT_SECONDS", "60"))
# Radarr imports a finished download within about a minute. Leave it alone until
# that chance has clearly passed.
IMPORT_GRACE_SECONDS = int(os.getenv("ARR_QBT_IMPORT_GRACE_SECONDS", "600"))
AUTOMATIC_RELEASE_SOURCES = {"rss", "search", "releasepush"}

_logger = logging.getLogger("arr_qbt_sync")
_logger.setLevel(logging.DEBUG)
try:
	_log_path = LOG_DIR / "hook.log"
	if _log_path.exists() and not os.access(_log_path, os.W_OK):
		_log_path.unlink()
	_file_handler = logging.FileHandler(_log_path)
	_file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
	_logger.addHandler(_file_handler)
except OSError:
	pass


def load_config(path):
	try:
		config = json.loads(path.read_text())
	except (OSError, json.JSONDecodeError) as error:
		raise RuntimeError(f"Unable to load configuration from {path}: {error}") from error

	path_mappings = config.get("arr_to_qbt_paths")
	jellyfin_path_mappings = config.get("arr_to_jellyfin_paths", {})
	video_extensions = config.get("video_extensions")
	if not isinstance(path_mappings, dict) or not path_mappings:
		raise RuntimeError("config.json must define a non-empty arr_to_qbt_paths object")
	if not isinstance(jellyfin_path_mappings, dict):
		raise RuntimeError("config.json arr_to_jellyfin_paths must be an object when defined")
	if not isinstance(video_extensions, list) or not video_extensions:
		raise RuntimeError("config.json must define a non-empty video_extensions list")

	return path_mappings, jellyfin_path_mappings, {
		extension.lower() if extension.startswith(".") else f".{extension.lower()}"
		for extension in video_extensions
	}


ARR_TO_QBT_PATHS, ARR_TO_JELLYFIN_PATHS, VIDEO_EXTENSIONS = load_config(CONFIG_PATH)
SIDECAR_EXTENSIONS = {
	".nfo",
	".srt",
	".ass",
	".ssa",
	".sub",
	".idx",
	".vtt",
	".jpg",
	".jpeg",
	".png",
	".webp",
	".xml",
}
SONARR_EPISODE_FILE_PATTERN = re.compile(
	r"(?i)(?:^|[ ._\-\[])"
	r"(?:s\d{1,3}e\d{1,3}(?:e\d{1,3})*|\d{1,3}x\d{1,3})"
	r"(?=$|[ ._\-\[])"
)


def log(message):
	_logger.info(message)
	print(f"[arr_qbt_sync] {message}")


def fail(message):
	_logger.error(message)
	print(f"[arr_qbt_sync] {message}")
	raise SystemExit(1)


def detect_app():
	if os.getenv("sonarr_eventtype"):
		return "sonarr"
	if os.getenv("radarr_eventtype"):
		return "radarr"
	return None


def longest_prefix_match(path_str, mapping):
	path_str = str(path_str)
	candidates = []
	for prefix, target in mapping.items():
		if path_str == prefix or path_str.startswith(prefix + "/"):
			candidates.append((len(prefix), prefix, target))
	if not candidates:
		return None, None
	_, prefix, target = max(candidates, key=lambda item: item[0])
	return prefix, target


def arr_to_qbt(path_str):
	if not path_str:
		return ""
	prefix, target = longest_prefix_match(path_str, ARR_TO_QBT_PATHS)
	if prefix is None:
		raise ValueError(f"No Arr->qBittorrent path mapping for: {path_str}")
	suffix = path_str[len(prefix):]
	return target + suffix


def qbt_to_arr(path_str):
	if not path_str:
		return ""
	reverse_mapping = {
		qbt_path: arr_path
		for arr_path, qbt_path in ARR_TO_QBT_PATHS.items()
	}
	prefix, target = longest_prefix_match(path_str, reverse_mapping)
	if prefix is None:
		raise ValueError(f"No qBittorrent->Arr path mapping for: {path_str}")
	suffix = path_str[len(prefix):]
	return target + suffix


def qbt_library_root_for_arr_path(path_str):
	prefix, _ = longest_prefix_match(path_str, ARR_TO_QBT_PATHS)
	if prefix is None:
		raise ValueError(f"No library root mapping for: {path_str}")
	return ARR_TO_QBT_PATHS[prefix]


def arr_to_jellyfin(path_str):
	if not path_str:
		return ""
	prefix, target = longest_prefix_match(path_str, ARR_TO_JELLYFIN_PATHS)
	if prefix is None:
		return ""
	suffix = path_str[len(prefix):]
	return target + suffix


def is_arr_root_path(path_str):
	if not path_str:
		return False
	return any(Path(path_str) == Path(prefix) for prefix in ARR_TO_QBT_PATHS)


def is_root_level_file_source(source_path, source_folder):
	if not source_path or not source_folder:
		return False
	source_path_obj = Path(source_path)
	source_folder_obj = Path(source_folder)
	return source_path_obj.parent == source_folder_obj and source_path_obj.name != ""


def extract_season_number(text):
	if not text:
		return None
	match = re.search(r"(?i)(?:^|[ ._\-])s(\d{1,2})(?:$|[ ._\-])", text)
	if not match:
		return None
	return int(match.group(1))


def looks_like_season_pack_folder(folder_name):
	if not folder_name:
		return False
	season_number = extract_season_number(folder_name)
	if season_number is None:
		return False
	# Treat names with Sxx but without Exx as season-pack roots.
	return re.search(r"(?i)(?:^|[ ._\-])e\d{1,3}(?:$|[ ._\-])", folder_name) is None


def path_is_within(path_str, parent_str):
	try:
		Path(path_str).relative_to(Path(parent_str))
		return True
	except ValueError:
		return False


def resolve_canonical_season_folder_name(series_path, imported_path, source_folder, source_path):
	imported_parent_name = Path(imported_path).parent.name
	season_number = (
		extract_season_number(imported_parent_name)
		or extract_season_number(Path(source_folder).name)
		or extract_season_number(Path(source_path).name)
		or extract_season_number(Path(imported_path).name)
	)
	if season_number is None:
		return None

	series_root = Path(series_path)
	if series_root.exists():
		for child in sorted(series_root.iterdir()):
			if not child.is_dir():
				continue
			child_season = extract_season_number(child.name)
			if child_season == season_number:
				return child.name

	if re.fullmatch(r"(?i)season\s+0*\d+", imported_parent_name):
		return imported_parent_name

	return f"Season {season_number:02d}"


def normalize_sonarr_target_paths(source_folder, source_path, imported_path, series_path):
	"""
	Force a canonical Sonarr series root for season-pack imports without
	overriding Sonarr's existing season folder naming when the import path is
	already under the correct series root.
	"""
	if not series_path:
		return imported_path
	if path_is_within(imported_path, series_path):
		return imported_path

	source_folder_name = Path(source_folder).name
	if not looks_like_season_pack_folder(source_folder_name):
		return imported_path

	season_folder_name = resolve_canonical_season_folder_name(
		series_path, imported_path, source_folder, source_path
	)
	if not season_folder_name:
		return imported_path

	canonical = str(Path(series_path) / season_folder_name / Path(imported_path).name)
	log(
		"Canonicalized Sonarr import target for season-pack source: "
		f"{imported_path} -> {canonical}"
	)
	return canonical


def ensure_state_dir(app_name):
	state_dir = Path(f"/config/arr-qbt-sync/{app_name}")
	state_dir.mkdir(parents=True, exist_ok=True)
	return state_dir


def state_path(app_name, download_id):
	safe_id = download_id.lower()
	return ensure_state_dir(app_name) / f"{safe_id}.json"


def load_state(app_name, download_id):
	path = state_path(app_name, download_id)
	if not path.exists():
		return {"mappings": []}
	return json.loads(path.read_text())


def save_state(app_name, download_id, payload):
	path = state_path(app_name, download_id)
	path.write_text(json.dumps(payload, indent=2, sort_keys=True))


def clear_state(app_name, download_id):
	path = state_path(app_name, download_id)
	if path.exists():
		path.unlink()


def jellyfin_scan_config():
	url = os.getenv("ARR_QBT_JELLYFIN_URL", "").rstrip("/")
	api_key = os.getenv("ARR_QBT_JELLYFIN_API_KEY", "")
	if not url or not api_key:
		return None
	return {
		"url": url,
		"api_key": api_key,
	}


def jellyfin_request(config, path, method="GET"):
	request = urllib.request.Request(
		config["url"] + path,
		headers={"Authorization": f'MediaBrowser Client="arr-qbt-sync", Device="arr-qbt-sync", DeviceId="arr-qbt-sync", Version="1.0", Token="{config["api_key"]}"'},
		method=method,
	)
	with urllib.request.urlopen(request, timeout=30) as response:
		return response.read()


def jellyfin_item_matches_path(item_path, jellyfin_root_path):
	if not item_path or not jellyfin_root_path:
		return False
	return item_path == jellyfin_root_path or item_path.startswith(jellyfin_root_path.rstrip("/") + "/")


def find_jellyfin_item_id(config, item_root_arr):
	jellyfin_root_path = arr_to_jellyfin(item_root_arr)
	if not jellyfin_root_path:
		log(f"Jellyfin targeted refresh skipped; no path mapping for {item_root_arr}")
		return None

	search_term = Path(item_root_arr).name
	query = urllib.parse.urlencode({
		"Recursive": "true",
		"IncludeItemTypes": "Series,Movie",
		"CollapseBoxSetItems": "false",
		"Fields": "Path",
		"SearchTerm": search_term,
		"Limit": "50",
	})
	raw = jellyfin_request(config, f"/Items?{query}")
	for item in json.loads(raw).get("Items", []):
		if jellyfin_item_matches_path(item.get("Path", ""), jellyfin_root_path):
			return item.get("Id")

	log(f"Jellyfin targeted refresh skipped; item not found for {jellyfin_root_path}")
	return None


def refresh_jellyfin_item(config, item_id):
	query = urllib.parse.urlencode({
		"Recursive": "true",
		"MetadataRefreshMode": "Default",
		"ImageRefreshMode": "Default",
		"ReplaceAllMetadata": "false",
		"ReplaceAllImages": "false",
	})
	jellyfin_request(config, f"/Items/{item_id}/Refresh?{query}", method="POST")
	log(f"Jellyfin item refresh requested for {item_id}")


def trigger_jellyfin_scan(item_root_arr=None):
	config = jellyfin_scan_config()
	if not config:
		log("Jellyfin scan skipped; ARR_QBT_JELLYFIN_URL/API_KEY are not configured")
		return False

	try:
		jellyfin_request(config, "/Library/Refresh", method="POST")
		if item_root_arr:
			item_id = find_jellyfin_item_id(config, item_root_arr)
			if item_id:
				refresh_jellyfin_item(config, item_id)
	except (OSError, urllib.error.HTTPError, urllib.error.URLError) as error:
		log(f"Jellyfin scan request failed: {error}")
		return False

	log("Jellyfin library scan requested")
	return True


def build_mapping(source_path_arr, imported_path_arr):
	return {
		"source_path_arr": source_path_arr,
		"source_path_qbt": arr_to_qbt(source_path_arr),
		"imported_path_arr": imported_path_arr,
		"imported_path_qbt": arr_to_qbt(imported_path_arr),
	}


def is_video_file(path_str):
	return Path(path_str).suffix.lower() in VIDEO_EXTENSIONS


def is_sidecar_file(path_str):
	return Path(path_str).suffix.lower() in SIDECAR_EXTENSIONS


def sidecar_matches_video(sidecar_name, video_name):
	stem = Path(video_name).stem
	return (
		Path(sidecar_name).stem == stem
		or sidecar_name.startswith(stem + ".")
		or sidecar_name.startswith(stem + "-")
	)


def move_matching_sidecars(source_folder, target_folder, video_name):
	if not source_folder or not target_folder or not video_name:
		return []
	source = Path(source_folder)
	target = Path(target_folder)
	if not source.exists() or not source.is_dir():
		return []
	target.mkdir(parents=True, exist_ok=True)

	moved = []
	for child in sorted(source.iterdir()):
		if not child.is_file() or not is_sidecar_file(child.name):
			continue
		if not sidecar_matches_video(child.name, video_name):
			continue
		destination = target / child.name
		if destination.exists():
			log(f"sidecar move skipped; destination exists: {destination}")
			continue
		shutil.move(str(child), str(destination))
		moved.append(str(destination))
		log(f"Moved sidecar with root-level video: {child} -> {destination}")
	return moved


def torrent_video_count(files):
	return sum(1 for item in files if is_video_file(item["name"]))


def sonarr_episode_video_count(files):
	video_names = [item["name"] for item in files if is_video_file(item["name"])]
	episode_names = [
		name
		for name in video_names
		if SONARR_EPISODE_FILE_PATTERN.search(Path(name).name)
	]
	return len(episode_names) if episode_names else len(video_names)


def expected_import_count(app_name, files, event):
	if event.get("expected_import_count"):
		return event["expected_import_count"]
	if app_name == "sonarr":
		return sonarr_episode_video_count(files)
	return torrent_video_count(files)


def same_file(left, right):
	try:
		return Path(left).exists() and Path(right).exists() and os.path.samefile(left, right)
	except OSError:
		return False


def same_content(left, right):
	"""Compare two regular files fully before replacing one with the other."""
	try:
		return (
			Path(left).is_file()
			and Path(right).is_file()
			and filecmp.cmp(str(left), str(right), shallow=False)
		)
	except OSError:
		return False


def wait_for_root_level_move(source, destination, timeout_seconds=None):
	"""Wait for qBittorrent's asynchronous rename to finish on disk."""
	if timeout_seconds is None:
		timeout_seconds = ROOT_LEVEL_RENAME_TIMEOUT_SECONDS
	deadline = time.time() + timeout_seconds
	while time.time() < deadline:
		if not Path(source).exists() and Path(destination).is_file():
			return True
		time.sleep(1)
	return not Path(source).exists() and Path(destination).is_file()


def imported_match_for_source(source_path, mappings):
	for mapping in mappings:
		if Path(mapping["source_path_arr"]) == Path(source_path):
			return mapping["imported_path_arr"]
	return None


def imported_copy_matches_source(source_path, mappings, source_folder=None, target_folder=None):
	source = Path(source_path)
	if not source.is_file():
		return False
	for mapping in mappings:
		imported = Path(mapping["imported_path_arr"])
		expected_sources = {Path(mapping["source_path_arr"])}
		if source_folder and target_folder:
			try:
				expected_sources.add(Path(source_folder) / imported.relative_to(Path(target_folder)))
			except ValueError:
				pass
		if source not in expected_sources or not imported.is_file():
			continue
		try:
			if imported.stat().st_size == source.stat().st_size:
				return True
		except OSError:
			continue
	return False


def move_remaining_source_items(source_folder, target_folder):
	source = Path(source_folder)
	target = Path(target_folder)
	if not source.exists():
		log(f"move_remaining: source does not exist: {source}")
		return True
	target.mkdir(parents=True, exist_ok=True)
	children = list(source.iterdir())
	log(f"move_remaining: {len(children)} items in {source} -> {target}")
	safe_to_remove_source = True
	for child in children:
		destination = target / child.name
		if destination.exists():
			if child.is_file() and is_video_file(child.name) and not same_file(child, destination):
				log(
					"move_remaining: blocking cleanup; destination video already exists "
					f"but is not the same file: {destination}"
				)
				safe_to_remove_source = False
			else:
				log(f"move_remaining: skip (exists): {child.name}")
			continue
		shutil.move(str(child), str(destination))
		log(f"move_remaining: moved {child.name}")
	return safe_to_remove_source


def source_folder_has_unique_video(
	source_folder,
	mappings,
	allow_imported_copies=False,
	target_folder=None,
):
	source = Path(source_folder)
	for child in source.rglob("*"):
		if not child.is_file() or not is_video_file(child.name):
			continue
		imported_path = imported_match_for_source(child, mappings)
		if imported_path and same_file(child, imported_path):
			continue
		if allow_imported_copies and imported_copy_matches_source(
			child,
			mappings,
			source_folder=source_folder,
			target_folder=target_folder,
		):
			continue
		log(f"remove_source: blocking cleanup; unique video remains in source: {child}")
		return True
	return False


def imported_videos_are_present(mappings):
	for mapping in mappings:
		imported = Path(mapping["imported_path_arr"])
		if not imported.is_file():
			log(f"cleanup guard: imported video is missing: {imported}")
			return False
		if imported.stat().st_size <= 0:
			log(f"cleanup guard: imported video is empty: {imported}")
			return False
	return True


def remove_source_folder(source_folder, mappings, allow_imported_copies=False, target_folder=None):
	source = Path(source_folder)
	if not source.exists():
		log(f"remove_source: does not exist: {source}")
		return True
	if source_folder_has_unique_video(
		source_folder,
		mappings,
		allow_imported_copies,
		target_folder,
	):
		return False
	remaining = list(source.rglob("*"))
	log(f"remove_source: deleting {source} ({len(remaining)} items remaining)")
	shutil.rmtree(source)
	log(f"remove_source: deleted {source}")
	return True


def cleanup_finished(source_folder, renamed_source_folder):
	paths = [source_folder]
	if renamed_source_folder:
		paths.append(renamed_source_folder)
	return all(not Path(path).exists() for path in paths)


def remove_empty_parents(folder, stop_at):
	"""Remove empty parent directories up to (not including) stop_at."""
	current = Path(folder).parent
	stop = Path(stop_at)
	while current != stop and current != current.parent:
		try:
			current.rmdir()
			current = current.parent
		except OSError:
			break


def remove_root_level_source_links(source_folder, mappings):
	if not is_arr_root_path(source_folder):
		return

	for mapping in mappings:
		source = Path(mapping["source_path_arr"])
		imported = Path(mapping["imported_path_arr"])
		if source == imported or source.parent != Path(source_folder):
			continue
		if not source.exists() or not imported.exists():
			continue
		try:
			if not os.path.samefile(source, imported):
				log(f"Skipping root-level source cleanup; files differ: {source}")
				continue
		except OSError as error:
			log(f"Skipping root-level source cleanup for {source}: {error}")
			continue
		source.unlink()
		log(f"Removed imported root-level hardlink: {source}")


def root_level_source_relative(mapping, file_names, source_base_qbt):
	"""Return the torrent-relative name for a root-level Arr source file."""
	source_rel = qbt_relative_path(mapping["source_path_qbt"], source_base_qbt)
	if source_rel and "/" not in source_rel and source_rel in file_names:
		return source_rel
	return None


def repoint_root_level_file(qbt, download_id, current_rel, desired_rel, mapping):
	"""
	Repoint a single root-level torrent file when Arr already copied it.

	qBittorrent cannot rename over an existing imported copy. Move that copy to
	a temporary name only after a full content comparison, let qBittorrent move
	the original file and update its torrent path, then remove the temporary
	copy. Restore the copy if qBittorrent rejects the rename.
	"""
	source = Path(mapping["source_path_arr"])
	imported = Path(mapping["imported_path_arr"])
	qbt_destination = source.parent / desired_rel
	backup = None
	move_succeeded = False

	if imported.exists():
		if not source.is_file() or not same_content(source, imported):
			log(
				"Root-level cleanup blocked; source and imported files differ: "
				f"{source} -> {imported}"
			)
			return False
		backup = imported.with_name(f".{imported.name}.arr-qbt-sync-{download_id}.bak")
		try:
			if backup.exists():
				backup.unlink()
			os.replace(imported, backup)
		except OSError as error:
			log(f"Root-level cleanup blocked; could not stage imported copy: {error}")
			return False

	try:
		qbt.stop(download_id)
		renamed = qbt.rename_file(download_id, current_rel, desired_rel)
		if not renamed:
			return False
		if not wait_for_root_level_move(source, qbt_destination):
			log(
				"Root-level cleanup blocked; qBittorrent acknowledged rename but "
				f"the source-volume move did not settle: {source} -> {qbt_destination}"
			)
			return False
		move_succeeded = True
	except OSError as error:
		log(f"Root-level cleanup blocked; qBittorrent rename failed locally: {error}")
		return False
	finally:
		if backup is not None and backup.exists():
			if move_succeeded or imported.exists():
				try:
					backup.unlink()
				except OSError as error:
					log(f"Root-level cleanup warning; temporary backup remains: {error}")
			else:
				try:
					os.replace(backup, imported)
					log(f"Restored staged imported copy after failed qBittorrent rename: {imported}")
				except OSError as error:
					log(f"Root-level cleanup error; could not restore imported copy: {error}")

	return True


def staged_copy_path(imported, download_id):
	imported = Path(imported)
	return imported.with_name(f".{imported.name}.arr-qbt-sync-{download_id}.bak")


def stage_imported_copies(mappings, download_id):
	"""
	Move Arr's imported copies out of the way of qBittorrent's rename.

	With hardlinks disabled, Arr copies a same-drive import, so the file
	already sits where qBittorrent has to move the torrent's own file.
	qBittorrent answers the rename with 200, but libtorrent will not overwrite
	the copy and the torrent silently keeps its old paths. Rename each copy to
	a hidden backup first. Return the staged (imported, backup) pairs, or None
	when a copy cannot be replaced safely.
	"""
	staged = []
	for mapping in mappings:
		source = Path(mapping["source_path_arr"])
		imported = Path(mapping["imported_path_arr"])
		if source == imported or not source.is_file() or not imported.is_file():
			continue
		if not same_file(source, imported) and source.stat().st_size != imported.stat().st_size:
			log(f"Re-point blocked; imported copy differs in size from the torrent file: {imported}")
			settle_staged_copies(staged)
			return None
		backup = staged_copy_path(imported, download_id)
		try:
			if backup.exists():
				backup.unlink()
			os.replace(imported, backup)
		except OSError as error:
			log(f"Re-point blocked; could not stage imported copy {imported}: {error}")
			settle_staged_copies(staged)
			return None
		staged.append((str(imported), str(backup)))
		log(f"Staged imported copy so qBittorrent can move its own file there: {imported}")
	return staged


def settle_staged_copies(staged):
	"""Drop each backup once qBittorrent's file is in place, otherwise restore it."""
	for imported, backup in staged:
		imported = Path(imported)
		backup = Path(backup)
		if not backup.exists():
			continue
		try:
			if imported.exists():
				backup.unlink()
			else:
				os.replace(backup, imported)
				log(f"Restored staged imported copy: {imported}")
		except OSError as error:
			log(f"Could not settle staged imported copy {backup}: {error}")


def wait_for_torrent_paths(qbt, download_id, expected_names, timeout_seconds=None):
	"""
	Wait until qBittorrent reports every expected file path.

	qBittorrent acknowledges a rename before libtorrent applies it, and a rename
	libtorrent refuses leaves the old path in place without any API error.
	"""
	if timeout_seconds is None:
		timeout_seconds = ROOT_LEVEL_RENAME_TIMEOUT_SECONDS
	deadline = time.time() + timeout_seconds
	while True:
		names = {item["name"] for item in qbt.get_files(download_id)}
		missing = [name for name in expected_names if name not in names]
		if not missing:
			return True
		if time.time() >= deadline:
			for name in missing:
				log(f"qBittorrent did not apply the re-point; still missing: {name}")
			return False
		time.sleep(1)


def common_root(file_names):
	split_names = [name.split("/") for name in file_names if name]
	if not split_names:
		return ""
	if any(len(parts) < 2 for parts in split_names):
		return ""
	if len(split_names) == 1:
		return "/".join(split_names[0][:-1])

	prefix = []
	for parts in zip(*split_names):
		if len(set(parts)) != 1:
			break
		prefix.append(parts[0])
	return "/".join(prefix)


class QBittorrentClient:
	def __init__(self):
		self.host = os.getenv("ARR_QBT_HOST", "qbittorrent")
		self.port = os.getenv("ARR_QBT_PORT", "8080")
		self.username = os.getenv("ARR_QBT_USERNAME")
		self.password = os.getenv("ARR_QBT_PASSWORD")
		if not self.username or self.password is None:
			fail("ARR_QBT_USERNAME and ARR_QBT_PASSWORD must be set in Radarr/Sonarr containers")
		self.base_url = f"http://{self.host}:{self.port}"
		self.cookie = None

	def _request(self, path, method="GET", data=None):
		url = self.base_url + path
		headers = {}
		if self.cookie:
			headers["Cookie"] = self.cookie
		encoded = None
		if data is not None:
			encoded = urllib.parse.urlencode(data).encode()
		request = urllib.request.Request(url, data=encoded, headers=headers, method=method)
		with urllib.request.urlopen(request) as response:
			set_cookie = response.headers.get("Set-Cookie")
			if set_cookie:
				self.cookie = set_cookie.split(";", 1)[0]
			raw = response.read()
		return raw

	def _post_with_fallback(self, paths, data):
		last_error = None
		for path in paths:
			try:
				self._request(path, method="POST", data=data)
				return
			except urllib.error.HTTPError as error:
				if error.code != 404:
					raise
				last_error = error
		if last_error is not None:
			raise last_error

	def login(self):
		try:
			raw = self._request(
				"/api/v2/auth/login",
				method="POST",
				data={"username": self.username, "password": self.password},
			)
		except urllib.error.HTTPError as error:
			# qBittorrent 5.2+ rejects a bad login with 401, and with 403 once the
			# address is banned after too many failures.
			fail(f"Failed to authenticate to qBittorrent (HTTP {error.code})")
		# Up to 5.1 the body says "Ok." or "Fails."; from 5.2 a successful login
		# is an empty 200/204 and only the status code carries the answer.
		if raw.decode(errors="ignore").strip() not in ("Ok.", ""):
			fail("Failed to authenticate to qBittorrent")

	def get_torrent(self, download_id):
		raw = self._request(f"/api/v2/torrents/info?hashes={download_id}")
		data = json.loads(raw)
		if not data:
			fail(f"Torrent {download_id} not found in qBittorrent")
		return data[0]

	def get_torrents(self):
		raw = self._request("/api/v2/torrents/info")
		return json.loads(raw)

	def get_files(self, download_id):
		raw = self._request(f"/api/v2/torrents/files?hash={download_id}")
		return json.loads(raw)

	def delete_torrent(self, download_id, delete_files=False):
		log(f"qBittorrent delete: {download_id} delete_files={delete_files}")
		self._request(
			"/api/v2/torrents/delete",
			method="POST",
			data={
				"hashes": download_id,
				"deleteFiles": "true" if delete_files else "false",
			},
		)

	def rename_folder(self, download_id, old_path, new_path):
		log(f"qBittorrent renameFolder: {old_path} -> {new_path}")
		try:
			self._request(
				"/api/v2/torrents/renameFolder",
				method="POST",
				data={"hash": download_id, "oldPath": old_path, "newPath": new_path},
			)
		except urllib.error.HTTPError as error:
			# qBittorrent returns 409 when newPath is already in use, which
			# happens on same-drive imports because Arr has already hardlinked
			# the file into its final folder. Treat as a soft failure so the
			# caller can skip destructive cleanup instead of crashing mid-run.
			log(f"qBittorrent renameFolder rejected ({error.code}); destination likely already exists: {new_path}")
			return False
		return True

	def rename_file(self, download_id, old_path, new_path):
		log(f"qBittorrent renameFile: {old_path} -> {new_path}")
		try:
			self._request(
				"/api/v2/torrents/renameFile",
				method="POST",
				data={"hash": download_id, "oldPath": old_path, "newPath": new_path},
			)
		except urllib.error.HTTPError as error:
			log(f"qBittorrent renameFile rejected ({error.code}); destination likely already exists: {new_path}")
			return False
		return True

	def set_location(self, download_id, location):
		log(f"qBittorrent setLocation: {location}")
		self._request(
			"/api/v2/torrents/setLocation",
			method="POST",
			data={"hashes": download_id, "location": location},
		)

	def recheck(self, download_id):
		self._request(
			"/api/v2/torrents/recheck",
			method="POST",
			data={"hashes": download_id},
		)

	def set_category(self, download_id, category, save_path):
		log(f"qBittorrent setCategory: {download_id} -> {category}")
		try:
			self._request(
				"/api/v2/torrents/createCategory",
				method="POST",
				data={"category": category, "savePath": save_path},
			)
		except urllib.error.HTTPError as error:
			# 409 means the category already exists.
			if error.code != 409:
				raise
		self._request(
			"/api/v2/torrents/setCategory",
			method="POST",
			data={"hashes": download_id, "category": category},
		)

	def stop(self, download_id):
		self._post_with_fallback(
			["/api/v2/torrents/stop", "/api/v2/torrents/pause"],
			data={"hashes": download_id},
		)

	def resume(self, download_id):
		self._post_with_fallback(
			["/api/v2/torrents/resume", "/api/v2/torrents/start"],
			data={"hashes": download_id},
		)

	def wait_for_recheck(self, download_id, timeout_seconds=RECHECK_TIMEOUT_SECONDS):
		deadline = time.time() + timeout_seconds
		start_deadline = min(deadline, time.time() + 15)
		saw_checking = False
		last_torrent = None
		while time.time() < deadline:
			last_torrent = self.get_torrent(download_id)
			state = last_torrent.get("state", "")
			is_checking = "checking" in state.lower()
			if is_checking:
				saw_checking = True
			elif saw_checking or time.time() >= start_deadline:
				return last_torrent
			time.sleep(2)
		return last_torrent or self.get_torrent(download_id)

	def wait_for_location_settle(self, download_id, expected_location, timeout_seconds=LOCATION_SETTLE_TIMEOUT_SECONDS):
		deadline = time.time() + timeout_seconds
		last_torrent = None
		while time.time() < deadline:
			last_torrent = self.get_torrent(download_id)
			state = last_torrent.get("state", "").lower()
			if last_torrent.get("save_path") == expected_location and "moving" not in state:
				return last_torrent
			time.sleep(2)
		return last_torrent or self.get_torrent(download_id)


def match_current_relative(file_names, desired_rel):
	if desired_rel in file_names:
		return desired_rel
	basename = os.path.basename(desired_rel)
	candidates = [name for name in file_names if os.path.basename(name) == basename]
	if len(candidates) == 1:
		return candidates[0]
	raise ValueError(f"Unable to uniquely match torrent file for desired path: {desired_rel}")


def qbt_relative_path(path_qbt, base_qbt):
	if not path_qbt or not base_qbt:
		return ""
	rel = posixpath.relpath(path_qbt, base_qbt).replace("\\", "/")
	if rel == "." or rel == ".." or rel.startswith("../"):
		return ""
	return rel


def replace_relative_root(path_rel, old_root, new_root):
	if path_rel == old_root:
		return new_root
	if path_rel.startswith(old_root + "/"):
		return new_root + path_rel[len(old_root):]
	return path_rel


def pre_rename_files_with_imported_names(
	qbt,
	download_id,
	file_names,
	mappings,
	old_root,
	desired_root_rel,
	source_base_qbt,
	library_root_qbt,
):
	if not old_root or not desired_root_rel or old_root == desired_root_rel:
		return True
	if is_video_file(old_root):
		return True

	repoint_complete = True
	for mapping in mappings:
		source_rel = qbt_relative_path(mapping["source_path_qbt"], source_base_qbt)
		if not source_rel or source_rel not in file_names:
			continue
		if source_rel == old_root or not source_rel.startswith(old_root + "/"):
			continue

		desired_rel = qbt_relative_path(mapping["imported_path_qbt"], library_root_qbt)
		if not desired_rel:
			desired_rel = os.path.relpath(mapping["imported_path_qbt"], library_root_qbt).replace("\\", "/")

		desired_with_old_root = replace_relative_root(
			desired_rel,
			desired_root_rel,
			old_root,
		)
		if desired_with_old_root == desired_rel:
			desired_with_old_root = old_root.rstrip("/") + "/" + os.path.basename(desired_rel)
		if source_rel == desired_with_old_root:
			continue
		if desired_with_old_root in file_names:
			log(
				"Skipping pre-folder file rename; destination already exists in torrent: "
				f"{source_rel} -> {desired_with_old_root}"
			)
			repoint_complete = False
			continue

		if qbt.rename_file(download_id, source_rel, desired_with_old_root):
			file_names[file_names.index(source_rel)] = desired_with_old_root
		else:
			repoint_complete = False
	return repoint_complete


def augment_state_from_target_files(state, qbt_files):
	target_root = Path(state["target_root_arr"])
	if not target_root.exists():
		return False
	qbt_video_basenames = {
		os.path.basename(item["name"])
		for item in qbt_files
		if is_video_file(item["name"])
	}
	existing = {(entry["source_path_arr"], entry["imported_path_arr"]) for entry in state.get("mappings", [])}
	changed = False
	for target in sorted(target_root.glob("*")):
		if not target.is_file() or not is_video_file(target.name):
			continue
		if target.name not in qbt_video_basenames:
			continue
		source = str(Path(state["source_folder_arr"]) / target.name)
		key = (source, str(target))
		if key in existing:
			continue
		state.setdefault("mappings", []).append(build_mapping(source, str(target)))
		existing.add(key)
		changed = True
	return changed


def env_first(*names):
	for name in names:
		value = os.getenv(name, "")
		if value:
			return value
	return ""


def env_value_matching(*patterns):
	for key, value in os.environ.items():
		lower_key = key.lower()
		if all(pattern in lower_key for pattern in patterns) and value:
			return value
	return ""


def delete_reason(app_name):
	return (
		env_first(
			f"{app_name}_delete_reason",
			f"{app_name}_episodefile_deletereason",
			f"{app_name}_moviefile_deletereason",
			f"{app_name}_episodefile_delete_reason",
			f"{app_name}_moviefile_delete_reason",
		)
		or env_value_matching(app_name, "delete", "reason")
	)


def deleted_file_path(app_name):
	if app_name == "sonarr":
		return (
			env_first(
				"sonarr_episodefile_path",
				"sonarr_deletedrelativepaths",
				"sonarr_deletedpaths",
			)
			or env_value_matching("sonarr", "episodefile", "path")
			or env_value_matching("sonarr", "deleted", "path")
		)
	return (
		env_first(
			"radarr_moviefile_path",
			"radarr_deletedrelativepaths",
			"radarr_deletedpaths",
		)
		or env_value_matching("radarr", "moviefile", "path")
		or env_value_matching("radarr", "deleted", "path")
	)


def torrent_file_absolute_paths(torrent, files):
	save_path = torrent.get("save_path", "").rstrip("/")
	content_path = torrent.get("content_path", "").rstrip("/")
	paths = set()
	if content_path:
		paths.add(content_path)
	for item in files:
		name = item.get("name", "").lstrip("/")
		if save_path and name:
			paths.add(f"{save_path}/{name}")
	return paths


def find_torrents_for_qbt_path(qbt, target_path):
	matches = []
	for torrent in qbt.get_torrents():
		torrent_hash = torrent.get("hash", "")
		if not torrent_hash:
			continue
		files = qbt.get_files(torrent_hash)
		if target_path in torrent_file_absolute_paths(torrent, files):
			matches.append(torrent)
	return matches


def path_is_currently_tracked_by_sonarr(path_arr):
	db_path = Path("/config/sonarr.db")
	if not db_path.exists():
		return True
	try:
		connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
		try:
			row = connection.execute(
				"""
				select 1
				from EpisodeFiles ef
				join Series s on s.Id = ef.SeriesId
				where s.Path || '/' || ef.RelativePath = ?
				limit 1
				""",
				(path_arr,),
			).fetchone()
		finally:
			connection.close()
	except sqlite3.Error as error:
		log(f"Unable to verify Sonarr tracking for {path_arr}: {error}")
		return True
	return row is not None


def path_is_currently_tracked_by_radarr(path_arr):
	db_path = Path("/config/radarr.db")
	if not db_path.exists():
		return True
	try:
		connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
		try:
			row = connection.execute(
				"""
				select 1
				from MovieFiles mf
				join Movies m on m.Id = mf.MovieId
				where m.Path || '/' || mf.RelativePath = ?
				limit 1
				""",
				(path_arr,),
			).fetchone()
		finally:
			connection.close()
	except sqlite3.Error as error:
		log(f"Unable to verify Radarr tracking for {path_arr}: {error}")
		return True
	return row is not None


def path_is_currently_tracked(app_name, path_arr):
	if app_name == "sonarr":
		return path_is_currently_tracked_by_sonarr(path_arr)
	if app_name == "radarr":
		return path_is_currently_tracked_by_radarr(path_arr)
	return True


def missing_radarr_movies_by_download_id(db_path=Path("/config/radarr.db")):
	if not db_path.exists():
		log(f"Radarr recovery skipped; database not found: {db_path}")
		return {}
	try:
		connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
		try:
			rows = connection.execute(
				"""
				select lower(h.DownloadId), m.Id, m.Path, mm.Title, mm.Year
				from History h
				join Movies m on m.Id = h.MovieId
				join MovieMetadata mm on mm.Id = m.MovieMetadataId
				where h.DownloadId is not null
				  and h.DownloadId != ''
				  and h.EventType = 1
				  and m.MovieFileId = 0
				order by h.Date desc
				"""
			).fetchall()
		finally:
			connection.close()
	except sqlite3.Error as error:
		log(f"Radarr recovery skipped; unable to read database: {error}")
		return {}

	movies = {}
	for download_id, movie_id, path_arr, title, year in rows:
		movies.setdefault(download_id, {
			"id": movie_id,
			"path_arr": path_arr,
			"title": title,
			"year": year,
		})
	return movies


def qbt_video_files(files):
	return [item for item in files if is_video_file(item.get("name", ""))]


def is_split_movie(video_files):
	"""True when the videos are numbered parts of one movie (part 1, CD2, ...)."""
	stems = {
		re.sub(r"(?i)[ ._\-]*(?:part|cd|dis[ck]|pt)[ ._\-]*\d+$", "", Path(item["name"]).stem)
		for item in video_files
	}
	return len(video_files) > 1 and len(stems) == 1 and all(
		Path(item["name"]).stem not in stems for item in video_files
	)


def torrent_arr_path(torrent, name):
	"""Arr-side path of a file or folder inside a torrent."""
	return Path(qbt_to_arr(torrent.get("save_path", "").rstrip("/"))) / name.lstrip("/")


def torrent_videos_on_disk(torrent, video_files):
	try:
		return bool(video_files) and all(
			torrent_arr_path(torrent, item["name"]).is_file() for item in video_files
		)
	except ValueError:
		return False


def move_release_folder_leftovers(torrent, old_root, movie_path):
	"""Carry subtitles and artwork qBittorrent does not know about, then drop the folder."""
	source = torrent_arr_path(torrent, old_root)
	if (
		is_arr_root_path(source)
		or not source.is_dir()
		or path_is_within(movie_path, source)
		or path_is_within(source, movie_path)
	):
		return
	if move_remaining_source_items(source, movie_path) and remove_source_folder(source, []):
		remove_empty_parents(source, qbt_to_arr(torrent["save_path"].rstrip("/")))


def recover_radarr_torrent(qbt, torrent, movie):
	"""Move one completed torrent into its movie folder. Return True once verified."""
	download_id = torrent["hash"].lower()
	name = torrent.get("name", download_id)
	if torrent.get("progress", 0) < 0.9999:
		log(f"Radarr recovery skipped incomplete torrent: {name}")
		return False

	files = qbt.get_files(download_id)
	file_names = [item.get("name", "") for item in files]
	video_files = qbt_video_files(files)
	split_movie = is_split_movie(video_files)
	if len(video_files) != 1 and not split_movie:
		log(
			"Radarr recovery skipped torrent with unexpected video count "
			f"({len(video_files)}): {name}"
		)
		return False
	if not torrent_videos_on_disk(torrent, video_files):
		log(f"Radarr recovery skipped torrent whose video is gone from disk: {name}")
		return False

	try:
		library_root_qbt = qbt_library_root_for_arr_path(movie["path_arr"])
		target_root_qbt = arr_to_qbt(movie["path_arr"])
	except ValueError as error:
		log(f"Radarr recovery skipped {movie['title']}: {error}")
		return False

	desired_root_rel = os.path.relpath(target_root_qbt, library_root_qbt).replace("\\", "/")
	current_rel = video_files[0].get("name", "").lstrip("/")
	desired_rel = desired_root_rel.rstrip("/") + "/" + os.path.basename(current_rel)
	old_root = common_root(file_names)
	location_changed = torrent.get("save_path") != library_root_qbt
	if split_movie and not old_root:
		log(f"Radarr recovery skipped split movie without a release folder: {name}")
		return False

	repointed = True
	expected_names = file_names
	folder_moved = False
	root_level_video = None
	if old_root and old_root != desired_root_rel and current_rel.startswith(old_root + "/"):
		repointed = qbt.rename_folder(download_id, old_root, desired_root_rel)
		folder_moved = repointed
		expected_names = [
			replace_relative_root(item, old_root, desired_root_rel) for item in file_names
		]
	elif current_rel != desired_rel and not split_movie:
		repointed = qbt.rename_file(download_id, current_rel, desired_rel)
		if "/" not in current_rel:
			root_level_video = current_rel
		expected_names = [desired_rel if item == current_rel else item for item in file_names]

	if not repointed or not wait_for_torrent_paths(qbt, download_id, expected_names):
		log(f"Radarr recovery left torrent unchanged after qBittorrent rejected re-point: {name}")
		return False

	if root_level_video:
		try:
			source_sidecar_root_arr = qbt_to_arr(torrent.get("save_path", ""))
		except ValueError as error:
			log(f"Radarr recovery sidecar move skipped: {error}")
		else:
			move_matching_sidecars(source_sidecar_root_arr, movie["path_arr"], root_level_video)

	if location_changed:
		qbt.stop(download_id)
		qbt.set_location(download_id, library_root_qbt)
		torrent_after_move = qbt.wait_for_location_settle(download_id, library_root_qbt)
		if torrent_after_move.get("save_path") != library_root_qbt:
			log(f"Radarr recovery location change did not settle for {name}")
			return False

	qbt.recheck(download_id)
	torrent_after = qbt.wait_for_recheck(download_id)
	if torrent_after.get("progress", 0) < 0.9999:
		log(f"Radarr recovery recheck incomplete for {name}")
		return False
	qbt.resume(download_id)
	if folder_moved:
		move_release_folder_leftovers(torrent, old_root, movie["path_arr"])
	qbt.set_category(download_id, RECOVERED_CATEGORY, library_root_qbt)
	log(
		"Radarr recovery re-pointed completed download: "
		f"{movie['title']} ({movie['year']}) -> {desired_rel}"
	)
	return True


def torrent_file_paths(torrent, files):
	save_path = torrent.get("save_path", "").rstrip("/")
	return {f"{save_path}/{item['name'].lstrip('/')}" for item in files if item.get("name")}


def remove_duplicate_torrent(qbt, torrent, kept_paths):
	"""
	Delete a redundant torrent, its files and the artwork written next to them.

	kept_paths are the qBittorrent-side files of the copy that stays. When both
	torrents share a file, only the torrent entry is removed.
	"""
	files = qbt.get_files(torrent["hash"])
	shared = torrent_file_paths(torrent, files) & set(kept_paths)
	delete_files = bool(files) and not shared
	qbt.delete_torrent(torrent["hash"], delete_files=delete_files)
	log(f"Removed duplicate download: {torrent.get('name', torrent['hash'])}")
	if not delete_files:
		return

	kept_names = {Path(path).name for path in kept_paths}
	for item in qbt_video_files(files):
		try:
			video = torrent_arr_path(torrent, item["name"])
		except ValueError as error:
			log(f"Duplicate sidecar cleanup skipped: {error}")
			continue
		deadline = time.time() + ROOT_LEVEL_RENAME_TIMEOUT_SECONDS
		while video.exists() and time.time() < deadline:
			time.sleep(1)
		if video.exists():
			log(f"Duplicate video is still on disk after removal: {video}")
			continue
		if not video.parent.is_dir():
			continue
		if not is_arr_root_path(video.parent):
			if not any(path_is_within(qbt_to_arr(path), video.parent) for path in kept_paths):
				remove_source_folder(video.parent, [])
			continue
		for child in sorted(video.parent.iterdir()):
			if (
				child.is_file()
				and is_sidecar_file(child.name)
				and sidecar_matches_video(child.name, video.name)
				and not any(sidecar_matches_video(child.name, name) for name in kept_names)
			):
				child.unlink()
				log(f"Removed sidecar of duplicate download: {child}")


def recover_missing_radarr_downloads(
	qbt,
	db_path=Path("/config/radarr.db"),
	movie_id=None,
	delete_superseded=False,
	on_recovered=None,
):
	"""
	Register completed downloads Radarr never imported.

	Only the newest usable download of a movie goes into its folder. Older ones
	are duplicates: they stay untouched unless delete_superseded is set.
	"""
	torrents = {
		torrent.get("hash", "").lower(): torrent for torrent in qbt.get_torrents()
	}
	candidates = {}
	for download_id, movie in missing_radarr_movies_by_download_id(db_path).items():
		if download_id in torrents and movie_id in (None, movie["id"]):
			candidates.setdefault(movie["id"], []).append((torrents[download_id], movie))

	recovered_movie_ids = []
	for current_movie_id, downloads in candidates.items():
		kept = None
		for torrent, movie in downloads:
			if kept is None:
				if recover_radarr_torrent(qbt, torrent, movie):
					kept = torrent
					recovered_movie_ids.append(current_movie_id)
					if on_recovered:
						on_recovered([current_movie_id])
				continue
			if torrent.get("progress", 0) < 0.9999 or not delete_superseded:
				log(f"Radarr recovery left another download of {movie['title']} alone: {torrent.get('name')}")
				continue
			kept_now = qbt.get_torrent(kept["hash"])
			remove_duplicate_torrent(
				qbt,
				torrent,
				torrent_file_paths(kept_now, qbt.get_files(kept["hash"])),
			)
	return recovered_movie_ids


def radarr_db_row(query, params, db_path=Path("/config/radarr.db")):
	try:
		connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
		try:
			return connection.execute(query, params).fetchone()
		finally:
			connection.close()
	except sqlite3.Error as error:
		log(f"Unable to read Radarr database: {error}")
		return None


def radarr_release_source(download_id, db_path=Path("/config/radarr.db"), timeout_seconds=None):
	"""Return how Radarr picked a release. Radarr may write history after the hook starts."""
	if timeout_seconds is None:
		timeout_seconds = RELEASE_SOURCE_TIMEOUT_SECONDS
	deadline = time.time() + timeout_seconds
	while True:
		row = radarr_db_row(
			"select Data from History where EventType = 1 and lower(DownloadId) = ? order by Date desc limit 1",
			(download_id,),
			db_path,
		)
		if row:
			data = {key.lower(): value for key, value in json.loads(row[0] or "{}").items()}
			return str(data.get("releasesource", "")).lower()
		if time.time() >= deadline:
			return ""
		time.sleep(2)


def radarr_upgrades_allowed(movie_id, db_path=Path("/config/radarr.db")):
	row = radarr_db_row(
		"""
		select q.UpgradeAllowed
		from Movies m
		join QualityProfiles q on q.Id = m.QualityProfileId
		where m.Id = ?
		""",
		(movie_id,),
		db_path,
	)
	# Without an answer, assume upgrades are wanted so nothing gets cancelled.
	return True if row is None else bool(row[0])


def guard_radarr_grab(qbt, movie_id, download_id, db_path=Path("/config/radarr.db")):
	"""
	Stop Radarr from downloading a movie it already has but never imported.

	Radarr only knows about imported files. If an import was missed, the next
	matching release looks like a first copy and lands beside the existing one.
	"""
	torrents = {
		torrent.get("hash", "").lower(): torrent for torrent in qbt.get_torrents()
	}
	existing = None
	for other_id, movie in missing_radarr_movies_by_download_id(db_path).items():
		torrent = torrents.get(other_id)
		if movie["id"] != movie_id or other_id == download_id or not torrent:
			continue
		if torrent.get("progress", 0) < 0.9999:
			continue
		files = qbt.get_files(other_id)
		if torrent_videos_on_disk(torrent, qbt_video_files(files)):
			existing = (torrent, files)
			break
	if existing is None:
		return False

	source = radarr_release_source(download_id, db_path)
	if source not in AUTOMATIC_RELEASE_SOURCES:
		log(f"Grab kept; release was not picked automatically (source: {source or 'unknown'})")
		return False

	torrent, files = existing
	log(f"Radarr grabbed a movie that is already downloaded: {torrent.get('name')}")
	if radarr_upgrades_allowed(movie_id, db_path):
		log("Grab kept; the quality profile allows upgrades")
	elif download_id in torrents:
		remove_duplicate_torrent(
			qbt, torrents[download_id], torrent_file_paths(torrent, files)
		)

	if time.time() - torrent.get("completion_on", 0) < IMPORT_GRACE_SECONDS:
		log("Recovery left to Radarr; the existing download finished moments ago")
		return True
	recover_missing_radarr_downloads(
		qbt, db_path, movie_id=movie_id, on_recovered=trigger_radarr_rescan
	)
	return True


def handle_radarr_background_event(event_type, qbt):
	try:
		movie_id = int(os.getenv("radarr_movie_id", ""))
	except ValueError:
		log(f"Ignoring {event_type} without a movie id")
		return
	if event_type == "Grab":
		download_id = os.getenv("radarr_download_id", "").strip().lower()
		if download_id:
			guard_radarr_grab(qbt, movie_id, download_id)
		return
	recover_missing_radarr_downloads(
		qbt, movie_id=movie_id, on_recovered=trigger_radarr_rescan
	)


def run_in_background():
	"""
	Re-run this hook detached. Radarr waits for its scripts, and it may only
	write the grab to its history once they have returned.
	"""
	subprocess.Popen(
		[sys.executable, str(Path(__file__).resolve())],
		env={**os.environ, "ARR_QBT_BACKGROUND": "1"},
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		start_new_session=True,
	)


def radarr_api_config(config_path=Path("/config/config.xml")):
	if not config_path.exists():
		return None
	try:
		root = ET.parse(config_path).getroot()
	except (ET.ParseError, OSError) as error:
		log(f"Radarr rescan skipped; unable to read config.xml: {error}")
		return None
	api_key = root.findtext("ApiKey")
	port = root.findtext("Port") or "7878"
	if not api_key:
		return None
	return {
		"url": f"http://127.0.0.1:{port}",
		"api_key": api_key,
	}


def trigger_radarr_rescan(movie_ids, config=None):
	if not movie_ids:
		return False
	config = config or radarr_api_config()
	if not config:
		log("Radarr rescan skipped; API config is unavailable")
		return False
	unique_movie_ids = sorted(set(movie_ids))
	requested = 0
	failed = False
	for movie_id in unique_movie_ids:
		payload = json.dumps({
			"name": "RescanMovie",
			"movieId": movie_id,
		}).encode()
		request = urllib.request.Request(
			config["url"] + "/api/v3/command",
			data=payload,
			headers={
				"Content-Type": "application/json",
				"X-Api-Key": config["api_key"],
			},
			method="POST",
		)
		try:
			with urllib.request.urlopen(request, timeout=30):
				pass
		except (OSError, urllib.error.HTTPError, urllib.error.URLError) as error:
			log(f"Radarr rescan request failed for movie {movie_id}: {error}")
			failed = True
			continue
		requested += 1
	log(f"Radarr rescan requested for {requested} recovered movie(s)")
	return requested > 0 and not failed


def handle_delete_event(app_name, qbt):
	reason = delete_reason(app_name)
	if reason.lower() != "upgrade":
		log(f"Ignoring delete event with reason: {reason or 'unknown'}")
		return

	path_arr = deleted_file_path(app_name)
	if not path_arr:
		log("Ignoring upgrade delete event without a file path")
		return

	try:
		path_qbt = arr_to_qbt(path_arr)
	except ValueError as error:
		log(f"Ignoring upgrade delete event: {error}")
		return

	matches = find_torrents_for_qbt_path(qbt, path_qbt)
	if not matches:
		log(f"No qBittorrent torrent matched upgraded file: {path_qbt}")
		return

	delete_files = Path(path_arr).exists() and not path_is_currently_tracked(app_name, path_arr)
	for torrent in matches:
		qbt.delete_torrent(torrent["hash"], delete_files=delete_files)
	log(
		f"Removed {len(matches)} upgraded qBittorrent torrent(s) for {path_qbt}; "
		f"delete_files={delete_files}"
	)


def collect_event(app_name):
	event_type = os.getenv(f"{app_name}_eventtype", "")
	if event_type == "Test":
		log("Received test event")
		raise SystemExit(0)
	if event_type in ("EpisodeFileDelete", "MovieFileDelete"):
		return {
			"delete_event": True,
		}
	if event_type not in ("Download", "ImportComplete"):
		log(f"Ignoring unsupported event type: {event_type}")
		raise SystemExit(0)

	download_client = os.getenv(f"{app_name}_download_client", "")
	if download_client.lower() != "qbittorrent":
		log(f"Ignoring download client: {download_client}")
		raise SystemExit(0)

	download_id = os.getenv(f"{app_name}_download_id", "").strip().lower()
	if not download_id:
		fail("Missing download id")

	if app_name == "sonarr":
		source_path = os.getenv("sonarr_episodefile_sourcepath", "")
		source_folder = os.getenv("sonarr_episodefile_sourcefolder", "")
		imported_path = os.getenv("sonarr_episodefile_path", "")
		series_path = os.getenv("sonarr_series_path", "")
		imported_paths = [
			path
			for path in os.getenv("sonarr_episodefile_paths", "").split("|")
			if path
		]
		try:
			imported_count = int(os.getenv("sonarr_episodefile_count", "0"))
		except ValueError:
			imported_count = 0
		if not source_path and not source_folder and not imported_path and imported_paths:
			return {
				"completion_event": True,
				"download_id": download_id,
				"expected_import_count": imported_count or len(imported_paths),
				"imported_paths_arr": imported_paths,
				"source_folder_arr": os.getenv("sonarr_sourcepath", ""),
				"target_root_arr": os.getenv("sonarr_destinationpath", ""),
				"library_item_root_arr": series_path,
			}
	else:
		source_path = os.getenv("radarr_moviefile_sourcepath", "")
		source_folder = os.getenv("radarr_moviefile_sourcefolder", "")
		imported_path = os.getenv("radarr_moviefile_path", "")
		series_path = ""

	if not source_path or not source_folder or not imported_path:
		fail("Missing source/import paths from Arr environment")

	root_level_file_source = is_arr_root_path(source_folder) and is_root_level_file_source(source_path, source_folder)
	if is_arr_root_path(source_folder) and not root_level_file_source:
		fail(
			f"Unsafe Arr event: source folder resolves to library root {source_folder}. "
			"Refusing to modify qBittorrent paths or move files."
		)
	if root_level_file_source:
		log(
			f"Allowing rename-only handling for root-level source file: "
			f"{source_path} -> {imported_path}"
		)

	if app_name == "sonarr":
		imported_path = normalize_sonarr_target_paths(source_folder, source_path, imported_path, series_path)
		library_item_root_arr = series_path
	else:
		library_item_root_arr = str(Path(imported_path).parent)

	return {
		"download_id": download_id,
		"source_path_arr": source_path,
		"source_folder_arr": source_folder,
		"imported_path_arr": imported_path,
		"source_path_qbt": arr_to_qbt(source_path),
		"source_folder_qbt": arr_to_qbt(source_folder),
		"imported_path_qbt": arr_to_qbt(imported_path),
		"target_root_arr": str(Path(imported_path).parent),
		"target_root_qbt": str(Path(arr_to_qbt(imported_path)).parent),
		"library_root_qbt": qbt_library_root_for_arr_path(imported_path),
		"library_item_root_arr": library_item_root_arr,
	}


def merge_sonarr_completion(state, event, qbt_files):
	source_folder = event.get("source_folder_arr") or state.get("source_folder_arr", "")
	target_root = event.get("target_root_arr") or state.get("target_root_arr", "")
	library_item_root = event.get("library_item_root_arr") or state.get("library_item_root_arr", "")
	if not source_folder or not target_root or not library_item_root:
		return state

	qbt_video_basenames = {
		Path(item["name"]).name
		for item in qbt_files
		if is_video_file(item["name"])
	}
	for imported_path in event.get("imported_paths_arr", []):
		if Path(imported_path).name not in qbt_video_basenames:
			continue
		source_path = str(Path(source_folder) / Path(imported_path).name)
		entry = build_mapping(source_path, imported_path)
		if entry not in state.setdefault("mappings", []):
			state["mappings"].append(entry)

	state["source_folder_arr"] = source_folder
	state["source_folder_qbt"] = arr_to_qbt(source_folder)
	state["target_root_arr"] = target_root
	state["target_root_qbt"] = arr_to_qbt(target_root)
	state["library_root_qbt"] = qbt_library_root_for_arr_path(target_root)
	state["library_item_root_arr"] = library_item_root
	return state


def merge_mapping(state, event):
	mappings = state.setdefault("mappings", [])
	entry = build_mapping(event["source_path_arr"], event["imported_path_arr"])
	if entry not in mappings:
		mappings.append(entry)

	state["source_folder_arr"] = event["source_folder_arr"]
	state["source_folder_qbt"] = event["source_folder_qbt"]
	state["target_root_arr"] = event["target_root_arr"]
	state["target_root_qbt"] = event["target_root_qbt"]
	state["library_root_qbt"] = event["library_root_qbt"]
	state["library_item_root_arr"] = event["library_item_root_arr"]
	return state


def finalize_transfer(app_name, qbt, download_id, state):
	source_folder_arr = state["source_folder_arr"]
	target_root_arr = state["target_root_arr"]
	target_root_qbt = state["target_root_qbt"]
	library_root_qbt = state["library_root_qbt"]
	library_item_root_arr = state.get("library_item_root_arr", target_root_arr)
	mappings = state["mappings"]

	torrent = qbt.get_torrent(download_id)
	files = qbt.get_files(download_id)
	file_names = [item["name"] for item in files]
	old_root = common_root(file_names)
	desired_root_rel = os.path.relpath(target_root_qbt, library_root_qbt).replace("\\", "/")

	# Detect whether setLocation will move files to a different volume
	location_changed = torrent.get("save_path") != library_root_qbt
	log(f"finalize: source_folder_arr={source_folder_arr}")
	log(f"finalize: target_root_arr={target_root_arr}")
	log(f"finalize: library_root_qbt={library_root_qbt}")
	log(f"finalize: save_path={torrent.get('save_path')} location_changed={location_changed}")
	log(f"finalize: old_root={old_root} desired_root_rel={desired_root_rel}")

	# Track whether qBittorrent's paths were fully re-pointed to the library
	# location. When a rename is rejected (typically because Arr already placed
	# the imported file at the destination on the same drive), qBittorrent keeps
	# its original paths, so we must NOT delete the source folder afterwards or
	# we would break seeding and leave Arr pointing at a relocated file.
	repoint_complete = True

	staged_copies = []
	if not location_changed and not is_arr_root_path(source_folder_arr):
		staged_copies = stage_imported_copies(mappings, download_id)
		if staged_copies is None:
			staged_copies = []
			repoint_complete = False

	try:
		if repoint_complete:
			repoint_complete = pre_rename_files_with_imported_names(
				qbt,
				download_id,
				file_names,
				mappings,
				old_root,
				desired_root_rel,
				torrent.get("save_path", ""),
				library_root_qbt,
			)

		if repoint_complete and old_root and desired_root_rel and old_root != desired_root_rel:
			if qbt.rename_folder(download_id, old_root, desired_root_rel):
				file_names = [
					replace_relative_root(name, old_root, desired_root_rel)
					for name in file_names
				]
			else:
				repoint_complete = False

		if repoint_complete:
			for mapping in mappings:
				desired_rel = os.path.relpath(mapping["imported_path_qbt"], library_root_qbt).replace("\\", "/")
				try:
					current_rel = match_current_relative(file_names, desired_rel)
				except ValueError as error:
					current_rel = root_level_source_relative(
						mapping,
						file_names,
						torrent.get("save_path", ""),
					) if is_arr_root_path(source_folder_arr) else None
					if current_rel is None:
						log(f"Skipping file re-point: {error}")
						repoint_complete = False
						continue
					log(
						"Matched root-level torrent file from event source path: "
						f"{current_rel} -> {desired_rel}"
					)
				if current_rel != desired_rel:
					if is_arr_root_path(source_folder_arr) and "/" not in current_rel:
						renamed = repoint_root_level_file(
							qbt,
							download_id,
							current_rel,
							desired_rel,
							mapping,
						)
					else:
						renamed = qbt.rename_file(download_id, current_rel, desired_rel)
					if renamed:
						if "/" not in current_rel and is_arr_root_path(source_folder_arr):
							move_matching_sidecars(
								source_folder_arr,
								target_root_arr,
								current_rel,
							)
						file_names[file_names.index(current_rel)] = desired_rel
					else:
						repoint_complete = False
			if repoint_complete:
				repoint_complete = wait_for_torrent_paths(qbt, download_id, file_names)
		else:
			log("Skipping remaining folder/file re-point because a prior re-point step failed")
	except BaseException:
		settle_staged_copies(staged_copies)
		raise

	if repoint_complete and location_changed:
		qbt.stop(download_id)
		qbt.set_location(download_id, library_root_qbt)
		torrent = qbt.wait_for_location_settle(download_id, library_root_qbt)
		log(
			f"qBittorrent location settle: save_path={torrent.get('save_path')} "
			f"state={torrent.get('state')}"
		)
	elif location_changed:
		log("Skipping qBittorrent location change because file re-point is incomplete")

	if not repoint_complete:
		log(
			f"qBittorrent kept its original file paths (destination already populated by {app_name}); "
			f"leaving the source folder in place to avoid breaking seeding or {app_name} tracking: {source_folder_arr}"
		)
		settle_staged_copies(staged_copies)
		qbt.recheck(download_id)
		torrent = qbt.wait_for_recheck(download_id)
		if torrent.get("progress", 0) >= 0.9999:
			qbt.resume(download_id)
			log(f"Recheck passed for {download_id}; resumed seeding from existing paths")
		else:
			log(
				f"Recheck incomplete for {download_id} after partial re-point; "
				"qBittorrent may report missing files until paths are reconciled on a later event"
			)
		# Preserve state so a subsequent Arr event can retry the re-point.
		return

	# Move remaining non-torrent debris from original source folder. If a video
	# conflict remains in the source, keep the source folder and state so a later
	# event or manual check can reconcile it without data loss.
	can_move_source_folder = not is_arr_root_path(source_folder_arr)
	cleanup_safe = True
	if can_move_source_folder:
		cleanup_safe = move_remaining_source_items(source_folder_arr, target_root_arr)
	else:
		log(f"Skipping unsafe move_remaining from Arr root: {source_folder_arr}")

	# For cross-volume moves, also clean the renamed source folder on the
	# source volume (e.g. /tv6/The Chosen/Season 4 after rename+setLocation).
	# Skip entirely when source is a library root (root-level file source):
	# computing renamed_source_arr from the root would point to a real show
	# folder that has nothing to do with this torrent.
	renamed_source_arr = None
	if location_changed and can_move_source_folder:
		source_root_arr, _ = longest_prefix_match(source_folder_arr, ARR_TO_QBT_PATHS)
		if source_root_arr and desired_root_rel:
			candidate = str(Path(source_root_arr) / desired_root_rel)
			if candidate != source_folder_arr:
				renamed_source_arr = candidate
				if not is_arr_root_path(renamed_source_arr):
					cleanup_safe = (
						move_remaining_source_items(renamed_source_arr, target_root_arr)
						and cleanup_safe
					)
				else:
					log(f"Skipping unsafe move_remaining from Arr root: {renamed_source_arr}")

	qbt.recheck(download_id)
	torrent = qbt.wait_for_recheck(download_id)
	if torrent.get("progress", 0) < 0.9999:
		for _, backup in staged_copies:
			log(f"Keeping staged imported copy for review: {backup}")
		fail(f"Recheck did not complete successfully for {download_id}; leaving source folder in place")
	qbt.resume(download_id)

	if not imported_videos_are_present(mappings):
		settle_staged_copies(staged_copies)
		fail(f"Imported files are not safely present for {download_id}; leaving source folder in place")
	settle_staged_copies(staged_copies)

	# Remove source folder(s)
	remove_root_level_source_links(source_folder_arr, mappings)
	if can_move_source_folder:
		cleanup_safe = remove_source_folder(source_folder_arr, mappings) and cleanup_safe
	else:
		log(f"Skipping unsafe source folder removal for Arr root: {source_folder_arr}")
	if renamed_source_arr:
		if not is_arr_root_path(renamed_source_arr):
			cleanup_safe = (
				remove_source_folder(
					renamed_source_arr,
					mappings,
					allow_imported_copies=True,
					target_folder=target_root_arr,
				)
				and cleanup_safe
			)
		else:
			log(f"Skipping unsafe source folder removal for Arr root: {renamed_source_arr}")
		source_root_arr, _ = longest_prefix_match(source_folder_arr, ARR_TO_QBT_PATHS)
		if source_root_arr:
			remove_empty_parents(renamed_source_arr, source_root_arr)

	if not cleanup_safe:
		if cleanup_finished(source_folder_arr, renamed_source_arr):
			log(
				f"Cleanup warnings were resolved for {download_id}; source folders are gone"
			)
		else:
			log(
				f"Cleanup left source files in place for {download_id}; preserving state for a later retry"
			)
			return

	clear_state(app_name, download_id)
	trigger_jellyfin_scan(library_item_root_arr)
	log(f"Finalized torrent sync for {download_id}")


def main():
	if os.getenv("ARR_QBT_RECOVER_MISSING_RADARR", "").lower() in ("1", "true", "yes"):
		qbt = QBittorrentClient()
		qbt.login()
		recover_missing_radarr_downloads(
			qbt,
			delete_superseded=os.getenv("ARR_QBT_DELETE_SUPERSEDED", "").lower() in ("1", "true", "yes"),
			on_recovered=trigger_radarr_rescan,
		)
		return

	app_name = detect_app()
	if not app_name:
		fail("Could not detect Sonarr or Radarr environment")

	event_type = os.getenv(f"{app_name}_eventtype", "")
	if app_name == "radarr" and event_type in ("Grab", "ManualInteractionRequired"):
		if os.getenv("radarr_download_client_type", "qbittorrent").lower() != "qbittorrent":
			return
		if not os.getenv("ARR_QBT_BACKGROUND"):
			run_in_background()
			return
		qbt = QBittorrentClient()
		qbt.login()
		handle_radarr_background_event(event_type, qbt)
		return

	event = collect_event(app_name)

	qbt = QBittorrentClient()
	qbt.login()
	if event.get("delete_event"):
		handle_delete_event(app_name, qbt)
		return

	download_id = event["download_id"]

	state = load_state(app_name, download_id)
	qbt_files = qbt.get_files(download_id)
	if event.get("completion_event"):
		state = merge_sonarr_completion(state, event, qbt_files)
	else:
		state = merge_mapping(state, event)
	if augment_state_from_target_files(state, qbt_files):
		log(f"Recovered additional imported files for {download_id} from target folder")
	save_state(app_name, download_id, state)
	video_count = expected_import_count(app_name, qbt_files, event)
	if len(state["mappings"]) < video_count:
		log(
			f"Waiting for import completion for {download_id}; "
			f"have {len(state['mappings'])}/{video_count} imported video files"
		)
		return

	finalize_transfer(app_name, qbt, download_id, state)


if __name__ == "__main__":
	main()
