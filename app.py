"""MW4 の武器・カスタムを画面で確認する（Streamlit）。

    .venv\\Scripts\\streamlit.exe run app.py

計算は src/ の関数をそのまま使う。ここは画面の部品と表の整形だけ。
    - 武器比較      : 武器ごとの偏差値（main2.py と同じ計算）
    - カスタム総当たり: rank_customs()（main5.py と同じ計算）
    - キルタイム    : kill_time()（main3.py と同じ計算）
"""

import os
import sys

import pandas as pd
import streamlit as st

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
from brute_force import SLOTS  # noqa: E402
from custom_score import DEFAULT_MAX_COUNT, DEFAULT_TOP, rank_customs  # noqa: E402
from db import fetch_attachments, fetch_weapons  # noqa: E402
from killtime import DEFAULT_HP, kill_time  # noqa: E402
from standard_score import standard_scores  # noqa: E402
from stat_catalog import DEFAULT_SELECTED, KILLTIME_DISTANCE, STAT_CATALOG, stat_value  # noqa: E402

SLOT_LABELS = {
    "muzzle": "マズル", "barrel": "バレル", "laser": "レーザー", "site": "サイト",
    "stock": "ストック", "underbarrel": "アンダーバレル", "ammo": "弾薬",
    "rear_grip": "リアグリップ", "magazine": "マガジン", "guard": "ガード",
}
DISTANCES = [5, 10, 15, 20, 30, 40, 50]

st.set_page_config(page_title="MW4 武器分析", layout="wide")


# ---------- データ取得（DB への問い合わせはキャッシュする） ----------

@st.cache_data(ttl=600)
def load_weapons():
    return fetch_weapons()


@st.cache_data(ttl=600)
def load_attachments(weapon_id):
    return fetch_attachments(weapon_id)


@st.cache_data(show_spinner=False, max_entries=50)
def run_rank(weapon_id, max_count, fixed_items, stats, top):
    """rank_customs() の結果をキャッシュする（同じ条件なら再計算しない）。"""
    return rank_customs(weapon_id, max_count=max_count, fixed=dict(fixed_items), stats=list(stats), top=top)


# ---------- 部品 ----------

def stat_label(n):
    col, label, higher = STAT_CATALOG[n]
    return f"{n} {label}（{'大' if higher else '小'}ほど良い）"


def stat_picker(key, default):
    return st.multiselect("偏差値を出す項目", list(STAT_CATALOG), default=default,
                          format_func=stat_label, key=key)


def fmt_value(v):
    if v is None:
        return None
    v = float(v)
    return round(v) if abs(v) >= 100 else round(v, 2)


# ---------- 武器比較 ----------

def page_weapons(weapons):
    st.subheader("武器比較（偏差値）")
    st.caption("50 が平均。高いほど良い（小さいほど良い項目は反転済み）。平均の高い順。")
    numbers = stat_picker("weapons_stats", DEFAULT_SELECTED)
    if not numbers:
        st.info("項目を選んでください")
        return
    show_values = st.toggle("実際の値も表示する", value=False)

    rows = {w["name"]: {} for w in weapons}
    for n in numbers:
        col, label, higher = STAT_CATALOG[n]
        values = [stat_value(w, col) for w in weapons]
        scores = standard_scores(values, higher)
        for w, v, s in zip(weapons, values, scores):
            rows[w["name"]][label] = None if s is None else round(s, 1)
            if show_values:
                rows[w["name"]][f"{label}(値)"] = fmt_value(v)

    df = pd.DataFrame.from_dict(rows, orient="index")
    labels = [STAT_CATALOG[n][1] for n in numbers]
    df.insert(0, "平均", df[labels].mean(axis=1, skipna=True).round(1))
    df = df.sort_values("平均", ascending=False)
    df.index.name = "武器"
    st.dataframe(df, width="stretch", height=min(40 + 35 * len(df), 600))
    if any(STAT_CATALOG[n][0] in ("ttk", "ttk_sprint") for n in numbers):
        st.caption(f"キルタイムは {KILLTIME_DISTANCE}m・全弾胴体で計算")


# ---------- カスタム総当たり ----------

