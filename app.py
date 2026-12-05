"""MW4 の武器・カスタムをブラウザで確認する画面（Flask）。

    .venv\\Scripts\\python.exe app.py
    → http://127.0.0.1:5000

計算は src/ の関数をそのまま使う。ここは URL ごとの処理と表の整形だけ。
画面の見た目は templates/（HTML）と static/style.css。
    /          武器比較（main2.py と同じ計算）
    /customs   カスタム総当たり（main5.py と同じ計算）
    /killtime  キルタイム（main3.py と同じ計算）
    /learning  学習（カスタムごとの戦績の記録）
    /inference 推論（ベイズ最適化で次に試すカスタムを選ぶ）
"""

import os
import sys
import time

import mysql.connector
from flask import Flask, abort, flash, redirect, render_template, request, url_for

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import bayes_opt  # noqa: E402
import learning_db  # noqa: E402
from brute_force import SLOTS, load_rules, parse_item, save_rules  # noqa: E402
from custom_score import DEFAULT_MAX_COUNT, DEFAULT_TOP, RULES_PATH, rank_customs  # noqa: E402
from db import fetch_attachments, fetch_categories, fetch_weapons  # noqa: E402
from killtime import DEFAULT_HP, kill_time  # noqa: E402
from standard_score import standard_scores  # noqa: E402
from stat_catalog import DEFAULT_SELECTED, KILLTIME_DISTANCE, STAT_CATALOG, stat_value  # noqa: E402

app = Flask(__name__)
# flash メッセージ（「登録しました」など）に使う。ローカルで使う前提なので固定値でよい
app.secret_key = os.getenv("FLASK_SECRET_KEY", "mw4-local")

# 学習画面で最初に選ばれている武器
LEARNING_DEFAULT_WEAPON = "HAN 86"
# 学習画面の武器のプルダウンで「すべての武器」を選んだときの値
ALL_WEAPONS = "all"
# 1 つのカスタムに付けられるアタッチメントの最大数
LEARNING_MAX_ATTACHMENTS = DEFAULT_MAX_COUNT

# 左のメニュー: (URL の関数名, 表示名, アイコン名)
MENU = [
    ("weaponlist", "武器一覧", "list"),
    ("weapons", "武器比較", "chart"),
    ("customs", "カスタム総当たり", "wrench"),
    ("killtime", "キルタイム", "timer"),
    ("learning", "学習", "book"),
    ("inference", "推論", "spark"),
]

SLOT_LABELS = {
    "muzzle": "マズル", "barrel": "バレル", "laser": "レーザー", "site": "サイト",
    "stock": "ストック", "underbarrel": "アンダーバレル", "ammo": "弾薬",
    "rear_grip": "リアグリップ", "magazine": "マガジン", "guard": "ガード",
}

# 項目を選ぶ画面で、番号をまとめて表示するグループ（stat_catalog.py の並びと同じ）
STAT_GROUPS = [
    ("バー", range(1, 6)),
    ("連射・威力", range(6, 10)),
    ("機動性", range(10, 18)),
    ("射程・弾薬", range(18, 21)),
    ("操作性", range(21, 27)),
    ("命中率（エイム時）", range(27, 33)),
    ("命中率（腰だめ撃ち）", range(33, 41)),
    ("ダメージ", range(41, 44)),
    ("キルタイム", range(44, 46)),
]

DISTANCES = [5, 10, 15, 20, 30, 40, 50]
KILLTIME_MODES = {
    "pure": "撃ち始めから",
    "ads": "エイム開始から（ADS 込み）",
    "sprint": "ダッシュ後から（ダッシュ硬直込み）",
}


# ---------- キャッシュ（DB の値は 10 分、総当たりの結果は 50 件まで覚えておく） ----------

CACHE_TTL = 600
_cache = {}
_rank_cache = {}
RANK_CACHE_MAX = 50


def cached(key, func):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    value = func()
    _cache[key] = (time.time(), value)
    return value


def load_weapons():
    return cached("weapons", fetch_weapons)


def load_attachments(weapon_id):
    return cached(("attachments", weapon_id), lambda: fetch_attachments(weapon_id))


def run_rank(weapon_id, max_count, fixed, stats, top):
    """rank_customs() の結果を返す。同じ条件なら前の結果を使う。戻り値は (結果, 計算にかかった秒, キャッシュか)。"""
    key = (weapon_id, max_count, tuple(sorted(fixed.items())), tuple(stats), top)
    if key in _rank_cache:
        result, seconds = _rank_cache[key]
        return result, seconds, True
    start = time.time()
    result = rank_customs(weapon_id, max_count=max_count, fixed=fixed, stats=stats, top=top)
    seconds = time.time() - start
    if len(_rank_cache) >= RANK_CACHE_MAX:
        _rank_cache.pop(next(iter(_rank_cache)))
    _rank_cache[key] = (result, seconds)
    return result, seconds, False


