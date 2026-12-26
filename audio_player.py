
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
import time
import urllib.request
from pathlib import Path

APP_VERSION = "1.0.0"
UPDATE_MANIFEST_URL = (
    "https://raw.githubusercontent.com/OnigiriCraft/AudioPlayer/main/version.json"
)

STATE_DIR = Path.home() / ".audio_player"
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus", ".wma"}
SEEKABLE_BACKENDS = {"ffplay", "cvlc"}


class AudioPlayerError(Exception):
    """ユーザー向けメッセージと終了コードを持つ実行時エラー"""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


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
        raise ValueError("再生位置が空です。")

    parts = raw.split(":")
    if len(parts) == 1:
        val = float(parts[0])
    elif len(parts) == 2:
        minutes = int(parts[0])
        seconds = float(parts[1])
        if minutes < 0:
            raise ValueError("分は0以上で指定してください。")
        val = minutes * 60 + seconds
    elif len(parts) == 3:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = float(parts[2])
        if hours < 0 or minutes < 0:
            raise ValueError("時・分は0以上で指定してください。")
        val = hours * 3600 + minutes * 60 + seconds
    else:
        raise ValueError(f"非対応の再生位置フォーマットです: {pos}")

    if not (val == val and val != float("inf")):
        raise ValueError("再生位置の数値が不正です。")
    if val < 0:
        raise ValueError("再生位置は0以上で指定してください。")
    return val


def resolve_audio_path(target: str) -> Path:
    p = Path(target).expanduser()
    if p.is_file():
        return p.resolve()

    cwd_candidate = (Path.cwd() / target).resolve()
    if cwd_candidate.is_file():
        return cwd_candidate

    if p.is_dir():
        files = sorted(
            [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS],
            key=lambda x: x.name.lower(),
        )
        if files:
            return files[0].resolve()
        raise FileNotFoundError(f"ディレクトリ内にオーディオファイルが見つかりません: {p}")

    raise FileNotFoundError(f"オーディオファイルが見つかりません: {target}")


def state_file_for(audio_path: Path) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(str(audio_path).encode("utf-8")).hexdigest()[:16]
    return STATE_DIR / f"session_{digest}.json"


def default_state(audio_path: Path) -> dict:
    return {
        "file": str(audio_path),
        "pid": None,
        "backend": None,
        "status": "stopped",  # playing | paused | stopped | error
        "elapsed": 0.0,
        "duration": 180.0,
        "seek_supported": False,
        "updated_at": time.time(),
    }


def load_state(audio_path: Path) -> dict:
    sf = state_file_for(audio_path)
    if sf.exists():
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {**default_state(audio_path), **data}
        except (OSError, json.JSONDecodeError):
            pass
    return default_state(audio_path)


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


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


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
    if os.name == "nt":
        return "powershell"
    for cmd in ("ffplay", "cvlc", "mpg123", "paplay"):
        if shutil.which(cmd):
            return cmd
    return "simulated"


def _popen_detached(args: list[str], backend_name: str) -> int:
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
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
            subprocess.run(
                ["termux-media-player", "stop"], capture_output=True, check=False
            )
            res = subprocess.run(
                ["termux-media-player", "play", str(audio_path)],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise AudioPlayerError(
                f"termux-media-player の実行に失敗しました: {exc}"
            ) from exc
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
            subprocess.run(
                ["termux-media-player", "stop"], capture_output=True, check=False
            )
        except OSError:
            pass
    if is_pid_alive(pid):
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
            subprocess.run(
                ["termux-media-player", "pause"], capture_output=True, check=False
            )
        except OSError:
            pass
    elif is_pid_alive(pid) and hasattr(signal, "SIGSTOP"):
        try:
            os.kill(pid, signal.SIGSTOP)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            sys.stderr.write(f"[WARN] 一時停止シグナル送信に失敗しました: {exc}\n")


def resume_player_process(state: dict) -> None:
    backend = state.get("backend")
    pid = state.get("pid")
    if backend == "termux":
        try:
            subprocess.run(
                ["termux-media-player", "resume"], capture_output=True, check=False
            )
        except OSError:
            pass
    elif is_pid_alive(pid) and hasattr(signal, "SIGCONT"):
        try:
            os.kill(pid, signal.SIGCONT)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            sys.stderr.write(f"[WARN] 再開シグナル送信に失敗しました: {exc}\n")


def do_play(audio_path: Path, start_pos: float | None = None) -> dict:
    state = load_state(audio_path)
    backend = detect_backend()

    if (
        start_pos is None
        and state.get("status") == "paused"
        and state.get("backend") == backend
    ):
        resume_player_process(state)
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
            "seek_supported": backend in SEEKABLE_BACKENDS,
        }
    )
    save_state(audio_path, state)
    return state


def do_pause(audio_path: Path) -> dict:
    state = load_state(audio_path)
    now = time.time()
    if state.get("status") == "playing":
        elapsed = float(state.get("elapsed", 0.0)) + max(
            0.0, now - float(state.get("updated_at", now))
        )
        state["elapsed"] = min(float(state.get("duration", 180.0)), elapsed)
        pause_player_process(state)
        state["status"] = "paused"
        save_state(audio_path, state)
    return state


def do_stop(audio_path: Path) -> dict:
    state = load_state(audio_path)
    stop_player_process(state)
    state["status"] = "stopped"
    state["elapsed"] = 0.0
    save_state(audio_path, state)
    return state


def fmt_time(sec: float) -> str:
    s = max(0, int(sec))
    h = s // 3600
    m = (s % 3600) // 60
    rem = s % 60
    if h > 0:
        return f"{h}:{m:02d}:{rem:02d}"
    return f"{m:02d}:{rem:02d}"


