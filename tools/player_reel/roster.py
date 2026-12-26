"""球隊名冊載入、同名消歧與本機隱私真名萃取模組 (tools/player_reel/roster.py)。

設計原則：
- 嚴格使用 `player_uid` 作為唯一識別，杜絕同隊同名選手（如 4 位 `蔡〇宇`）錯誤合併。
- 公開名冊 `config/roster_mapping.yaml` 僅含遮罩姓名與背號／年份／組別，絕不寫入真名。
- 排除 `coach_pitch_888` 與所有「教練拋打」紀錄。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

import yaml

# 支援直接以腳本執行
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from tools.player_reel.models import is_coach_pitch_player

DEFAULT_DB_PATH = Path("data/pirates.db")
DEFAULT_PUBLIC_ROSTER_PATH = Path("config/roster_mapping.yaml")
DEFAULT_LOCAL_ROSTER_PATH = Path("config/roster_mapping.local.yaml")


class PlayerNotFoundError(ValueError):
    """查詢不到符合的球員。"""


class AmbiguousPlayerError(ValueError):
    """查詢條件命中多位同名或同背號球員，必須強制消歧。"""

    def __init__(self, query: str, candidates: list["RosterPlayer"]) -> None:
        self.query = query
        self.candidates = candidates
        desc = ", ".join(
            f"{c.player_uid}（背號:{'/'.join(c.jersey_numbers) or '-'}，年份:{'/'.join(map(str, c.active_seasons)) or '-'}）"
            for c in candidates
        )
        super().__init__(
            f"球員查詢「{query}」命中 {len(candidates)} 位同名選手，請改用 player_uid 指定：{desc}"
        )


@dataclass
class RosterPlayer:
    """單一球員名冊資料（公開欄位＋選填本機私用覆寫欄位）。"""

    player_uid: str
    masked_name: str
    birth_ym: Optional[str] = None
    jersey_numbers: list[str] = field(default_factory=list)
    active_seasons: list[int] = field(default_factory=list)
    age_groups: list[str] = field(default_factory=list)
    local_display_name: Optional[str] = None
    aliases: list[str] = field(default_factory=list)

    @property
    def primary_jersey(self) -> str:
        return self.jersey_numbers[0] if self.jersey_numbers else ""

    def display_name(self, mode: Literal["masked", "local"] = "masked") -> str:
        if mode == "local" and self.local_display_name:
            return self.local_display_name
        return self.masked_name


def _open_readonly_db(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(
            f"找不到資料庫檔案：{path}（請先執行：python scripts/state_store.py pull --assets db）"
        )
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


def generate_roster_from_db(
    db_path: Path | str = DEFAULT_DB_PATH,
    output_path: Path | str = DEFAULT_PUBLIC_ROSTER_PATH,
) -> Path:
    """由唯讀 SQLite 資料庫自動生成公開安全版 `config/roster_mapping.yaml`（零真名）。"""
    conn = _open_readonly_db(db_path)
    try:
        player_rows = conn.execute(
            """
            SELECT player_uid, masked_name, birth_ym
            FROM players
            ORDER BY player_uid ASC;
            """
        ).fetchall()

        roster_rows = conn.execute(
            """
            SELECT tr.player_uid, tr.jersey_number, l.year, l.age_group
            FROM team_rosters tr
            JOIN teams t ON tr.team_id = t.team_id
            JOIN leagues l ON t.league_id = l.league_id
            ORDER BY l.year DESC, t.team_id DESC, tr.player_uid ASC;
            """
        ).fetchall()
    finally:
        conn.close()

    meta_by_uid: dict[str, dict[str, object]] = {}
    for row in roster_rows:
        uid = str(row["player_uid"])
        bucket = meta_by_uid.setdefault(
            uid,
            {"jerseys": [], "seasons": set(), "age_groups": set()},
        )
        jersey = str(row["jersey_number"] or "").strip()
        jerseys: list[str] = bucket["jerseys"]  # type: ignore[assignment]
        if jersey and jersey not in jerseys:
            jerseys.append(jersey)
        if row["year"] is not None:
            bucket["seasons"].add(int(row["year"]))  # type: ignore[attr-defined]
        age = str(row["age_group"] or "").strip()
        if age:
            bucket["age_groups"].add(age)  # type: ignore[attr-defined]

    players_payload: list[dict[str, object]] = []
    skipped_coach = 0
    for pr in player_rows:
        uid = str(pr["player_uid"])
        masked = str(pr["masked_name"] or "")
        if is_coach_pitch_player(uid, masked):
            skipped_coach += 1
            continue
        meta = meta_by_uid.get(uid, {"jerseys": [], "seasons": set(), "age_groups": set()})
        players_payload.append(
            {
                "player_uid": uid,
                "masked_name": masked,
                "birth_ym": pr["birth_ym"] or None,
                "jersey_numbers": list(meta["jerseys"]),  # type: ignore[arg-type]
                "active_seasons": sorted(meta["seasons"]),  # type: ignore[arg-type]
                "age_groups": sorted(meta["age_groups"]),  # type: ignore[arg-type]
            }
        )

    doc = {
        "version": 1,
        "privacy_mode": "masked_only",
        "excluded_coach_pitch_count": skipped_coach,
        "players": players_payload,
    }

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# 台中小海盜公開安全名冊對照表（由 tools/player_reel/roster.py 自動生成）\n"
        "# 嚴禁寫入真實姓名；本機私用真名請置於 .gitignore 之 config/roster_mapping.local.yaml\n"
    )
    body = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)
    out.write_text(header + body, encoding="utf-8")
    return out


def extract_local_real_names(
    local_override_path: Path | str = DEFAULT_LOCAL_ROSTER_PATH,
) -> set[str]:
    """從本機私用覆寫檔萃取真實姓名／非遮罩別名，供隱私閘道反向掃描公開產物。"""
    path = Path(local_override_path)
    if not path.exists():
        return set()
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    if not isinstance(data, dict):
        return set()

    entries = data.get("players") or []
    real_names: set[str] = set()
    if isinstance(entries, dict):
        # 支援 mapping 格式：{player_uid: {local_display_name, aliases}}
        iter_items = entries.values()
    elif isinstance(entries, list):
        iter_items = entries
    else:
        return set()

    for item in iter_items:
        if not isinstance(item, dict):
            continue
        ldn = str(item.get("local_display_name") or item.get("real_name") or "").strip()
        if len(ldn) >= 2 and "〇" not in ldn:
            real_names.add(ldn)
        for alias in item.get("aliases") or []:
            a = str(alias or "").strip()
            # 排除背號（#12）、遮罩名（含 〇）與過短單字
            if len(a) >= 2 and "〇" not in a and not a.startswith("#") and not a.isdigit():
                real_names.add(a)
    return real_names


class RosterRegistry:
    """記憶體名冊註冊表，支援公開名冊＋本機私用覆寫合併與同名強制消歧。"""

    def __init__(self, players: list[RosterPlayer]) -> None:
        self._players: dict[str, RosterPlayer] = {p.player_uid: p for p in players}

    @property
    def players(self) -> dict[str, RosterPlayer]:
        return self._players

    @classmethod
    def load(
        cls,
        public_path: Path | str = DEFAULT_PUBLIC_ROSTER_PATH,
        local_override_path: Path | str | None = None,
    ) -> "RosterRegistry":
        pub_file = Path(public_path)
        if not pub_file.exists():
            raise FileNotFoundError(f"找不到公開名冊檔：{pub_file}")
        pub_data = yaml.safe_load(pub_file.read_text(encoding="utf-8-sig")) or {}
        players_map: dict[str, RosterPlayer] = {}

        for raw in pub_data.get("players") or []:
            if not isinstance(raw, dict):
                continue
            uid = str(raw.get("player_uid") or "").strip()
            masked = str(raw.get("masked_name") or "").strip()
            if not uid or is_coach_pitch_player(uid, masked):
                continue
            players_map[uid] = RosterPlayer(
                player_uid=uid,
                masked_name=masked,
                birth_ym=str(raw["birth_ym"]).strip() if raw.get("birth_ym") else None,
                jersey_numbers=[str(j).strip() for j in (raw.get("jersey_numbers") or []) if str(j).strip()],
                active_seasons=[int(y) for y in (raw.get("active_seasons") or [])],
                age_groups=[str(g).strip() for g in (raw.get("age_groups") or []) if str(g).strip()],
                aliases=[str(a).strip() for a in (raw.get("aliases") or []) if str(a).strip()],
            )

        if local_override_path is not None:
            local_file = Path(local_override_path)
            if local_file.exists():
                local_data = yaml.safe_load(local_file.read_text(encoding="utf-8-sig")) or {}
                raw_local = local_data.get("players") or []
                local_items: list[tuple[str, dict[str, object]]] = []
                if isinstance(raw_local, dict):
                    for k, v in raw_local.items():
                        if isinstance(v, dict):
                            local_items.append((str(k).strip(), v))
                elif isinstance(raw_local, list):
                    for v in raw_local:
                        if isinstance(v, dict) and v.get("player_uid"):
                            local_items.append((str(v["player_uid"]).strip(), v))
                for uid, ov in local_items:
                    if uid not in players_map or is_coach_pitch_player(uid):
                        continue
                    target = players_map[uid]
                    ldn = str(ov.get("local_display_name") or ov.get("real_name") or "").strip()
                    if ldn:
                        target.local_display_name = ldn
                    for alias in ov.get("aliases") or []:
                        a = str(alias or "").strip()
                        if a and a not in target.aliases:
                            target.aliases.append(a)

        return cls(list(players_map.values()))

    def _narrow(
        self,
        candidates: list[RosterPlayer],
        *,
        season: Optional[int] = None,
        jersey: Optional[str] = None,
    ) -> list[RosterPlayer]:
        out = candidates
        if season is not None:
            narrowed = [p for p in out if season in p.active_seasons]
            if narrowed:
                out = narrowed
        if jersey is not None:
            j = str(jersey).strip().lstrip("#")
            narrowed = [p for p in out if j in p.jersey_numbers]
            if narrowed:
                out = narrowed
        return out

    def resolve_player(
        self,
        query: str,
        *,
        season: Optional[int] = None,
        jersey: Optional[str] = None,
    ) -> RosterPlayer:
        """將 player_uid、遮罩名、本機真名、別名或背號解析為唯一球員。"""
        q = (query or "").strip()
        if not q:
            raise PlayerNotFoundError("球員查詢字串不得為空")
        if is_coach_pitch_player(q):
            raise PlayerNotFoundError(f"已排除教練拋打紀錄：{q}")

        # 1. 精準 player_uid
        if q in self._players:
            return self._players[q]

        # 2. 遮罩姓名（多位同名時先嘗試以 season/jersey 消歧，仍多筆則強制報錯）
        all_p = list(self._players.values())
        for matcher in (
            lambda p: p.masked_name == q,
            lambda p: bool(p.local_display_name) and p.local_display_name == q,
            lambda p: q in p.aliases,
            lambda p: q.lstrip("#") in p.jersey_numbers if q.lstrip("#").isdigit() else False,
        ):
            hits = [p for p in all_p if matcher(p)]
            if not hits:
                continue
            hits = self._narrow(hits, season=season, jersey=jersey)
            if len(hits) == 1:
                return hits[0]
            raise AmbiguousPlayerError(q, hits)

        raise PlayerNotFoundError(f"名冊中找不到符合「{q}」的球員")

    def get_display_name(
        self,
        player_uid: str,
        mode: Literal["masked", "local"] = "masked",
    ) -> str:
        player = self._players.get(player_uid)
        if player is None:
            return player_uid.split("_")[0]
        return player.display_name(mode=mode)

    def get_jersey(self, player_uid: str) -> str:
        player = self._players.get(player_uid)
        return player.primary_jersey if player else ""


def main() -> None:
    parser = argparse.ArgumentParser(description="從 pirates.db 生成公開安全名冊 roster_mapping.yaml")
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH))
    parser.add_argument("--output", type=str, default=str(DEFAULT_PUBLIC_ROSTER_PATH))
    args = parser.parse_args()
    out = generate_roster_from_db(db_path=args.db, output_path=args.output)
    reg = RosterRegistry.load(out)
    print(f"已生成公開安全名冊：{out}（共 {len(reg.players)} 位球員，已排除教練拋打）")


if __name__ == "__main__":
    main()