# ---------- 画面で使う小さな関数 ----------

@app.template_filter("num")
def fmt_value(v):
    """値を表示用にする（100 以上は整数、それ以外は小数 2 桁まで）。"""
    if v is None:
        return "-"
    v = float(v)
    if abs(v) >= 100:
        return f"{v:.0f}"
    return f"{v:.2f}".rstrip("0").rstrip(".")


@app.template_filter("tint")
def score_tint(score):
    """偏差値に合わせたセルの背景色（50 より上は緑、下は赤。離れるほど濃い）。"""
    if score is None:
        return ""
    strength = min(abs(score - 50) / 25, 1) * 0.55
    color = "34, 197, 94" if score >= 50 else "239, 68, 68"
    return f"background-color: rgba({color}, {strength:.2f});"


@app.context_processor
def common():
    # learning_detail なども「学習」を選択中にする
    active = (request.endpoint or "").split("_")[0]
    return {"menu": MENU, "active": active}


def selected_stats(default):
    """フォームで選んだ項目の番号。フォームを送っていなければ default。"""
    if "submitted" not in request.args:
        return list(default)
    return [n for n in request.args.getlist("s", type=int) if n in STAT_CATALOG]


def stat_groups():
    return [(name, [(n, STAT_CATALOG[n]) for n in numbers if n in STAT_CATALOG]) for name, numbers in STAT_GROUPS]


@app.errorhandler(mysql.connector.Error)
def db_error(e):
    return render_template("error.html", message=f"DB に接続できません: {e}"), 500


@app.post("/reload")
def reload():
    """DB を読み直す（キャッシュを消す）。"""
    _cache.clear()
    _rank_cache.clear()
    return redirect(request.referrer or url_for("weapons"))


# ---------- 武器一覧 ----------

def damage_steps(w):
    """距離ごとのダメージを [(ダメージ, その距離の上限 m または None), ...] にする（None は「それより遠く全部」）。"""
    steps = []
    for n in range(1, 5):
        damage = w.get(f"range{n}_damage")
        if damage is None:
            break
        upto = w.get(f"range{n}_max")
        steps.append((damage, upto))
        if upto is None:
            break
    return steps


@app.get("/weapon-list")
def weaponlist():
    """登録されている武器の基本ステータスを一覧にする。category でカテゴリーを絞り込む。"""
    weapon_rows = load_weapons()
    categories = cached("categories", fetch_categories)
    names = {c["id"]: c["name"] for c in categories}
    category_id = request.args.get("category", type=int)
    if category_id not in names:
        category_id = None
    counts = {c["id"]: 0 for c in categories}
    for w in weapon_rows:
        counts[w["category_id"]] = counts.get(w["category_id"], 0) + 1

    rows = []
    for w in weapon_rows:
        if category_id is not None and w["category_id"] != category_id:
            continue
        attachments = load_attachments(w["id"])
        rows.append({
            **w,
            "category_name": names.get(w["category_id"], "-"),
            "damage_steps": damage_steps(w),
            "attachment_count": sum(len(v) for v in attachments.values()),
        })
    return render_template(
        "weaponlist.html", rows=rows, categories=categories, counts=counts,
        category_id=category_id, weapon_count=len(weapon_rows),
    )


def find_weapon(weapon_id):
    weapon = next((w for w in load_weapons() if w["id"] == weapon_id), None)
    if weapon is None:
        abort(404)
    return weapon


def rule_item(text, attachments):
    """フォームの "スロット名:ident" を (スロット名, ident) にする。その武器にないものは None。"""
    try:
        slot, ident = parse_item(text or "")
    except ValueError:
        return None
    return (slot, ident) if ident in attachments.get(slot, {}) else None


def item_label(item, attachments):
    slot, ident = item
    return f"{SLOT_LABELS.get(slot, slot)}「{attachments.get(slot, {}).get(ident, {}).get('name', f'#{ident}')}」"


def sorted_pair(pair):
    """組み合わせの 2 つを SLOTS の順に並べる。"""
    return sorted(pair, key=lambda item: (SLOTS.index(item[0]), item[1]))


def pair_label(pair, attachments):
    a, b = sorted_pair(pair)
    return f"{item_label(a, attachments)}と{item_label(b, attachments)}"


@app.get("/weapon-list/<int:weapon_id>")
def weaponlist_detail(weapon_id):
    """武器のアタッチメントの除外（incompatible.json）を設定する画面。"""
    weapon = find_weapon(weapon_id)
    categories = {c["id"]: c["name"] for c in cached("categories", fetch_categories)}
    attachments = load_attachments(weapon_id)
    unavailable, incompatible = load_rules(RULES_PATH, weapon_id)
    pairs = []
    for pair in incompatible:
        a, b = sorted_pair(pair)
        pairs.append({"key": (SLOTS.index(a[0]), a[1], SLOTS.index(b[0]), b[1]),
                      "label": pair_label(pair, attachments), "value": f"{a[0]}:{a[1]}|{b[0]}:{b[1]}"})
    pairs.sort(key=lambda p: p["key"])
    return render_template(
        "weaponlist_detail.html", weapon=weapon, category_name=categories.get(weapon["category_id"], "-"),
        attachments=attachments, slots=[s for s in SLOTS if s in attachments], slot_labels=SLOT_LABELS,
        unavailable=unavailable, pairs=pairs,
        attachment_count=sum(len(v) for v in attachments.values()),
        excluded_count=sum(len(v & set(attachments.get(slot, {}))) for slot, v in unavailable.items()),
    )


