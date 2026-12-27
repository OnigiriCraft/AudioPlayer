#!/usr/bin/env python3
"""AudioPlayer - Cross-platform CLI/TUI audio player (MIT License)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

APP_VERSION = "1.1.1"
UPDATE_MANIFEST_URL = (
    "https://raw.githubusercontent.com/OnigiriCraft/AudioPlayer/main/version.json"
)
INSTALLER_DEFAULT_URL = (
    "https://raw.githubusercontent.com/OnigiriCraft/AudioPlayer/main/install.py"
)

STATE_DIR = Path.home() / ".audio_player"
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus", ".wma"}
SEEKABLE_BACKENDS = {"ffplay", "cvlc"}
BACKEND_CANDIDATES = (
    "termux-media-player",
    "ffplay",
    "cvlc",
    "afplay",
    "mpg123",
    "paplay",
)


class AudioPlayerError(Exception):
    """ユーザー向けメッセージと終了コードを持つ実行時エラー"""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def is_windows() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def parse_version(ver: str) -> tuple[int, ...]:
    nums: list[int] = []
    for part in ver.strip().lstrip("v").split("."):
        if part.isdigit():
            nums.append(int(part))
        else:
            break
    return tuple(nums) if nums else (0,)


def parse_position_seconds(pos: str) -> float:
    """0:00:00 / MM:SS / 秒数(小数可) を秒(float)に変換"""
    raw = pos.strip()
    if not raw:
        raise ValueError("再生位置が入力されていません。")

    parts = raw.split(":")
    if len(parts) == 1:
        val = float(parts[0])
    elif len(parts) == 2:
        minutes = int(parts[0])
        seconds = float(parts[1])
        if minutes < 0:
            raise ValueError("分は0以上にしてください。")
        val = minutes * 60 + seconds
    elif len(parts) == 3:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = float(parts[2])
        if hours < 0 or minutes < 0:
            raise ValueError("時・分は0以上にしてください。")
        val = hours * 3600 + minutes * 60 + seconds
    else:
        raise ValueError(f"非対応の再生位置フォーマットです: {pos}")

    if not (val == val and val != float("inf")):
        raise ValueError("再生位置の数値が不正です。")
    if val < 0:
        raise ValueError("再生位置は0以上にしてください。")
    return val


def parse_seek_delta(delta: str) -> float:
    """+10 / -5 / 15.5 のような相対シーク秒数をパース"""
    raw = delta.strip()
    if not raw:
        raise ValueError("シーク幅が入力されていません。")
    sign = 1.0
    if raw.startswith("+"):
        raw = raw[1:]
    elif raw.startswith("-"):
        sign = -1.0
        raw = raw[1:]
    mag = parse_position_seconds(raw)
    return sign * mag


def collect_playlist(target_path: Path) -> list[Path]:
    parent = target_path.parent if target_path.is_file() else target_path
    files = sorted(
        [f.resolve() for f in parent.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS],
        key=lambda x: x.name.lower(),
    )
    if target_path.is_file() and target_path.resolve() not in files:
        files.insert(0, target_path.resolve())
    return files


def resolve_audio_target(target: str) -> tuple[Path, list[Path]]:
    p = Path(target).expanduser()
    if p.is_file():
        resolved = p.resolve()
        return resolved, collect_playlist(resolved)

    cwd_candidate = (Path.cwd() / target).resolve()
    if cwd_candidate.is_file():
        return cwd_candidate, collect_playlist(cwd_candidate)

    if p.is_dir():
        resolved_dir = p.resolve()
        files = collect_playlist(resolved_dir)
        if files:
            return files[0], files
        raise FileNotFoundError(f"ディレクトリ内にオーディオファイルが見つかりません: {resolved_dir}")

    raise FileNotFoundError(f"オーディオファイルが見つかりません: {target}")


def state_file_for(audio_path: Path) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(str(audio_path).encode("utf-8")).hexdigest()[:16]
    return STATE_DIR / f"session_{digest}.json"


def default_state(audio_path: Path, playlist: list[Path] | None = None) -> dict:
    pl = [str(x) for x in (playlist or [audio_path])]
    idx = pl.index(str(audio_path)) if str(audio_path) in pl else 0
    return {
        "file": str(audio_path),
        "playlist": pl,
        "index": idx,
        "loop": False,
        "pid": None,
        "backend": None,
        "status": "stopped",  # playing | paused | stopped | error
        "elapsed": 0.0,
        "duration": 180.0,
        "seek_supported": False,
        "updated_at": time.time(),
    }


def is_pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False

    if is_windows():
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(
                handle, ctypes.byref(exit_code)
            ):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

    # Linux / Termux でのゾンビプロセス除外
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2 :].split()
            if fields and fields[0] == "Z":
                return False
    except OSError:
        pass

    return True


def current_elapsed(state: dict) -> float:
    now = time.time()
    elapsed = float(state.get("elapsed", 0.0))
    if state.get("status") == "playing":
        elapsed += max(0.0, now - float(state.get("updated_at", now)))
    duration = max(1.0, float(state.get("duration", 180.0)))
    return min(elapsed, duration)


def sync_state_liveness(audio_path: Path, state: dict, persist: bool = True) -> tuple[dict, bool]:
    """PID生存状態と status の不整合（ゴースト状態）を検出し、必要なら自動補正する。"""
    backend = state.get("backend")
    pid = state.get("pid")
    status = state.get("status", "stopped")

    # termux-media-player は常駐PIDを持たないため除外
    if backend == "termux":
        return state, True

    if pid is None:
        alive = False
    else:
        alive = is_pid_alive(pid)

    changed = False
    if pid is not None and not alive:
        state["pid"] = None
        changed = True

    if status == "playing" and not alive:
        state["elapsed"] = current_elapsed(state)
        state["status"] = "stopped"
        changed = True

    if changed and persist:
        save_state(audio_path, state)

    return state, alive


def load_state(audio_path: Path, playlist: list[Path] | None = None) -> dict:
    sf = state_file_for(audio_path)
    base = default_state(audio_path, playlist)
    merged = base
    if sf.exists():
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged = {**base, **data}
                if playlist:
                    merged["playlist"] = [str(x) for x in playlist]
        except (OSError, json.JSONDecodeError):
            merged = base

    synced, _ = sync_state_liveness(audio_path, merged, persist=True)
    return synced


def save_state(audio_path: Path, state: dict) -> None:
    state["updated_at"] = time.time()
    sf = state_file_for(audio_path)
    tmp = sf.with_suffix(".json.tmp")
    try:
        tmp.write_text(
            json.dumps(state, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, sf)
    except OSError as exc:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        sys.stderr.write(f"[WARN] 状態ファイルの保存に失敗しました: {exc}\n")


def probe_duration_seconds(audio_path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            res = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(audio_path),
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            val = float(res.stdout.strip())
            if val > 0:
                return val
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return 180.0


def detect_backend() -> str:
    if shutil.which("termux-media-player"):
        return "termux"
    if sys.platform == "darwin" and shutil.which("afplay"):
        return "afplay"
    if is_windows():
        return "powershell"
    for cmd in ("ffplay", "cvlc", "mpg123", "paplay"):
        if shutil.which(cmd):
            return cmd
    return "simulated"


def check_backends_report() -> list[tuple[str, bool, str]]:
    rows: list[tuple[str, bool, str]] = []
    for cmd in BACKEND_CANDIDATES:
        found = shutil.which(cmd) is not None
        seek = "seek可" if cmd in SEEKABLE_BACKENDS else "seek非対応"
        rows.append((cmd, found, seek))
    if is_windows():
        ps_ok = shutil.which("powershell") is not None
        rows.append(("powershell(WMPlayer)", ps_ok, "位置再開対応"))
    return rows


def _popen_detached(args: list[str], backend_name: str) -> int:
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if is_windows():
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(args, **kwargs)
        return proc.pid
    except FileNotFoundError as exc:
        raise AudioPlayerError(f"{backend_name} が見つかりません: {exc}") from exc
    except OSError as exc:
        raise AudioPlayerError(f"{backend_name} の起動に失敗しました: {exc}") from exc


def spawn_player_process(
    audio_path: Path, backend: str, start_pos: float = 0.0
) -> int | None:
    if backend == "termux":
        try:
            subprocess.run(["termux-media-player", "stop"], capture_output=True, check=False)
            res = subprocess.run(
                ["termux-media-player", "play", str(audio_path)],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise AudioPlayerError(f"termux-media-player の実行に失敗しました: {exc}") from exc
        if res.returncode != 0:
            raise AudioPlayerError(
                f"termux-media-player 再生エラー: {res.stderr.strip() or res.returncode}"
            )
        return None

    if backend == "afplay":
        return _popen_detached(["afplay", str(audio_path)], "afplay")

    if backend == "ffplay":
        cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"]
        if start_pos > 0:
            cmd.extend(["-ss", f"{start_pos:.3f}"])
        cmd.append(str(audio_path))
        return _popen_detached(cmd, "ffplay")

    if backend == "cvlc":
        cmd = ["cvlc", "--play-and-exit", "--intf", "dummy"]
        if start_pos > 0:
            cmd.append(f"--start-time={start_pos:.3f}")
        cmd.append(str(audio_path))
        return _popen_detached(cmd, "cvlc")

    if backend == "mpg123":
        return _popen_detached(["mpg123", "-q", str(audio_path)], "mpg123")

    if backend == "paplay":
        return _popen_detached(["paplay", str(audio_path)], "paplay")

    if backend == "powershell":
        escaped = str(audio_path).replace("'", "''")
        ps_cmd = (
            f"$p = New-Object -ComObject WMPlayer.OCX; "
            f"$p.URL = '{escaped}'; "
            f"$p.controls.currentPosition = {start_pos:.3f}; "
            f"$p.controls.play(); Start-Sleep -Seconds 3600"
        )
        return _popen_detached(
            [
                "powershell",
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-Command",
                ps_cmd,
            ],
            "powershell",
        )

    return None


def stop_player_process(state: dict) -> None:
    backend = state.get("backend")
    pid = state.get("pid")
    if backend == "termux":
        try:
            subprocess.run(["termux-media-player", "stop"], capture_output=True, check=False)
        except OSError:
            pass
    if pid and is_windows():
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/F", "/T"],
                capture_output=True,
                check=False,
            )
        except OSError:
            pass
    elif is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            sys.stderr.write(f"[WARN] プロセス停止時に警告が発生しました: {exc}\n")
    state["pid"] = None


def pause_player_process(state: dict) -> None:
    backend = state.get("backend")
    pid = state.get("pid")
    if backend == "termux":
        try:
            subprocess.run(["termux-media-player", "pause"], capture_output=True, check=False)
        except OSError:
            pass
    elif is_windows():
        stop_player_process(state)
    elif is_pid_alive(pid) and hasattr(signal, "SIGSTOP"):
        try:
            os.kill(pid, signal.SIGSTOP)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            sys.stderr.write(f"[WARN] 一時停止シグナル送信に失敗しました: {exc}\n")


def resume_player_process(audio_path: Path, state: dict) -> None:
    backend = state.get("backend") or detect_backend()
    pid = state.get("pid")
    if backend == "termux":
        try:
            subprocess.run(["termux-media-player", "resume"], capture_output=True, check=False)
        except OSError:
            pass
    elif is_windows():
        pos = float(state.get("elapsed", 0.0))
        state["pid"] = spawn_player_process(audio_path, backend, start_pos=pos)
    elif is_pid_alive(pid) and hasattr(signal, "SIGCONT"):
        try:
            os.kill(pid, signal.SIGCONT)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            sys.stderr.write(f"[WARN] 再開シグナル送信に失敗しました: {exc}\n")


def do_play(
    audio_path: Path,
    playlist: list[Path] | None = None,
    start_pos: float | None = None,
    loop: bool | None = None,
) -> dict:
    state = load_state(audio_path, playlist)
    if loop is not None:
        state["loop"] = loop
    backend = detect_backend()

    if (
        start_pos is None
        and state.get("status") == "paused"
        and state.get("backend") == backend
        and (backend == "termux" or is_pid_alive(state.get("pid")) or is_windows())
    ):
        resume_player_process(audio_path, state)
        state["status"] = "playing"
        save_state(audio_path, state)
        return state

    stop_player_process(state)
    duration = probe_duration_seconds(audio_path)
    pos = 0.0 if start_pos is None else min(start_pos, duration)

    try:
        pid = spawn_player_process(audio_path, backend, start_pos=pos)
    except AudioPlayerError:
        state["status"] = "error"
        state["backend"] = backend
        save_state(audio_path, state)
        raise

    state.update(
        {
            "file": str(audio_path),
            "pid": pid,
            "backend": backend,
            "status": "playing",
            "elapsed": pos,
            "duration": duration,
            "seek_supported": backend in SEEKABLE_BACKENDS or (is_windows() and backend == "powershell"),
        }
    )
    save_state(audio_path, state)
    return state


def do_pause(audio_path: Path, playlist: list[Path] | None = None) -> dict:
    state = load_state(audio_path, playlist)
    if state.get("status") == "playing":
        state["elapsed"] = current_elapsed(state)
        pause_player_process(state)
        state["status"] = "paused"
        save_state(audio_path, state)
    return state


def do_stop(audio_path: Path, playlist: list[Path] | None = None) -> dict:
    state = load_state(audio_path, playlist)
    stop_player_process(state)
    state["status"] = "stopped"
    state["elapsed"] = 0.0
    save_state(audio_path, state)
    return state


def do_seek(audio_path: Path, delta_sec: float, playlist: list[Path] | None = None) -> dict:
    state = load_state(audio_path, playlist)
    duration = max(1.0, float(state.get("duration", probe_duration_seconds(audio_path))))
    target_pos = max(0.0, min(duration, current_elapsed(state) + delta_sec))
    backend = detect_backend()
    stop_player_process(state)
    pid = spawn_player_process(audio_path, backend, start_pos=target_pos)
    state.update(
        {
            "file": str(audio_path),
            "pid": pid,
            "backend": backend,
            "status": "playing",
            "elapsed": target_pos,
            "duration": duration,
            "seek_supported": backend in SEEKABLE_BACKENDS or (is_windows() and backend == "powershell"),
        }
    )
    save_state(audio_path, state)
    return state


def step_playlist(
    audio_path: Path, playlist: list[Path], step: int
) -> tuple[Path, dict]:
    if not playlist:
        return audio_path, do_play(audio_path, playlist)
    state = load_state(audio_path, playlist)
    cur_idx = 0
    for i, item in enumerate(playlist):
        if item == audio_path:
            cur_idx = i
            break
    next_idx = (cur_idx + step) % len(playlist)
    next_path = playlist[next_idx]
    stop_player_process(state)
    next_state = do_play(next_path, playlist, start_pos=0.0, loop=bool(state.get("loop")))
    return next_path, next_state


def fmt_time(sec: float) -> str:
    s = max(0, int(sec))
    h = s // 3600
    m = (s % 3600) // 60
    rem = s % 60
    if h > 0:
        return f"{h}:{m:02d}:{rem:02d}"
    return f"{m:02d}:{rem:02d}"


def render_ui(audio_path: Path, playlist: list[Path], state: dict) -> None:
    elapsed = current_elapsed(state)
    duration = max(1.0, float(state.get("duration", 180.0)))
    ratio = elapsed / duration
    bar_width = 34
    filled = int(ratio * bar_width)
    bar = "#" * filled + "-" * (bar_width - filled)
    loop_label = "ON" if state.get("loop") else "OFF"
    idx = 1
    if playlist:
        for i, item in enumerate(playlist, start=1):
            if item == audio_path:
                idx = i
                break

    sys.stdout.write("\033[2J\033[H")
    print("+--------------------------------------------------+")
    print("|                 AudioPlayer TUI                  |")
    print("+--------------------------------------------------+")
    print(f"  File    : {audio_path.name} ({idx}/{max(1, len(playlist))})")
    print(
        f"  Status  : {str(state.get('status', 'stopped')).upper()}  "
        f"(backend: {state.get('backend', 'none')}, loop: {loop_label})"
    )
    print(f"  [{bar}] {fmt_time(elapsed)} / {fmt_time(duration)}")
    print("+--------------------------------------------------+")
    print("|  [P] 再生/再開  [H] 一時停止  [S] 停止  [L] ループ |")
    print("|  [N] 次の曲     [B] 前の曲    [+] +10s  [-] -10s |")
    print("|  [Q] 終了 (再生維持)                              |")
    print("+--------------------------------------------------+")
    sys.stdout.flush()


def interactive_tui(
    audio_path: Path,
    playlist: list[Path],
    start_pos: float | None = None,
    loop: bool | None = None,
) -> None:
    cur_path = audio_path
    do_play(cur_path, playlist, start_pos=start_pos, loop=loop)

    old_settings = None
    fd = sys.stdin.fileno()
    is_tty = sys.stdin.isatty() and not is_windows()
    if is_tty:
        import termios
        import tty

        try:
            old_settings = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        except termios.error:
            is_tty = False

    try:
        while True:
            state = load_state(cur_path, playlist)
            elapsed = current_elapsed(state)
            duration = float(state.get("duration", 180.0))
            if state.get("status") == "playing" and elapsed >= duration and playlist:
                if state.get("loop"):
                    do_play(cur_path, playlist, start_pos=0.0, loop=True)
                else:
                    cur_path, state = step_playlist(cur_path, playlist, 1)

            render_ui(cur_path, playlist, state)
            if is_tty:
                rlist, _, _ = select.select([sys.stdin], [], [], 0.25)
                if rlist:
                    ch = sys.stdin.read(1).lower()
                    if ch == "p":
                        do_play(cur_path, playlist)
                    elif ch == "h":
                        do_pause(cur_path, playlist)
                    elif ch == "s":
                        do_stop(cur_path, playlist)
                    elif ch == "l":
                        st = load_state(cur_path, playlist)
                        st["loop"] = not bool(st.get("loop"))
                        save_state(cur_path, st)
                    elif ch == "n":
                        cur_path, _ = step_playlist(cur_path, playlist, 1)
                    elif ch == "b":
                        cur_path, _ = step_playlist(cur_path, playlist, -1)
                    elif ch == "+":
                        do_seek(cur_path, 10.0, playlist)
                    elif ch == "-":
                        do_seek(cur_path, -10.0, playlist)
                    elif ch == "q":
                        break
            else:
                time.sleep(1.0)
                break
    except KeyboardInterrupt:
        pass
    finally:
        if is_tty and old_settings is not None:
            import termios

            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
            except termios.error:
                pass
        print()


def _download_bytes(url: str, timeout: int = 15, label: str = "ファイル") -> bytes:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read()
    except Exception as exc:
        raise AudioPlayerError(f"{label}のダウンロードに失敗しました: {exc}") from exc


def _verify_sha256(data: bytes, expected_sha256: str, label: str) -> None:
    expected = expected_sha256.strip().lower()
    if expected.startswith("sha256:"):
        expected = expected.removeprefix("sha256:")
    if not expected:
        return
    actual = hashlib.sha256(data).hexdigest().lower()
    if actual != expected:
        raise AudioPlayerError(
            f"{label}の SHA-256 が一致しません (期待: {expected}, 実際: {actual})"
        )


def _run_installer_from_manifest(manifest: dict, remote_ver: str) -> None:
    files_map = manifest.get("files")
    installer_url = ""
    installer_sha256 = ""

    if isinstance(files_map, dict):
        inst_meta = files_map.get("install.py")
        if isinstance(inst_meta, dict):
            installer_url = str(inst_meta.get("url", "")).strip()
            installer_sha256 = str(inst_meta.get("sha256", "")).strip().lower()

    if not installer_url:
        installer_url = str(manifest.get("installer_url", "")).strip()
        installer_sha256 = str(manifest.get("installer_sha256", "")).strip().lower()

    if not installer_url:
        installer_url = INSTALLER_DEFAULT_URL

    tmp_dir = Path(tempfile.mkdtemp(prefix="audioplayer_installer_"))
    try:
        installer_path = tmp_dir / "install.py"
        installer_bytes = _download_bytes(installer_url, timeout=20, label="install.py")
        _verify_sha256(installer_bytes, installer_sha256, "install.py")
        installer_path.write_bytes(installer_bytes)

        cmd = [sys.executable, str(installer_path), "--yes"]
        env = os.environ.copy()
        env["AUDIOPLAYER_TARGET_VERSION"] = remote_ver

        proc = subprocess.run(cmd, cwd=str(tmp_dir), env=env, check=False)
        if proc.returncode != 0:
            raise AudioPlayerError(
                f"install.py --yes が失敗しました (exit={proc.returncode})"
            )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def check_and_update(
    manifest_url: str = UPDATE_MANIFEST_URL,
    apply: bool = True,
    use_installer: bool = True,
) -> None:
    try:
        with urllib.request.urlopen(manifest_url, timeout=8) as resp:
            manifest = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise AudioPlayerError(f"更新情報の取得に失敗しました: {exc}") from exc

    if not isinstance(manifest, dict):
        raise AudioPlayerError("version.json の形式が不正です。")

    remote_ver = str(manifest.get("version", "")).strip()
    download_url = str(manifest.get("url", "")).strip()
    expected_sha256 = str(manifest.get("sha256", "")).strip().lower()

    if not remote_ver:
        raise AudioPlayerError("version.json に version がありません。")

    if parse_version(remote_ver) <= parse_version(APP_VERSION):
        print(f"[UPDATE] 最新版です (現在: v{APP_VERSION} / 最新: v{remote_ver})")
        return

    print(f"[UPDATE] 新バージョンが見つかりました: v{APP_VERSION} -> v{remote_ver}")
    if not apply:
        return

    if use_installer:
        _run_installer_from_manifest(manifest, remote_ver)
        print(f"[UPDATE] install.py --yes 経由で v{remote_ver} へ更新しました")
        return

    if not download_url:
        raise AudioPlayerError("version.json に url がありません。")

    new_bytes = _download_bytes(download_url, timeout=15, label="audio_player.py")
    _verify_sha256(new_bytes, expected_sha256, "audio_player.py")

    script_path = Path(__file__).resolve()
    backup_path = script_path.with_suffix(".py.bak")
    tmp_path = script_path.with_suffix(".py.tmp")

    try:
        if script_path.exists():
            backup_path.write_bytes(script_path.read_bytes())
        tmp_path.write_bytes(new_bytes)
        os.replace(tmp_path, script_path)
    except OSError as exc:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise AudioPlayerError(f"ファイル更新に失敗しました: {exc}") from exc

    print(f"[UPDATE] v{remote_ver} に更新しました (バックアップ: {backup_path.name})")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="AudioPlayer", description="Cross-platform CLI/TUI AudioPlayer"
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Audio file path, filename in current dir, or directory",
    )
    parser.add_argument("--play", action="store_true", help="Start or resume playback")
    parser.add_argument("--pause", action="store_true", help="Pause playback")
    parser.add_argument("--stop", action="store_true", help="Stop playback")
    parser.add_argument("--next", dest="next_track", action="store_true", help="Play next track")
    parser.add_argument("--prev", dest="prev_track", action="store_true", help="Play previous track")
    parser.add_argument("--loop", action="store_true", help="Enable loop playback")
    parser.add_argument(
        "--play-pos",
        metavar="TIME",
        help="Start playback position (e.g. 0:01:30 or 90)",
    )
    parser.add_argument(
        "--seek",
        metavar="DELTA",
        help="Relative seek in seconds (e.g. +10 or -5)",
    )
    parser.add_argument("--status", action="store_true", help="Show playback status")
    parser.add_argument("--check-backend", action="store_true", help="List available backends")
    parser.add_argument("-nogui", "--nogui", action="store_true", help="Run without text UI")
    parser.add_argument("--version", action="store_true", help="Show version")
    parser.add_argument("--check-update", action="store_true", help="Check for updates")
    parser.add_argument("--update", action="store_true", help="Download and apply latest update")
    return parser


def main() -> None:
    args = build_parser().parse_args()

    if args.version:
        print(f"AudioPlayer v{APP_VERSION}")
        return
    if args.check_backend:
        active = detect_backend()
        print(f"アクティブバックエンド: {active}")
        for cmd, found, seek in check_backends_report():
            mark = "OK" if found else "NO"
            print(f"  [{mark}] {cmd} ({seek})")
        return
    if args.check_update:
        check_and_update(apply=False)
        return
    if args.update:
        check_and_update(apply=True)
        return

    if not args.target:
        raise ValueError("オーディオファイルのパスを指定してください (例: AudioPlayer song.mp3)")

    audio_path, playlist = resolve_audio_target(args.target)

    if args.status:
        state = load_state(audio_path, playlist)
        _, alive = sync_state_liveness(audio_path, state, persist=False)
        print(
            json.dumps(
                {
                    **state,
                    "elapsed": round(current_elapsed(state), 2),
                    "alive": alive,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    if args.next_track:
        next_path, state = step_playlist(audio_path, playlist, 1)
        if not args.nogui:
            print(f"[NEXT] {next_path.name} ({state['backend']})")
        return

    if args.prev_track:
        prev_path, state = step_playlist(audio_path, playlist, -1)
        if not args.nogui:
            print(f"[PREV] {prev_path.name} ({state['backend']})")
        return

    if args.seek is not None:
        delta = parse_seek_delta(args.seek)
        state = do_seek(audio_path, delta, playlist)
        if not args.nogui:
            print(f"[SEEK {args.seek}] {audio_path.name} -> {fmt_time(state['elapsed'])}")
        return

    if args.stop:
        state = do_stop(audio_path, playlist)
        if not args.nogui:
            print(f"[STOP] {audio_path.name} ({state['backend']})")
        return

    if args.pause:
        state = do_pause(audio_path, playlist)
        if not args.nogui:
            print(f"[PAUSE] {audio_path.name} ({state['backend']})")
        return

    start_pos = parse_position_seconds(args.play_pos) if args.play_pos is not None else None
    loop_flag = True if args.loop else None

    if args.play or args.nogui:
        state = do_play(audio_path, playlist, start_pos=start_pos, loop=loop_flag)
        if not args.nogui:
            note = "" if (start_pos is None or state.get("seek_supported")) else " (seek非対応)"
            print(f"[PLAY] {audio_path.name} ({state['backend']}){note}")
        return

    interactive_tui(audio_path, playlist, start_pos=start_pos, loop=loop_flag)


if __name__ == "__main__":
    try:
        main()
    except AudioPlayerError as exc:
        sys.stderr.write(f"[ERROR] {exc}\n")
        sys.exit(exc.exit_code)
    except (FileNotFoundError, ValueError) as exc:
        sys.stderr.write(f"[INPUT ERROR] {exc}\n")
        sys.exit(2)
    except KeyboardInterrupt:
        sys.stderr.write("\n[INFO] 中断されました。\n")
        sys.exit(130)
    except Exception as exc:
        sys.stderr.write(f"[UNEXPECTED ERROR] {type(exc).__name__}: {exc}\n")
        sys.exit(1)
