"""MW4 の武器・カスタムをブラウザで確認する画面（Flask）。

    .venv\\Scripts\\python.exe app.py
    → http://127.0.0.1:5000

計算は src/ の関数をそのまま使う。ここは URL ごとの処理と表の整形だけ。
画面の見た目は templates/（HTML）と static/style.css。
    /          武器比較（main2.py と同じ計算）
    /customs   カスタム総当たり（main5.py と同じ計算）
    /killtime  キルタイム（main3.py と同じ計算）
    /learning  学習（準備中）
"""

import os
import sys
import time

import mysql.connector
from flask import Flask, redirect, render_template, request, url_for

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
from brute_force import SLOTS  # noqa: E402
from custom_score import DEFAULT_MAX_COUNT, DEFAULT_TOP, rank_customs  # noqa: E402
from db import fetch_attachments, fetch_weapons  # noqa: E402
from killtime import DEFAULT_HP, kill_time  # noqa: E402
from standard_score import standard_scores  # noqa: E402
from stat_catalog import DEFAULT_SELECTED, KILLTIME_DISTANCE, STAT_CATALOG, stat_value  # noqa: E402

app = Flask(__name__)

# 左のメニュー: (URL の関数名, 表示名, アイコン名)
MENU = [
    ("weapons", "武器比較", "chart"),
    ("customs", "カスタム総当たり", "wrench"),
    ("killtime", "キルタイム", "timer"),
    ("learning", "学習", "book"),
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
    return {"menu": MENU, "active": request.endpoint}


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

@app.get("/learning")
def learning():
    return render_template("learning.html")


if __name__ == "__main__":
    app.run(debug=True)