@app.post("/weapon-list/<int:weapon_id>/unavailable")
def weaponlist_unavailable(weapon_id):
    """チェックしたアタッチメントを「付けられないアタッチメント」として保存する（チェックを外したものは戻す）。"""
    find_weapon(weapon_id)
    attachments = load_attachments(weapon_id)
    _, incompatible = load_rules(RULES_PATH, weapon_id)
    unavailable = {}
    for text in request.form.getlist("x"):
        item = rule_item(text, attachments)
        if item:
            unavailable.setdefault(item[0], set()).add(item[1])
    save_rules(RULES_PATH, weapon_id, unavailable, incompatible)
    _rank_cache.clear()
    count = sum(len(v) for v in unavailable.values())
    flash(f"付けられないアタッチメントを保存しました（{count} 個）。" if count
          else "付けられないアタッチメントをなしにしました。", "info")
    return redirect(url_for("weaponlist_detail", weapon_id=weapon_id))


@app.post("/weapon-list/<int:weapon_id>/incompatible")
def weaponlist_incompatible(weapon_id):
    """一緒に付けられない組み合わせを追加（action=add, a, b）・削除（action=delete, pair）する。"""
    find_weapon(weapon_id)
    attachments = load_attachments(weapon_id)
    unavailable, incompatible = load_rules(RULES_PATH, weapon_id)
    back = redirect(url_for("weaponlist_detail", weapon_id=weapon_id) + "#incompatible")

    if request.form.get("action") == "delete":
        texts = (request.form.get("pair") or "").split("|")
        items = [rule_item(t, attachments) for t in texts]
        pair = frozenset(items) if len(items) == 2 and all(items) else None
        if pair not in incompatible:
            flash("その組み合わせは登録されていません。", "error")
            return back
        incompatible.discard(pair)
        save_rules(RULES_PATH, weapon_id, unavailable, incompatible)
        _rank_cache.clear()
        flash(f"{pair_label(pair, attachments)}の組み合わせを削除しました。", "info")
        return back

    a = rule_item(request.form.get("a"), attachments)
    b = rule_item(request.form.get("b"), attachments)
    if not a or not b:
        flash("アタッチメントを 2 つ選んでください。", "error")
    elif a[0] == b[0]:
        flash("同じスロットのアタッチメントはもともと一緒に付けられません。違うスロットから選んでください。", "error")
    elif frozenset({a, b}) in incompatible:
        flash("その組み合わせは登録済みです。", "error")
    else:
        incompatible.add(frozenset({a, b}))
        save_rules(RULES_PATH, weapon_id, unavailable, incompatible)
        _rank_cache.clear()
        flash(f"{pair_label({a, b}, attachments)}を一緒に付けられない組み合わせに追加しました。", "info")
    return back


# ---------- 武器比較 ----------

@app.get("/")
def weapons():
    weapon_rows = load_weapons()
    numbers = selected_stats(DEFAULT_SELECTED)
    show_values = request.args.get("values") == "1"

    columns = [STAT_CATALOG[n] for n in numbers]
    cells = {w["id"]: [] for w in weapon_rows}
    for col, _, higher in columns:
        values = [stat_value(w, col) for w in weapon_rows]
        for w, v, s in zip(weapon_rows, values, standard_scores(values, higher)):
            cells[w["id"]].append({"value": v, "score": s})

    rows = []
    for w in weapon_rows:
        scores = [c["score"] for c in cells[w["id"]] if c["score"] is not None]
        rows.append({
            "name": w["name"],
            "average": sum(scores) / len(scores) if scores else None,
            "cells": cells[w["id"]],
        })
    rows.sort(key=lambda r: -1 if r["average"] is None else r["average"], reverse=True)

    uses_killtime = any(col in ("ttk", "ttk_sprint") for col, _, _ in columns)
    return render_template(
        "weapons.html", rows=rows, columns=columns, numbers=numbers, groups=stat_groups(),
        show_values=show_values, weapon_count=len(weapon_rows),
        killtime_note=f"キルタイムは {KILLTIME_DISTANCE}m・全弾胴体で計算" if uses_killtime else None,
    )


# ---------- カスタム総当たり ----------

