"""MTGA 本地 SQLite 卡牌数据库、多语言文本与官方 AbilityHanger 关键字词典模块。"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_SPRITE_RE = re.compile(r'<sprite="[^"]*"\s+name="x?([^"]+)">')
_TAG_RE = re.compile(r"<[^>]+>")
_MANA_TOKEN_RE = re.compile(r"o([0-9XYZCSWUBRGPTE]+|\([^)]+\))")
_BRACED_MANA_RE = re.compile(r"\{o([^}]+)\}")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_PLACEHOLDER_RE = re.compile(r"\{(?:numeral|cost|count|value|color|type|subtype)\}", re.IGNORECASE)

# 自动附注时跳过的最基础常识关键字（主动查词仍可查到）
_BASIC_KEYWORDS_SKIP_AUTO = {
    "flying",
    "haste",
    "vigilance",
    "reach",
    "lifelink",
    "defender",
}

# 容易与普通英文正文冲突的非机制停用词（防止正文出现普通英语动词时误触发）
_AMBIGUOUS_ENGLISH_STOPWORDS = {
    "accept",
    "activate",
    "add",
    "all",
    "any",
    "attack",
    "attacks",
    "base",
    "basic",
    "battle",
    "begin",
    "block",
    "blocks",
    "card",
    "cards",
    "cast",
    "choose",
    "color",
    "combat",
    "control",
    "copy",
    "cost",
    "counter",
    "create",
    "creature",
    "damage",
    "deal",
    "deals",
    "destroy",
    "discard",
    "draw",
    "effect",
    "end",
    "enter",
    "enters",
    "exile",
    "extra",
    "face",
    "fight",
    "gain",
    "game",
    "graveyard",
    "hand",
    "land",
    "leave",
    "legendary",
    "library",
    "life",
    "lose",
    "mana",
    "may",
    "mill",
    "mode",
    "more",
    "name",
    "nonland",
    "number",
    "one",
    "opponent",
    "order",
    "owner",
    "pay",
    "permanent",
    "phase",
    "play",
    "player",
    "power",
    "put",
    "remove",
    "return",
    "reveal",
    "sacrifice",
    "search",
    "select",
    "shuffle",
    "source",
    "spell",
    "step",
    "tap",
    "target",
    "text",
    "time",
    "token",
    "toughness",
    "trigger",
    "turn",
    "type",
    "untap",
    "upkeep",
    "win",
    "zone",
}

# 允许在规则正文任意位置精确命中的高价值机制/指示物短语（即使不在行首也能触发注解）
_ALWAYS_EXTRACT_MECHANICS = {
    "deathtouch",
    "trample",
    "menace",
    "first strike",
    "double strike",
    "ward",
    "hexproof",
    "indestructible",
    "shroud",
    "protection",
    "flash",
    "evoke",
    "impending",
    "stun counter",
    "shield counter",
    "poison counter",
    "finality counter",
    "oil counter",
    "time counter",
    "rad counter",
    "surveil",
    "manifest dread",
    "cloak",
    "offspring",
    "forage",
    "plot",
    "spree",
    "saddle",
    "behold",
    "endure",
    "harmonize",
    "mobilize",
    "warp",
    "renew",
    "start your engines",
    "max speed",
    "discover",
    "bargain",
    "convoke",
    "delirium",
    "threshold",
    "descend",
    "celebration",
    "craft",
    "flashback",
    "kicker",
    "prowess",
    "cascade",
    "annihilator",
    "adventure",
    "prototype",
    "suspect",
    "toxic",
    "infect",
    "wither",
    "persist",
    "undying",
    "myriad",
    "exalted",
    "escalate",
    "blitz",
    "connive",
    "casualty",
    "nighstalk",
    "ninjutsu",
    "channel",
    "reconfigure",
    "disturb",
    "cleave",
    "foretell",
    "escape",
    "mutate",
    "cycling",
    "affinity",
    "emerge",
    "delve",
    "dredge",
    "storm",
    "split second",
    "phasing",
    "phase out",
    "goad",
    "ring tempts",
    "venture into the dungeon",
    "initiative",
    "monarch",
    "daybound",
    "nightbound",
}


def _clean_text(text: str | None) -> str:
    """清理 MTGA 富文本/精灵图标标签并规范化组合法术力符号（如 {o1oB} -> {1}{B}、{o(U/B)o(U/B)} -> {U/B}{U/B}）。"""
    if not text:
        return ""
    cleaned = _SPRITE_RE.sub(lambda m: "{" + m.group(1) + "}", text)
    cleaned = _TAG_RE.sub("", cleaned)
    cleaned = _BRACED_MANA_RE.sub(
        lambda m: format_old_school_mana("o" + m.group(1)),
        cleaned,
    )
    cleaned = cleaned.replace("{numeral}", "N").replace("\r\n", "\n").strip()
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned


def format_old_school_mana(raw: str | None) -> str:
    """将 MTGA 的 OldSchoolManaText（如 o2oUoB、o(U/B)）转换为标准格式 {2}{U}{B}、{U/B}。"""
    if not raw:
        return ""
    if "{" in raw:
        return _clean_text(raw)
    tokens = _MANA_TOKEN_RE.findall(raw)
    if not tokens:
        return raw
    cleaned_tokens = [
        tok[1:-1] if (tok.startswith("(") and tok.endswith(")")) else tok for tok in tokens
    ]
    return "".join(f"{{{tok}}}" for tok in cleaned_tokens)


def _normalize_keyword_name(raw_name: str) -> str:
    """将 AbilityHanger 标题或 Key 标准化为可匹配的关键字名称。"""
    s = _clean_text(raw_name)
    s = _PLACEHOLDER_RE.sub("", s)
    s = re.sub(r"\s*[—–-]\s*$", "", s)
    s = re.sub(r"\s+\d+$", "", s)
    s = re.sub(r"\s+[NX]$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


@dataclass(frozen=True)
class CardInfo:
    """单张卡牌的结构化信息。"""

    grp_id: int
    name_en: str
    name_zh: str
    mana_cost: str
    types: tuple[str, ...]
    subtypes: tuple[str, ...]
    supertypes: tuple[str, ...]
    colors: tuple[str, ...]
    power: str
    toughness: str
    is_token: bool
    expansion: str
    abilities_en: tuple[str, ...]
    ability_map_en: dict[int, str]
    linked_face_grp_ids: tuple[int, ...]

    @property
    def display_name(self) -> str:
        """返回适合 AI 与玩家共读的双语牌名。"""
        if self.name_zh and self.name_zh != self.name_en:
            return f"{self.name_en} ({self.name_zh})"
        return self.name_en or f"Card#{self.grp_id}"

    @property
    def type_line(self) -> str:
        """拼接标准卡牌类别行。"""
        left = " ".join((*self.supertypes, *self.types)).strip()
        right = " ".join(self.subtypes).strip()
        if left and right:
            return f"{left} — {right}"
        return left or right

    @property
    def is_land(self) -> bool:
        """判断卡牌是否为地牌。"""
        return "Land" in self.types

    @property
    def oracle_text_en(self) -> str:
        """返回完整的英文规则文本（多条异能按行拼接）。"""
        return "\n".join(a for a in self.abilities_en if a)


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    """以只读 URI 模式打开 SQLite，避免阻塞 MTGA 客户端。"""
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


class KeywordGlossary:
    """基于官方 Raw_ClientLocalization_*.mtga (AbilityHanger) 的万智牌关键字与机制规则词典。"""

    def __init__(self, client_loc_db_path: Path | None) -> None:
        self.db_path = client_loc_db_path
        # lower_name -> (display_name, official_rule_text)
        self._entries: dict[str, tuple[str, str]] = {}
        self._load()

    @property
    def size(self) -> int:
        """返回已加载的去重官方关键字/机制词条总数。"""
        return len(self._entries)

    def _register(self, name: str, body: str, prefer_overwrite: bool = False) -> None:
        clean_name = _normalize_keyword_name(name)
        clean_body = _clean_text(body)
        if not clean_name or len(clean_name) < 3 or not clean_body or len(clean_body) < 12:
            return
        # 剔除仅用于客户端界面提示的非规则条目
        if "{formats}" in clean_body or "card style" in clean_body.lower():
            return
        key = clean_name.lower()
        # 优先保留含清晰规则描述的通用条目（避免数字特化版覆盖通用版）
        if key not in self._entries or prefer_overwrite:
            self._entries[key] = (clean_name, clean_body)

    def _load(self) -> None:
        """从官方 Raw_ClientLocalization_*.mtga 加载所有 AbilityHanger 机制解释。"""
        if not self.db_path or not self.db_path.is_file():
            return

        conn = _open_readonly_sqlite(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT Key, enUS
                FROM Loc
                WHERE (
                    Key LIKE 'AbilityHanger/Keyword/%'
                    OR Key LIKE 'AbilityHanger/AbilityWord/%'
                    OR Key LIKE 'AbilityHanger/Counters/%'
                    OR Key LIKE 'AbilityHanger/Designation/%'
                    OR Key LIKE 'AbilityHanger/SpecialHangers/%'
                )
                  AND enUS IS NOT NULL AND length(enUS) > 0
                """
            ).fetchall()
        finally:
            conn.close()

        raw_map: dict[str, str] = {str(r["Key"]): str(r["enUS"]) for r in rows}

        # 第一轮：优先配对处理 *_Body 与对应的 *_Title / *_Header
        for key, body in raw_map.items():
            if not key.endswith("_Body"):
                continue
            stem = key[: -len("_Body")]
            # 跳过纯数字变体（如 Adapt1_Body），保留通用版本
            if re.search(r"_?\d+$", stem):
                continue
            title = raw_map.get(f"{stem}_Title") or raw_map.get(f"{stem}_Header") or ""
            if not title:
                short_key = stem.rsplit("/", 1)[-1]
                short_key = re.sub(r"Reference$", "", short_key)
                short_key = re.sub(r"_[NX]$", "", short_key)
                title = _CAMEL_SPLIT_RE.sub(" ", short_key.replace("_", " "))
            # 通用 Body（无 _N / Reference 后缀）权重更高
            prefer = not stem.endswith("Reference")
            self._register(title, body, prefer_overwrite=prefer)

        # 第二轮：处理直接以机制名作为 Key 的标准词条（如 AbilityHanger/Keyword/Evoke, Menace）
        for key, body in raw_map.items():
            if any(
                key.endswith(sfx)
                for sfx in ("_Body", "_Title", "_Header", "_Reference", "BodyNoParams")
            ):
                continue
            short_key = key.rsplit("/", 1)[-1]
            if re.search(r"\d+$", short_key):
                continue
            title = raw_map.get(f"{key}_Title") or raw_map.get(f"{key}_Header")
            if not title:
                title = _CAMEL_SPLIT_RE.sub(" ", short_key.replace("_", " "))
            self._register(title, body, prefer_overwrite=False)

    def lookup(self, query: str) -> list[tuple[str, str]]:
        """精确或模糊查询关键字官方规则说明。"""
        q = _normalize_keyword_name(query).lower()
        if not q:
            return []
        if q in self._entries:
            return [self._entries[q]]

        # 常见复数/变形兜底（例如 stun counters -> stun counter）
        if q.endswith("s") and q[:-1] in self._entries:
            return [self._entries[q[:-1]]]

        # 前缀与子串模糊匹配（最多返回 5 条最相关结果）
        prefix_hits = [v for k, v in self._entries.items() if k.startswith(q)]
        if prefix_hits:
            return prefix_hits[:5]
        sub_hits = [v for k, v in self._entries.items() if q in k]
        return sub_hits[:5]

    def extract_from_abilities(
        self,
        ability_lines: list[str],
        exclude_keys: set[str] | None = None,
        skip_basic: bool = True,
    ) -> list[tuple[str, str]]:
        """从一组单卡异能文本中精准提取需要注解的官方关键字与机制规则。

        匹配策略（零噪音）：
        1. 行首关键字/异能词位置（如 `Impending 5—{1}{B}`、`Evoke {U/B}{U/B}`、`Threshold — ...`、`Ward {2}`）；
        2. 整行由逗号分隔的关键字列表（如 `Menace, lifelink, haste`）；
        3. 正文中明确出现的白名单高价值机制/指示物短语（如 `stun counter`、`surveil`、`offspring`）。
        """
        if not ability_lines or not self._entries:
            return []

        excluded = {k.lower() for k in (exclude_keys or set())}
        if skip_basic:
            excluded |= _BASIC_KEYWORDS_SKIP_AUTO

        found: list[tuple[str, str]] = []
        found_keys: set[str] = set()

        def _try_add(term: str) -> None:
            norm = _normalize_keyword_name(term).lower()
            if (
                not norm
                or len(norm) < 4
                or norm in excluded
                or norm in found_keys
                or norm in _AMBIGUOUS_ENGLISH_STOPWORDS
            ):
                return
            entry = self._entries.get(norm)
            if not entry and norm.endswith("s"):
                entry = self._entries.get(norm[:-1])
                norm = norm[:-1]
            if entry and norm not in excluded and norm not in found_keys:
                found_keys.add(norm)
                found.append(entry)

        joined_lower = "\n".join(ability_lines).lower()

        # 策略 1 & 2：解析每条异能的行首关键字/异能词与纯关键字行
        for raw_line in ability_lines:
            line = raw_line.strip()
            if not line:
                continue

            # 异能词前缀：如 "Threshold — Whenever ..." 或 "Impending 5—{1}{B}"
            dash_match = re.match(r"^([A-Za-z][A-Za-z\s'-]{2,26}?)(?:\s+\d+)?\s*[—–-]", line)
            if dash_match:
                _try_add(dash_match.group(1))

            # 行首关键字 + 费用/数字：如 "Evoke {U/B}{U/B}"、"Ward {2}"、"Cycling {2}"
            kw_cost_match = re.match(r"^([A-Za-z][A-Za-z\s]{2,24}?)\s+(?:\{|\d+)", line)
            if kw_cost_match:
                _try_add(kw_cost_match.group(1))

            # 纯关键字行（无句号，长度较短，例如 "Flying, trample" 或 "First strike, menace"）
            if "." not in line and len(line) <= 60:
                for part in line.split(","):
                    _try_add(part.strip())

        # 策略 3：在全文中按严格词边界扫描高价值机制/指示物白名单（含新系列机制）
        for mech in _ALWAYS_EXTRACT_MECHANICS:
            if mech in excluded or mech in found_keys:
                continue
            if mech not in self._entries:
                continue
            # 兼容复数形式（如 stun counters）
            if re.search(rf"\b{re.escape(mech)}s?\b", joined_lower):
                found_keys.add(mech)
                found.append(self._entries[mech])

        return found


