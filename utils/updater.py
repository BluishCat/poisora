"""GitHub Releases を使った更新確認と本体の自己更新。

配布物は onedir 形式（Poisora.exe + _internal フォルダー）。実行中は _internal を
リネームできないため、置き換えはアプリの終了後に「新しい版の exe」自身が行う。

流れ:
  1. fetch_latest_release() で最新リリースを取得し、is_newer() で現在の版と比べる
  2. download_update() で zip を取得し、GitHub が公開している sha256 と照合してから
     アプリのフォルダー内の `_poisora_update/` に新しい版を丸ごと展開する
  3. apply_update() で書き込めるか確かめ、置き換えを予約する
  4. アプリ終了時に restart_app()（再起動する）/ finish_pending_on_exit()（しない）が
     `_poisora_update/Poisora.exe --finish-update <フォルダー> <pid>` を起動する
  5. 新しい版は旧プロセスの終了を待ち、旧ファイルを `*.poisora-old` に退避して自分を
     コピーし（失敗したら元に戻す）、本来の場所の Poisora.exe を起動する
  6. 次回起動時に cleanup_leftovers() で退避したファイルと `_poisora_update/` を消す

v0.9.x 以前（onefile の exe 1個）から更新するときも同じ手順で onedir に移行する。

更新できるのは PyInstaller でビルドした Windows の exe だけ。ソースから実行しているときは
確認と通知のみ行う。
"""
import hashlib
import os
import shutil
import subprocess
import sys
import time
import zipfile

import requests

from utils.version import __version__
from utils.i18n import tr

REPO = "BluishCat/poisora"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
EXE_NAME = "Poisora.exe"
INTERNAL_DIR = "_internal"
# リリースの zip 名は `Poisora_vX.Y.Z_win64.zip`（onedir）。v0.9.x 以前の更新機能は
# `Poisora-` で始まる zip の exe だけを取り出すので、その名前は onefile 版専用にしておく
ASSET_SUFFIX = "_win64.zip"
STAGING_DIR = "_poisora_update"
OLD_SUFFIX = ".poisora-old"
FINISH_ARG = "--finish-update"
NO_LAUNCH_ARG = "--no-launch"

_TIMEOUT = 15
_CHUNK = 256 * 1024


class UpdateError(Exception):
    """更新処理の失敗。メッセージはそのままユーザーに見せる。"""


def parse_version(text):
    """'v0.5.1' / '0.5.1' → (0, 5, 1)。数字以外を含む版（プレリリース等）は None。"""
    if not text:
        return None
    text = text.strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    parts = text.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def is_newer(latest, current=__version__):
    lv, cv = parse_version(latest), parse_version(current)
    if lv is None or cv is None:
        return False
    return lv > cv


def can_self_update():
    """exe の置き換えまでできるか（PyInstaller でビルドした Windows 版のみ）。"""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _headers():
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Poisora/{__version__}",
    }


def fetch_latest_release(timeout=_TIMEOUT):
    """最新リリースの情報を dict で返す。取得できないときは UpdateError。"""
    try:
        resp = requests.get(LATEST_API, headers=_headers(), timeout=timeout)
    except requests.RequestException as e:
        raise UpdateError(tr("update.err.connect", error=e)) from e
    if resp.status_code == 404:
        raise UpdateError(tr("update.err.no_release"))
    if resp.status_code == 403:
        raise UpdateError(tr("update.err.rate_limit"))
    if resp.status_code != 200:
        raise UpdateError(tr("update.err.http", status=resp.status_code))
    try:
        data = resp.json()
    except ValueError as e:
        raise UpdateError(tr("update.err.format")) from e

    tag = data.get("tag_name") or ""
    asset = None
    for a in data.get("assets") or []:
        name = a.get("name") or ""
        if name.startswith("Poisora") and name.lower().endswith(ASSET_SUFFIX):
            asset = a
            break

    digest = (asset or {}).get("digest") or ""
    sha256 = digest[len("sha256:"):].lower() if digest.startswith("sha256:") else None
    return {
        "tag": tag,
        "version": tag[1:] if tag[:1] in ("v", "V") else tag,
        "name": data.get("name") or tag,
        "body": data.get("body") or "",
        "html_url": data.get("html_url") or RELEASES_PAGE,
        "asset_name": (asset or {}).get("name"),
        "asset_url": (asset or {}).get("browser_download_url"),
        "asset_size": (asset or {}).get("size") or 0,
        "sha256": sha256,
    }


def _exe_path():
    return os.path.abspath(sys.executable)


def _staged_paths(exe=None):
    exe = exe or _exe_path()
    folder = os.path.dirname(exe)
    return {
        "part": exe + ".download",
        "staging": os.path.join(folder, STAGING_DIR),
        "old": exe + ".old",
    }


def _remove_quietly(path):
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        elif os.path.lexists(path):
            os.remove(path)
        return True
    except OSError:
        return False