@app.get("/customs")
def customs():
    weapon_rows = [w for w in load_weapons() if load_attachments(w["id"])]
    if not weapon_rows:
        return render_template("customs.html", weapons=[], weapon=None)

    weapon_id = request.args.get("weapon", type=int)
    weapon = next((w for w in weapon_rows if w["id"] == weapon_id), weapon_rows[0])
    attachments = load_attachments(weapon["id"])
    slots = [s for s in SLOTS if s in attachments]

    max_count = request.args.get("max", DEFAULT_MAX_COUNT, type=int)
    top = request.args.get("top", DEFAULT_TOP, type=int)
    numbers = selected_stats(DEFAULT_SELECTED)

    # 武器を変えたときは、前の武器で選んでいた固定アタッチメントを使わない
    same_weapon = request.args.get("prev_weapon", type=int) == weapon["id"]
    fixed = {}
    if same_weapon:
        for slot in slots:
            ident = request.args.get(f"fixed_{slot}", type=int)
            if ident in attachments[slot]:
                fixed[slot] = ident

    result = error = None
    seconds = from_cache = None
    if "run" in request.args and same_weapon:
        if not numbers:
            error = "項目を 1 つ以上選んでください"
        else:
            try:
                result, seconds, from_cache = run_rank(weapon["id"], max_count, fixed, numbers, top)
            except ValueError as e:
                error = str(e)

    return render_template(
        "customs.html", weapons=weapon_rows, weapon=weapon, attachments=attachments, slots=slots,
        slot_labels=SLOT_LABELS, max_count=max_count, top=top, numbers=numbers, groups=stat_groups(),
        fixed=fixed, result=result, error=error, seconds=seconds, from_cache=from_cache,
    )


# ---------- キルタイム ----------

@app.get("/killtime")
def killtime():
    weapon_rows = load_weapons()
    mode = request.args.get("mode", "pure")
    if mode not in KILLTIME_MODES:
        mode = "pure"
    hp = max(1, request.args.get("hp", DEFAULT_HP, type=int))

    rows = []
    for w in weapon_rows:
        results = [kill_time(w, d, hp=hp, include_ads=mode == "ads", include_sprint=mode == "sprint")
                   for d in DISTANCES]
        rows.append({
            "name": w["name"],
            "auto": "オート" in (w.get("fire_mode") or ""),
            "results": results,
            "average": sum(r["ttk"] for r in results) / len(results),
        })
    rows.sort(key=lambda r: r["average"])

    # 色を付けるため、距離ごとに偏差値を出す（短いほど良い）
    for i in range(len(DISTANCES)):
        scores = standard_scores([r["results"][i]["ttk"] for r in rows], higher_is_better=False)
        for r, s in zip(rows, scores):
            r["results"][i]["score"] = s

    return render_template("killtime.html", rows=rows, distances=DISTANCES, modes=KILLTIME_MODES,
                           mode=mode, hp=hp)


# ---------- 学習 ----------

_learning_ready = False


def learning_tables():
    """学習用のテーブルを（最初の 1 回だけ）用意する。"""
    global _learning_ready
    if not _learning_ready:
        learning_db.ensure_tables()
        _learning_ready = True


def weapons_with_attachments():
    return [w for w in load_weapons() if load_attachments(w["id"])]


def read_attachments(form, attachments, prefix="att_"):
    """フォームから {スロット: ident} を読む（その武器にないものは無視）。"""
    chosen = {}
    for slot in SLOTS:
        ident = form.get(f"{prefix}{slot}", type=int)
        if slot in attachments and ident in attachments[slot]:
            chosen[slot] = ident
    return chosen


def check_loadout(weapon_id, chosen):
    """付けられないカスタムならその理由を返す。問題なければ None。"""
    if len(chosen) > LEARNING_MAX_ATTACHMENTS:
        return f"アタッチメントは {LEARNING_MAX_ATTACHMENTS} 個までです（{len(chosen)} 個選ばれています）"
    unavailable, incompatible = load_rules(RULES_PATH, weapon_id)
    for slot, ident in chosen.items():
        if ident in unavailable.get(slot, set()):
            return f"{slot}:{ident} は incompatible.json で付けられないアタッチメントです"
    items = set(chosen.items())
    for pair in incompatible:
        if pair <= items:
            a, b = sorted(pair)
            return f"{a[0]}:{a[1]} と {b[0]}:{b[1]} は同時に付けられません（incompatible.json）"
    return None


def describe(loadout, attachments):
    """カスタムのアタッチメントを [(スロット表示名, アタッチメント名, スロット), ...] にする。"""
    return [
        (SLOT_LABELS.get(slot, slot), attachments.get(slot, {}).get(ident, {}).get("name", f"#{ident}"), slot)
        for slot in SLOTS if (ident := loadout["attachments"].get(slot)) is not None
    ]


