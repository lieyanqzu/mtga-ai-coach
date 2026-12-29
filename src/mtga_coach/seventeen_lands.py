"""17Lands 限制赛数据客户端、本地缓存与全系列限制赛战术全书（Set Primer）编译模块。"""

from __future__ import annotations

import json
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from mtga_coach import __version__
from mtga_coach.card_db import CardDatabase, CardInfo
from mtga_coach.storage import write_json_atomic

CACHE_DIR = Path.home() / ".mtga-coach-cache" / "17lands"
CACHE_TTL_SECONDS = 12 * 3600  # 本地磁盘缓存有效期 12 小时
USER_AGENT = f"mtga-ai-coach/{__version__}"

_RARITY_ORDER = {"mythic": 0, "rare": 1, "uncommon": 2, "common": 3, "basic": 4}
_RARITY_CODE = {1: "basic", 2: "common", 3: "uncommon", 4: "rare", 5: "mythic"}
_COLOR_ORDER = ("W", "U", "B", "R", "G", "M", "C", "L")
_COLOR_TITLES = {
    "W": "白色 (W)",
    "U": "蓝色 (U)",
    "B": "黑色 (B)",
    "R": "红色 (R)",
    "G": "绿色 (G)",
    "M": "多色 / 金卡 (Multicolor)",
    "C": "无色 / 神器 (Colorless)",
    "L": "地牌 (Lands)",
}


def estimate_mana_value(mana_cost: str) -> int:
    """从标准法术力费用字符串（如 {2}{U}{B}、{X}{G}）估算总法术力值 (CMC)。"""
    if not mana_cost:
        return 0
    total = 0
    for tok in re.findall(r"\{([^}]+)\}", mana_cost):
        if tok.isdigit():
            total += int(tok)
        elif tok.upper() in ("X", "Y", "Z"):
            continue
        elif "/" in tok:
            # 混血或单色二选一（如 U/B 或 2/W）
            parts = tok.split("/")
            nums = [int(p) for p in parts if p.isdigit()]
            total += max(nums) if nums else 1
        else:
            total += 1
    return total


POWER_CUBE = "POWERCUBE"
POWER_CUBE_API = "Cube - Powered"
CUBE_PERIOD = "LATEST_EVENT"
CUBE_TTL_SECONDS = 300


def _cache_ttl(expansion: str) -> int:
    """轮换牌池只短时复用最近一期查询，常规系列维持原缓存时长。"""
    return CUBE_TTL_SECONDS if expansion == POWER_CUBE else CACHE_TTL_SECONDS


def _cache_filename(expansion: str, fmt: str) -> str:
    """将最近一期与旧版全历史统计分开存储。"""
    suffix = CUBE_PERIOD if expansion == POWER_CUBE else "v2"
    return f"{expansion}_{fmt}_{suffix}.json"


CUBE_GUIDE = (
    "Power Cube 为跨系列牌池，优先评估爆发加速、低费互动、抓牌和调色。"
    "组合技要核对启动件、收益件和替代路线，不能假定关键牌会再出现。"
    "仅参考本赛制最近一期统计，当前可选牌与已抓牌以日志为准，勿按常规系列稀有度判断信号。"
)
_CUBE_NAME = r"(?:power(?:ed)?[ _-]*cube|cube[ _-]*power(?:ed)?)"


def normalize_expansion(value: str) -> str:
    """仅将明确的 Power Cube 别名映射到安全的本地缓存键。"""
    value = value.strip()
    if re.fullmatch(_CUBE_NAME, value, re.I):
        return POWER_CUBE
    return value.upper()


def extract_expansion_from_event(event_name: str | None) -> str:
    """从 MTGA 事件名（如 PremierDraft_TRK_20261110 / QuickDraft_FRA_20261001）提取系列代码。"""
    if not event_name:
        return ""
    if re.search(_CUBE_NAME, event_name, re.I):
        return POWER_CUBE
    m = re.search(
        r"(?:PremierDraft|TradDraft|QuickDraft|PickTwoDraft|Sealed|TradSealed|BotDraft|CompDraft)_([A-Za-z0-9]{2,6})(?:_|$)",
        event_name,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).upper()
    return ""


def infer_format_from_event(event_name: str | None) -> str:
    """从 MTGA 事件名推断对应的 17Lands event_type 参数。"""
    if not event_name:
        return "PremierDraft"
    low = event_name.lower()
    if extract_expansion_from_event(event_name) == POWER_CUBE:
        if "arenadirect" in low:
            return "ArenaDirect_Draft"
        if "trad" in low or "bo3" in low:
            return "TradDraft"
        return "PremierDraft"
    if "quickdraft" in low or "botdraft" in low:
        return "QuickDraft"
    if "traddraft" in low:
        return "TradDraft"
    if "picktwo" in low:
        return "PickTwoDraft"
    if "tradsealed" in low:
        return "TradSealed"
    if "sealed" in low:
        return "Sealed"
    return "PremierDraft"


@dataclass(frozen=True)
class CardRating:
    """单张卡牌在 17Lands 限制赛中的统计指标。"""

    mtga_id: int
    name: str
    color: str
    rarity: str
    gih_wr: float | None  # ever_drawn_win_rate
    iwd: float | None  # drawn_improvement_win_rate
    alsa: float | None  # avg_seen
    ata: float | None  # avg_pick
    oh_wr: float | None  # opening_hand_win_rate
    games: int  # ever_drawn_game_count
    play_rate: float | None