class CardDatabase:
    """MTGA 本地离线卡牌、异能、枚举、提示词与官方关键字词典数据库。"""

    def __init__(
        self,
        official_db_path: Path | None,
        extras_db_path: Path | None = None,
        client_loc_db_path: Path | None = None,
    ) -> None:
        """初始化只读卡牌数据库连接与基础字典缓存。

        参数:
            official_db_path: 官方 Raw_CardDatabase_*.mtga 路径。
            extras_db_path: 可选的 BepInEx 扩展库路径（用于中文本地化）。
            client_loc_db_path: 可选的官方 Raw_ClientLocalization_*.mtga 路径（用于关键字规则词典）。
        """
        self.official_db_path = official_db_path
        self.extras_db_path = extras_db_path
        self.client_loc_db_path = client_loc_db_path
        self._conn_en: sqlite3.Connection | None = (
            _open_readonly_sqlite(official_db_path) if official_db_path else None
        )
        self._conn_zh: sqlite3.Connection | None = (
            _open_readonly_sqlite(extras_db_path) if extras_db_path else None
        )
        self.glossary = KeywordGlossary(client_loc_db_path)
        self._zh_loc_table: str | None = self._detect_zh_table()
        self._enums: dict[str, dict[int, str]] = {}
        self._prompts: dict[int, str] = {}
        self._load_enums_and_prompts()

    def _detect_zh_table(self) -> str | None:
        """自动探测扩展库中的中文本地化表名（兼容 zhCN 及晨曦之光注入的 jaJP）。"""
        if not self._conn_zh:
            return None
        cur = self._conn_zh.cursor()
        tables = {
            row[0]
            for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for candidate in ("Localizations_zhCN", "Localizations_zhHans", "Localizations_jaJP"):
            if candidate in tables:
                sample = cur.execute(
                    f"SELECT Loc FROM {candidate} WHERE Loc IS NOT NULL AND length(Loc) > 2 LIMIT 20"
                ).fetchall()
                if any(re.search(r"[\u4e00-\u9fff]", r[0] or "") for r in sample):
                    return candidate
        return None

    def _load_enums_and_prompts(self) -> None:
        """预加载所有 Enums 与 Prompts 映射表到内存。"""
        if not self._conn_en:
            return
        cur = self._conn_en.cursor()
        for row in cur.execute(
            """
            SELECT e.Type, e.Value, l.Loc
            FROM Enums e
            LEFT JOIN Localizations_enUS l ON e.LocId = l.LocId AND l.Formatted = 1
            """
        ):
            self._enums.setdefault(row["Type"], {})[int(row["Value"])] = _clean_text(row["Loc"])

        for row in cur.execute(
            """
            SELECT p.Id, l.Loc
            FROM Prompts p
            LEFT JOIN Localizations_enUS l ON p.LocId = l.LocId AND l.Formatted = 1
            """
        ):
            if row["Loc"]:
                self._prompts[int(row["Id"])] = _clean_text(row["Loc"])

    def _lookup_loc_en(self, loc_id: int | None) -> str:
        """按 LocId 查询官方英文文本。"""
        if not self._conn_en or not loc_id:
            return ""
        row = self._conn_en.execute(
            "SELECT Loc FROM Localizations_enUS WHERE LocId = ? ORDER BY Formatted DESC LIMIT 1",
            (loc_id,),
        ).fetchone()
        return _clean_text(row["Loc"]) if row else ""

    def _lookup_zh_title(self, grp_id: int) -> str:
        """从汉化扩展库查询卡牌中文名称。"""
        if not self._conn_zh or not self._zh_loc_table:
            return ""
        row = self._conn_zh.execute(
            f"""
            SELECT l.Loc
            FROM Cards c
            LEFT JOIN {self._zh_loc_table} l ON c.TitleId = l.LocId
            WHERE c.GrpId = ?
            ORDER BY l.Formatted DESC
            LIMIT 1
            """,
            (grp_id,),
        ).fetchone()
        return _clean_text(row["Loc"]) if row and row["Loc"] else ""

    def _parse_enum_list(self, enum_type: str, raw: str | None) -> tuple[str, ...]:
        """解析逗号分隔的整数枚举字段。"""
        if not raw:
            return ()
        mapping = self._enums.get(enum_type, {})
        result: list[str] = []
        for part in str(raw).split(","):
            part = part.strip()
            if not part:
                continue
            try:
                val = int(part)
                name = mapping.get(val)
                if name:
                    result.append(name)
            except ValueError:
                continue
        return tuple(result)

    @lru_cache(maxsize=4096)
    def get_card(self, grp_id: int) -> CardInfo | None:
        """按 GrpId 查询完整卡牌信息（带内存 LRU 缓存）。"""
        if not self._conn_en or not grp_id:
            return None
        row = self._conn_en.execute(
            """
            SELECT GrpId, TitleId, OldSchoolManaText, Power, Toughness,
                   Colors, Types, Subtypes, Supertypes, IsToken, ExpansionCode,
                   AbilityIds, LinkedFaceGrpIds
            FROM Cards
            WHERE GrpId = ?
            """,
            (grp_id,),
        ).fetchone()
        if not row:
            return None

        name_en = self._lookup_loc_en(row["TitleId"])
        name_zh = self._lookup_zh_title(grp_id)

        abilities_en: list[str] = []
        ability_map: dict[int, str] = {}
        raw_abilities = row["AbilityIds"] or ""
        for pair in str(raw_abilities).split(","):
            pair = pair.strip()
            if not pair:
                continue
            if ":" in pair:
                aid_str, tid_str = pair.split(":", 1)
                try:
                    aid = int(aid_str)
                    tid = int(tid_str)
                except ValueError:
                    continue
                text = self._lookup_loc_en(tid)
                if text:
                    text = text.replace("CARDNAME", name_en or "this card")
                    abilities_en.append(text)
                    ability_map[aid] = text
            else:
                try:
                    aid = int(pair)
                except ValueError:
                    continue
                text = self.get_ability_text(aid, card_name=name_en)
                if text:
                    abilities_en.append(text)
                    ability_map[aid] = text

        linked_faces: list[int] = []
        for token in str(row["LinkedFaceGrpIds"] or "").split(","):
            token = token.strip()
            if token.isdigit():
                linked_faces.append(int(token))

        return CardInfo(
            grp_id=int(row["GrpId"]),
            name_en=name_en or f"Card#{grp_id}",
            name_zh=name_zh,
            mana_cost=format_old_school_mana(row["OldSchoolManaText"]),
            types=self._parse_enum_list("CardType", row["Types"]),
            subtypes=self._parse_enum_list("SubType", row["Subtypes"]),
            supertypes=self._parse_enum_list("SuperType", row["Supertypes"]),
            colors=self._parse_enum_list("Color", row["Colors"]),
            power=str(row["Power"] or ""),
            toughness=str(row["Toughness"] or ""),
            is_token=bool(row["IsToken"]),
            expansion=str(row["ExpansionCode"] or ""),
            abilities_en=tuple(abilities_en),
            ability_map_en=ability_map,
            linked_face_grp_ids=tuple(linked_faces),
        )

    @lru_cache(maxsize=4096)
    def get_ability_text(self, ability_id: int, card_name: str = "") -> str:
        """按 AbilityId 查询异能英文规则文本。"""
        if not self._conn_en or not ability_id:
            return ""
        row = self._conn_en.execute(
            """
            SELECT l.Loc
            FROM Abilities a
            LEFT JOIN Localizations_enUS l ON a.TextId = l.LocId
            WHERE a.Id = ?
            ORDER BY l.Formatted DESC
            LIMIT 1
            """,
            (ability_id,),
        ).fetchone()
        text = _clean_text(row["Loc"]) if row and row["Loc"] else ""
        if card_name and text:
            text = text.replace("CARDNAME", card_name)
        return text

    def get_prompt_text(self, prompt_id: int | None) -> str:
        """按 PromptId 查询提示词文本。"""
        if not prompt_id:
            return ""
        return self._prompts.get(int(prompt_id), f"Prompt#{prompt_id}")

    def close(self) -> None:
        """关闭 SQLite 只读连接。"""
        if self._conn_en:
            self._conn_en.close()
            self._conn_en = None
        if self._conn_zh:
            self._conn_zh.close()
            self._conn_zh = None
