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

if os.name == "nt" or sys.platform.startswith("win"):
    import winreg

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


def default_shell_profile() -> Path:
    bashrc = Path.home() / ".bashrc"
    if bashrc.exists() or is_termux() or os.name == "posix":
        return bashrc
    return Path.home() / ".profile"


def _normalize_path_entry(entry: str) -> str:
    cleaned = entry.strip().strip('"')
    if not cleaned:
        return ""
    if is_windows():
        return os.path.normcase(os.path.normpath(cleaned))
    return os.path.normpath(cleaned)


def _read_windows_user_path() -> tuple[str, int]:
    if not is_windows():
        return "", 0
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ
        ) as key:
            val, reg_type = winreg.QueryValueEx(key, "PATH")
            return str(val or ""), int(reg_type)
    except FileNotFoundError:
        return "", winreg.REG_EXPAND_SZ


def is_in_path(bin_dir: Path, extra_user_path: str = "") -> bool:
    target = _normalize_path_entry(str(bin_dir))
    if not target:
        return False
    entries = os.environ.get("PATH", "").split(os.pathsep)
    if extra_user_path:
        sep = ";" if is_windows() else os.pathsep
        entries.extend(extra_user_path.split(sep))
    return any(_normalize_path_entry(e) == target for e in entries)


def _broadcast_environment_change() -> None:
    if not is_windows():
        return
    HWND_BROADCAST = 0xFFFF
    WM_SETTINGCHANGE = 0x001A
    SMTO_ABORTIFHUNG = 0x0002
    result = ctypes.c_ulong()
    ctypes.windll.user32.SendMessageTimeoutW(
        HWND_BROADCAST,
        WM_SETTINGCHANGE,
        0,
        "Environment",
        SMTO_ABORTIFHUNG,
        5000,
        ctypes.byref(result),
    )


def register_windows_user_path(bin_dir: Path) -> bool:
    if not is_windows():
        return False

    bin_str = str(bin_dir.resolve())
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Environment",
        0,
        winreg.KEY_READ | winreg.KEY_WRITE,
    ) as key:
        try:
            raw_value, reg_type = winreg.QueryValueEx(key, "PATH")
        except FileNotFoundError:
            raw_value, reg_type = "", winreg.REG_EXPAND_SZ

        existing = str(raw_value or "")
        if is_in_path(bin_dir, existing):
            return False

        parts = [p for p in existing.split(";") if p.strip()]
        parts.append(bin_str)
        new_value = ";".join(parts)
        store_type = (
            reg_type
            if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ)
            else winreg.REG_EXPAND_SZ
        )
        winreg.SetValueEx(key, "PATH", 0, store_type, new_value)

    _broadcast_environment_change()
    return True


def register_posix_profile_path(bin_dir: Path, profile_path: Path) -> bool:
    bin_str = str(bin_dir)
    export_line = f'export PATH="{bin_str}:$PATH"'
    existing = profile_path.read_text(encoding="utf-8") if profile_path.exists() else ""
    if export_line in existing or bin_str in existing:
        return False

    profile_path.parent.mkdir(parents=True, exist_ok=True)
    with profile_path.open("a", encoding="utf-8") as f:
        if existing and not existing.endswith("\n"):
            f.write("\n")
        f.write(f"{export_line}\n")
    return True


def apply_path_registration(bin_dir: Path, profile_path: Path) -> tuple[bool, str]:
    if is_windows():
        changed = register_windows_user_path(bin_dir)
        if changed:
            return True, "ユーザー環境変数 PATH (HKCU\\Environment) に登録しました。新しいターミナルを開き直してください。"
        return False, "ユーザー環境変数 PATH に既に登録済みです。"

    changed = register_posix_profile_path(bin_dir, profile_path)
    if changed:
        return True, f"{profile_path} に登録しました。反映: source {profile_path}"
    return False, f"{profile_path} に既に登録済みです。"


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
    register_path: bool = False,
    profile_path: Path | None = None,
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

    bin_dir = wrapper_dest.parent
    target_profile = profile_path or default_shell_profile()
    path_updated = False
    path_message = ""

    if register_path:
        path_updated, path_message = apply_path_registration(bin_dir, target_profile)

    print("\n[完了] AudioPlayer のインストールが完了しました。")
    print(f"  対象       : {scope}")
    print(f"  本体       : {script_dest}")
    print(f"  コマンド   : {wrapper_dest}")
    if register_path:
        print(f"  PATH登録   : {path_message}")

    user_path_extra = _read_windows_user_path()[0] if is_windows() else ""
    if not path_updated and not is_in_path(bin_dir, user_path_extra):
        print("\n[PATH案内] PATH に入ってないため、実行ができません。パスを追加してください:")
        if is_windows():
            print(f'  setx PATH "%PATH%;{bin_dir}"')
        else:
            print(f'  echo \'export PATH="{bin_dir}:$PATH"\' >> {target_profile}')
            print(f"  source {target_profile}")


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
        if raw_scope.lower() in ("all", "alluser", "allusers", "all_user", "all_users"):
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

    # 質問6: PATH 登録の確認
    print("\n" + "=" * 56)
    print("  質問6: パスを登録しますか？")
    print("=" * 56)
    bin_dir = wrapper_dest.parent
    user_path_extra = _read_windows_user_path()[0] if is_windows() else ""
    already_in_path = is_in_path(bin_dir, user_path_extra)
    profile_path = Path(r"HKCU\Environment") if is_windows() else default_shell_profile()

    if already_in_path:
        print(f"  すでに PATH に含まれています: {bin_dir}")
        register_path = False
    else:
        target_desc = "ユーザー環境変数 PATH (HKCU\\Environment)" if is_windows() else str(profile_path)
        print(f"  対象ディレクトリ : {bin_dir}")
        print(f"  登録先           : {target_desc}")
        register_path = ask_yes_no("  PATH に登録しますか？", default=True)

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
    if already_in_path:
        print("  PATH登録         : スキップ（登録済み）")
    else:
        print(f"  PATH登録         : {'する' if register_path else 'しない'} ({profile_path})")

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
        register_path=register_path,
        profile_path=profile_path,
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
    parser.add_argument("--no-path", action="store_true", help="Skip automatic PATH registration in --yes mode")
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
                register_path=not args.no_path,
                profile_path=default_shell_profile(),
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