@dataclass
class SetLimitedData:
    """单个系列的完整 17Lands + 本地卡牌库聚合数据集（自适应双色/混色/三色环境）。"""

    expansion: str
    event_format: str
    source: str  # "17lands" | "cache" | "sqlite_fallback"
    ratings_by_id: dict[int, CardRating]
    ratings_by_name: dict[str, CardRating]
    color_pairs: list[tuple[str, float, int]]  # 纯双色 (pair_code, win_rate, games)
    color_trios: list[tuple[str, float, int]]  # 纯三色 (trio_code, win_rate, games)
    deck_color_buckets: dict[
        str, tuple[float, float, int]
    ]  # bucket_name -> (share, win_rate, games)
    card_grp_ids: list[int]  # 该系列限制赛全部可能出现的卡牌 grpId

    fetched_at: float | None = None
    gih_baseline: float = 0.5

    @property
    def stale(self) -> bool:
        """根据实际抓取时间判断缓存是否已超过有效期。"""
        return self.fetched_at is not None and time.time() - self.fetched_at >= _cache_ttl(
            self.expansion
        )

    def describe_source(self, requested_format: str = "") -> str:
        """说明数据来源、更新时刻和实际统计赛制。"""
        if self.source == "sqlite_fallback":
            return "仅本地卡库，无 17Lands 统计"
        source = "17Lands 缓存" if self.source == "cache" else "17Lands"
        if self.expansion == POWER_CUBE:
            source += " · 最近一期（LATEST_EVENT）"
        stamp = (
            datetime.fromtimestamp(self.fetched_at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            if self.fetched_at is not None
            else "时间未知"
        )
        fallback = (
            "（跨赛制借用）" if requested_format and requested_format != self.event_format else ""
        )
        return f"{source} · {self.event_format}{fallback} · {stamp}" + (
            " · 已过期，仅供参考" if self.stale else ""
        )

    def ranking_score(self, rating: CardRating | None, missing: float = 0.0) -> float:
        """仅用于排序。以 300 局为先验权重，将小样本向系列基准收缩。"""
        if not rating or rating.gih_wr is None:
            return missing
        games = max(0, rating.games)
        return (rating.gih_wr * games + self.gih_baseline * 300) / (games + 300)


class SeventeenLandsClient:
    """17Lands 公开数据获取与本地磁盘缓存管理器（失败自动优雅降级到本地 SQLite）。"""

    def __init__(self, card_db: CardDatabase, cache_dir: Path = CACHE_DIR) -> None:
        self.card_db = card_db
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._mem_cache: dict[tuple[str, str], tuple[float, SetLimitedData]] = {}
        self._cube_refresh_after: dict[str, float] = {}
        self._filters_cache: tuple[float, dict[str, Any]] | None = None

    def _http_get_json(self, url: str, timeout: float = 12.0) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _get_filters(self) -> dict[str, Any]:
        """获取并缓存 17Lands /data/filters（含各系列发布日期 start_dates）。"""
        if (
            self._filters_cache is not None
            and time.time() - self._filters_cache[0] < CACHE_TTL_SECONDS
        ):
            return self._filters_cache[1]
        cache_file = self.cache_dir / "filters.json"
        if cache_file.is_file() and (time.time() - cache_file.stat().st_mtime) < CACHE_TTL_SECONDS:
            try:
                filters = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(filters, dict):
                    self._filters_cache = (cache_file.stat().st_mtime, filters)
                    return filters
            except Exception:
                pass
        try:
            data = self._http_get_json("https://www.17lands.com/data/filters", timeout=10.0)
            if isinstance(data, dict):
                self._filters_cache = (time.time(), data)
                write_json_atomic(cache_file, data)
                return data
        except Exception:
            pass
        return {}

    def _load_sqlite_set_grp_ids(self, expansion: str) -> list[int]:
        """兜底从官方本地 SQLite 查询该系列全部主牌（排除衍生物与基本地）。"""
        conn = self.card_db._conn_en
        if not conn:
            return []
        rows = conn.execute(
            """
            SELECT GrpId
            FROM Cards
            WHERE upper(ExpansionCode) = ?
              AND IsPrimaryCard = 1
              AND IsToken = 0
              AND Rarity > 1
            ORDER BY GrpId ASC
            """,
            (expansion.upper(),),
        ).fetchall()
        return [int(r["GrpId"]) for r in rows]

    def _build_set_limited_data(
        self,
        exp: str,
        fmt: str,
        source: str,
        raw_cards: list[dict[str, Any]] | None,
        raw_colors: list[dict[str, Any]] | None,
    ) -> SetLimitedData:
        """将原始 17Lands 卡牌与色组列表组装为 SetLimitedData 对象（纯本地计算，零网络调用）。"""
        ratings_by_id: dict[int, CardRating] = {}
        ratings_by_name: dict[str, CardRating] = {}
        card_grp_ids: list[int] = []
        seen_ids: set[int] = set()

        for row in raw_cards or []:
            gid = row.get("mtga_id")
            if not gid:
                continue
            gid_int = int(gid)
            cr = CardRating(
                mtga_id=gid_int,
                name=str(row.get("name") or ""),
                color=str(row.get("color") or ""),
                rarity=str(row.get("rarity") or "").lower(),
                gih_wr=float(row["ever_drawn_win_rate"])
                if row.get("ever_drawn_win_rate") is not None
                else None,
                iwd=float(row["drawn_improvement_win_rate"])
                if row.get("drawn_improvement_win_rate") is not None
                else None,
                alsa=float(row["avg_seen"]) if row.get("avg_seen") is not None else None,
                ata=float(row["avg_pick"]) if row.get("avg_pick") is not None else None,
                oh_wr=float(row["opening_hand_win_rate"])
                if row.get("opening_hand_win_rate") is not None
                else None,
                games=int(row.get("ever_drawn_game_count") or 0),
                play_rate=float(row["play_rate"]) if row.get("play_rate") is not None else None,
            )
            ratings_by_id[gid_int] = cr
            if cr.name:
                ratings_by_name[cr.name.lower()] = cr
            if gid_int not in seen_ids:
                seen_ids.add(gid_int)
                card_grp_ids.append(gid_int)

        if not card_grp_ids and exp != POWER_CUBE:
            card_grp_ids = self._load_sqlite_set_grp_ids(exp)

        color_pairs: list[tuple[str, float, int]] = []
        color_trios: list[tuple[str, float, int]] = []
        raw_summaries: dict[str, tuple[int, int]] = {}

        for item in raw_colors or []:
            games = int(item.get("games") or 0)
            wins = int(item.get("wins") or 0)
            if item.get("is_summary"):
                cname = str(item.get("color_name") or "")
                if cname and games > 0:
                    raw_summaries[cname] = (wins, games)
                continue
            short = str(item.get("short_name") or "")
            if games < 50:
                continue
            if len(short) == 2 and "+" not in short:
                color_pairs.append((short, wins / games, games))
            elif len(short) == 3 and "+" not in short:
                color_trios.append((short, wins / games, games))

        color_pairs.sort(key=lambda x: -x[1])
        color_trios.sort(key=lambda x: -x[1])

        tot_games = raw_summaries.get("All Decks", (0, 0))[1]
        deck_color_buckets: dict[str, tuple[float, float, int]] = {}
        for k in (
            "Mono-color",
            "Two-color",
            "Two-color + Splash",
            "Three-color",
            "Three-color + Splash",
            "Four-color",
            "Five-color",
        ):
            w, g = raw_summaries.get(k, (0, 0))
            if 0 < g <= tot_games:
                deck_color_buckets[k] = (g / tot_games, w / g, g)

        reliable = [
            r.gih_wr for r in ratings_by_id.values() if r.gih_wr is not None and r.games >= 300
        ]
        return SetLimitedData(
            gih_baseline=statistics.median(reliable) if len(reliable) >= 10 else 0.5,
            fetched_at=time.time() if source == "17lands" else None,
            expansion=exp,
            event_format=fmt,
            source=source,
            ratings_by_id=ratings_by_id,
            ratings_by_name=ratings_by_name,
            color_pairs=color_pairs,
            color_trios=color_trios,
            deck_color_buckets=deck_color_buckets,
            card_grp_ids=card_grp_ids,
        )

    @staticmethod
    def _cache_key(expansion: str, event_format: str) -> tuple[str, str]:
        """校验用于缓存文件名的系列和赛制，非法输入抛出 ValueError。"""
        exp = normalize_expansion(expansion)
        fmt = event_format.strip() or "PremierDraft"
        if not re.fullmatch(r"[A-Z0-9]{2,10}", exp) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,64}", fmt
        ):
            raise ValueError(
                "系列须为 2 至 10 位字母或数字，赛制仅支持字母、数字、下划线和连字符。"
            )
        return exp, fmt

    def get_cached_set_data(
        self,
        expansion: str,
        event_format: str = "PremierDraft",
        allow_stale: bool = True,
    ) -> SetLimitedData | None:
        """100% 纯离线、零联网读取系列数据（专供实时对局诡计雷达，即使缓存超 12h 也绝不发起同步 HTTP）。"""
        exp, fmt = self._cache_key(expansion, event_format)
        # 主动预热必须先查询指定赛制。实时查询可在没有专属数据时借用人抓评分。
        cube = exp == POWER_CUBE
        if cube:
            # 跨赛制最近一场可能对应不同牌池，不回退到其他赛制或过期快照。
            allow_stale = False
        formats = [fmt]
        if allow_stale and fmt != "PremierDraft":
            formats.append("PremierDraft")
        for try_fmt in formats:
            hit = self._mem_cache.get((exp, try_fmt))
            if hit is not None and time.time() - hit[0] < _cache_ttl(exp):
                return hit[1]
            names = [_cache_filename(exp, try_fmt)]
            if not cube:
                names.append(f"{exp}_{try_fmt}.json")
            for fname in names:
                cfile = self.cache_dir / fname
                try:
                    modified = cfile.stat().st_mtime
                    if cube and modified < self._cube_refresh_after.get(try_fmt, 0):
                        continue
                    if hit is not None and modified <= hit[0]:
                        continue
                    if not allow_stale and time.time() - modified >= _cache_ttl(exp):
                        continue
                    cached = json.loads(cfile.read_text(encoding="utf-8"))
                    if (
                        (cube and cached.get("time_period") != CUBE_PERIOD)
                        or cached.get("format", try_fmt) != try_fmt
                        or cached.get("expansion", exp) != exp
                    ):
                        continue
                    raw_cards = cached.get("cards") or []
                    raw_colors = cached.get("colors") or []
                    if raw_cards:
                        res = self._build_set_limited_data(
                            exp, try_fmt, "cache", raw_cards, raw_colors
                        )
                        res.fetched_at = modified
                        self._mem_cache[(exp, try_fmt)] = (modified, res)
                        return res
                except Exception:
                    continue
            if hit is not None and allow_stale:
                return hit[1]
        return None

    def get_set_data(
        self,
        expansion: str,
        event_format: str = "PremierDraft",
        force_refresh: bool = False,
    ) -> SetLimitedData:
        """加载指定系列的 17Lands 卡牌评分与色组胜率（支持内存 + 磁盘二级缓存与离线兜底）。"""
        exp, fmt = self._cache_key(expansion, event_format)

        if exp == POWER_CUBE and force_refresh:
            # 新一期尚无统计或刷新失败时，不让后续选牌重新读到预热前的牌池。
            self._cube_refresh_after[fmt] = time.time()
            self._mem_cache.pop((exp, fmt), None)
        if not force_refresh:
            fresh_cached = self.get_cached_set_data(exp, fmt, allow_stale=False)
            if fresh_cached is not None:
                return fresh_cached

        raw_cards: list[dict[str, Any]] | None = None
        raw_colors: list[dict[str, Any]] | None = None
        source = "sqlite_fallback"

        cube = exp == POWER_CUBE
        period = CUBE_PERIOD if cube else "ALL_TIME"
        remote_exp = POWER_CUBE_API if cube else exp
        formats_to_try = [fmt] if cube or fmt == "PremierDraft" else [fmt, "PremierDraft"]
        for try_fmt in formats_to_try:
            try:
                url_cards = (
                    f"https://www.17lands.com/api/card_data"
                    f"?expansion={urllib.parse.quote(remote_exp)}"
                    f"&event_type={urllib.parse.quote(try_fmt)}"
                    f"&time_period={period}"
                )
                resp_obj = self._http_get_json(url_cards, timeout=14.0)
                rows = resp_obj.get("data") if isinstance(resp_obj, dict) else resp_obj
                if isinstance(rows, list) and rows:
                    raw_cards = rows
                    fmt = try_fmt
                    source = "17lands"
                    break
            except Exception:
                continue

        if raw_cards:
            if cube:
                color_window = f"time_period={period}"
            else:
                flt = self._get_filters()
                start_dt = (flt.get("start_dates") or {}).get(remote_exp, "2025-01-01")[:10]
                color_window = f"start_date={start_dt}&end_date={date.today().isoformat()}"
            url_colors = (
                f"https://www.17lands.com/color_ratings/data"
                f"?expansion={urllib.parse.quote(remote_exp)}"
                f"&event_type={urllib.parse.quote(fmt)}"
                f"&{color_window}&combine_splash=false"
            )
            for _attempt in range(2):
                try:
                    c_obj = self._http_get_json(url_colors, timeout=18.0)
                    if isinstance(c_obj, list) and c_obj:
                        raw_colors = c_obj
                        break
                except Exception:
                    raw_colors = []

            try:
                write_json_atomic(
                    self.cache_dir / _cache_filename(exp, fmt),
                    {
                        "expansion": exp,
                        "format": fmt,
                        "time_period": period,
                        "cards": raw_cards,
                        "colors": raw_colors or [],
                    },
                )
            except OSError:
                pass
        elif not cube:
            # 联网失败时优雅回退旧磁盘缓存，避免空手而归
            stale = self.get_cached_set_data(exp, fmt, allow_stale=True)
            if stale is not None:
                return stale

        result = self._build_set_limited_data(exp, fmt, source, raw_cards, raw_colors)
        if raw_cards:
            self._mem_cache[(exp, fmt)] = (time.time(), result)
        return result


