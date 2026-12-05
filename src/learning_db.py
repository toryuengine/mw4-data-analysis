"""学習画面のデータ（一度使ったカスタムと、試合ごとのキル・デス）を DB に保存・検索する。

テーブル（なければ ensure_tables() で作る）:
    loadout            一度使ったカスタム。武器とアタッチメントの組み合わせで 1 行（is_favorite: お気に入りの ★）
    loadout_attachment カスタムに付けたアタッチメント（スロットごとに 1 行）
    game_mode          ゲームモードの一覧。is_active フラグが 1 のものだけプルダウンに出す
    game_map           マップの一覧。is_active フラグが 1 のものだけプルダウンに出す
    match_record       試合ごとの戦績（キル・デス・勝敗・ゲームモード・マップ・メモ・記録日時）

アタッチメントは {スロット名: ident} の辞書で受け渡しする（brute_force.py の combinations と同じ形）。

ゲームモード・マップの表示・非表示は is_active で切り替える（行は消さない。過去の戦績の名前は残る）:
    UPDATE game_map  SET is_active = 0 WHERE name = 'カフェ';            -- プルダウンに出さない
    UPDATE game_mode SET is_active = 1 WHERE name = 'ドミネーション';    -- また出す
    INSERT INTO game_map (name, sort_order) VALUES ('新マップ', 23);     -- 追加
"""

from datetime import datetime

from brute_force import SLOTS
from db import connect

# 選択肢のテーブル: テーブル名 -> (説明, 初めて作ったときに登録する名前。この順でプルダウンに並ぶ)
CHOICE_TABLES = {
    "game_mode": ("ゲームモード", [
        "ドミネーション", "チームデスマッチ", "ハードポイント", "キルコンファーム",
    ]),
    "game_map": ("マップ", [
        "オーバーフロー", "カフェ", "キャシェット", "キャニオン", "キルブロック", "コール",
        "シップメント", "シュートハウス", "スマグラー", "セントリー", "トランジット213",
        "ニューヨーク", "ノーティカル", "バックスタブ", "ミニストリー", "ミューニション", "ムンバイ",
        "ライブラリ", "リアクター U92", "リチウム", "ルーフトップ", "ロータス",
    ]),
}


def _choice_table_sql(table, label):
    return f"""
    CREATE TABLE IF NOT EXISTS {table} (
        id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(50) NOT NULL COMMENT '{label}名',
        is_active TINYINT(1) NOT NULL DEFAULT 1 COMMENT '1: プルダウンに出す / 0: 出さない',
        sort_order INT NOT NULL DEFAULT 0 COMMENT 'プルダウンの並び順（小さいほど上）',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '登録日時',
        UNIQUE KEY uq_{table}_name (name)
    ) COMMENT='学習：{label}の一覧'
    """


SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS loadout (
        id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        weapon_id INT NOT NULL COMMENT '武器ID',
        signature VARCHAR(255) NOT NULL COMMENT 'アタッチメントの組み合わせ（slot:ident を | でつなぐ）',
        is_favorite TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1: お気に入り（学習画面の ★）',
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
    *[_choice_table_sql(table, label) for table, (label, _) in CHOICE_TABLES.items()],
    """
    CREATE TABLE IF NOT EXISTS match_record (
        id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        loadout_id INT NOT NULL COMMENT 'カスタムID',
        kills INT NOT NULL COMMENT 'キル数',
        deaths INT NOT NULL COMMENT 'デス数',
        is_win TINYINT(1) NULL COMMENT '勝敗（1: 勝ち / 0: 負け）',
        mode_id INT NULL COMMENT 'ゲームモードID（game_mode.id）',
        map_id INT NULL COMMENT 'マップID（game_map.id）',
        note VARCHAR(255) NULL COMMENT 'メモ',
        played_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '記録した日時（自動）',
        KEY idx_match_loadout (loadout_id, played_at),
        CONSTRAINT fk_match_loadout FOREIGN KEY (loadout_id) REFERENCES loadout (id) ON DELETE CASCADE,
        CONSTRAINT fk_match_mode FOREIGN KEY (mode_id) REFERENCES game_mode (id),
        CONSTRAINT fk_match_map FOREIGN KEY (map_id) REFERENCES game_map (id)
    ) COMMENT='学習：試合ごとの戦績'
    """,
]