def _retry(fn, attempts=20, delay=0.5):
    """ウイルス対策ソフトや終了途中の旧プロセスが一瞬掴んでいることがあるので数回試す。"""
    for i in range(attempts):
        try:
            return fn()
        except OSError:
            if i == attempts - 1:
                raise
            time.sleep(delay)


def _extract_package(zip_path, dest):
    """zip 内の Poisora.exe があるフォルダーの中身を dest に展開する（onedir 必須）。"""
    with zipfile.ZipFile(zip_path) as z:
        names = [n.replace("\\", "/") for n in z.namelist()]
        exes = [n for n in names if n.rsplit("/", 1)[-1].lower() == EXE_NAME.lower()]
        if len(exes) != 1:
            raise UpdateError(tr("update.err.no_exe"))
        prefix = exes[0][: -len(EXE_NAME)]
        if not any(n.startswith(prefix + INTERNAL_DIR + "/") for n in names):
            raise UpdateError(tr("update.err.bad_package"))
        dest_abs = os.path.abspath(dest)
        for info, name in zip(z.infolist(), names):
            if not name.startswith(prefix) or name == prefix:
                continue
            rel = name[len(prefix):]
            out = os.path.abspath(os.path.join(dest_abs, *rel.split("/")))
            if os.path.commonpath([dest_abs, out]) != dest_abs:  # zip slip
                raise UpdateError(tr("update.err.bad_package"))
            if name.endswith("/"):
                os.makedirs(out, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with z.open(info) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst, _CHUNK)
    with open(os.path.join(dest, EXE_NAME), "rb") as f:
        if f.read(2) != b"MZ":
            raise UpdateError(tr("update.err.not_exe"))


def download_update(info, on_progress=None, exe=None):
    """リリースの zip を取得して検証し、新しい版を `_poisora_update/` に展開してそのパスを返す。

    on_progress(done_bytes, total_bytes) を時々呼ぶ（ワーカースレッドから）。
    """
    if not info.get("asset_url"):
        raise UpdateError(tr("update.err.no_zip"))
    if not info.get("sha256"):
        # 改ざん・破損を確認できないものは置き換えに使わない
        raise UpdateError(tr("update.err.no_hash"))

    paths = _staged_paths(exe)
    _remove_quietly(paths["part"])
    if not _remove_quietly(paths["staging"]):
        raise UpdateError(tr("update.err.save", error=paths["staging"]))

    total = int(info.get("asset_size") or 0)
    hasher = hashlib.sha256()
    done = 0
    try:
        with requests.get(info["asset_url"], headers={"User-Agent": f"Poisora/{__version__}"},
                          stream=True, timeout=_TIMEOUT) as resp:
            if resp.status_code != 200:
                raise UpdateError(tr("update.err.download_http", status=resp.status_code))
            total = int(resp.headers.get("Content-Length") or total or 0)
            with open(paths["part"], "wb") as f:
                for chunk in resp.iter_content(_CHUNK):
                    if not chunk:
                        continue
                    f.write(chunk)
                    hasher.update(chunk)
                    done += len(chunk)
                    if on_progress:
                        on_progress(done, total)
    except requests.RequestException as e:
        _remove_quietly(paths["part"])
        raise UpdateError(tr("update.err.download", error=e)) from e
    except OSError as e:
        _remove_quietly(paths["part"])
        raise UpdateError(tr("update.err.save", error=e)) from e

    if hasher.hexdigest().lower() != info["sha256"]:
        _remove_quietly(paths["part"])
        raise UpdateError(tr("update.err.hash_mismatch"))

    try:
        _extract_package(paths["part"], paths["staging"])
    except UpdateError:
        _remove_quietly(paths["staging"])
        raise
    except (zipfile.BadZipFile, OSError) as e:
        _remove_quietly(paths["staging"])
        raise UpdateError(tr("update.err.extract", error=e)) from e
    finally:
        _remove_quietly(paths["part"])
    return paths["staging"]


# apply_update() で予約した置き換え: (展開先, アプリのフォルダー)
_pending = None


def apply_update(staging, exe=None):
    """置き換えを予約する。実際の置き換えはアプリ終了後に新しい版が行う。

    ここではフォルダーに書き込めるか（実行中の exe をリネームできるか）だけ確かめる。
    """
    global _pending
    exe = exe or _exe_path()
    if not os.path.isfile(os.path.join(staging, EXE_NAME)):
        raise UpdateError(tr("update.err.no_exe"))
    probe = exe + ".poisora-probe"
    try:
        os.replace(exe, probe)
        os.replace(probe, exe)
    except OSError as e:
        raise UpdateError(tr("update.err.replace", error=e)) from e
    _pending = (os.path.abspath(staging), os.path.dirname(os.path.abspath(exe)))
    return exe


def _reset_env():
    env = dict(os.environ)
    # PyInstaller onefile の子孫として起動すると親の展開先(_MEI…)を引き継いでしまうため、
    # 独立した新しいアプリとして起動させる (PyInstaller 6.9+)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _spawn_detached(args, cwd):
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, cwd=cwd, env=_reset_env(), creationflags=flags, close_fds=True)