def _bucket_color(card: CardInfo, rating: CardRating | None) -> str:
    """将卡牌分入 W/U/B/R/G/M(多色)/C(无色)/L(地牌) 展示桶。"""
    if card.is_land:
        return "L"
    if rating and rating.color:
        if len(rating.color) == 1 and rating.color in ("W", "U", "B", "R", "G"):
            return rating.color
        if len(rating.color) > 1:
            return "M"
    color_map = {"White": "W", "Blue": "U", "Black": "B", "Red": "R", "Green": "G"}
    letters = [color_map[c] for c in card.colors if c in color_map]
    if len(letters) == 1:
        return letters[0]
    if len(letters) > 1:
        return "M"
    return "C"


def _is_instant_speed_interaction(card: CardInfo) -> tuple[bool, str]:
    """识别限制赛中对手留费时需要重点提防的瞬间战斗诡计、瞬间去除、反击与闪现生物。"""
    types = set(card.types)
    text_low = card.oracle_text_en.lower()
    is_instant = "Instant" in types
    has_flash = any(
        a.strip().lower() == "flash" or a.strip().lower().startswith("flash,")
        for a in card.abilities_en
    )
    if not is_instant and not has_flash:
        return False, ""

    # 分类标签
    if "counter target" in text_low:
        return True, "反击"
    if any(
        kw in text_low
        for kw in (
            "destroy target",
            "exile target",
            "deals ",
            "gets -",
            "return target",
            "tap target",
            "loses all abilities",
            "fight",
            "bite",
            "damage equal to",
        )
    ):
        return True, "瞬间解/交互"
    if any(
        kw in text_low
        for kw in (
            "gets +",
            "indestructible",
            "hexproof",
            "first strike",
            "double strike",
            "deathtouch",
            "lifelink",
            "trample",
            "untap target",
            "prevent all",
            "phase out",
            "+1/+1 counter",
        )
    ):
        return True, "战斗诡计"
    if has_flash and "Creature" in types:
        return True, "闪现生物"
    if is_instant:
        return True, "瞬间"
    return False, ""


