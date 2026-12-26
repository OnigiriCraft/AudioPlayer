#!/usr/bin/env python3
"""Interactive text-wizard installer for AudioPlayer."""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import stat
import sys
import urllib.request
from pathlib import Path

RAW_SCRIPT_URL = (
    "https://raw.githubusercontent.com/OnigiriCraft/AudioPlayer/main/audio_player.py"
)

BACKEND_CANDIDATES = (
    "termux-media-player",
    "ffplay",
    "cvlc",
    "afplay",
    "mpg123",
    "paplay",
)


class PermissionDeniedError(PermissionError):
    """All ユーザー向けインストールが権限不足で拒否されたときのエラー"""


def is_windows() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "") or "TERMUX_VERSION" in os.environ


def can_install_for_all_users() -> tuple[bool, str]:
    if is_windows():
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception as exc:
            return False, f"管理者権限の確認に失敗しました ({exc})"
        return (True, "管理者権限として実行されています。") if is_admin else (False, "管理者権限として実行されていません。")

    if is_termux():
        return False, "Termux 環境では全ユーザー配置は非対応です。"

    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid) and geteuid() == 0:
        return True, "root 権限として実行されています。"
    return False, "root 権限として実行されていません。"


def default_paths(scope: str) -> tuple[Path, Path]:
    scope_norm = scope.lower()
    if is_windows():
        if scope_norm == "all":
            base = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "AudioPlayer"
            return base / "audio_player.py", base / "bin" / "AudioPlayer.cmd"
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "AudioPlayer"
        return base / "audio_player.py", base / "bin" / "AudioPlayer.cmd"

    if scope_norm == "all":
        return (
            Path("/usr/local/share/audio_player/audio_player.py"),
            Path("/usr/local/bin/AudioPlayer"),
        )

    return (
        Path.home() / ".local" / "share" / "audio_player" / "audio_player.py",
        Path.home() / ".local" / "bin" / "AudioPlayer",
    )


def ask_choice(prompt: str, choices: list[str]) -> str:
    lower_map = {c.lower(): c for c in choices}
    while True:
        raw = input(prompt).strip()
        key = raw.lower()
        if key in lower_map:
            return lower_map[key]
        print(f"  入力できるのは {', '.join(choices)} です。")


def ask_yes_no(question: str, default: bool = False) -> bool:
    hint = "y/N" if not default else "Y/n"
    while True:
        ans = input(f"{question} [{hint}]: ").strip().lower()
        if not ans:
            return default
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False
        print("　返答が無効です。 y か n で答えてください。")


def ask_text(question: str, default: str) -> str:
    ans = input(f"{question} [{default}]: ").strip()
    return ans or default


def detect_backends() -> list[str]:
    return [cmd for cmd in BACKEND_CANDIDATES if shutil.which(cmd)]


def fetch_source(source_mode: str, url: str) -> bytes:
    local_file = Path(__file__).resolve().parent / "audio_player.py"
    if source_mode == "local":
        if not local_file.is_file():
            raise FileNotFoundError(f"同梱の audio_player.py が見つかりませんでした: {local_file}")
        return local_file.read_bytes()
    with urllib.request.urlopen(url, timeout=15) as resp:
        return resp.read()


