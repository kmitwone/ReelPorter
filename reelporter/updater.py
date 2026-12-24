"""In-app updater: check GitHub Releases, download + verify the asset, swap files and restart.

Flow
----
1. ``check_latest()``  GETs the latest release from the GitHub API (falls back to the
   HTML ``/releases/latest`` redirect when the API is rate-limited).  The result is
   cached in memory for a few minutes.
2. ``start_download()`` downloads the platform asset (Windows portable zip / macOS
   universal zip) to ``TMP_DIR/update-<version>/`` in a background thread, verifies
   its SHA-256 against the release's ``SHA256SUMS.txt``, and extracts it into a
   staging directory.
3. ``apply_update()`` writes a tiny helper script (bat on Windows, sh on macOS)
   that waits for this process to exit, copies the staged files over the app
   directory (preserving ``data/``), and relaunches the app.  The server then
   exits via ``os._exit(0)``.

Only packaged builds (portable python runtime / .app bundle) can apply updates;
a source checkout reports ``can_apply = False`` and the UI asks for a manual update.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import requests

from . import __version__, config, db

GITHUB_REPO = "kmitwone/ReelPorter"
API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
LATEST_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
UA = "ReelPorter-Updater"
CHECK_CACHE_TTL = 10 * 60


class UpdateError(Exception):
    def __init__(self, message: str, code: str = "update_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


# --------------------------------------------------------------------------- state

_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, object] = {"ts": 0.0, "data": None}
_STATE: dict[str, object] = {
    "phase": "idle",  # idle | downloading | verifying | extracting | ready | applying | error
    "progress": 0.0,
    "message": "",
    "version": "",
    "error": "",
    "asset": "",
    "size": 0,
    "downloaded": 0,
    "payload_root": "",
    "staging": "",
    "payload_exe": "",
}


def status() -> dict:
    with _LOCK:
        return {
            "phase": _STATE["phase"],
            "progress": _STATE["progress"],
            "message": _STATE["message"],
            "version": _STATE["version"],
            "error": _STATE["error"],
            "asset": _STATE["asset"],
            "size": _STATE["size"],
            "downloaded": _STATE["downloaded"],
        }


# ------------------------------------------------------------------- version helpers

def parse_version(text: str) -> tuple[int, ...]:
    """'v1.2.3' / '1.2.3' -> (1, 2, 3).  Non-numeric suffixes are ignored."""
    parts = re.findall(r"\d+", str(text or ""))
    return tuple(int(p) for p in parts[:4]) if parts else ()


def is_newer(latest: str, current: str) -> bool:
    a, b = parse_version(latest), parse_version(current)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


# ------------------------------------------------------------------------- network

def _open(url: str, *, timeout: float = 20, stream: bool = False, headers: dict[str, str] | None = None, allow_redirects: bool = True):
    """GET with a direct connection first, then fall back to the environment proxy.

    A local HTTP proxy is fine for small API calls but tends to stall large uploads
    and downloads, so direct is tried first.
    """
    merged = {"User-Agent": UA, **(headers or {})}
    last_exc: Exception | None = None
    for direct in (True, False):
        session = requests.Session()
        session.trust_env = not direct
        try:
            resp = session.get(url, timeout=timeout, stream=stream, headers=merged, allow_redirects=allow_redirects)
        except requests.RequestException as exc:
            session.close()
            last_exc = exc
            continue
        if resp.status_code >= 400:
            status_code = resp.status_code
            resp.close()
            session.close()
            last_exc = RuntimeError(f"HTTP {status_code}")
            continue
        return session, resp
    raise RuntimeError(f"网络请求失败：{last_exc}")


_WIN_ASSET_SUFFIXES = ("-windows-x64-setup.exe", "-windows-x64-portable.zip")


def _asset_suffix() -> str:
    if sys.platform.startswith("win"):
        return _WIN_ASSET_SUFFIXES[0]
    if sys.platform == "darwin":
        return "-macOS-universal.zip"
    return ""


def _pick_asset(latest: str, assets: list[dict]) -> dict | None:
    if sys.platform.startswith("win"):
        # 优先装 exe：用户只要「下载 → 覆盖」，不需要先解压一整个 150MB 的目录包。
        for suffix in _WIN_ASSET_SUFFIXES:
            for asset in assets:
                if str(asset.get("name") or "").endswith(suffix):
                    return asset
        return None
    suffix = _asset_suffix()
    if not suffix:
        return None
    for asset in assets:
        if str(asset.get("name") or "").endswith(suffix):
            return asset
    name = f"ReelPorter-{latest}{suffix}"
    return {"name": name, "size": 0, "url": f"https://github.com/{GITHUB_REPO}/releases/download/v{latest}/{name}"}


def _fetch_latest() -> dict:
    current = __version__
    latest = ""
    notes = ""
    html_url = f"https://github.com/{GITHUB_REPO}/releases"
    published_at = ""
    assets: list[dict] = []
    error = ""
    try:
        session, resp = _open(API_LATEST, timeout=15, headers={"Accept": "application/vnd.github+json"})
        try:
            data = resp.json()
        finally:
            resp.close()
            session.close()
        if not isinstance(data, dict):
            raise RuntimeError("GitHub 返回了无法识别的数据")
        latest = str(data.get("tag_name") or "").strip().lstrip("vV")
        notes = str(data.get("body") or "")
        html_url = str(data.get("html_url") or html_url)
        published_at = str(data.get("published_at") or "")
        for item in data.get("assets") or []:
            if isinstance(item, dict):
                assets.append(
                    {
                        "name": str(item.get("name") or ""),
                        "size": int(item.get("size") or 0),
                        "url": str(item.get("browser_download_url") or ""),
                    }
                )
    except Exception as exc:  # noqa: BLE001 - fall back to the HTML redirect
        error = str(exc)
        try:
            session, resp = _open(LATEST_PAGE, timeout=15, allow_redirects=False)
            try:
                location = str(resp.headers.get("Location") or "")
            finally:
                resp.close()
                session.close()
            match = re.search(r"/tag/v?([0-9][0-9A-Za-z.\-+]*)", location)
            if match:
                latest = match.group(1)
                error = ""
        except Exception as exc2:  # noqa: BLE001
            error = f"{error}；{exc2}"

    if not latest:
        raise UpdateError(f"无法获取最新版本信息：{error or '未知错误'}", "check_failed")

    asset = _pick_asset(latest, assets)
    sha_asset = next((a for a in assets if str(a.get("name") or "").lower() == "sha256sums.txt"), None)
    has_update = is_newer(latest, current)
    can_apply, reason = _can_apply()
    if has_update and not asset:
        can_apply, reason = False, "这个版本没有适用于当前系统的安装包。"
    return {
        "current": current,
        "latest": latest,
        "has_update": has_update,
        "notes": notes,
        "html_url": html_url,
        "published_at": published_at,
        "asset_name": asset["name"] if asset else "",
        "asset_size": int(asset.get("size") or 0) if asset else 0,
        "asset_url": asset.get("url") or "" if asset else "",
        "sha_url": (sha_asset or {}).get("url") or "",
        "can_apply": can_apply,
        "apply_reason": reason,
    }


def check_latest(force: bool = False) -> dict:
    now = time.time()
    if not force:
        with _CACHE_LOCK:
            cached = _CACHE.get("data")
            if cached and now - float(_CACHE.get("ts") or 0) < CHECK_CACHE_TTL:
                return dict(cached)  # type: ignore[arg-type]
    info = _fetch_latest()
    with _CACHE_LOCK:
        _CACHE["ts"] = now
        _CACHE["data"] = info
    return dict(info)


# ------------------------------------------------------------------- platform bits

def _macos_app_path() -> Path | None:
    text = str(config.ROOT_DIR).replace("\\", "/")
    if ".app/" not in text or "/Contents/Resources/app" not in text:
        return None
    app = config.ROOT_DIR.parents[2]
    return app if app.name.endswith(".app") else None


def _can_apply() -> tuple[bool, str]:
    if sys.platform.startswith("win"):
        if not (config.ROOT_DIR / "python" / "python.exe").is_file():
            return False, "当前为源码运行模式，自动更新不可用，请手动更新。"
        return True, ""
    if sys.platform == "darwin":
        if not _macos_app_path():
            return False, "当前为源码运行模式，自动更新不可用，请手动更新。"
        return True, ""
    return False, "当前系统不支持自动更新，请手动下载。"


# ------------------------------------------------------------------------ download

def start_download() -> dict:
    with _LOCK:
        if _STATE["phase"] in ("downloading", "verifying", "extracting", "applying"):
            raise UpdateError("已有更新正在进行中。", "busy")
    info = check_latest(force=True)
    if not info.get("has_update"):
        raise UpdateError("当前已是最新版本。", "up_to_date")
    if not info.get("asset_name"):
        raise UpdateError("这个版本没有适用于当前系统的安装包。", "no_asset")
    with _LOCK:
        _STATE.update(
            phase="downloading",
            progress=0.0,
            message=f"正在下载 v{info['latest']}…",
            version=info["latest"],
            error="",
            asset=info["asset_name"],
            size=int(info.get("asset_size") or 0),
            downloaded=0,
            payload_root="",
            staging="",
        )
    threading.Thread(target=_download_worker, args=(info,), daemon=True).start()
    return status()


def _expected_sha(sums_text: str, asset_name: str) -> str:
    for line in sums_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0], parts[1].lstrip("*").strip()
        if name == asset_name:
            return digest
    return ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_zip(zip_path: Path, dest: Path) -> None:
    """Extract a zip preserving symlinks and exec bits (the macOS .app bundle needs both)."""
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or name.endswith("/"):
                continue
            target = (dest / name).resolve()
            if dest not in target.parents and target != dest:
                raise UpdateError("更新包包含非法路径，已取消更新。", "bad_zip")
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                link = zf.read(info).decode("utf-8")
                if target.exists() or target.is_symlink():
                    target.unlink()
                try:
                    os.symlink(link, target)
                except OSError:
                    pass
                continue
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            perm = (info.external_attr >> 16) & 0o777
            if perm:
                try:
                    os.chmod(target, perm)
                except OSError:
                    pass


def _download_worker(info: dict) -> None:
    version = str(info["latest"])
    asset_name = str(info["asset_name"])
    asset_url = str(info.get("asset_url") or "")
    sha_url = str(info.get("sha_url") or "") or f"https://github.com/{GITHUB_REPO}/releases/download/v{version}/SHA256SUMS.txt"
    base = config.TMP_DIR / f"update-{version}"
    try:
        config.ensure_directories()
        for old in config.TMP_DIR.glob("update-*"):
            if old.is_dir():
                shutil.rmtree(old, ignore_errors=True)
        base.mkdir(parents=True, exist_ok=True)
        target = base / asset_name

        # 1) download with progress
        session, resp = _open(asset_url, timeout=60, stream=True)
        try:
            total = int(resp.headers.get("Content-Length") or info.get("asset_size") or 0)
            downloaded = 0
            with open(target, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    fh.write(chunk)
                    downloaded += len(chunk)
                    pct = (downloaded / total * 100) if total else 0
                    with _LOCK:
                        _STATE["progress"] = round(min(pct, 99.0), 1)
                        _STATE["downloaded"] = downloaded
                        _STATE["size"] = total
        finally:
            resp.close()
            session.close()

        # 2) verify sha256 against SHA256SUMS.txt of the same release
        with _LOCK:
            _STATE["phase"] = "verifying"
            _STATE["progress"] = 99.0
            _STATE["message"] = "正在校验 SHA256…"
        sha_session, sha_resp = _open(sha_url, timeout=20)
        try:
            sums_text = sha_resp.text
        finally:
            sha_resp.close()
            sha_session.close()
        expected = _expected_sha(sums_text, asset_name)
        if not expected:
            raise UpdateError("校验文件里没有这个安装包的记录，已取消更新。", "sha_missing")
        if _sha256_file(target).lower() != expected.lower():
            raise UpdateError("下载的文件校验不通过，已删除，请重试。", "sha_mismatch")

        # 3) Windows 的 exe 更新包不需要解压：留着原样，安装时直接覆盖
        if asset_name.lower().endswith(".exe"):
            with _LOCK:
                _STATE.update(
                    phase="ready",
                    progress=100.0,
                    message=f"更新包 v{version} 已就绪",
                    payload_root="",
                    staging="",
                    payload_exe=str(target),
                )
            return

        # 3) extract to staging
        with _LOCK:
            _STATE["phase"] = "extracting"
            _STATE["progress"] = 100.0
            _STATE["message"] = "正在解压更新包…"
        staging = base / "staging"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        _extract_zip(target, staging)
        entries = [p for p in staging.iterdir() if p.is_dir()]
        if len(entries) != 1:
            raise UpdateError("更新包结构不正确，已取消更新。", "bad_zip")
        payload_root = entries[0]
        if sys.platform == "darwin":
            if not (payload_root / "ReelPorter.app").is_dir():
                raise UpdateError("更新包里没有 ReelPorter.app，已取消更新。", "bad_zip")
        else:
            if not (payload_root / "app.py").is_file():
                raise UpdateError("更新包里没有 app.py，已取消更新。", "bad_zip")

        with _LOCK:
            _STATE.update(
                phase="ready",
                progress=100.0,
                message=f"更新包 v{version} 已就绪",
                payload_root=str(payload_root),
                staging=str(staging),
            )
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            _STATE.update(phase="error", error=str(exc), message="更新失败")


# --------------------------------------------------------------------------- apply

def _write_windows_installer_helper(base: Path, exe: Path) -> Path:
    """等当前进程退出后，用安装包静默覆盖到同一个目录。

    用户数据（data/downloads 与 data/reelporter.db）在安装过程中不会被碰到，
    因为它压根不在安装包里：make_package.py 把 data 列为排除项，installer_rp.nsi
    的 Install 段只有 File /r，没有 RMDir /r $INSTDIR。所以这里不需要把 data 搬来搬去
    ——搬出去再搬回来反而多出「中途失败把视频库放不回去」的风险。

    唯一两条硬约束：
    1. NSIS 的 /D 必须在整行最后，且不能加引号（带空格的路径由 /D 原样吃到行尾）。
    2. 必须等旧进程真正退出，否则 exe 与 start.bat 被占用，覆盖会失败。
    """
    helper = base / "install_update.bat"
    body = (
        "@echo off\r\n"
        "setlocal\r\n"
        'set "PID=%~1"\r\n'
        'set "EXE=%~2"\r\n'
        'set "DST=%~3"\r\n'
        ":wait\r\n"
        # 匹配带引号的 PID：CSV 输出里内存列形如 "21,304 K"，只认带引号的 PID 才不会误判。
        # find 必须写绝对路径 —— 装了 Git Bash 的用户 PATH 里 /usr/bin 排在前面，
        # 裸写 find 会命中 GNU find，对存活进程也报「未找到」，安装就永远等不到启动。
        'tasklist /FI "PID eq %PID%" /FO CSV /NH 2>nul | "%SystemRoot%\\System32\\find.exe" """%PID%""" >nul\r\n'
        "if not errorlevel 1 (\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        "  goto wait\r\n"
        ")\r\n"
        '"%EXE%" /S /D=%DST%\r\n'
        "if errorlevel 1 (\r\n"
        "  echo [ReelPorter] update failed\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        'start "" "%DST%\\start.bat"\r\n'
        "endlocal\r\n"
        "exit /b 0\r\n"
    )
    helper.write_text(body, encoding="ascii", newline="")
    return helper


def _write_windows_helper(base: Path, payload_root: Path) -> Path:
    helper = base / "apply_update.bat"
    body = (
        "@echo off\r\n"
        "setlocal\r\n"
        'set "PID=%~1"\r\n'
        'set "SRC=%~2"\r\n'
        'set "DST=%~3"\r\n'
        ":wait\r\n"
        'tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul\r\n'
        "if not errorlevel 1 (\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        "  goto wait\r\n"
        ")\r\n"
        'robocopy "%SRC%" "%DST%" /E /XD data /NFL /NDL /NJH /NJS /NP >nul\r\n'
        "if errorlevel 8 (\r\n"
        "  echo [ReelPorter] update failed\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        'start "" "%DST%\\start.bat"\r\n'
        "endlocal\r\n"
    )
    helper.write_text(body, encoding="ascii", newline="")
    return helper


def _write_macos_helper(base: Path) -> Path:
    helper = base / "apply_update.sh"
    body = (
        "#!/bin/bash\n"
        'PID="$1"\n'
        'SRC="$2"\n'
        'DST="$3"\n'
        'while kill -0 "$PID" 2>/dev/null; do sleep 1; done\n'
        'OLD="${DST}.old-$$"\n'
        'rm -rf "$OLD"\n'
        'if mv "$DST" "$OLD" 2>/dev/null; then\n'
        '  if cp -R "$SRC" "$DST"; then\n'
        '    xattr -dr com.apple.quarantine "$DST" 2>/dev/null\n'
        '    rm -rf "$OLD"\n'
        '    open "$DST"\n'
        '    exit 0\n'
        '  fi\n'
        '  rm -rf "$DST"\n'
        '  mv "$OLD" "$DST"\n'
        'fi\n'
        'exit 1\n'
    )
    helper.write_text(body, encoding="utf-8", newline="\n")
    return helper


def apply_update() -> dict:
    with _LOCK:
        if _STATE["phase"] != "ready":
            raise UpdateError("更新包还没有准备好，请先检查更新并下载。", "not_ready")
        version = str(_STATE["version"])
        payload_root = Path(str(_STATE["payload_root"]))
        staging = Path(str(_STATE["staging"]))
        payload_exe = str(_STATE.get("payload_exe") or "")
    can_apply, reason = _can_apply()
    if not can_apply:
        raise UpdateError(reason or "当前环境不支持自动更新。", "not_supported")
    active = int(db.stats().get("active_jobs", 0) or 0)
    if active:
        raise UpdateError("还有任务正在运行，请等待完成或取消后再更新。", "busy_jobs")
    if payload_exe:
        if not Path(payload_exe).is_file():
            raise UpdateError("更新文件已丢失，请重新检查更新。", "not_ready")
    elif not payload_root.is_dir() or not staging.is_dir():
        raise UpdateError("更新文件已丢失，请重新检查更新。", "not_ready")

    pid = os.getpid()
    if sys.platform.startswith("win"):
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        if payload_exe:
            # 下载到的就是安装包本身：退出后静默运行它，/D 指回当前目录，等价于「覆盖旧的」。
            exe_path = Path(payload_exe)
            helper = _write_windows_installer_helper(exe_path.parent, exe_path)
            subprocess.Popen(
                ["cmd.exe", "/c", str(helper), str(pid), str(exe_path), str(config.ROOT_DIR)],
                creationflags=flags,
                close_fds=True,
            )
        else:
            helper = _write_windows_helper(staging, payload_root)
            subprocess.Popen(
                ["cmd.exe", "/c", str(helper), str(pid), str(payload_root), str(config.ROOT_DIR)],
                creationflags=flags,
                close_fds=True,
            )
    else:
        app_path = _macos_app_path()
        if not app_path:
            raise UpdateError("找不到 ReelPorter.app，无法自动更新。", "not_supported")
        helper = _write_macos_helper(staging)
        subprocess.Popen(
            ["/bin/sh", str(helper), str(pid), str(payload_root / "ReelPorter.app"), str(app_path)],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with _LOCK:
        _STATE["phase"] = "applying"
        _STATE["message"] = "正在重启并应用更新…"
    # Give the HTTP response a moment to flush, then exit so the helper can swap files.
    threading.Timer(1.2, lambda: os._exit(0)).start()
    return {"ok": True, "restarting": True, "version": version}