def can_pay_mana_cost(
    mana_cost: str,
    land_color_options: list[set[str]],
) -> bool:
    """精确判定给定一组未横置法术力源（每源提供可产颜色集合）能否合法支付指定费用。"""
    if not mana_cost:
        return True
    tokens = re.findall(r"\{([^}]+)\}", mana_cost)
    if not tokens:
        return True

    generic_needed = 0
    colored_reqs: list[set[str]] = []
    has_x = False

    for tok in tokens:
        up = tok.upper()
        if up.isdigit():
            generic_needed += int(up)
        elif up in ("X", "Y", "Z"):
            has_x = True
        elif up in ("W", "U", "B", "R", "G"):
            colored_reqs.append({up})
        elif up == "C":
            colored_reqs.append({"C"})
        elif "/" in up:
            parts = up.split("/")
            # 非瑞克西亚法术力（如 W/P）可付血免色费；混血如 U/B 任选一色
            if "P" in parts:
                continue
            colors = {p for p in parts if p in ("W", "U", "B", "R", "G")}
            if colors:
                colored_reqs.append(colors)
            else:
                generic_needed += 1
        else:
            generic_needed += 1

    # 对含 X 的去除咒语（如 {X}{R}），至少需要 X>=1 才具备实战威胁
    min_total = generic_needed + len(colored_reqs) + (1 if has_x else 0)
    if len(land_color_options) < min_total:
        return False

    if not colored_reqs:
        return True

    # 用极快二分匹配回溯校验每条有色需求能否匹配到不同的未横置法术力源
    used = [False] * len(land_color_options)
    # 约束更紧（单色）的优先匹配，剪枝极快
    colored_reqs.sort(key=len)

    def _dfs(req_idx: int) -> bool:
        if req_idx == len(colored_reqs):
            return True
        need = colored_reqs[req_idx]
        for i, opts in enumerate(land_color_options):
            if not used[i] and (opts & need):
                used[i] = True
                if _dfs(req_idx + 1):
                    return True
                used[i] = False
        return False

    return _dfs(0)