def perform_install(
    scope: str,
    source_mode: str,
    url: str,
    script_dest: Path,
    wrapper_dest: Path,
    make_backup: bool = True,
) -> None:
    if scope == "All":
        allowed, reason = can_install_for_all_users()
        if not allowed:
            raise PermissionDeniedError(
                f"All ユーザーへのインストールは権限不足の為、配置できません。 ({reason})"
            )

    print("\n[1/3] ソース取得中...")
    data = fetch_source(source_mode, url)

    script_dest.parent.mkdir(parents=True, exist_ok=True)
    wrapper_dest.parent.mkdir(parents=True, exist_ok=True)

    if make_backup and script_dest.exists():
        bak = script_dest.with_suffix(".py.bak")
        shutil.copy2(script_dest, bak)
        print(f"  バックアップを作成しました: {bak}")

    print("[2/3] 本体配置中...")
    tmp = script_dest.with_suffix(".py.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, script_dest)

    print("[3/3] コマンドラッパー作成中...")
    if is_windows():
        wrapper_dest.write_text(
            f'@echo off\r\npython "{script_dest}" %*\r\n', encoding="utf-8"
        )
    else:
        py_exe = shutil.which("python3") or shutil.which("python") or "python3"
        wrapper_dest.write_text(
            f'#!/usr/bin/env sh\nexec "{py_exe}" "{script_dest}" "$@"\n',
            encoding="utf-8",
        )
        mode = wrapper_dest.stat().st_mode
        wrapper_dest.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    print("\n[完了] AudioPlayer のインストールが完了しました。")
    print(f"  対象       : {scope}")
    print(f"  本体       : {script_dest}")
    print(f"  コマンド   : {wrapper_dest}")

    bin_dir = str(wrapper_dest.parent)
    if bin_dir not in os.environ.get("PATH", "").split(os.pathsep):
        print("\n[PATH案内] PATH に入ってないため、実行ができません。パスを追加してください:")
        if is_windows():
            print(f'  setx PATH "%PATH%;{bin_dir}"')
        else:
            print(f'  echo \'export PATH="{bin_dir}:$PATH"\' >> ~/.bashrc')
            print("  source ~/.bashrc")


def run_wizard(args: argparse.Namespace) -> None:
    local_file = Path(__file__).resolve().parent / "audio_player.py"
    backends = detect_backends()
    can_all, reason = can_install_for_all_users()

    # 質問1: ようこそ
    print("=" * 56)
    print("  質問1: AudioPlayer インストーラーへようこそ")
    print("=" * 56)
    print("  使える入力: N（次へ）/ e（終了）")
    step1 = ask_choice("  選択してください [N/e]: ", ["N", "e"])
    if step1 == "e":
        print("  終了しました。")
        return

    # 質問2: 対象ユーザー
    print("\n" + "=" * 56)
    print("  質問2: どのユーザーにインストールをしますか？")
    print("=" * 56)
    if can_all:
        print(f"  権限チェック: All / Current 両方許可されてます ({reason})")
        raw_scope = ask_choice("  入力してください [All/Current]: ", ["All", "Current"])
        scope = "All" if raw_scope.lower() == "all" else "Current"
    else:
        print(f"  権限チェック: Current のみ使用できます。 ({reason})")
        raw_scope = input("  入力してください [Current]: ").strip()
        if raw_scope.lower() == "all":
            raise PermissionDeniedError(
                f"権限不足エラー: All は使用できません ({reason})"
            )
        if raw_scope.lower() not in ("", "current"):
            print("  Current として進めます。")
        scope = "Current"

    # 質問3: ソース取得元
    print("\n" + "=" * 56)
    print("  質問3: ソース取得元を選択してください")
    print("=" * 56)
    print(f"  [1] 同梱の audio_player.py ({'あり' if local_file.is_file() else 'なし'})")
    print(f"  [2] GitHub raw URL ({args.url})")
    src_choice = ask_choice("  選択してください。 [1/2]: ", ["1", "2"])
    source_mode = "local" if src_choice == "1" else "remote"
    source_url = args.url
    if source_mode == "remote":
        source_url = ask_text("  GitHub raw URL を確認してください。", args.url)

    # 質問4: インストール先ディレクトリ
    print("\n" + "=" * 56)
    print("  質問4: インストール先ディレクトリ")
    print("=" * 56)
    default_script, default_wrapper = default_paths(scope)
    default_dir = str(default_script.parent)
    chosen_dir = Path(
        ask_text("  配置先ディレクトリ (Enterで既定値)", default_dir)
    ).expanduser()
    script_dest = chosen_dir / "audio_player.py"
    wrapper_dest = (
        default_wrapper
        if chosen_dir == default_script.parent
        else chosen_dir / ("AudioPlayer.cmd" if is_windows() else "AudioPlayer")
    )

    make_backup = True
    if script_dest.exists():
        make_backup = ask_yes_no(
            "  既存ファイルが存在しているようです。.bak にバックアップをしますか？", default=True
        )

    # 質問5: 実行確認
    print("\n" + "=" * 56)
    print("  質問5: 実行内容の確認")
    print("=" * 56)
    print(
        f"  検出バックエンド : {', '.join(backends) if backends else 'なし (simulated)'}"
    )
    print(f"  対象ユーザー     : {scope}")
    print(
        f"  ソース取得元     : {'ローカル (' + str(local_file) + ')' if source_mode == 'local' else source_url}"
    )
    print(f"  インストール先   : {script_dest}")
    print(f"  コマンドラッパー : {wrapper_dest}")

    if not ask_yes_no("  この内容でインストールをしますか？", default=False):
        print("  キャンセルしました。")
        return

    perform_install(
        scope=scope,
        source_mode=source_mode,
        url=source_url,
        script_dest=script_dest,
        wrapper_dest=wrapper_dest,
        make_backup=make_backup,
    )


def uninstall_app(yes: bool) -> None:
    targets: list[Path] = []
    for scope in ("Current", "All"):
        script_dest, wrapper_dest = default_paths(scope)
        targets.extend([wrapper_dest, script_dest, script_dest.with_suffix(".py.bak")])

    existing = [t for t in targets if t.exists()]
    if not existing:
        print("消す対象が見つかりませんでした。")
        return

    print("削除対象:")
    for t in existing:
        print(f"  - {t}")

    if not yes and not ask_yes_no("本当に削除しますか？", default=False):
        print("キャンセルしました。")
        return

    for t in existing:
        t.unlink()
        print(f"  削除: {t}")
    print("アンインストールが完了しました。")


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactive AudioPlayer Installer")
    parser.add_argument("--url", default=RAW_SCRIPT_URL, help="GitHub raw audio_player.py URL")
    parser.add_argument("--yes", action="store_true", help="Non-interactive install with defaults")
    parser.add_argument("--uninstall", action="store_true", help="Uninstall AudioPlayer")
    args = parser.parse_args()

    try:
        if args.uninstall:
            uninstall_app(yes=args.yes)
            return

        if args.yes:
            local_file = Path(__file__).resolve().parent / "audio_player.py"
            source_mode = "local" if local_file.is_file() else "remote"
            script_dest, wrapper_dest = default_paths("Current")
            perform_install(
                scope="Current",
                source_mode=source_mode,
                url=args.url,
                script_dest=script_dest,
                wrapper_dest=wrapper_dest,
                make_backup=True,
            )
            return

        run_wizard(args)
    except PermissionDeniedError as exc:
        sys.stderr.write(f"[PERMISSION ERROR] {exc}\n")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.stderr.write("\n[CANCEL] 中断されました。\n")
        sys.exit(130)
    except Exception as exc:
        sys.stderr.write(f"[ERROR] {exc}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
