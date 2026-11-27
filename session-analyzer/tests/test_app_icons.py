"""所有 App / 缓存都是临时夹具，osascript 和 mdfind 全部打桩。"""
import base64
import dataclasses
import plistlib
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agent_registry
import app_icons


def png_fixture():
    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))
    header = struct.pack("!2I5B", 64, 64, 8, 6, 0, 0, 0)
    pixels = zlib.compress((b"\0" + b"\0\0\0\0" * 64) * 64)
    return app_icons.PNG_SIGNATURE + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


class AppIconsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.app = self.root / "Grok Bot's 测试.app"
        (self.app / "Contents").mkdir(parents=True)
        self.set_version("1")
        self.spec = dataclasses.replace(agent_registry.BY_KEY["grok"], icon_app=str(self.app))
        self.cache = self.root / "cache" / "icons"
        self.png = png_fixture()
        for patcher in (mock.patch.object(app_icons.sys, "platform", "darwin"),
                        mock.patch.object(app_icons, "CACHE_DIR", self.cache)):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(app_icons.subprocess, "run", side_effect=self.export)
        self.run = patcher.start()
        self.addCleanup(patcher.stop)

    def set_version(self, version):
        with (self.app / "Contents" / "Info.plist").open("wb") as f:
            plistlib.dump({"CFBundleVersion": version}, f)

    def export(self, args, **kwargs):
        self.assertEqual(args[:4], ["osascript", "-l", "JavaScript", "-e"])
        self.assertEqual(args[-2], str(self.app))
        self.assertNotIn(str(self.app), args[4])
        self.assertEqual(kwargs["timeout"], 20)
        self.assertTrue(kwargs["check"])
        Path(args[-1]).write_bytes(self.png)
        return subprocess.CompletedProcess(args, 0, "", "")

    def test_extract_and_cache_hit_with_private_permissions(self):
        uri = app_icons.icon_data_uri(self.spec)
        self.assertEqual(base64.b64decode(uri.split(",")[1]), self.png)
        self.assertEqual(app_icons.icon_data_uri(self.spec), uri)
        self.run.assert_called_once()
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.cache / "grok.png").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.cache / "grok.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), ["grok.json", "grok.png"])

    def test_version_change_reextracts(self):
        app_icons.icon_data_uri(self.spec)
        self.set_version("2")
        self.assertIsNotNone(app_icons.icon_data_uri(self.spec))
        self.assertIsNotNone(app_icons.icon_data_uri(self.spec))
        self.assertEqual(self.run.call_count, 2)

    def test_missing_app_returns_none(self):
        spec = dataclasses.replace(self.spec, icon_app=str(self.root / "Missing.app"))
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        self.assertIsNone(app_icons.icon_data_uri(spec))
        self.assertEqual(self.run.call_args.args[0], ["mdfind", "kMDItemCFBundleIdentifier == 'com.anysphere.sand'"])
        self.assertEqual(self.run.call_args.kwargs["timeout"], 20)
        self.assertFalse(self.cache.exists())

    def test_spotlight_first_result_is_used(self):
        spec = dataclasses.replace(self.spec, icon_app=str(self.root / "Missing.app"))
        def run(args, **kwargs):
            if args[0] == "mdfind":
                return subprocess.CompletedProcess(args, 0, str(self.app) + "\n/other/app\n", "")
            return self.export(args, **kwargs)
        self.run.side_effect = run
        self.assertIsNotNone(app_icons.icon_data_uri(spec))
        self.assertEqual(self.run.call_count, 2)

    def test_subprocess_failures_and_timeouts_return_none(self):
        for exception in (subprocess.CalledProcessError(1, "osascript", stderr="SECRET"),
                          subprocess.TimeoutExpired("osascript", 20), FileNotFoundError("SECRET")):
            with self.subTest(exception=exception):
                self.run.side_effect = exception
                self.assertIsNone(app_icons.icon_data_uri(self.spec))
                self.assertEqual(list(self.cache.iterdir()), [])
                missing = dataclasses.replace(self.spec, icon_app="/missing-fixture.app")
                self.assertIsNone(app_icons.icon_data_uri(missing))

    def test_failed_version_refresh_is_retried(self):
        app_icons.icon_data_uri(self.spec)
        self.set_version("2")
        self.run.side_effect = subprocess.TimeoutExpired("osascript", 20)
        self.assertIsNone(app_icons.icon_data_uri(self.spec))
        self.run.side_effect = self.export
        self.assertIsNotNone(app_icons.icon_data_uri(self.spec))
        self.assertEqual(self.run.call_count, 3)

    def test_bad_plist_or_invalid_png_returns_none(self):
        self.png = b"not a png"
        self.assertIsNone(app_icons.icon_data_uri(self.spec))
        self.assertEqual(list(self.cache.iterdir()), [])
        (self.app / "Contents" / "Info.plist").write_bytes(b"invalid plist")
        self.run.reset_mock()
        self.assertIsNone(app_icons.icon_data_uri(self.spec))
        self.run.assert_not_called()

    def test_corrupt_cache_reextracts(self):
        app_icons.icon_data_uri(self.spec)
        (self.cache / "grok.png").write_bytes(b"bad")
        self.assertIsNotNone(app_icons.icon_data_uri(self.spec))
        self.assertEqual(self.run.call_count, 2)

    def test_non_macos_always_returns_none(self):
        for platform in ("linux", "win32"):
            with mock.patch.object(app_icons.sys, "platform", platform):
                self.assertIsNone(app_icons.icon_data_uri(self.spec))
                self.assertEqual(app_icons.icons_for([{"key": "grok"}, {"key": "claude"}]), {"grok": None, "claude": None})
        self.run.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_one_agent_failure_does_not_affect_others(self):
        with mock.patch.object(app_icons, "icon_data_uri", side_effect=[RuntimeError("SECRET"), "data:image/png;base64,fixture"]):
            self.assertEqual(app_icons.icons_for([{"key": "grok"}, {"key": "claude"}, {"key": "unknown"}]),
                             {"grok": None, "claude": "data:image/png;base64,fixture", "unknown": None})

    def test_script_draws_into_new_bitmap_instead_of_resizing_tiff(self):
        script = app_icons.ICON_SCRIPT
        for required in ("function run(argv)", "iconForFile(argv[0])", "NSBitmapImageRep.alloc",
                         "null, 64, 64", "graphicsContextWithBitmapImageRep(rep)",
                         "drawInRectFromRectOperationFraction", "NSBitmapImageFileTypePNG"):
            self.assertIn(required, script)
        for forbidden in ("setSize", "TIFF", "sips"):
            self.assertNotIn(forbidden, script)


if __name__ == "__main__":
    unittest.main()