def format_live_trick_radar(
    set_data: SetLimitedData,
    card_db: CardDatabase,
    land_color_options: list[set[str]],
    opp_known_colors: set[str] | None = None,
    max_items: int = 4,
) -> str:
    """限制赛「实时对手留费诡计雷达」：结合对手已知主色与未横置地牌，精准列出 Top 4 铁/银瞬间诡计与去除。"""
    if not land_color_options:
        return ""

    known_cols = {c.upper() for c in (opp_known_colors or set()) if c.upper() in "WUBRG"}
    cmap = {"White": "W", "Blue": "U", "Black": "B", "Red": "R", "Green": "G"}

    candidates: list[tuple[float, str]] = []
    for gid in set_data.card_grp_ids:
        card = card_db.get_card(gid)
        if not card or not card.mana_cost:
            continue
        ok, tag = _is_instant_speed_interaction(card)
        if not ok:
            continue
        rating = set_data.ratings_by_id.get(gid)
        rarity = (rating.rarity if rating else "").lower()
        if rarity not in ("common", "uncommon", ""):
            continue
        if not can_pay_mana_cost(card.mana_cost, land_color_options):
            continue

        # 已见颜色用于排序，不排除当前地牌可支付的其他颜色或混血费用。
        c_letters = set((rating.color if rating and rating.color else "") or "")
        if not c_letters:
            c_letters = {cmap[c] for c in card.colors if c in cmap}
        known_fit = not known_cols or c_letters.issubset(known_cols)
        gih = set_data.ranking_score(rating, missing=set_data.gih_baseline)
        # 用稀有度和互动类别作启发式排序，胜率不代表持有概率。
        priority_score = (
            gih
            + (0.025 if known_fit else 0.0)
            + (0.018 if rarity == "common" else 0.0)
            + (0.012 if tag == "战斗诡计" else 0.0)
        )
        rar_ch = rarity[:1].upper() if rarity else "?"
        short_o = _compact_oracle(card.abilities_en, 58)
        entry = f"**{card.display_name}** {card.mana_cost} [{rar_ch}|{tag}: {short_o}]"
        candidates.append((priority_score, entry))

    if not candidates:
        return ""
    candidates.sort(key=lambda x: -x[0])
    top_entries = [x[1] for x in candidates[:max_items]]

    disp_colors = (
        known_cols
        if known_cols
        else {c for opts in land_color_options for c in opts if c in "WUBRG"}
    )
    color_str = "".join(sorted(disp_colors, key=lambda c: "WUBRG".index(c))) or "C"
    return (
        f"⚠️ **实时诡计雷达 ({set_data.expansion} · 已见色或可用色 [{color_str}] · 按 {len(land_color_options)} 块未横置地估算，仅列部分可能响应)**: "
        + "  |  ".join(top_entries)
        + f"（{set_data.describe_source()}）"
    )


