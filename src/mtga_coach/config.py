"""MTGA 路径自动发现与运行时配置模块。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class MtgaPaths:
    """MTGA 本地资源与日志路径集合。"""

    install_dir: Path | None
    official_card_db: Path | None
    client_loc_db: Path | None
    extras_card_db: Path | None
    active_log_path: Path | None
    available_logs: tuple[Path, ...]


def _candidate_install_dirs() -> list[Path]:
    """返回常见的 MTGA 安装目录候选列表。"""
    env_dir = os.environ.get("MTGA_INSTALL_DIR")
    if env_dir:
        return [Path(env_dir).expanduser()]

    candidates = [Path.cwd()]
    if os.name == "nt":
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        steam_root = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        candidates.extend(
            [
                steam_root / "Steam" / "steamapps" / "common" / "MTGA",
                program_files / "Wizards of the Coast" / "MTGA",
            ]
        )
        candidates.extend(
            Path(f"{drive}:/SteamLibrary/steamapps/common/MTGA") for drive in "CDEFGH"
        )
    return candidates


def _pick_latest(paths: list[Path]) -> Path | None:
    """从有效文件列表中挑选最近修改的文件。"""
    existing = [p for p in paths if p.is_file()]
    if not existing:
        return None
    existing.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return existing[0]


def discover_mtga_paths(
    install_dir_override: str | Path | None = None,
    log_path_override: str | Path | None = None,
) -> MtgaPaths:
    """自动发现 MTGA 安装目录、官方卡牌库、汉化扩展库与最新日志文件。

    参数:
        install_dir_override: 可选的 MTGA 安装目录覆盖路径。
        log_path_override: 可选的日志文件路径覆盖。

    返回:
        包含各项已发现本地路径的 MtgaPaths 对象。
    """
    install_dir: Path | None = None
    search_dirs = (
        [Path(install_dir_override)] if install_dir_override else _candidate_install_dirs()
    )
    for candidate in search_dirs:
        if (candidate / "MTGA_Data").is_dir():
            install_dir = candidate
            break

    official_card_db: Path | None = None
    client_loc_db: Path | None = None
    extras_card_db: Path | None = None
    log_candidates: list[Path] = []

    if install_dir:
        raw_dir = install_dir / "MTGA_Data" / "Downloads" / "Raw"
        if raw_dir.is_dir():
            official_card_db = _pick_latest(list(raw_dir.glob("Raw_CardDatabase_*.mtga")))
            client_loc_db = _pick_latest(list(raw_dir.glob("Raw_ClientLocalization_*.mtga")))

        extras_candidate = install_dir / "BepInEx" / "extras" / "Raw_CardDatabase.mtga"
        if extras_candidate.is_file():
            extras_card_db = extras_candidate

        utc_log_dir = install_dir / "MTGA_Data" / "Logs" / "Logs"
        if utc_log_dir.is_dir():
            log_candidates.extend(utc_log_dir.glob("UTC_Log*.log"))

    # 检查 Windows AppData LocalLow 下的 Unity Player.log
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        local_low_dir = (
            Path(user_profile) / "AppData" / "LocalLow" / "Wizards Of The Coast" / "MTGA"
        )
        for name in ("Player.log", "Player-prev.log"):
            p = local_low_dir / name
            if p.is_file():
                log_candidates.append(p)

    # 去重并按修改时间降序排列
    unique_logs: list[Path] = []
    seen: set[Path] = set()
    for p in log_candidates:
        resolved = p.resolve()
        if resolved not in seen and resolved.is_file():
            seen.add(resolved)
            unique_logs.append(resolved)
    unique_logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    active_log: Path | None = None
    env_log = log_path_override or os.environ.get("MTGA_LOG_PATH")
    if env_log:
        p = Path(env_log)
        if p.is_file():
            active_log = p.resolve()
    elif unique_logs:
        # 优先选择 Player.log（实时性最好），如果 UTC_Log 比它更新很多则选最新的
        player_logs = [p for p in unique_logs if p.name == "Player.log"]
        if (
            player_logs
            and abs(player_logs[0].stat().st_mtime - unique_logs[0].stat().st_mtime) < 120
        ):
            active_log = player_logs[0]
        else:
            active_log = unique_logs[0]

    return MtgaPaths(
        install_dir=install_dir,
        official_card_db=official_card_db,
        client_loc_db=client_loc_db,
        extras_card_db=extras_card_db,
        active_log_path=active_log,
        available_logs=tuple(unique_logs),
    )
