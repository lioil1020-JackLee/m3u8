"""Safe updater for downloader runtime tools on Windows."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable


N_M3U8DL_RELEASE_URL = (
    "https://api.github.com/repos/nilaoda/N_m3u8DL-RE/releases/latest"
)
FFMPEG_ARCHIVE_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
FFMPEG_VERSION_URL = FFMPEG_ARCHIVE_URL + ".ver"
FFMPEG_SHA256_URL = FFMPEG_ARCHIVE_URL + ".sha256"
STATE_FILE = ".tool-versions.json"
USER_AGENT = "m3u8-downloader-tool-updater/1.1.2"


def hidden_subprocess_kwargs() -> dict:
    """Return subprocess options that prevent console windows on Windows."""
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "startupinfo": startupinfo,
        "creationflags": subprocess.CREATE_NO_WINDOW,
    }


@dataclass(frozen=True)
class ToolUpdateResult:
    name: str
    status: str
    current_version: str = ""
    latest_version: str = ""
    message: str = ""


def _request(url: str, *, accept: str | None = None):
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def _read_text(url: str, timeout: int = 30) -> str:
    with urllib.request.urlopen(_request(url), timeout=timeout) as response:
        return response.read().decode("utf-8-sig").strip()


def _read_json(url: str, timeout: int = 30) -> dict:
    with urllib.request.urlopen(
        _request(url, accept="application/vnd.github+json"),
        timeout=timeout,
    ) as response:
        return json.load(response)


def _download(
    url: str,
    destination: Path,
    *,
    timeout: int = 300,
    progress: Callable[[str], None] | None = None,
) -> str:
    progress = progress or (lambda _message: None)
    digest = hashlib.sha256()
    with urllib.request.urlopen(_request(url), timeout=timeout) as response:
        total = int(response.headers.get("Content-Length") or 0)
        downloaded = 0
        last_percent = -1
        with destination.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
                downloaded += len(chunk)
                if total:
                    percent = int(downloaded * 100 / total)
                    if percent >= last_percent + 10:
                        last_percent = percent
                        progress(f"下載進度 {percent}%")
    if destination.stat().st_size == 0:
        raise RuntimeError("下載檔案為空")
    return digest.hexdigest()


def _parse_sha256(text: str) -> str:
    for token in text.replace("*", " ").split():
        candidate = token.strip().lower()
        if len(candidate) == 64 and all(char in "0123456789abcdef" for char in candidate):
            return candidate
    raise ValueError("找不到有效的 SHA-256")


def _asset_digest(asset: dict) -> str | None:
    digest = str(asset.get("digest") or "")
    if digest.lower().startswith("sha256:"):
        return digest.split(":", 1)[1].strip().lower()
    return None


def _n_m3u8dl_release() -> tuple[str, str, str, str | None]:
    release = _read_json(N_M3U8DL_RELEASE_URL)
    version = str(release.get("tag_name") or release.get("name") or "latest")
    pattern = re.compile(r"^N_m3u8DL-RE_.*_win-x64_[^/]+\.zip$", re.IGNORECASE)
    matches = [
        asset for asset in release.get("assets", [])
        if pattern.match(str(asset.get("name") or ""))
    ]
    if not matches:
        raise RuntimeError("N_m3u8DL-RE 最新版本缺少 Windows x64 ZIP")
    asset = max(matches, key=lambda item: str(item.get("updated_at") or ""))
    return (
        str(asset["browser_download_url"]),
        version,
        str(asset["name"]),
        _asset_digest(asset),
    )


def _safe_zip_member(archive: zipfile.ZipFile, filename: str) -> str:
    matches = []
    for member in archive.namelist():
        path = PurePosixPath(member.replace("\\", "/"))
        if path.name.lower() == filename.lower() and not path.is_absolute() and ".." not in path.parts:
            matches.append(member)
    if not matches:
        raise FileNotFoundError(f"壓縮檔中找不到 {filename}")
    return min(matches, key=lambda item: (len(PurePosixPath(item).parts), len(item)))


def _extract_files(
    archive_path: Path,
    filenames: Iterable[str],
    destination: Path,
) -> dict[str, Path]:
    extracted = {}
    with zipfile.ZipFile(archive_path) as archive:
        for filename in filenames:
            member = _safe_zip_member(archive, filename)
            output = destination / filename
            with archive.open(member) as source, output.open("wb") as target:
                shutil.copyfileobj(source, target)
            if output.stat().st_size == 0:
                raise RuntimeError(f"{filename} 解壓後為空")
            extracted[filename] = output
    return extracted


def _run_version(path: Path, args: list[str]) -> str:
    if not path.is_file():
        return ""
    try:
        process = subprocess.run(
            [str(path), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if process.returncode != 0 or not process.stdout.strip():
        return ""
    return process.stdout.strip().splitlines()[0].strip()


def get_n_m3u8dl_version(path: Path) -> str:
    output = _run_version(path, ["--version"])
    match = re.search(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", output)
    return match.group(1) if match else output


def get_ffmpeg_version(path: Path) -> str:
    output = _run_version(path, ["-version"])
    match = re.search(r"ffmpeg version\s+([^\s]+)", output, re.IGNORECASE)
    return match.group(1) if match else output


def get_ffprobe_version(path: Path) -> str:
    output = _run_version(path, ["-version"])
    match = re.search(r"ffprobe version\s+([^\s]+)", output, re.IGNORECASE)
    return match.group(1) if match else ""


def _ffmpeg_pair_current(ffmpeg: Path, ffprobe: Path, latest: str) -> bool:
    versions = (get_ffmpeg_version(ffmpeg), get_ffprobe_version(ffprobe))
    return all(
        version and re.match(r"\d+(?:\.\d+)+", version)
        and _normalized_version(version) == _normalized_version(latest)
        for version in versions
    )


def _normalized_version(value: str) -> str:
    match = re.search(r"\d+(?:\.\d+){1,3}", value)
    return match.group(0) if match else value.strip().lower().lstrip("v")


def _is_writable_directory(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        return os.access(path, os.W_OK)
    except OSError:
        return False


def get_tool_dir() -> Path:
    configured = os.environ.get("M3U8_TOOL_DIR", "").strip()
    if configured:
        target = Path(configured).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    base_dir = (
        Path(sys.executable).resolve().parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent
    )
    preferred = base_dir / "exe"
    if _is_writable_directory(preferred):
        return preferred

    local_app_data = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    fallback = Path(local_app_data) / "m3u8-downloader" / "tools"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def resolve_tool_path(filename: str) -> str:
    candidates = [get_tool_dir() / filename]
    source_dir = Path(__file__).resolve().parent
    candidates.append(source_dir / "exe" / filename)
    bundled_dir = getattr(sys, "_MEIPASS", None)
    if bundled_dir:
        candidates.append(Path(bundled_dir) / "exe" / filename)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which(filename) or str(candidates[0])


def _state_path(tool_dir: Path) -> Path:
    return tool_dir / STATE_FILE


def load_state(tool_dir: Path) -> dict:
    try:
        value = json.loads(_state_path(tool_dir).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def save_state(tool_dir: Path, state: dict) -> None:
    state_file = _state_path(tool_dir)
    temporary = state_file.with_name(state_file.name + ".new")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(temporary, state_file)


def _verify_download(actual: str, expected: str | None, name: str) -> None:
    if not expected:
        raise RuntimeError(f"{name} 最新版本未提供 SHA-256，已拒絕安裝")
    if actual.lower() != expected.lower():
        raise RuntimeError(f"{name} SHA-256 驗證失敗")


def _atomic_install(
    files: dict[Path, Path],
    validators: dict[Path, Callable[[Path], str]],
) -> Path | None:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = next(iter(files)).parent / "tool-backups" / timestamp
    staged: dict[Path, Path] = {}
    backups: dict[Path, Path] = {}
    replaced: list[Path] = []
    try:
        for target, source in files.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            staged_path = target.with_name(target.name + ".new")
            staged_path.unlink(missing_ok=True)
            staged[target] = staged_path
            shutil.copy2(source, staged_path)
            if not validators[target](staged_path):
                raise RuntimeError(f"{target.name} 執行驗證失敗")

        for target, staged_path in staged.items():
            if target.exists():
                backup_dir.mkdir(parents=True, exist_ok=True)
                backup = backup_dir / target.name
                shutil.copy2(target, backup)
                backups[target] = backup
            os.replace(staged_path, target)
            replaced.append(target)

        for target in replaced:
            if not validators[target](target):
                raise RuntimeError(f"{target.name} 安裝後驗證失敗")
        return backup_dir if backups else None
    except Exception:
        for target in reversed(replaced):
            target.unlink(missing_ok=True)
            backup = backups.get(target)
            if backup and backup.exists():
                shutil.copy2(backup, target)
        raise
    finally:
        for path in staged.values():
            path.unlink(missing_ok=True)


def check_tool_updates() -> list[ToolUpdateResult]:
    tool_dir = get_tool_dir()
    results = []
    try:
        _url, latest, _asset_name, _digest = _n_m3u8dl_release()
        current = get_n_m3u8dl_version(Path(resolve_tool_path("N_m3u8DL-RE.exe")))
        status = "current" if current and _normalized_version(current) == _normalized_version(latest) else "available"
        results.append(ToolUpdateResult("N_m3u8DL-RE", status, current, latest))
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as error:
        results.append(ToolUpdateResult("N_m3u8DL-RE", "failed", message=str(error)))

    try:
        latest = _read_text(FFMPEG_VERSION_URL).splitlines()[0].strip()
        ffmpeg = Path(resolve_tool_path("ffmpeg.exe"))
        ffprobe = Path(resolve_tool_path("ffprobe.exe"))
        current = get_ffmpeg_version(ffmpeg)
        status = "current" if _ffmpeg_pair_current(ffmpeg, ffprobe, latest) else "available"
        results.append(ToolUpdateResult("FFmpeg/ffprobe", status, current, latest))
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as error:
        results.append(ToolUpdateResult("FFmpeg/ffprobe", "failed", message=str(error)))

    return results


def _update_n_m3u8dl(
    tool_dir: Path,
    *,
    force: bool,
    progress: Callable[[str], None],
) -> ToolUpdateResult:
    url, latest, asset_name, expected_digest = _n_m3u8dl_release()
    target = tool_dir / "N_m3u8DL-RE.exe"
    current = get_n_m3u8dl_version(Path(resolve_tool_path("N_m3u8DL-RE.exe")))
    if not force and current and _normalized_version(current) == _normalized_version(latest):
        return ToolUpdateResult("N_m3u8DL-RE", "current", current, latest, "已是最新版")

    with tempfile.TemporaryDirectory(prefix="n-m3u8dl-update-") as temporary_dir:
        temporary = Path(temporary_dir)
        archive = temporary / asset_name
        digest = _download(url, archive, progress=progress)
        _verify_download(digest, expected_digest, "N_m3u8DL-RE")
        source = _extract_files(
            archive, ["N_m3u8DL-RE.exe"], temporary
        )["N_m3u8DL-RE.exe"]
        _atomic_install(
            {target: source},
            {target: get_n_m3u8dl_version},
        )
    return ToolUpdateResult("N_m3u8DL-RE", "updated", current, latest, f"已更新至 {latest}")


def _update_ffmpeg(
    tool_dir: Path,
    *,
    force: bool,
    progress: Callable[[str], None],
) -> ToolUpdateResult:
    latest = _read_text(FFMPEG_VERSION_URL).splitlines()[0].strip()
    expected_digest = _parse_sha256(_read_text(FFMPEG_SHA256_URL))
    ffmpeg_target = tool_dir / "ffmpeg.exe"
    ffprobe_target = tool_dir / "ffprobe.exe"
    ffmpeg = Path(resolve_tool_path("ffmpeg.exe"))
    ffprobe = Path(resolve_tool_path("ffprobe.exe"))
    current = get_ffmpeg_version(ffmpeg)
    if not force and _ffmpeg_pair_current(ffmpeg, ffprobe, latest):
        return ToolUpdateResult("FFmpeg/ffprobe", "current", current, latest, "已是最新版")

    with tempfile.TemporaryDirectory(prefix="ffmpeg-update-") as temporary_dir:
        temporary = Path(temporary_dir)
        archive = temporary / "ffmpeg-release-essentials.zip"
        digest = _download(FFMPEG_ARCHIVE_URL, archive, progress=progress)
        _verify_download(digest, expected_digest, "FFmpeg")
        extracted = _extract_files(archive, ["ffmpeg.exe", "ffprobe.exe"], temporary)
        _atomic_install(
            {
                ffmpeg_target: extracted["ffmpeg.exe"],
                ffprobe_target: extracted["ffprobe.exe"],
            },
            {
                ffmpeg_target: get_ffmpeg_version,
                ffprobe_target: get_ffprobe_version,
            },
        )
    return ToolUpdateResult("FFmpeg/ffprobe", "updated", current, latest, f"已更新至 {latest}")


def update_all_tools(
    *,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
) -> list[ToolUpdateResult]:
    progress = progress or (lambda _message: None)
    tool_dir = get_tool_dir()
    results = []
    updaters = [
        ("N_m3u8DL-RE", lambda: _update_n_m3u8dl(tool_dir, force=force, progress=progress)),
        ("FFmpeg/ffprobe", lambda: _update_ffmpeg(tool_dir, force=force, progress=progress)),
    ]
    for name, updater in updaters:
        progress(f"正在檢查 {name}...")
        try:
            result = updater()
        except (
            OSError,
            ValueError,
            RuntimeError,
            urllib.error.URLError,
            zipfile.BadZipFile,
        ) as error:
            result = ToolUpdateResult(name, "failed", message=str(error))
        results.append(result)
        progress(f"{name}: {result.message or result.status}")

    state = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "tool_dir": str(tool_dir),
        "results": [asdict(result) for result in results],
    }
    save_state(tool_dir, state)
    return results


def format_results(results: Iterable[ToolUpdateResult]) -> str:
    labels = {
        "updated": "已更新",
        "current": "最新版",
        "available": "有新版",
        "failed": "失敗",
    }
    lines = []
    for result in results:
        versions = ""
        if result.current_version or result.latest_version:
            versions = f"（目前: {result.current_version or '未安裝'}；最新: {result.latest_version or '未知'}）"
        details = f"：{result.message}" if result.message else ""
        lines.append(f"{result.name}: {labels.get(result.status, result.status)}{versions}{details}")
    return "\n".join(lines)


def main() -> int:
    results = update_all_tools(progress=print)
    print(format_results(results))
    return 1 if any(result.status == "failed" for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
