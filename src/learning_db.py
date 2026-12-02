"""学習画面のデータ（一度使ったカスタムと、試合ごとのキル・デス）を DB に保存・検索する。

テーブル（なければ ensure_tables() で作る）:
    loadout            一度使ったカスタム。武器とアタッチメントの組み合わせで 1 行
    loadout_attachment カスタムに付けたアタッチメント（スロットごとに 1 行）
    match_record       試合ごとの戦績（キル・デス・ゲームモード・マップ・メモ・日時）

アタッチメントは {スロット名: ident} の辞書で受け渡しする（brute_force.py の combinations と同じ形）。
"""

import json
import os
from datetime import datetime

from brute_force import SLOTS
from db import ROOT, connect

# 戦績に記録するゲームモード（画面のプルダウンの選択肢）
GAME_MODES = ["ドミネーション", "チームデスマッチ", "ハードポイント", "キルコンファーム"]

# マップの選択肢はプロジェクト直下の maps.json に書く（["マップ名", ...]）
MAPS_PATH = os.path.join(ROOT, "maps.json")


def load_maps(path=MAPS_PATH):
    """maps.json のマップ名のリストを返す（ファイルがなければ空）。"""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        maps = json.load(f)
    if not isinstance(maps, list) or not all(isinstance(m, str) for m in maps):
        raise ValueError("maps.json はマップ名（文字列）の配列で書いてください")
    return [m.strip() for m in maps if m.strip()]

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS loadout (
        id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        weapon_id INT NOT NULL COMMENT '武器ID',
        signature VARCHAR(255) NOT NULL COMMENT 'アタッチメントの組み合わせ（slot:ident を | でつなぐ）',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '登録日時',
        UNIQUE KEY uq_loadout (weapon_id, signature)
    ) COMMENT='学習：一度使ったカスタム'
    """,
    """
    CREATE TABLE IF NOT EXISTS loadout_attachment (
        loadout_id INT NOT NULL COMMENT 'カスタムID',
        slot VARCHAR(20) NOT NULL COMMENT 'スロット名（テーブル名）',
        ident INT NOT NULL COMMENT '武器内アタッチメント番号',
        PRIMARY KEY (loadout_id, slot),
        CONSTRAINT fk_loadout_attachment FOREIGN KEY (loadout_id) REFERENCES loadout (id) ON DELETE CASCADE
    ) COMMENT='学習：カスタムに付けたアタッチメント'
    """,
    """
    CREATE TABLE IF NOT EXISTS match_record (
        id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        loadout_id INT NOT NULL COMMENT 'カスタムID',
        kills INT NOT NULL COMMENT 'キル数',
        deaths INT NOT NULL COMMENT 'デス数',
        game_mode VARCHAR(30) NULL COMMENT 'ゲームモード（GAME_MODES のどれか）',
        map_name VARCHAR(50) NULL COMMENT 'マップ（maps.json のどれか）',
        note VARCHAR(255) NULL COMMENT 'メモ',
        played_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '試合日時',
        KEY idx_match_loadout (loadout_id, played_at),
        CONSTRAINT fk_match_loadout FOREIGN KEY (loadout_id) REFERENCES loadout (id) ON DELETE CASCADE
    ) COMMENT='学習：試合ごとの戦績'
    """,
]


# match_record に後から追加した列（列名, 定義）。追加した順に並べる
ADDED_COLUMNS = [
    ("game_mode", "VARCHAR(30) NULL COMMENT 'ゲームモード（GAME_MODES のどれか）' AFTER deaths"),
    ("map_name", "VARCHAR(50) NULL COMMENT 'マップ（maps.json のどれか）' AFTER game_mode"),
]


def ensure_tables():
    """学習用のテーブルがなければ作る。"""
    conn = connect()
    try:
        cursor = conn.cursor()
        for sql in SCHEMA:
            cursor.execute(sql)
        # 後から追加した列は、古いテーブルにはここで足す
        for column, definition in ADDED_COLUMNS:
            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'match_record' AND COLUMN_NAME = %s",
                (column,),
            )
            if cursor.fetchone()[0] == 0:
                cursor.execute(f"ALTER TABLE match_record ADD COLUMN {column} {definition}")
        conn.commit()
    finally:
        conn.close()


def signature(attachments):
    """{スロット: ident} を、並び順を揃えた文字列にする（同じ組み合わせなら同じ文字列）。"""
    return "|".join(f"{slot}:{attachments[slot]}" for slot in SLOTS if slot in attachments)


def find_or_create_loadout(weapon_id, attachments):
    """同じ組み合わせのカスタムがあればその id、なければ登録して id を返す。戻り値は (id, 新しく登録したか)。"""
    sig = signature(attachments)
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM loadout WHERE weapon_id = %s AND signature = %s", (weapon_id, sig))
        row = cursor.fetchone()
        if row:
            return row[0], False
        cursor.execute("INSERT INTO loadout (weapon_id, signature) VALUES (%s, %s)", (weapon_id, sig))
        loadout_id = cursor.lastrowid
        cursor.executemany(
            "INSERT INTO loadout_attachment (loadout_id, slot, ident) VALUES (%s, %s, %s)",
            [(loadout_id, slot, ident) for slot, ident in attachments.items()],
        )
        conn.commit()
        return loadout_id, True
    finally:
        conn.close()


def _summaries(cursor, where, params):
    """カスタムの一覧を、戦績の合計付きで返す。"""
    cursor.execute(
        f"""
        SELECT l.id, l.weapon_id, l.created_at,
               COUNT(m.id) AS matches,
               COALESCE(SUM(m.kills), 0) AS kills,
               COALESCE(SUM(m.deaths), 0) AS deaths,
               MAX(m.played_at) AS last_played
        FROM loadout l
        LEFT JOIN match_record m ON m.loadout_id = l.id
        WHERE {where}
        GROUP BY l.id, l.weapon_id, l.created_at
        """,
        params,
    )
    loadouts = {r["id"]: {**r, "attachments": {}} for r in cursor.fetchall()}
    if loadouts:
        ids = list(loadouts)
        cursor.execute(
            f"SELECT loadout_id, slot, ident FROM loadout_attachment WHERE loadout_id IN ({', '.join(['%s'] * len(ids))})",
            ids,
        )
        for r in cursor.fetchall():
            loadouts[r["loadout_id"]]["attachments"][r["slot"]] = r["ident"]
    for lo in loadouts.values():
        lo["kills"] = int(lo["kills"])
        lo["deaths"] = int(lo["deaths"])
        lo["kd"] = kd_ratio(lo["kills"], lo["deaths"])
    return list(loadouts.values())


def search_loadouts(weapon_id, selected):
    """その武器のカスタムのうち、selected のアタッチメントをすべて含むものを返す（部分一致）。

    selected が空なら、その武器のカスタムを全部返す。最後に使った順（未使用は登録の新しい順で後ろ）。
    """
    conn = connect()
    try:
        cursor = conn.cursor(dictionary=True)
        loadouts = _summaries(cursor, "l.weapon_id = %s", (weapon_id,))
    finally:
        conn.close()
    matched = [lo for lo in loadouts
               if all(lo["attachments"].get(slot) == ident for slot, ident in selected.items())]
    matched.sort(key=lambda lo: (lo["last_played"] or datetime.min, lo["created_at"]), reverse=True)
    return matched


def get_loadout(loadout_id):
    """カスタム 1 件を戦績の合計付きで返す。なければ None。"""
    conn = connect()
    try:
        cursor = conn.cursor(dictionary=True)
        rows = _summaries(cursor, "l.id = %s", (loadout_id,))
    finally:
        conn.close()
    return rows[0] if rows else None


def add_record(loadout_id, kills, deaths, game_mode=None, map_name=None, note=None, played_at=None):
    """試合の戦績を 1 件追加する。

    game_mode : GAME_MODES のどれか（それ以外は ValueError）
    map_name  : maps.json のどれか（それ以外は ValueError）
    """
    if game_mode is not None and game_mode not in GAME_MODES:
        raise ValueError(f"ゲームモードが正しくありません: {game_mode!r}")
    if map_name is not None and map_name not in load_maps():
        raise ValueError(f"マップが maps.json にありません: {map_name!r}")
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO match_record (loadout_id, kills, deaths, game_mode, map_name, note, played_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (loadout_id, kills, deaths, game_mode, map_name, note or None, played_at or datetime.now()),
        )
        conn.commit()
    finally:
        conn.close()


def list_records(loadout_id):
    """カスタムの戦績を新しい順で返す。"""
    conn = connect()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, kills, deaths, game_mode, map_name, note, played_at FROM match_record WHERE loadout_id = %s "
            "ORDER BY played_at DESC, id DESC",
            (loadout_id,),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    for r in rows:
        r["kd"] = kd_ratio(r["kills"], r["deaths"])
    return rows


def delete_record(record_id):
    """戦績を 1 件消す。消した戦績のカスタム id を返す（なければ None）。"""
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT loadout_id FROM match_record WHERE id = %s", (record_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        cursor.execute("DELETE FROM match_record WHERE id = %s", (record_id,))
        conn.commit()
        return row[0]
    finally:
        conn.close()


def kd_ratio(kills, deaths):
    """K/D（デス 0 のときはキル数そのまま）。"""
    return kills / deaths if deaths else float(kills)