def format_combat_tricks_table(
    set_data: SetLimitedData,
    card_db: CardDatabase,
    colors_filter: str = "",
    max_cmc: int = 5,
) -> str:
    """编译某系列按颜色与法术力费用排序的「瞬间战斗诡计 / 去除 / 闪现生物速查表」。"""
    allowed = {c.upper() for c in colors_filter if c.upper() in "WUBRG"}
    buckets: dict[str, list[tuple[int, float, str]]] = defaultdict(list)

    for gid in set_data.card_grp_ids:
        card = card_db.get_card(gid)
        if not card:
            continue
        ok, tag = _is_instant_speed_interaction(card)
        if not ok:
            continue
        cmc = estimate_mana_value(card.mana_cost)
        if cmc > max_cmc:
            continue

        rating = set_data.ratings_by_id.get(gid)
        bucket = _bucket_color(card, rating)
        if allowed:
            # 只要卡牌任意颜色落在对手当前颜色里（或无色），都纳入防范清单
            c_letters = set((rating.color if rating and rating.color else "") or "")
            if not c_letters:
                cmap = {"White": "W", "Blue": "U", "Black": "B", "Red": "R", "Green": "G"}
                c_letters = {cmap[c] for c in card.colors if c in cmap}
            if c_letters and not c_letters.issubset(allowed):
                continue

        wr_str = (
            f"GIH:{rating.gih_wr:.1%}/{rating.games}局"
            if (rating and rating.gih_wr is not None)
            else ""
        )
        rar = rating.rarity[:1].upper() if rating and rating.rarity else "?"
        pt = f" {card.power}/{card.toughness}" if (card.power or card.toughness) else ""
        short_oracle = " | ".join(a for a in card.abilities_en if a)
        if len(short_oracle) > 130:
            short_oracle = short_oracle[:127] + "..."
        line = (
            f"  - `{card.mana_cost or '{0}'}` [{rar}|{tag}] **{card.display_name}**{pt}"
            + (f" ({wr_str})" if wr_str else "")
            + f": {short_oracle}"
        )
        sort_wr = set_data.ranking_score(rating)
        buckets[bucket].append((cmc, -sort_wr, line))

    color_hint = f" (筛选颜色: {''.join(sorted(allowed))})" if allowed else " (全色)"
    lines = [
        f"## {set_data.expansion} 限制赛对手留费防范速查表（战斗诡计 / 瞬间解 / 闪现，≤{max_cmc} 费）{color_hint}"
    ]
    total_found = 0
    for col in ("W", "U", "B", "R", "G", "M", "C"):
        items = buckets.get(col)
        if not items:
            continue
        items.sort(key=lambda x: (x[0], x[1]))
        total_found += len(items)
        lines.append(f"### {_COLOR_TITLES[col]} ({len(items)} 张)")
        for _, _, text in items:
            lines.append(text)
    if total_found == 0:
        lines.append("- 当前筛选条件下未匹配到低费瞬间诡计/去除。")
    return "\n".join(lines)


def _compact_oracle(abilities: tuple[str, ...], limit: int = 105) -> str:
    """将多行异能压缩为单行紧凑规则摘要，消除换行导致的膨胀与截断。"""
    raw = " | ".join(a.replace("\n", " ").strip() for a in abilities if a and a.strip())
    raw = re.sub(r"\s+", " ", raw)
    if len(raw) > limit:
        return raw[: limit - 3] + "..."
    return raw


def compute_format_dna_lines(
    set_data: SetLimitedData,
    card_db: CardDatabase,
) -> list[str]:
    """列出本系列的可观察统计，不从单个代理指标推断必选策略。"""
    lines = [f"## 零、{set_data.expansion} 环境观察（{set_data.event_format}，17Lands）"]
    buckets = set_data.deck_color_buckets
    labels = {
        "Mono-color": "单色",
        "Two-color": "双色",
        "Two-color + Splash": "双色混色",
        "Three-color": "三色",
        "Three-color + Splash": "三色混色",
        "Four-color": "四色",
        "Five-color": "五色",
    }
    if buckets:
        parts = [
            f"{labels.get(key, key)} {share:.1%}/{wr:.1%}（{games:,} 局）"
            for key, (share, wr, games) in sorted(buckets.items(), key=lambda item: -item[1][0])
        ]
        lines.append("- 各类套牌占比/胜率：" + " | ".join(parts))
        lines.append(
            "- 混色先核对可用调色、早期色点和混色收益，占比和胜率不能说明混色本身带来的效果。"
        )

    low_wr, high_wr, opening_delta, rare_iwds = [], [], [], []
    for gid, rating in set_data.ratings_by_id.items():
        if rating.gih_wr is None or rating.games < 300:
            continue
        card = card_db.get_card(gid)
        if not card or card.is_land:
            continue
        cmc = estimate_mana_value(card.mana_cost)
        if rating.rarity in ("common", "uncommon"):
            if cmc <= 2:
                low_wr.append(rating.gih_wr)
            elif cmc >= 5:
                high_wr.append(rating.gih_wr)
        if rating.rarity in ("rare", "mythic") and rating.iwd is not None:
            rare_iwds.append(rating.iwd)
        if rating.oh_wr is not None and cmc <= 2 and "Creature" in card.types:
            opening_delta.append(rating.oh_wr - rating.gih_wr)

    if low_wr and high_wr:
        lines.append(
            f"- 普通及非普通牌平均 GIH：≤2 费 {statistics.mean(low_wr):.1%}（{len(low_wr)} 种），"
            f"≥5 费 {statistics.mean(high_wr):.1%}（{len(high_wr)} 种）。"
        )
    if opening_delta:
        lines.append(
            f"- ≤2 费生物起手胜率与 GIH 平均差 {statistics.mean(opening_delta) * 100:+.2f}pp（{len(opening_delta)} 种）。结合曲线和互动判断节奏，不能直接推算平均局长。"
        )
    if rare_iwds:
        top = sorted(rare_iwds, reverse=True)[:15]
        lines.append(
            f"- 稀有及秘稀牌 IWD 最高的 {len(top)} 种均值 {statistics.mean(top) * 100:+.1f}pp。结合牌池的威胁和解牌密度评估。"
        )
    if low_wr and high_wr or opening_delta or rare_iwds:
        lines.append("- 上述单卡均值按卡牌条目等权计算，仅纳入 GIH 样本至少 300 局的牌。")
    return lines