def _spawn_finisher(launch):
    global _pending
    staging, target = _pending
    _pending = None
    args = [os.path.join(staging, EXE_NAME), FINISH_ARG, target, str(os.getpid())]
    if not launch:
        args.append(NO_LAUNCH_ARG)
    _spawn_detached(args, staging)


def finish_pending_on_exit():
    """再起動せずに終了するとき、予約済みの置き換えだけ済ませる（次回から新しい版）。"""
    if _pending:
        _spawn_finisher(launch=False)


def restart_app(exe=None):
    """アプリを別プロセスで起動し直す（呼び出し側はこの後すぐ終了すること）。

    置き換えが予約されていれば新しい版に任せる。ソースから実行しているとき
    （言語の変更による再起動など）は同じスクリプトを起動し直す。
    """
    if exe is None and _pending:
        _spawn_finisher(launch=True)
        return
    if exe is None and not getattr(sys, "frozen", False):
        script = os.path.abspath(sys.argv[0])
        subprocess.Popen([sys.executable, script, *sys.argv[1:]], cwd=os.getcwd(), close_fds=True)
        return
    exe = exe or _exe_path()
    _spawn_detached([exe], os.path.dirname(exe))


def _wait_for_exit(pid, timeout):
    if not pid or sys.platform != "win32":
        return
    import ctypes
    kernel32 = ctypes.windll.kernel32
    synchronize = 0x00100000
    handle = kernel32.OpenProcess(synchronize, False, int(pid))
    if not handle:
        return  # もう終了している
    try:
        kernel32.WaitForSingleObject(handle, int(timeout * 1000))
    finally:
        kernel32.CloseHandle(handle)


def finish_update(staging, target, wait_pid=None, wait_timeout=60):
    """staging の中身で target を置き換える。失敗したら元に戻して UpdateError。

    置き換えるのは staging にある項目（exe・_internal・同梱の文書）だけ。config.json などの
    利用者のファイルには触れない。
    """
    _wait_for_exit(wait_pid, wait_timeout)
    entries = sorted(os.listdir(staging))
    if EXE_NAME not in entries:
        raise UpdateError(tr("update.err.no_exe"))
    moved, copied = [], []
    try:
        for name in entries:
            dst = os.path.join(target, name)
            if os.path.lexists(dst):
                bak = dst + OLD_SUFFIX
                if os.path.lexists(bak) and not _remove_quietly(bak):
                    bak = f"{bak}.{os.getpid()}"
                _retry(lambda d=dst, b=bak: os.replace(d, b))
                moved.append((dst, bak))
        for name in entries:
            src, dst = os.path.join(staging, name), os.path.join(target, name)
            copied.append(dst)
            if os.path.isdir(src):
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
    except Exception as e:
        for dst in copied:
            _remove_quietly(dst)
        for dst, bak in reversed(moved):
            try:
                os.replace(bak, dst)
            except OSError:
                pass
        if isinstance(e, UpdateError):
            raise
        raise UpdateError(str(e)) from e
    return os.path.join(target, EXE_NAME)


def run_finisher(argv):
    """`Poisora.exe --finish-update <フォルダー> <pid> [--no-launch]` の処理。終了コードを返す。

    _poisora_update/ に展開された新しい版として起動されたときだけ動く。
    """
    try:
        i = argv.index(FINISH_ARG)
        target = os.path.abspath(argv[i + 1])
        pid = int(argv[i + 2])
    except (ValueError, IndexError):
        return 2
    launch = NO_LAUNCH_ARG not in argv
    staging = os.path.dirname(_exe_path())
    # 想定外の場所から呼ばれたら何もしない（自分が target/_poisora_update にいるときだけ）
    if os.path.normcase(staging) != os.path.normcase(os.path.join(target, STAGING_DIR)):
        return 2
    exe = os.path.join(target, EXE_NAME)
    try:
        finish_update(staging, target, wait_pid=pid)
    except Exception as e:
        msg = tr("update.err.finish", error=e)
        try:
            with open(os.path.join(target, "update_error.log"), "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {e}\n")
        except OSError:
            pass
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, msg, tr("update.title"), 0x10)
            except Exception:
                pass
        if launch and os.path.isfile(exe):
            try:
                _spawn_detached([exe], target)
            except OSError:
                pass
        return 1
    if launch:
        _spawn_detached([exe], target)
    return 0


def cleanup_leftovers(exe=None):
    """前回の更新で残ったものを消す。全部消えたら True（使用中なら次回に持ち越し）。"""
    if not can_self_update() and exe is None:
        return True
    exe = exe or _exe_path()
    folder = os.path.dirname(exe)
    base = os.path.basename(exe)
    try:
        names = os.listdir(folder)
    except OSError:
        return True
    clean = True
    for name in names:
        if (name.startswith(base + ".old") or name in (base + ".new", base + ".download")
                or OLD_SUFFIX in name or name == STAGING_DIR):
            clean = _remove_quietly(os.path.join(folder, name)) and clean
    return clean