@app.get("/learning")
def learning():
    learning_tables()
    weapon_rows = weapons_with_attachments()
    if not weapon_rows:
        return render_template("learning.html", weapons=[], weapon=None, all_weapons=False)

    names ={w["id"]: w["name"] for w in load_weapons()}

    # 「すべての武器」: アタッチメントは武器ごとに違うので、絞り込みと登録はしない
    if request.args.get("weapon") == ALL_WEAPONS:
        loadouts = learning_db.search_loadouts(None, {})
        for lo in loadouts:
            lo["parts"] = describe(lo, load_attachments(lo["weapon_id"]))
            lo["weapon_name"] = names.get(lo["weapon_id"], f"武器 {lo['weapon_id']}")
        return render_template(
            "learning.html", weapons=weapon_rows, weapon=None, all_weapons=True, attachments={}, slots=[],
            slot_labels=SLOT_LABELS, selected={}, loadouts=loadouts, exact=None,
            max_attachments=LEARNING_MAX_ATTACHMENTS, all_value=ALL_WEAPONS,
        )

    default = next((w for w in weapon_rows if w["name"] == LEARNING_DEFAULT_WEAPON), weapon_rows[0])
    weapon_id = request.args.get("weapon", type=int)
    weapon = next((w for w in weapon_rows if w["id"] == weapon_id), default)
    attachments = load_attachments(weapon["id"])
    slots = [s for s in SLOTS if s in attachments]

    # 武器を変えたときは、前の武器で選んでいたアタッチメントを使わない
    same_weapon = request.args.get("prev_weapon", type=int) == weapon["id"]
    selected = read_attachments(request.args, attachments) if same_weapon else {}

    loadouts = learning_db.search_loadouts(weapon["id"], selected)
    exact = next((lo for lo in loadouts if lo["attachments"] == selected), None)
    for lo in loadouts:
        lo["parts"] = describe(lo, attachments)
        lo["weapon_name"] = weapon["name"]

    return render_template(
        "learning.html", weapons=weapon_rows, weapon=weapon, all_weapons=False, attachments=attachments,
        slots=slots, slot_labels=SLOT_LABELS, selected=selected, loadouts=loadouts, exact=exact,
        max_attachments=LEARNING_MAX_ATTACHMENTS, all_value=ALL_WEAPONS,
    )


@app.post("/learning/new")
def learning_new():
    """選んだアタッチメントのカスタムを登録して（登録済みならそのまま）、戦績の入力画面へ。"""
    learning_tables()
    weapon_id = request.form.get("weapon", type=int)
    weapon = next((w for w in weapons_with_attachments() if w["id"] == weapon_id), None)
    if weapon is None:
        abort(400)
    attachments = load_attachments(weapon_id)
    chosen = read_attachments(request.form, attachments)
    problem = check_loadout(weapon_id, chosen)
    if problem:
        flash(problem, "error")
        query = {f"att_{slot}": ident for slot, ident in chosen.items()}
        return redirect(url_for("learning", weapon=weapon_id, prev_weapon=weapon_id, **query))
    loadout_id, created = learning_db.find_or_create_loadout(weapon_id, chosen)
    flash("カスタムを登録しました。戦績を入力してください。" if created else "登録済みのカスタムを開きました。", "info")
    return redirect(url_for("learning_detail", loadout_id=loadout_id))


@app.post("/learning/<int:loadout_id>/favorite")
def learning_favorite(loadout_id):
    """学習画面の ★ ボタン。on=1 でお気に入りに入れ、on=0 で外す。

    画面の JavaScript から送られたとき（X-Requested-With: fetch）は JSON を返し、画面は移らない。
    """
    learning_tables()
    on = request.form.get("on") == "1"
    if not learning_db.set_favorite(loadout_id, on):
        abort(404)
    if request.headers.get("X-Requested-With") == "fetch":
        return {"favorite": on}
    flash("お気に入りに登録しました。" if on else "お気に入りから外しました。", "info")
    # 戻り先は同じサイトの中だけ（外のサイトに飛ばさない）
    back = request.form.get("next") or ""
    if not back.startswith("/") or back.startswith("//"):
        back = url_for("learning")
    return redirect(back)