def render_ui(audio_path: Path, state: dict) -> None:
    now = time.time()
    elapsed = float(state.get("elapsed", 0.0))
    if state.get("status") == "playing":
        elapsed += max(0.0, now - float(state.get("updated_at", now)))
    duration = max(1.0, float(state.get("duration", 180.0)))
    elapsed = min(elapsed, duration)

    ratio = elapsed / duration
    bar_width = 34
    filled = int(ratio * bar_width)
    bar = "#" * filled + "-" * (bar_width - filled)

    sys.stdout.write("\033[2J\033[H")
    print("+--------------------------------------------------+")
    print("|                 AudioPlayer TUI                  |")
    print("+--------------------------------------------------+")
    print(f"  File    : {audio_path.name}")
    print(
        f"  Status  : {str(state.get('status', 'stopped')).upper()}  "
        f"(backend: {state.get('backend', 'none')})"
    )
    print(f"  [{bar}] {fmt_time(elapsed)} / {fmt_time(duration)}")
    print("+--------------------------------------------------+")
    print("|  [P] 再生 / 再開    [H] 一時停止    [S] 停止     |")
    print("|  [Q] 終了 (再生維持)                              |")
    print("+--------------------------------------------------+")
    sys.stdout.flush()


def interactive_tui(audio_path: Path, start_pos: float | None = None) -> None:
    do_play(audio_path, start_pos=start_pos)

    old_settings = None
    fd = sys.stdin.fileno()
    is_tty = sys.stdin.isatty() and os.name != "nt"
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
            state = load_state(audio_path)
            render_ui(audio_path, state)
            if is_tty:
                rlist, _, _ = select.select([sys.stdin], [], [], 0.25)
                if rlist:
                    ch = sys.stdin.read(1).lower()
                    if ch == "p":
                        do_play(audio_path)
                    elif ch == "h":
                        do_pause(audio_path)
                    elif ch == "s":
                        do_stop(audio_path)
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


def check_and_update(
    manifest_url: str = UPDATE_MANIFEST_URL, apply: bool = True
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

    if not remote_ver or not download_url:
        raise AudioPlayerError(
            "version.json に version または url がありません。"
        )

    if parse_version(remote_ver) <= parse_version(APP_VERSION):
        print(f"[UPDATE] 最新版です (現在: v{APP_VERSION} / 最新: v{remote_ver})")
        return

    print(f"[UPDATE] 新バージョンがあります: v{APP_VERSION} -> v{remote_ver}")
    if not apply:
        return

    try:
        with urllib.request.urlopen(download_url, timeout=15) as resp:
            new_bytes = resp.read()
    except Exception as exc:
        raise AudioPlayerError(f"最新版のダウンロードに失敗しました: {exc}") from exc

    if expected_sha256:
        actual = hashlib.sha256(new_bytes).hexdigest().lower()
        if actual != expected_sha256:
            raise AudioPlayerError(
                f"SHA-256 が一致しません (期待: {expected_sha256}, 実際: {actual})"
            )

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
        raise AudioPlayerError(f"ファイルの更新に失敗しました: {exc}") from exc

    print(f"[UPDATE] v{remote_ver} に更新しました (バックアップ: {backup_path.name})")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="AudioPlayer", description="Text-based AudioPlayer"
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Audio file path, filename in current dir, or directory",
    )
    parser.add_argument("--play", action="store_true", help="Start or resume playback")
    parser.add_argument("--pause", action="store_true", help="Pause playback")
    parser.add_argument("--stop", action="store_true", help="Stop playback")
    parser.add_argument(
        "--play-pos",
        metavar="TIME",
        help="Start playback position (e.g. 0:01:30 or 90)",
    )
    parser.add_argument(
        "-nogui", "--nogui", action="store_true", help="Run without text UI"
    )
    parser.add_argument("--version", action="store_true", help="Show version")
    parser.add_argument(
        "--check-update", action="store_true", help="Check for updates"
    )
    parser.add_argument(
        "--update", action="store_true", help="Download and apply latest update"
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()

    if args.version:
        print(f"AudioPlayer v{APP_VERSION}")
        return
    if args.check_update:
        check_and_update(apply=False)
        return
    if args.update:
        check_and_update(apply=True)
        return

    if not args.target:
        raise ValueError(
            "オーディオファイルのパスを指定してください (例: AudioPlayer song.mp3)"
        )

    audio_path = resolve_audio_path(args.target)
    start_pos = (
        parse_position_seconds(args.play_pos) if args.play_pos is not None else None
    )

    if args.stop:
        state = do_stop(audio_path)
        if not args.nogui:
            print(f"[STOP] {audio_path.name} ({state['backend']})")
        return

    if args.pause:
        state = do_pause(audio_path)
        if not args.nogui:
            print(f"[PAUSE] {audio_path.name} ({state['backend']})")
        return

    if args.play:
        state = do_play(audio_path, start_pos=start_pos)
        if not args.nogui:
            note = (
                ""
                if (start_pos is None or state.get("seek_supported"))
                else " (seek未対応バックエンド)"
            )
            print(f"[PLAY] {audio_path.name} ({state['backend']}){note}")
        return

    if args.nogui:
        state = do_play(audio_path, start_pos=start_pos)
        note = (
            ""
            if (start_pos is None or state.get("seek_supported"))
            else " (seek未対応バックエンド)"
        )
        print(f"[PLAY] {audio_path.name} ({state['backend']}){note}")
        return

    interactive_tui(audio_path, start_pos=start_pos)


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
