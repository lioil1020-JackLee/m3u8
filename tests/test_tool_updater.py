import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import zipfile

import tool_updater


class ToolUpdaterTests(unittest.TestCase):
    def test_parse_sha256_accepts_common_sidecar_format(self):
        digest = "a" * 64
        self.assertEqual(
            tool_updater._parse_sha256(f"{digest} *ffmpeg-release-essentials.zip"),
            digest,
        )

    def test_release_selects_windows_x64_asset(self):
        release = {
            "tag_name": "v0.6.0-beta",
            "assets": [
                {
                    "name": "N_m3u8DL-RE_v0.6.0-beta_win-arm64_20260629.zip",
                    "browser_download_url": "https://example.invalid/arm.zip",
                },
                {
                    "name": "N_m3u8DL-RE_v0.6.0-beta_win-x64_20260629.zip",
                    "browser_download_url": "https://example.invalid/x64.zip",
                    "digest": "sha256:" + "b" * 64,
                    "updated_at": "2026-06-29T00:00:00Z",
                },
            ],
        }
        with mock.patch.object(tool_updater, "_read_json", return_value=release):
            url, version, name, digest = tool_updater._n_m3u8dl_release()
        self.assertEqual(url, "https://example.invalid/x64.zip")
        self.assertEqual(version, "v0.6.0-beta")
        self.assertIn("win-x64", name)
        self.assertEqual(digest, "b" * 64)

    def test_safe_zip_member_rejects_missing_executable(self):
        with tempfile.TemporaryDirectory() as root:
            archive_path = Path(root) / "tools.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../not-ffmpeg.exe", b"bad")
            with zipfile.ZipFile(archive_path) as archive:
                with self.assertRaises(FileNotFoundError):
                    tool_updater._safe_zip_member(archive, "ffmpeg.exe")

    def test_atomic_install_replaces_group_and_keeps_backup(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            first = root_path / "first.exe"
            second = root_path / "second.exe"
            first.write_bytes(b"old-first")
            second.write_bytes(b"old-second")
            new_first = root_path / "new-first"
            new_second = root_path / "new-second"
            new_first.write_bytes(b"new-first")
            new_second.write_bytes(b"new-second")

            backup = tool_updater._atomic_install(
                {first: new_first, second: new_second},
                {first: lambda path: str(path.stat().st_size), second: lambda path: str(path.stat().st_size)},
            )

            self.assertEqual(first.read_bytes(), b"new-first")
            self.assertEqual(second.read_bytes(), b"new-second")
            self.assertIsNotNone(backup)
            self.assertEqual((backup / "first.exe").read_bytes(), b"old-first")

    def test_atomic_install_rolls_back_when_validation_fails(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            target = root_path / "tool.exe"
            source = root_path / "new-tool.exe"
            target.write_bytes(b"old")
            source.write_bytes(b"new")
            calls = {"count": 0}

            def validator(_path):
                calls["count"] += 1
                return "ok" if calls["count"] == 1 else ""

            with self.assertRaises(RuntimeError):
                tool_updater._atomic_install({target: source}, {target: validator})
            self.assertEqual(target.read_bytes(), b"old")

    def test_n_m3u8dl_update_verifies_digest_and_installs(self):
        payload = b"n-m3u8dl-binary"
        with tempfile.TemporaryDirectory() as root:
            tool_dir = Path(root)
            archive_digest = {"value": ""}

            def fake_download(_url, destination, **_kwargs):
                with zipfile.ZipFile(destination, "w") as archive:
                    archive.writestr("N_m3u8DL-RE.exe", payload)
                archive_digest["value"] = hashlib.sha256(destination.read_bytes()).hexdigest()
                return archive_digest["value"]

            def fake_release():
                archive_path = tool_dir / "digest-source.zip"
                with zipfile.ZipFile(archive_path, "w") as archive:
                    archive.writestr("N_m3u8DL-RE.exe", payload)
                expected = hashlib.sha256(archive_path.read_bytes()).hexdigest()
                archive_path.unlink()
                return ("https://example.invalid/n.zip", "v1.2.3", "n.zip", expected)

            with mock.patch.object(
                tool_updater,
                "_n_m3u8dl_release",
                side_effect=fake_release,
            ), mock.patch.object(tool_updater, "_download", side_effect=fake_download), \
                 mock.patch.object(tool_updater, "get_n_m3u8dl_version", return_value="0.0.1"):
                result = tool_updater._update_n_m3u8dl(
                    tool_dir,
                    force=False,
                    progress=lambda _message: None,
                )

            self.assertEqual(result.status, "updated")
            self.assertEqual((tool_dir / "N_m3u8DL-RE.exe").read_bytes(), payload)

    def test_ffmpeg_pair_rejects_mismatched_probe(self):
        with mock.patch.object(tool_updater, "get_ffmpeg_version", return_value="9.1"), mock.patch.object(tool_updater, "get_ffprobe_version", return_value="8.0.1"):
            self.assertFalse(tool_updater._ffmpeg_pair_current(Path("ffmpeg.exe"), Path("ffprobe.exe"), "9.1"))
        with mock.patch.object(tool_updater, "get_ffmpeg_version", return_value="9.1"), mock.patch.object(tool_updater, "get_ffprobe_version", return_value="9.1"):
            self.assertTrue(tool_updater._ffmpeg_pair_current(Path("ffmpeg.exe"), Path("ffprobe.exe"), "9.1"))

    def test_digest_mismatch_is_rejected(self):
        with self.assertRaises(RuntimeError):
            tool_updater._verify_download("a" * 64, "b" * 64, "tool")

    def test_resolve_tool_path_prefers_persistent_tool_dir(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ffmpeg.exe"
            path.write_bytes(b"x")
            with mock.patch.object(tool_updater, "get_tool_dir", return_value=Path(root)):
                self.assertEqual(tool_updater.resolve_tool_path("ffmpeg.exe"), str(path))


if __name__ == "__main__":
    unittest.main()