@app.get("/learning/<int:loadout_id>")
def learning_detail(loadout_id):
    learning_tables()
    loadout = learning_db.get_loadout(loadout_id)
    if loadout is None:
        abort(404)
    weapon = next((w for w in load_weapons() if w["id"] == loadout["weapon_id"]), None)
    attachments = load_attachments(loadout["weapon_id"])
    records = learning_db.list_records(loadout_id)

    summary = None
    if records:
        kills = [r["kills"] for r in records]
        summary = {
            "matches": len(records),
            "kills": loadout["kills"],
            "deaths": loadout["deaths"],
            "kd": loadout["kd"],
            "avg_kills": sum(kills) / len(kills),
            "avg_deaths": loadout["deaths"] / len(records),
            "best": max(kills),
            "wins": loadout["wins"],
            "losses": loadout["losses"],
            "win_rate": loadout["win_rate"],
        }

    # プルダウンに出すもの（is_active = 1）と、集計の並び順（非表示のものも含む）
    modes = learning_db.load_modes()
    maps = learning_db.load_maps()
    mode_order = [m["name"] for m in learning_db.load_modes(active_only=False)]
    map_order = [m["name"] for m in learning_db.load_maps(active_only=False)]
    mode_summary = group_summary(records, "mode_name", mode_order)
    map_summary = group_summary(records, "map_name", map_order)

    # 前回選んだモード・マップを、次の入力の初期値にする
    last_mode = records[0]["mode_id"] if records else None
    last_map = records[0]["map_id"] if records else None
    # グラフ用（古い順）
    chart = [{"kd": r["kd"], "kills": r["kills"], "deaths": r["deaths"], "is_win": r["is_win"],
              "date": r["played_at"].strftime("%m/%d %H:%M")} for r in reversed(records)]
    return render_template(
        "learning_detail.html", loadout=loadout, weapon=weapon, parts=describe(loadout, attachments),
        records=records, summary=summary, chart=chart,
        modes=modes, last_mode=last_mode, mode_summary=mode_summary,
        maps=maps, last_map=last_map, map_summary=map_summary,
    )


def group_summary(records, key, order):
    """戦績を key（mode_name / map_name）ごとに集計する。記録のあるものだけ、order の順で、未設定は最後。"""
    groups = {}
    for r in records:
        g = groups.setdefault(r[key] or "未設定", {"matches": 0, "kills": 0, "deaths": 0, "wins": 0, "losses": 0})
        g["matches"] += 1
        g["kills"] += r["kills"]
        g["deaths"] += r["deaths"]
        if r["is_win"] == 1:
            g["wins"] += 1
        elif r["is_win"] == 0:
            g["losses"] += 1
    names = [n for n in order if n in groups] + sorted(n for n in groups if n not in order and n != "未設定")
    if "未設定" in groups:
        names.append("未設定")
    return [{"name": n, **groups[n],
             "kd": learning_db.kd_ratio(groups[n]["kills"], groups[n]["deaths"]),
             "win_rate": learning_db.win_rate(groups[n]["wins"], groups[n]["losses"])}
            for n in names]


def choice_options(active, current_id, current_name):
    """プルダウンの選択肢。編集中の戦績が非表示（is_active = 0）のものを使っていれば、それも残す。"""
    options = [dict(m) for m in active]
    if current_id is not None and current_id not in {m["id"] for m in options}:
        options.append({"id": current_id, "name": f"{current_name}（非表示中）"})
    return options


def read_record_form(form, keep_mode=None, keep_map=None):
    """戦績のフォームを読む。戻り値は (値の辞書, エラーメッセージ)。エラーがなければメッセージは None。

    keep_mode / keep_map : 編集のとき、今の戦績のゲームモード・マップ（非表示にしたものでも選べるようにする）
    """
    kills = form.get("kills", type=int)
    deaths = form.get("deaths", type=int)
    if kills is None or deaths is None or kills < 0 or deaths < 0:
        return None, "キルとデスは 0 以上の整数で入力してください"
    result = form.get("result")
    if result not in ("win", "lose"):
        return None, "勝ち・負けを選んでください"
    # 選べるもの（is_active = 1）が 1 つでもあれば必須
    modes = {m["id"]: m["name"] for m in learning_db.load_modes()}
    allowed_modes = set(modes) | ({keep_mode} if keep_mode else set())
    mode_id = form.get("mode_id", type=int)
    if allowed_modes and mode_id not in allowed_modes:
        return None, "ゲームモードを選んでください"
    maps = {m["id"]: m["name"] for m in learning_db.load_maps()}
    allowed_maps = set(maps) | ({keep_map} if keep_map else set())
    map_id = form.get("map_id", type=int)
    if allowed_maps and map_id not in allowed_maps:
        return None, "マップを選んでください"
    values = {
        "kills": kills, "deaths": deaths, "is_win": result == "win",
        "mode_id": mode_id, "map_id": map_id, "note": (form.get("note") or "").strip()[:255],
    }
    return values, None


def record_label(r):
    """戦績を「勝ち・ドミネーション・カフェ・12 キル / 6 デス」のような 1 行にする。"""
    wl = "勝ち" if r.get("is_win") in (1, True) else ("負け" if r.get("is_win") in (0, False) else None)
    parts = [p for p in (wl, r.get("mode_name"), r.get("map_name")) if p]
    return "・".join(parts + [f"{r['kills']} キル / {r['deaths']} デス"])