def page_customs(weapons):
    st.subheader("カスタム総当たり")
    st.caption("その武器の全組み合わせの中で偏差値を出し、選んだ項目の平均が高い順に表示する。")

    with_att = [w for w in weapons if load_attachments(w["id"])]
    if not with_att:
        st.warning("アタッチメントが登録されている武器がありません")
        return

    c1, c2, c3 = st.columns([2, 1, 1])
    weapon = c1.selectbox("武器", with_att, format_func=lambda w: f"{w['name']}（id {w['id']}）")
    max_count = c2.number_input("最大セット数", 0, 10, DEFAULT_MAX_COUNT)
    top = c3.number_input("表示件数", 1, 200, DEFAULT_TOP)
    numbers = stat_picker("custom_stats", DEFAULT_SELECTED)

    attachments = load_attachments(weapon["id"])
    fixed = {}
    with st.expander("必ず付けるアタッチメント（固定）"):
        cols = st.columns(3)
        for i, slot in enumerate(s for s in SLOTS if s in attachments):
            options = [None] + list(attachments[slot])
            ident = cols[i % 3].selectbox(
                SLOT_LABELS.get(slot, slot), options, key=f"fixed_{weapon['id']}_{slot}",
                format_func=lambda x, s=slot: "なし" if x is None else f"{x}: {attachments[s][x]['name']}",
            )
            if ident is not None:
                fixed[slot] = ident

    if not numbers:
        st.info("項目を選んでください")
        return
    if not st.button("総当たりを実行", type="primary"):
        return

    try:
        with st.spinner("総当たり中…（武器によっては 1 分ほどかかります）"):
            result = run_rank(weapon["id"], int(max_count), tuple(sorted(fixed.items())),
                              tuple(numbers), int(top))
    except ValueError as e:
        st.error(str(e))
        return

    st.write(f"組み合わせ数: **{result['total']:,}** 通り")
    rows = []
    for r in result["results"]:
        row = {"順位": r["rank"], "平均": round(r["average"], 1)}
        for slot in SLOTS:
            if slot in attachments:
                att = r["attachments"].get(slot)
                row[SLOT_LABELS.get(slot, slot)] = att[1] if att else ""
        for col, label, _ in result["stats"]:
            v, s = r["values"][col], r["scores"][col]
            row[label] = None if s is None else f"{fmt_value(v)} ({s:.0f})"
        rows.append(row)
    st.dataframe(pd.DataFrame(rows).set_index("順位"), width="stretch")
    st.caption("項目の列は「付けた後の値 (偏差値)」")


# ---------- キルタイム ----------

def page_killtime(weapons):
    st.subheader("キルタイム（ミリ秒・全弾胴体）")
    c1, c2 = st.columns([2, 1])
    mode = c1.radio("どこから数えるか", ["撃ち始めから", "エイム開始から（ADS 込み）", "ダッシュ後から（ダッシュ硬直込み）"],
                    horizontal=True)
    hp = c2.number_input("HP", 1, 300, DEFAULT_HP)
    include_ads = mode.startswith("エイム")
    include_sprint = mode.startswith("ダッシュ")

    ttk_rows, stk_rows = {}, {}
    for w in weapons:
        results = [kill_time(w, d, hp=hp, include_ads=include_ads, include_sprint=include_sprint) for d in DISTANCES]
        name = w["name"] + ("" if "オート" in (w.get("fire_mode") or "") else " ※")
        ttk_rows[name] = {f"{d}m": round(r["ttk"]) for d, r in zip(DISTANCES, results)}
        ttk_rows[name]["平均"] = round(sum(r["ttk"] for r in results) / len(results))
        stk_rows[name] = {f"{d}m": f"{r['damage']}x{r['stk']}" + ("" if r["enough_ammo"] else "*")
                          for d, r in zip(DISTANCES, results)}

    df = pd.DataFrame.from_dict(ttk_rows, orient="index").sort_values("平均")
    df.index.name = "武器"
    st.dataframe(df, width="stretch", height=min(40 + 35 * len(df), 600))
    st.markdown("**1発のダメージ x 必要な弾数**")
    stk = pd.DataFrame.from_dict(stk_rows, orient="index").loc[df.index]
    st.dataframe(stk, width="stretch", height=min(40 + 35 * len(stk), 600))
    st.caption("* … 1マガジンでは倒せない　※ … オート射撃がない武器（rpm どおりに撃ち続ける前提なので実際より速く出ることがある）")


# ---------- 画面 ----------

def main():
    st.title("MW4 武器分析")
    try:
        weapons = load_weapons()
    except Exception as e:  # DB に繋がらないとき
        st.error(f"DB に接続できません: {e}")
        st.stop()

    if st.sidebar.button("DB を読み直す"):
        st.cache_data.clear()
        st.rerun()
    st.sidebar.write(f"武器 {len(weapons)} 件")

    tab1, tab2, tab3 = st.tabs(["武器比較", "カスタム総当たり", "キルタイム"])
    with tab1:
        page_weapons(weapons)
    with tab2:
        page_customs(weapons)
    with tab3:
        page_killtime(weapons)


main()
