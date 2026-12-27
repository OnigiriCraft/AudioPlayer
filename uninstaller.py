#!/usr/bin/env python3
"""Interactive text-wizard uninstaller for AudioPlayer (Windows / Termux / POSIX)."""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import sys
from pathlib import Path

if os.name == "nt" or sys.platform.startswith("win"):
    import winreg

BACKEND_CANDIDATES = (
    "termux-media-player",
    "ffplay",
    "cvlc",
    "afplay",
    "mpg123",
    "paplay",
)


class PermissionDeniedError(PermissionError):
    """All ユーザー向けの削除が権限不足で拒否されたときのエラー"""


def is_windows() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "") or "TERMUX_VERSION" in os.environ


def can_uninstall_for_all_users() -> tuple[bool, str]:
    if is_windows():
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception as exc:
            return False, f"管理者権限の確認に失敗しました ({exc})"
        return (
            (True, "管理者権限として実行されています。")
            if is_admin
            else (False, "管理者権限として実行されていません。")
        )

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
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = (
            Path(local_app_data) / "AudioPlayer"
            if local_app_data
            else Path.home() / "AppData" / "Local" / "AudioPlayer"
        )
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


def default_shell_profiles() -> list[Path]:
    candidates = [
        Path.home() / ".bashrc",
        Path.home() / ".bash_profile",
        Path.home() / ".zshrc",
        Path.home() / ".profile",
    ]
    existing = [p for p in candidates if p.exists()]
    return existing or [Path.home() / ".bashrc"]


def _normalize_windows_entry(entry: str) -> str:
    cleaned = entry.strip().strip('"')
    if not cleaned:
        return ""
    expanded = os.path.expandvars(cleaned)
    try:
        resolved = str(Path(expanded).resolve())
    except OSError:
        resolved = os.path.normpath(expanded)
    return os.path.normcase(resolved)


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


def remove_windows_user_path(bin_dirs: list[Path]) -> list[str]:
    if not is_windows() or not bin_dirs:
        return []

    targets = {_normalize_windows_entry(str(d)) for d in bin_dirs}
    removed: list[str] = []

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Environment",
            0,
            winreg.KEY_READ | winreg.KEY_WRITE,
        ) as key:
            try:
                raw_value, reg_type = winreg.QueryValueEx(key, "PATH")
            except FileNotFoundError:
                return []

            existing = str(raw_value or "")
            kept: list[str] = []
            for part in existing.split(";"):
                stripped = part.strip()
                if not stripped:
                    continue
                if _normalize_windows_entry(stripped) in targets:
                    removed.append(stripped)
                else:
                    kept.append(stripped)

            if not removed:
                return []

            new_value = ";".join(kept)
            store_type = (
                reg_type
                if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ)
                else winreg.REG_EXPAND_SZ
            )
            winreg.SetValueEx(key, "PATH", 0, store_type, new_value)

        _broadcast_environment_change()
    except FileNotFoundError:
        return []
    return removed


def remove_posix_profile_path(bin_dirs: list[Path]) -> list[Path]:
    if is_windows() or not bin_dirs:
        return []

    targets = {os.path.normpath(str(d)) for d in bin_dirs}
    updated_files: list[Path] = []

    for profile in default_shell_profiles():
        if not profile.is_file():
            continue
        lines = profile.read_text(encoding="utf-8").splitlines(keepends=True)
        new_lines: list[str] = []
        changed = False
        for line in lines:
            if "PATH" in line and any(t in line for t in targets):
                changed = True
                continue
            new_lines.append(line)
        if changed:
            profile.write_text("".join(new_lines), encoding="utf-8")
            updated_files.append(profile)

    return updated_files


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
        print("  y または n で入力してください。")


def collect_targets(
    scopes: list[str], extra_dir: Path | None = None
) -> tuple[list[Path], list[Path]]:
    files: list[Path] = []
    bin_dirs: list[Path] = []

    for scope in scopes:
        script_dest, wrapper_dest = default_paths(scope)
        candidates = [
            wrapper_dest,
            script_dest,
            script_dest.with_suffix(".py.bak"),
            script_dest.with_suffix(".py.tmp"),
        ]
        if extra_dir is not None:
            custom_script = extra_dir / "audio_player.py"
            custom_wrapper = extra_dir / (
                "AudioPlayer.cmd" if is_windows() else "AudioPlayer"
            )
            candidates.extend(
                [
                    custom_wrapper,
                    custom_script,
                    custom_script.with_suffix(".py.bak"),
                    custom_script.with_suffix(".py.tmp"),
                ]
            )
            if extra_dir not in bin_dirs:
                bin_dirs.append(extra_dir)

        for path in candidates:
            if path.exists() and path not in files:
                files.append(path)
        if wrapper_dest.parent not in bin_dirs:
            bin_dirs.append(wrapper_dest.parent)

    return files, bin_dirs


def prune_empty_dirs(scopes: list[str], extra_dir: Path | None = None) -> list[Path]:
    removed_dirs: list[Path] = []
    candidates: list[Path] = []

    for scope in scopes:
        script_dest, wrapper_dest = default_paths(scope)
        candidates.append(wrapper_dest.parent)
        candidates.append(script_dest.parent)
        if is_windows():
            base = (
                script_dest.parent.parent
                if script_dest.parent.name == "bin"
                else script_dest.parent
            )
            candidates.append(base)

    if extra_dir is not None:
        candidates.append(extra_dir)

    for d in dict.fromkeys(candidates):
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
                removed_dirs.append(d)
        except OSError:
            pass
    return removed_dirs


