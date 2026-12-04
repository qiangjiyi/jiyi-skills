#!/usr/bin/env python3
"""从本机 App 取访达图标，缓存 64×64 PNG；失败时交给前端显示名称。"""
from __future__ import annotations

import base64
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import agent_registry

CACHE_DIR = Path.home() / ".cache" / "session-analyzer" / "icons"
CACHE_LOCK = threading.Lock()
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# 重新绘制到位图才能真正缩小像素尺寸；路径只通过 argv 传入。
ICON_SCRIPT = """
ObjC.import('AppKit');
function run(argv) {
    var src = $.NSWorkspace.sharedWorkspace.iconForFile(argv[0]);
    var rep = $.NSBitmapImageRep.alloc
        .initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
            null, 64, 64, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
    $.NSGraphicsContext.saveGraphicsState;
    $.NSGraphicsContext.setCurrentContext(
        $.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep));
    src.drawInRectFromRectOperationFraction(
        $.NSMakeRect(0, 0, 64, 64), $.NSZeroRect, $.NSCompositingOperationSourceOver, 1.0);
    $.NSGraphicsContext.restoreGraphicsState;
    var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
    if (!png.writeToFileAtomically(argv[1], true)) {
        throw new Error('Icon export failed');
    }
}
"""


def _find_app(spec):
    if spec.icon_app:
        app = Path(spec.icon_app).expanduser()
        if app.is_dir():
            return app
    if not spec.icon_bundle_id:
        return None
    bundle_id = spec.icon_bundle_id.replace("\\", "\\\\").replace("'", "\\'")
    found = subprocess.run(
        ["mdfind", f"kMDItemCFBundleIdentifier == '{bundle_id}'"],
        capture_output=True, text=True, check=True, timeout=20,
    ).stdout.splitlines()
    if found:
        app = Path(found[0])
        if app.is_dir():
            return app
    return None


def _data_uri(path):
    png = path.read_bytes()
    if not png.startswith(PNG_SIGNATURE):
        raise ValueError("图标不是 PNG")
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _cached_icon(spec, app, version):
    CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    CACHE_DIR.chmod(0o700)
    png_path = CACHE_DIR / f"{spec.key}.png"
    meta_path = CACHE_DIR / f"{spec.key}.json"
    expected = {"version": version, "app": str(app)}
    try:
        if json.loads(meta_path.read_text(encoding="utf-8")) == expected:
            png_path.chmod(0o600)
            meta_path.chmod(0o600)
            return _data_uri(png_path)
    except (OSError, ValueError):
        pass

    # 使用临时文件，提取失败不会把上一版缓存当成新版本。
    fd, name = tempfile.mkstemp(prefix=".icon-", suffix=".png", dir=CACHE_DIR)
    os.close(fd)
    temporary = Path(name)
    meta_temporary = None
    try:
        subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", ICON_SCRIPT, str(app), str(temporary)],
            capture_output=True, text=True, check=True, timeout=20,
        )
        temporary.chmod(0o600)
        uri = _data_uri(temporary)
        fd, name = tempfile.mkstemp(prefix=".icon-", suffix=".json", dir=CACHE_DIR)
        meta_temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(expected, f)
        os.replace(temporary, png_path)
        os.replace(meta_temporary, meta_path)
        return uri
    finally:
        temporary.unlink(missing_ok=True)
        if meta_temporary is not None:
            meta_temporary.unlink(missing_ok=True)


def icon_data_uri(spec) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        app = _find_app(spec)
        if app is None:
            return None
        with (app / "Contents" / "Info.plist").open("rb") as f:
            version = plistlib.load(f)["CFBundleVersion"]
        with CACHE_LOCK:
            return _cached_icon(spec, app, str(version))
    except Exception:
        # 图标不可用不阻止报告，且不把子进程输出泄漏到页面。
        return None


def icons_for(agents) -> dict:
    icons = {}
    for agent in agents:
        key = agent["key"]
        icons[key] = None
        if sys.platform != "darwin":
            continue
        spec = agent_registry.BY_KEY.get(key)
        if spec is not None:
            try:
                icons[key] = icon_data_uri(spec)
            except Exception:
                pass
    return icons