def get_primer_included_grp_ids(
    set_data: SetLimitedData,
    card_db: CardDatabase,
    mode: str = "full",
    section: str = "all",
) -> set[int]:
    """仅登记完整展示规则的牌。概览和精简模式的摘要不用于跳过选牌时的原文。"""
    sec = (section or "all").strip().upper()
    included: set[int] = set()
    if mode != "full" or sec not in ("ALL", "WUB", "RGMCL"):
        return included

    target_cols = (
        ("W", "U", "B")
        if sec == "WUB"
        else (("R", "G", "M", "C", "L") if sec == "RGMCL" else _COLOR_ORDER)
    )
    for gid in set_data.card_grp_ids:
        card = card_db.get_card(gid)
        if not card:
            continue
        rating = set_data.ratings_by_id.get(gid)
        if _bucket_color(card, rating) in target_cols and not _compact_oracle(
            card.abilities_en, 95
        ).endswith("..."):
            included.add(gid)
    return included


def _cube_overview(data: SetLimitedData, db: CardDatabase) -> list[str]:
    """仅预热统计样本，混合牌池的单卡原文在实际抓位展示。"""
    lines = [
        "按当前赛制最近一期数据列出常被早抓的牌，顺序不是推荐排名。无需预读全牌池，按实际卡包查询规则。"
    ]
    ratings = sorted(
        (r for r in data.ratings_by_id.values() if r.ata is not None and r.games >= 300),
        key=lambda r: r.ata,
    )
    names = set()
    for rating in ratings:
        if rating.name in names:
            continue
        names.add(rating.name)
        card = db.get_card(rating.mtga_id)
        label = card.display_name if card else rating.name
        lines.append(f"- {label} · 平均抓位 {rating.ata:.1f} · 上手样本 {rating.games}")
        if len(names) >= 15:
            break
    return lines