def perform_uninstall(
    scopes: list[str],
    remove_path: bool = True,
    clean_empty_dirs: bool = True,
    extra_dir: Path | None = None,
    yes: bool = False,
) -> None:
    if "All" in scopes:
        allowed, reason = can_uninstall_for_all_users()
        if not allowed:
            raise PermissionDeniedError(
                f"All ユーザー向けの削除は権限不足のため実行できません。 ({reason})"
            )

    files, bin_dirs = collect_targets(scopes, extra_dir=extra_dir)
    if not files:
        print("削除対象が見つかりませんでした。")
        return

    print("\n削除対象:")
    for f in files:
        print(f"  - {f}")
    if remove_path:
        if is_windows():
            print(r"PATH 登録解除: HKCU\Environment (PATH)")
        else:
            print(
                "PATH 登録解除: "
                + ", ".join(str(p) for p in default_shell_profiles())
            )

    if not yes and not ask_yes_no("本当に削除しますか？", default=False):
        print("キャンセルしました。")
        return

    print("\n[1/3] 本体・ラッパー削除中...")
    for f in files:
        if f.is_dir():
            shutil.rmtree(f)
        else:
            f.unlink()
        print(f"  削除: {f}")

    print("[2/3] PATH 登録解除中...")
    if remove_path:
        if is_windows():
            removed_entries = remove_windows_user_path(bin_dirs)
            if removed_entries:
                print(
                    r"  HKCU\Environment から解除: "
                    + ", ".join(removed_entries)
                )
            else:
                print(r"  HKCU\Environment に該当エントリはありませんでした。")
        else:
            updated = remove_posix_profile_path(bin_dirs)
            if updated:
                for p in updated:
                    print(f"  更新: {p} (反映: source {p})")
            else:
                print("  シェル設定ファイルに該当 PATH 行はありませんでした。")
    else:
        print("  スキップしました。")

    print("[3/3] 空ディレクトリ整理中...")
    if clean_empty_dirs:
        removed_dirs = prune_empty_dirs(scopes, extra_dir=extra_dir)
        for d in removed_dirs:
            print(f"  削除: {d}")
    else:
        print("  スキップしました。")

    print("\n[完了] AudioPlayer のアンインストールが完了しました。")


def run_wizard(extra_dir: Path | None = None) -> None:
    backends = [cmd for cmd in BACKEND_CANDIDATES if shutil.which(cmd)]
    can_all, reason = can_uninstall_for_all_users()

    print("=" * 56)
    print("  質問1: AudioPlayer アンインストーラーへようこそ")
    print("=" * 56)
    print("  使える入力: N（次へ）/ e（終了）")
    step1 = ask_choice("  選択してください [N/e]: ", ["N", "e"])
    if step1 == "e":
        print("  終了しました。")
        return

    print("\n" + "=" * 56)
    print("  質問2: どのスコープを削除しますか？")
    print("=" * 56)
    if can_all:
        print(f"  権限チェック: Current / All / Both 選択可能 ({reason})")
        choice = ask_choice(
            "  入力してください [Current/All/Both]: ",
            ["Current", "All", "Both"],
        )
        scopes = ["Current", "All"] if choice == "Both" else [choice]
    else:
        print(f"  権限チェック: Current のみ使用可能 ({reason})")
        raw = input("  入力してください [Current]: ").strip()
        if raw.lower() in ("all", "both"):
            raise PermissionDeniedError(
                f"All ユーザー向けの削除は権限不足のため実行できません。 ({reason})"
            )
        scopes = ["Current"]

    print("\n" + "=" * 56)
    print("  質問3: PATH の登録も解除しますか？")
    print("=" * 56)
    remove_path = ask_yes_no(
        "  PATH から AudioPlayer 用ディレクトリを解除しますか？", default=True
    )

    print("\n" + "=" * 56)
    print("  質問4: 空になったディレクトリも削除しますか？")
    print("=" * 56)
    clean_empty_dirs = ask_yes_no("  空の配置フォルダを整理しますか？", default=True)

    files, _ = collect_targets(scopes, extra_dir=extra_dir)
    print("\n" + "=" * 56)
    print("  質問5: 削除内容の確認")
    print("=" * 56)
    print(f"  検出バックエンド : {', '.join(backends) if backends else 'なし'}")
    print(f"  対象スコープ     : {', '.join(scopes)}")
    print(f"  対象ファイル数   : {len(files)}")
    print(f"  PATH 解除        : {'する' if remove_path else 'しない'}")
    print(f"  空フォルダ整理   : {'する' if clean_empty_dirs else 'しない'}")

    if not ask_yes_no("  この内容でアンインストールしますか？", default=False):
        print("  キャンセルしました。")
        return

    perform_uninstall(
        scopes=scopes,
        remove_path=remove_path,
        clean_empty_dirs=clean_empty_dirs,
        extra_dir=extra_dir,
        yes=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Interactive AudioPlayer Uninstaller"
    )
    parser.add_argument(
        "--scope",
        choices=("Current", "All", "Both"),
        default="Current",
        help="Target scope in --yes mode",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="Optional custom install/bin directory to clean up as well",
    )
    parser.add_argument(
        "--yes", action="store_true", help="Non-interactive uninstall"
    )
    parser.add_argument(
        "--keep-path", action="store_true", help="Keep PATH entries"
    )
    parser.add_argument(
        "--keep-dirs", action="store_true", help="Keep empty directories"
    )
    args = parser.parse_args()

    try:
        if args.yes:
            scopes = ["Current", "All"] if args.scope == "Both" else [args.scope]
            perform_uninstall(
                scopes=scopes,
                remove_path=not args.keep_path,
                clean_empty_dirs=not args.keep_dirs,
                extra_dir=args.dir,
                yes=True,
            )
            return

        run_wizard(extra_dir=args.dir)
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