# 後から追加した列（テーブル, 列名, ALTER TABLE ... ADD に続ける定義）。追加した順に並べる
ADDED_COLUMNS = [
    ("match_record", "mode_id", "COLUMN mode_id INT NULL COMMENT 'ゲームモードID（game_mode.id）' AFTER deaths, "
                "ADD CONSTRAINT fk_match_mode FOREIGN KEY (mode_id) REFERENCES game_mode (id)"),
    ("match_record", "map_id", "COLUMN map_id INT NULL COMMENT 'マップID（game_map.id）' AFTER mode_id, "
               "ADD CONSTRAINT fk_match_map FOREIGN KEY (map_id) REFERENCES game_map (id)"),
    ("match_record", "is_win", "COLUMN is_win TINYINT(1) NULL COMMENT '勝敗（1: 勝ち / 0: 負け）' AFTER deaths"),
    ("loadout", "is_favorite",
     "COLUMN is_favorite TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1: お気に入り（学習画面の ★）' AFTER signature"),
]

# 以前は名前の文字列で持っていた列: (古い列, 選択肢のテーブル, 新しい id の列)
LEGACY_NAME_COLUMNS = [
    ("game_mode", "game_mode", "mode_id"),
    ("map_name", "game_map", "map_id"),
]


def _has_column(cursor, table, column):
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (table, column),
    )
    return cursor.fetchone()[0] > 0


def ensure_tables():
    """学習用のテーブルがなければ作る。選択肢のテーブルが空なら CHOICE_TABLES の名前を登録する。"""
    conn = connect()
    try:
        cursor = conn.cursor()
        for sql in SCHEMA:
            cursor.execute(sql)

        for table, (_, names) in CHOICE_TABLES.items():
            cursor.execute(f"SELECT COUNT(*) FROM {table}")
            if cursor.fetchone()[0] == 0:
                cursor.executemany(
                    f"INSERT INTO {table} (name, sort_order) VALUES (%s, %s)",
                    [(name, n) for n, name in enumerate(names, start=1)],
                )

        # 後から追加した列は、古いテーブルにはここで足す
        for table, column, definition in ADDED_COLUMNS:
            if not _has_column(cursor, table, column):
                cursor.execute(f"ALTER TABLE {table} ADD {definition}")

        # 名前の文字列で持っていた古い列が残っていれば、id の列に移してから消す
        # （選択肢にない名前は is_active = 0 で選択肢のテーブルに足す）
        for old, table, new in LEGACY_NAME_COLUMNS:
            if _has_column(cursor, "match_record", old):
                cursor.execute(
                    f"INSERT IGNORE INTO {table} (name, is_active, sort_order) "
                    f"SELECT DISTINCT {old}, 0, 999 FROM match_record WHERE {old} IS NOT NULL"
                )
                cursor.execute(
                    f"UPDATE match_record m JOIN {table} t ON t.name = m.{old} "
                    f"SET m.{new} = t.id WHERE m.{old} IS NOT NULL"
                )
                cursor.execute(f"ALTER TABLE match_record DROP COLUMN {old}")
        conn.commit()
    finally:
        conn.close()


def load_choices(table, active_only=True):
    """選択肢のテーブル（game_mode / game_map）の一覧 [{id, name, is_active, sort_order}, ...] を並び順で返す。

    active_only=True なら is_active = 1 のもの（プルダウンに出すもの）だけ。
    """
    if table not in CHOICE_TABLES:
        raise ValueError(f"選択肢のテーブルではありません: {table!r}")
    conn = connect()
    try:
        cursor = conn.cursor(dictionary=True)
        where = "WHERE is_active = 1" if active_only else ""
        cursor.execute(f"SELECT id, name, is_active, sort_order FROM {table} {where} ORDER BY sort_order, id")
        return cursor.fetchall()
    finally:
        conn.close()


def load_modes(active_only=True):
    return load_choices("game_mode", active_only)


def load_maps(active_only=True):
    return load_choices("game_map", active_only)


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