@app.post("/learning/<int:loadout_id>/records")
def learning_add_record(loadout_id):
    learning_tables()
    if learning_db.get_loadout(loadout_id) is None:
        abort(404)
    values, error = read_record_form(request.form)
    if error:
        flash(error, "error")
        return redirect(url_for("learning_detail", loadout_id=loadout_id))
    learning_db.add_record(loadout_id, **values)
    modes = {m["id"]: m["name"] for m in learning_db.load_modes()}
    maps = {m["id"]: m["name"] for m in learning_db.load_maps()}
    label = record_label({**values, "mode_name": modes.get(values["mode_id"]), "map_name": maps.get(values["map_id"])})
    flash(f"戦績を追加しました（{label}）", "info")
    return redirect(url_for("learning_detail", loadout_id=loadout_id))


def record_page_context(record):
    """戦績の編集・削除画面で使う、カスタムと武器の情報。"""
    loadout = learning_db.get_loadout(record["loadout_id"])
    weapon = next((w for w in load_weapons() if w["id"] == loadout["weapon_id"]), None)
    attachments = load_attachments(loadout["weapon_id"])
    return {"record": record, "loadout": loadout, "weapon": weapon, "parts": describe(loadout, attachments),
            "label": record_label(record)}


@app.route("/learning/records/<int:record_id>/edit", methods=["GET", "POST"])
def learning_edit_record(record_id):
    learning_tables()
    record = learning_db.get_record(record_id)
    if record is None:
        abort(404)
    if request.method == "POST":
        values, error = read_record_form(request.form, keep_mode=record["mode_id"], keep_map=record["map_id"])
        if error:
            flash(error, "error")
            return redirect(url_for("learning_edit_record", record_id=record_id))
        learning_db.update_record(record_id, **values)
        flash(f"戦績を更新しました（{record_label(learning_db.get_record(record_id))}）", "info")
        return redirect(url_for("learning_detail", loadout_id=record["loadout_id"]))

    return render_template(
        "learning_record_edit.html", **record_page_context(record),
        modes=choice_options(learning_db.load_modes(), record["mode_id"], record["mode_name"]),
        maps=choice_options(learning_db.load_maps(), record["map_id"], record["map_name"]),
    )


@app.route("/learning/records/<int:record_id>/delete", methods=["GET", "POST"])
def learning_delete_record(record_id):
    """GET は確認画面。確認画面の「削除する」ボタン（confirm=yes 付き）で送られたときだけ消す。"""
    learning_tables()
    record = learning_db.get_record(record_id)
    if record is None:
        abort(404)
    if request.method == "POST" and request.form.get("confirm") == "yes":
        learning_db.delete_record(record_id)
        flash(f"戦績を 1 件削除しました（{record_label(record)}）", "info")
        return redirect(url_for("learning_detail", loadout_id=record["loadout_id"]))
    return render_template("learning_record_delete.html", **record_page_context(record))


def weapon_name(weapon_id):
    return next((w["name"] for w in load_weapons() if w["id"] == weapon_id), f"武器 {weapon_id}")


def render_loadout_edit(loadout, weapon_rows, weapon, chosen, merge_target=None):
    """カスタムの修正画面。merge_target があれば「登録済みのカスタムにまとめますか？」の確認を出す。"""
    attachments = load_attachments(weapon["id"])
    if merge_target:
        merge_target["parts"] = describe(merge_target, attachments)
    return render_template(
        "learning_loadout_edit.html", loadout=loadout, weapon=next(
            (w for w in load_weapons() if w["id"] == loadout["weapon_id"]), None),
        parts=describe(loadout, load_attachments(loadout["weapon_id"])),
        weapons=weapon_rows, new_weapon=weapon, attachments=attachments,
        slots=[s for s in SLOTS if s in attachments], slot_labels=SLOT_LABELS, chosen=chosen,
        max_attachments=LEARNING_MAX_ATTACHMENTS, merge_target=merge_target,
    )


@app.route("/learning/<int:loadout_id>/edit", methods=["GET", "POST"])
def learning_edit_loadout(loadout_id):
    """カスタムの武器・アタッチメントを修正する。戦績はそのまま引き継ぐ。

    修正後の組み合わせが登録済みなら、確認してから（merge=yes 付きで送られたら）戦績をそちらにまとめる。
    """
    learning_tables()
    loadout = learning_db.get_loadout(loadout_id)
    if loadout is None:
        abort(404)
    weapon_rows = weapons_with_attachments()
    form = request.form if request.method == "POST" else request.args
    weapon_id = form.get("weapon", type=int, default=loadout["weapon_id"])
    weapon = next((w for w in weapon_rows if w["id"] == weapon_id), None)
    if weapon is None:
        abort(400)
    attachments = load_attachments(weapon["id"])

    if request.method == "GET":
        # 武器を変えたときは、アタッチメントを選び直す
        chosen = dict(loadout["attachments"]) if weapon["id"] == loadout["weapon_id"] else {}
        return render_loadout_edit(loadout, weapon_rows, weapon, chosen)

    chosen = read_attachments(request.form, attachments)
    problem = check_loadout(weapon["id"], chosen)
    if problem:
        flash(problem, "error")
        return render_loadout_edit(loadout, weapon_rows, weapon, chosen)
    if weapon["id"] == loadout["weapon_id"] and chosen == loadout["attachments"]:
        flash("変更はありませんでした。", "info")
        return redirect(url_for("learning_detail", loadout_id=loadout_id))

    target_id = learning_db.find_loadout(weapon["id"], chosen)
    if target_id is None:
        learning_db.update_loadout(loadout_id, weapon["id"], chosen)
        flash("カスタムを修正しました。", "info")
        return redirect(url_for("learning_detail", loadout_id=loadout_id))
    if request.form.get("merge") != "yes":
        return render_loadout_edit(loadout, weapon_rows, weapon, chosen,
                                   merge_target=learning_db.get_loadout(target_id))
    moved = learning_db.merge_loadout(loadout_id, target_id)
    flash(f"登録済みのカスタムに戦績 {moved} 件をまとめました。", "info")
    return redirect(url_for("learning_detail", loadout_id=target_id))