def build_set_primer(
    set_data: SetLimitedData,
    card_db: CardDatabase,
    mode: str = "full",
    section: str = "all",
) -> str:
    """编译开抓前一次性注入 AI 上下文的「全系列限制赛战术全书 (Set Primer)」。

    参数:
        set_data: 17Lands + SQLite 聚合系列数据集。
        card_db: 本地双语卡牌与官方关键字词典库。
        mode: "full"（默认，含全部卡池）或 "compact"（仅精华榜单与诡计表）。
        section: 分片控制，防止部分客户端（如 Codex）截断超长单次输出：
                 - "overview": 第 1~5 章（双色胜率、信号银卡、新机制词典、铁牌标杆、战斗诡计表）
                 - "WUB": 仅白/蓝/黑全部单卡清单
                 - "RGMCL": 仅红/绿/多色/无色/地牌全部单卡清单
                 - "all": 全部章节（默认；若客户端支持大输出可一次读完）
    """
    exp = set_data.expansion
    sec = (section or "all").strip().upper()
    if sec not in ("ALL", "OVERVIEW", "WUB", "RGMCL"):
        sec = "ALL"

    lines: list[str] = [
        f"# 📘 {exp} 限制赛战术全书 [{sec}] | 赛制: {set_data.event_format} | 卡池: {len(set_data.card_grp_ids)} 张 | 数据源: {set_data.describe_source()}",
    ]

    if exp == POWER_CUBE:
        lines[0] = (
            f"# Power Cube 轮抽 [{sec}] · {set_data.event_format} · 最近一期统计 {len(set_data.card_grp_ids)} 种印次 · {set_data.describe_source()}"
        )
        lines.append(CUBE_GUIDE)
        if sec == "OVERVIEW":
            lines.extend(_cube_overview(set_data, card_db))
            return "\n".join(lines)

    # 按颜色分桶，收集信号银卡、系列新机制关键字和全部单卡
    grouped: dict[str, list[tuple[int, int, float, CardInfo, CardRating | None]]] = defaultdict(
        list
    )
    signpost_uncommons: list[tuple[str, CardInfo, CardRating | None]] = []
    all_abilities: list[str] = []

    for gid in set_data.card_grp_ids:
        card = card_db.get_card(gid)
        if not card:
            continue
        rating = set_data.ratings_by_id.get(gid)
        bucket = _bucket_color(card, rating)
        rar_str = rating.rarity if rating and rating.rarity else ""
        rar_rank = _RARITY_ORDER.get(rar_str, 3)
        cmc = estimate_mana_value(card.mana_cost)
        gih = set_data.ranking_score(rating)
        grouped[bucket].append((cmc, rar_rank, -gih, card, rating))
        all_abilities.extend(card.abilities_en)

        if bucket == "M" and rar_str == "uncommon":
            col_tag = rating.color if (rating and rating.color) else "M"
            signpost_uncommons.append((col_tag, card, rating))

    if sec in ("ALL", "OVERVIEW") and exp != POWER_CUBE:
        lines.append(
            "_提示: 为避免超长输出被客户端截断，建议依次加载 `section='overview'`、`section='WUB'`、`section='RGMCL'` 三片，仅供速查，遇到省略号请按需核实原文。_"
        )
        lines.append("")

        # 0. 数据驱动按可用数据展示环境统计
        dna_lines = compute_format_dna_lines(set_data, card_db)
        if len(dna_lines) > 1:
            lines.extend(dna_lines)
            lines.append("")

        # 1. 色组胜率排行（自动兼容双色环境与三色环境）
        if set_data.color_pairs or set_data.color_trios:
            lines.append("## 一、色组胜率排行 (17Lands Color Ratings)")
            if set_data.color_pairs:
                pair_strs = [f"**{p}** {wr:.1%}({g:,})" for p, wr, g in set_data.color_pairs[:10]]
                lines.append("- **纯双色**: " + " | ".join(pair_strs))
            if set_data.color_trios:
                tri_share = sum(
                    set_data.deck_color_buckets.get(k, (0.0, 0.0, 0))[0]
                    for k in ("Three-color", "Three-color + Splash", "Four-color", "Five-color")
                )
                tri_gold_total = sum(
                    1 for r in set_data.ratings_by_id.values() if len(r.color) >= 3
                )
                # 仅在三色占比 >= 12% 或存在原生三色牌时展示三色榜，避免在严格双色环境干扰视线
                if tri_share >= 0.12 or tri_gold_total >= 10:
                    top_trios = [x for x in set_data.color_trios if x[2] >= 500][:8]
                    if top_trios:
                        trio_strs = [f"**{p}** {wr:.1%}({g:,})" for p, wr, g in top_trios]
                        lines.append("- **纯三色**: " + " | ".join(trio_strs))
            lines.append("")

        # 2. 多色信号银卡（双色及三色信号银卡均自动覆盖）
        if signpost_uncommons:
            signpost_uncommons.sort(key=lambda x: (len(x[0]), x[0]))
            lines.append(f"## 二、多色非普通牌（候选主题，共 {len(signpost_uncommons)} 张）")
            for col_tag, card, rating in signpost_uncommons:
                wr_part = (
                    f" {rating.gih_wr:.1%}/A{rating.alsa:.1f}"
                    if (rating and rating.gih_wr is not None and rating.alsa is not None)
                    else ""
                )
                pt = f" {card.power}/{card.toughness}" if (card.power or card.toughness) else ""
                lines.append(
                    f"- [{col_tag}] **{card.display_name}** {card.mana_cost}{pt}{wr_part}: {_compact_oracle(card.abilities_en, 115)}"
                )
            lines.append("")

        # 3. 系列专属机制关键字官方规则注解
        kw_entries = card_db.glossary.extract_from_abilities(all_abilities)
        if kw_entries:
            lines.append(f"## 三、{exp} 机制关键字官方规则 ({len(kw_entries)} 条)")
            for kw_name, kw_rule in kw_entries[:40]:
                lines.append(f"- **{kw_name}**: {kw_rule}")
            lines.append("")

        # 4. 各色最强铁牌标杆
        lines.append("## 四、各色普通牌（按样本修正排序）（结合样本和实际传牌判断）")
        for col in ("W", "U", "B", "R", "G"):
            commons = [
                (card, rating)
                for _, _, _, card, rating in grouped.get(col, [])
                if rating
                and rating.rarity == "common"
                and rating.gih_wr is not None
                and rating.games >= 300
            ]
            commons.sort(key=lambda x: -set_data.ranking_score(x[1]))
            if commons:
                top_s = ", ".join(
                    f"{c.display_name}({r.gih_wr:.1%}/A{r.alsa:.1f})"
                    if r.alsa is not None
                    else f"{c.display_name}({r.gih_wr:.1%})"
                    for c, r in commons[:5]
                )
                lines.append(f"- **{col}**: {top_s}")
        lines.append("")

        # 5. 对手留费防范：瞬间战斗诡计与去除速查表
        lines.append("## 五、对局防范：瞬间战斗诡计 / 瞬间去除 / 闪现（≤4 费）")
        tricks_md = format_combat_tricks_table(set_data, card_db, max_cmc=4)
        lines.extend(tricks_md.splitlines()[1:])
        lines.append("")

    # 6. 全系列完整单卡池（按分片输出）
    if mode == "full" and sec in ("ALL", "WUB", "RGMCL"):
        target_cols = (
            ("W", "U", "B")
            if sec == "WUB"
            else (("R", "G", "M", "C", "L") if sec == "RGMCL" else _COLOR_ORDER)
        )
        lines.append(f"## {exp} 限制赛单卡明细 [{''.join(target_cols)}]（按颜色与曲线排列）")
        lines.append("_格式: `[稀] 牌名 费用 攻防 (GIH/ALSA) — 精简规则`_")
        for col in target_cols:
            items = grouped.get(col)
            if not items:
                continue
            items.sort(key=lambda x: (x[0], x[1], x[2]))
            lines.append(f"### {_COLOR_TITLES[col]} ({len(items)})")
            for _cmc, _rr, _ngih, card, rating in items:
                rar_ch = rating.rarity[:1].upper() if rating and rating.rarity else "?"
                pt = f" {card.power}/{card.toughness}" if (card.power or card.toughness) else ""
                stat_bits: list[str] = []
                if rating:
                    if rating.gih_wr is not None:
                        stat_bits.append(f"{rating.gih_wr:.1%}/{rating.games}局")
                    if rating.alsa is not None:
                        stat_bits.append(f"A{rating.alsa:.1f}")
                stat_s = f" ({'/'.join(stat_bits)})" if stat_bits else ""
                oracle = _compact_oracle(card.abilities_en, 95)
                lines.append(
                    f"- [{rar_ch}] {card.display_name} {card.mana_cost}{pt}{stat_s}"
                    + (f" — {oracle}" if oracle else "")
                )
    elif mode != "full" and sec == "ALL":
        lines.append(
            "_（当前为 compact 模式；可调用 `prepare_draft_set(expansion, mode='full', section='WUB')` 与 `section='RGMCL'` 补查单卡摘要）_"
        )

    return "\n".join(lines)