def find_loadout(weapon_id, attachments):
    """同じ組み合わせのカスタムの id を返す。なければ None。"""
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM loadout WHERE weapon_id = %s AND signature = %s",
                       (weapon_id, signature(attachments)))
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def update_loadout(loadout_id, weapon_id, attachments):
    """カスタムの武器・アタッチメントを書き換える（戦績はそのまま）。

    書き換えた先の組み合わせが別のカスタムとして登録済みなら ValueError（merge_loadout() でまとめる）。
    """
    other = find_loadout(weapon_id, attachments)
    if other is not None and other != loadout_id:
        raise ValueError(f"同じ組み合わせのカスタムが登録済みです: id {other}")
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE loadout SET weapon_id = %s, signature = %s WHERE id = %s",
                       (weapon_id, signature(attachments), loadout_id))
        cursor.execute("DELETE FROM loadout_attachment WHERE loadout_id = %s", (loadout_id,))
        cursor.executemany(
            "INSERT INTO loadout_attachment (loadout_id, slot, ident) VALUES (%s, %s, %s)",
            [(loadout_id, slot, ident) for slot, ident in attachments.items()],
        )
        conn.commit()
    finally:
        conn.close()


def merge_loadout(source_id, target_id):
    """source_id のカスタムの戦績をすべて target_id に移し、source_id のカスタムを消す。移した戦績の件数を返す。"""
    if source_id == target_id:
        raise ValueError("同じカスタムにはまとめられません")
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM loadout WHERE id = %s", (target_id,))
        if cursor.fetchone()[0] == 0:
            raise ValueError(f"まとめる先のカスタムがありません: id {target_id}")
        cursor.execute("UPDATE match_record SET loadout_id = %s WHERE loadout_id = %s", (target_id, source_id))
        moved = cursor.rowcount
        # まとめる元がお気に入りなら、まとめた先もお気に入りにする
        cursor.execute("UPDATE loadout t JOIN loadout s ON s.id = %s SET t.is_favorite = 1 "
                       "WHERE t.id = %s AND s.is_favorite = 1", (source_id, target_id))
        cursor.execute("DELETE FROM loadout WHERE id = %s", (source_id,))
        conn.commit()
        return moved
    finally:
        conn.close()


def set_favorite(loadout_id, on):
    """カスタムをお気に入りに入れる（on=True）・外す（on=False）。カスタムがあれば True。"""
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE loadout SET is_favorite = %s WHERE id = %s", (1 if on else 0, loadout_id))
        conn.commit()
        cursor.execute("SELECT COUNT(*) FROM loadout WHERE id = %s", (loadout_id,))
        return cursor.fetchone()[0] > 0
    finally:
        conn.close()