@app.route("/learning/<int:loadout_id>/delete", methods=["GET", "POST"])
def learning_delete_loadout(loadout_id):
    """GET は確認画面。確認画面の「削除する」ボタン（confirm=yes 付き）で送られたときだけ消す。"""
    learning_tables()
    loadout = learning_db.get_loadout(loadout_id)
    if loadout is None:
        abort(404)
    if request.method == "POST" and request.form.get("confirm") == "yes":
        learning_db.delete_loadout(loadout_id)
        flash(f"{weapon_name(loadout['weapon_id'])} のカスタムを削除しました（戦績 {loadout['matches']} 件も削除）。", "info")
        return redirect(url_for("learning", weapon=loadout["weapon_id"]))
    return render_template(
        "learning_loadout_delete.html", loadout=loadout,
        weapon=next((w for w in load_weapons() if w["id"] == loadout["weapon_id"]), None),
        parts=describe(loadout, load_attachments(loadout["weapon_id"])),
    )


# ---------- 推論 ----------

# 推論画面に並べる方法: (URL の関数名, 名前, 説明)
INFERENCE_METHODS = [
    ("inference_bayes", "ベイズ最適化",
     "学習画面の戦績から、まだ試していないカスタムの成績を予想し、次に試すとよいカスタムを選びます。"),
]


@app.get("/inference")
def inference():
    return render_template("inference.html", methods=INFERENCE_METHODS)


@app.get("/inference/bayes")
def inference_bayes():
    """GET で条件を表示。「最適化を開始」（run=1）で送られたときだけ計算する。"""
    learning_tables()
    weapon_rows = weapons_with_attachments()
    if not weapon_rows:
        return render_template("inference_bayes.html", weapon=None)

    default = next((w for w in weapon_rows if w["name"] == LEARNING_DEFAULT_WEAPON), weapon_rows[0])
    weapon_id = request.args.get("weapon", type=int)
    weapon = next((w for w in weapon_rows if w["id"] == weapon_id), default)
    attachments = load_attachments(weapon["id"])

    objective = request.args.get("objective", "kd")
    if objective not in bayes_opt.OBJECTIVES:
        objective = "kd"
    acquisition = request.args.get("acquisition", "ei")
    if acquisition not in bayes_opt.ACQUISITIONS:
        acquisition = "ei"
    max_count = min(max(request.args.get("max", LEARNING_MAX_ATTACHMENTS, type=int), 0), LEARNING_MAX_ATTACHMENTS)
    top = min(max(request.args.get("top", 10, type=int), 1), 50)
    kappa = min(max(request.args.get("kappa", bayes_opt.DEFAULT_KAPPA, type=float), 0.0), 10.0)

    loadouts = learning_db.search_loadouts(weapon["id"], {})
    with_records = [lo for lo in loadouts if lo["matches"]]

    result = error = seconds = None
    if request.args.get("run"):
        unavailable, incompatible = load_rules(RULES_PATH, weapon["id"])
        start = time.time()
        try:
            result = bayes_opt.optimize(
                loadouts, attachments, max_count, unavailable, incompatible,
                objective=objective, acquisition=acquisition, kappa=kappa, top=top,
            )
        except ValueError as e:
            error = str(e)
        seconds = time.time() - start
        if result:
            for o in result["observed"]:
                o["parts"] = describe(o["loadout"], attachments)
            for s in result["suggestions"]:
                s["parts"] = describe(s, attachments)

    return render_template(
        "inference_bayes.html", weapons=weapon_rows, weapon=weapon,
        objectives=bayes_opt.OBJECTIVES, objective=objective,
        acquisitions=bayes_opt.ACQUISITIONS, acquisition=acquisition,
        max_count=max_count, max_limit=LEARNING_MAX_ATTACHMENTS, top=top, kappa=kappa,
        loadout_count=len(loadouts), record_count=sum(lo["matches"] for lo in with_records),
        tried_count=len(with_records), result=result, error=error, seconds=seconds,
    )


if __name__ == "__main__":
    app.run(debug=True)