def delete_loadout(loadout_id):
    """カスタムを消す（アタッチメントと戦績も一緒に消える）。消したら True。"""
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM loadout WHERE id = %s", (loadout_id,))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def _summaries(cursor, where, params):
    """カスタムの一覧を、戦績の合計付きで返す。"""
    cursor.execute(
        f"""
        SELECT l.id, l.weapon_id, l.is_favorite, l.created_at,
               COUNT(m.id) AS matches,
               COALESCE(SUM(m.kills), 0) AS kills,
               COALESCE(SUM(m.deaths), 0) AS deaths,
               COALESCE(SUM(m.is_win = 1), 0) AS wins,
               COALESCE(SUM(m.is_win = 0), 0) AS losses,
               MAX(m.played_at) AS last_played
        FROM loadout l
        LEFT JOIN match_record m ON m.loadout_id = l.id
        WHERE {where}
        GROUP BY l.id, l.weapon_id, l.is_favorite, l.created_at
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
        for key in ("kills", "deaths", "wins", "losses"):
            lo[key] = int(lo[key])
        lo["kd"] = kd_ratio(lo["kills"], lo["deaths"])
        lo["win_rate"] = win_rate(lo["wins"], lo["losses"])
    return list(loadouts.values())


def search_loadouts(weapon_id, selected):
    """その武器のカスタムのうち、selected のアタッチメントをすべて含むものを返す（部分一致）。

    weapon_id が None なら全武器のカスタムが対象。
    selected が空なら、対象のカスタムを全部返す。お気に入りが先で、その中は最後に使った順
    （未使用は登録の新しい順で後ろ）。
    """
    conn = connect()
    try:
        cursor = conn.cursor(dictionary=True)
        if weapon_id is None:
            loadouts = _summaries(cursor, "1 = 1", ())
        else:
            loadouts = _summaries(cursor, "l.weapon_id = %s", (weapon_id,))
    finally:
        conn.close()
    matched = [lo for lo in loadouts
               if all(lo["attachments"].get(slot) == ident for slot, ident in selected.items())]
    matched.sort(key=lambda lo: (lo["is_favorite"], lo["last_played"] or datetime.min, lo["created_at"]), reverse=True)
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


def add_record(loadout_id, kills, deaths, is_win=None, mode_id=None, map_id=None, note=None, played_at=None):
    """試合の戦績を 1 件追加する。

    is_win    : True = 勝ち / False = 負け / None = 記録しない
    mode_id   : game_mode の id。is_active = 1 のものだけ（それ以外は ValueError）
    map_id    : game_map の id。is_active = 1 のものだけ（それ以外は ValueError）
    played_at : 省略時は今の日時
    """
    if mode_id is not None and mode_id not in {m["id"] for m in load_modes()}:
        raise ValueError(f"選べないゲームモードです: id {mode_id!r}")
    if map_id is not None and map_id not in {m["id"] for m in load_maps()}:
        raise ValueError(f"選べないマップです: id {map_id!r}")
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO match_record (loadout_id, kills, deaths, is_win, mode_id, map_id, note, played_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (loadout_id, kills, deaths, None if is_win is None else int(bool(is_win)), mode_id, map_id,
             note or None, played_at or datetime.now()),
        )
        conn.commit()
    finally:
        conn.close()


def list_records(loadout_id):
    """カスタムの戦績を新しい順で返す（ゲームモード名・マップ名付き）。"""
    conn = connect()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "SELECT m.id, m.kills, m.deaths, m.is_win, m.mode_id, gm.name AS mode_name, m.map_id, g.name AS map_name, "
            "       m.note, m.played_at "
            "FROM match_record m "
            "LEFT JOIN game_mode gm ON gm.id = m.mode_id "
            "LEFT JOIN game_map g ON g.id = m.map_id "
            "WHERE m.loadout_id = %s "
            "ORDER BY m.played_at DESC, m.id DESC",
            (loadout_id,),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    for r in rows:
        r["kd"] = kd_ratio(r["kills"], r["deaths"])
    return rows


def get_record(record_id):
    """戦績 1 件を返す（ゲームモード名・マップ名付き）。なければ None。"""
    conn = connect()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "SELECT m.id, m.loadout_id, m.kills, m.deaths, m.is_win, m.mode_id, gm.name AS mode_name, "
            "       m.map_id, g.name AS map_name, m.note, m.played_at "
            "FROM match_record m "
            "LEFT JOIN game_mode gm ON gm.id = m.mode_id "
            "LEFT JOIN game_map g ON g.id = m.map_id "
            "WHERE m.id = %s",
            (record_id,),
        )
        row = cursor.fetchone()
    finally:
        conn.close()
    if row:
        row["kd"] = kd_ratio(row["kills"], row["deaths"])
    return row


def update_record(record_id, kills, deaths, is_win=None, mode_id=None, map_id=None, note=None):
    """戦績 1 件を書き換える（記録日時はそのまま）。

    mode_id / map_id は is_active = 1 のもの、または今の戦績と同じもの（非表示にしたものでもそのまま残せる）。
    """
    current = get_record(record_id)
    if current is None:
        raise ValueError(f"戦績がありません: id {record_id}")
    if mode_id is not None and mode_id != current["mode_id"] and mode_id not in {m["id"] for m in load_modes()}:
        raise ValueError(f"選べないゲームモードです: id {mode_id!r}")
    if map_id is not None and map_id != current["map_id"] and map_id not in {m["id"] for m in load_maps()}:
        raise ValueError(f"選べないマップです: id {map_id!r}")
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE match_record SET kills = %s, deaths = %s, is_win = %s, mode_id = %s, map_id = %s, note = %s "
            "WHERE id = %s",
            (kills, deaths, None if is_win is None else int(bool(is_win)), mode_id, map_id, note or None, record_id),
        )
        conn.commit()
    finally:
        conn.close()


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


def win_rate(wins, losses):
    """勝率（0〜1）。勝敗を記録した試合がなければ None。"""
    games = wins + losses
    return wins / games if games else None
