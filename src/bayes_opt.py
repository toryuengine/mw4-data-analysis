"""学習画面の戦績から、次に試すとよいカスタムをベイズ最適化で選ぶ。

流れ:
    1. その武器で戦績のあるカスタムを集め、カスタムごとの成績（K/D・勝率・平均キル）を目的の値にする
    2. カスタムを数値のベクトルにする（付けたアタッチメントの 0/1 ＋ バー 5 項目の増減の合計）
    3. ガウス過程回帰で「まだ試していないカスタムの成績の予想（平均）と、その自信のなさ（標準偏差）」を出す
    4. 獲得関数（EI か UCB）が大きいカスタムを、次に試す候補として返す

試合数が多いカスタムほど成績のぶれ（ノイズ）が小さいとみなす。
組み合わせが多い武器は全部ではなく、ランダムに選んだ候補と、試したカスタムの近く（1 か所だけ違うもの）から選ぶ。
DB への接続は持たない。呼び出し側がカスタムの一覧とアタッチメントを渡す。
"""

import math
import random

import numpy as np

from brute_force import SLOTS, combinations

# 目的の値: キー -> (表示名, 値の目安のばらつき。カスタムごとの成績の差がこれより小さくても、このくらいはあるとみなす)
OBJECTIVES = {
    "kd": ("K/D", 0.5),
    "win_rate": ("勝率", 0.25),
    "avg_kills": ("平均キル", 5.0),
}
# 獲得関数: キー -> 表示名
ACQUISITIONS = {
    "ei": "EI（期待改善量）",
    "ucb": "UCB（楽観的な上限）",
}

# アタッチメントのベクトルに足すバー（アタッチメントテーブルの列）
BAR_FEATURES = ["power", "range", "accuracy", "mobility", "handling"]
# バーの増減をこの値で割ってからベクトルに入れる（アタッチメント 1 つの 0/1 と釣り合う大きさにする）
BAR_SCALE = 10.0

# 組み合わせがこれ以下なら全部を候補にする。多ければ SAMPLE_SIZE 個をランダムに選ぶ
ENUM_LIMIT = 60000
SAMPLE_SIZE = 20000
# 1 試合あたりの成績のぶれ（正規化した単位）。試合数で割ってノイズにする
NOISE_PER_MATCH = 0.5
# カーネルの長さ（この中から周辺尤度が一番高いものを選ぶ）
LENGTH_SCALES = [1.0, 1.5, 2.5, 4.0]
DEFAULT_LENGTH_SCALE = 2.0
EI_XI = 0.01
DEFAULT_KAPPA = 2.0


def objective_value(loadout, objective):
    """カスタム 1 件の目的の値と重み（試合数）を返す。値がなければ (None, 0)。"""
    matches = loadout["matches"]
    if objective == "kd":
        return (loadout["kd"], matches) if matches else (None, 0)
    if objective == "avg_kills":
        return (loadout["kills"] / matches, matches) if matches else (None, 0)
    if objective == "win_rate":
        decided = loadout["wins"] + loadout["losses"]
        return (loadout["wins"] / decided, decided) if decided else (None, 0)
    raise ValueError(f"目的の値が正しくありません: {objective!r}")


def signature(combo):
    return tuple(sorted(combo.items()))


# ---------- カスタムをベクトルにする ----------

class Encoder:
    def __init__(self, attachments):
        self.attachments = attachments
        self.index = {}
        for slot in SLOTS:
            for ident in attachments.get(slot, {}):
                self.index[(slot, ident)] = len(self.index)
        self.size = len(self.index) + len(BAR_FEATURES)

    def encode(self, combos):
        x = np.zeros((len(combos), self.size))
        n = len(self.index)
        for row, combo in enumerate(combos):
            for slot, ident in combo.items():
                if (slot, ident) not in self.index:
                    continue  # DB から消えたアタッチメント
                x[row, self.index[(slot, ident)]] = 1.0
                att = self.attachments[slot][ident]
                for k, col in enumerate(BAR_FEATURES):
                    x[row, n + k] += float(att.get(col) or 0) / BAR_SCALE
        return x


# ---------- 候補のカスタム ----------

def count_ways(sizes, max_count):
    """ways[i][r] = スロット i 以降から r 個まで付ける組み合わせの数（incompatible は考えない）。"""
    ways = [[0] * (max_count + 1) for _ in range(len(sizes) + 1)]
    ways[len(sizes)] = [1] * (max_count + 1)
    for i in range(len(sizes) - 1, -1, -1):
        for r in range(max_count + 1):
            ways[i][r] = ways[i + 1][r] + (sizes[i] * ways[i + 1][r - 1] if r > 0 else 0)
    return ways


def random_combo(rng, slots, ways, max_count):
    """組み合わせを 1 つ、どれも同じ確率で選ぶ（incompatible は呼び出し側で除く）。"""
    combo, r = {}, max_count
    for i, (slot, idents) in enumerate(slots):
        total = ways[i][r]
        if rng.random() * total >= ways[i + 1][r]:
            combo[slot] = rng.choice(idents)
            r -= 1
    return combo


def neighbors(combo, slots, max_count):
    """1 か所だけ違う組み合わせ（付け替え・外す・足す）。"""
    for slot, idents in slots:
        current = combo.get(slot)
        if current is not None:
            yield {k: v for k, v in combo.items() if k != slot}
        if current is not None or len(combo) < max_count:
            for ident in idents:
                if ident != current:
                    yield {**combo, slot: ident}


def candidates(attachments, max_count, unavailable, incompatible, observed, seed=0):
    """候補の組み合わせの一覧と、全部を候補にしたか（False ならランダムに選んだ）を返す。"""
    slots = [(slot, [i for i in attachments[slot] if i not in unavailable.get(slot, set())])
             for slot in SLOTS if slot in attachments]
    slots = [(slot, idents) for slot, idents in slots if idents]
    ways = count_ways([len(idents) for _, idents in slots], max_count)
    if ways[0][max_count] <= ENUM_LIMIT:
        slot_map = {slot: idents for slot, idents in slots}
        return list(combinations(slot_map, max_count, unavailable, incompatible)), True

    def allowed(combo):
        items = list(combo.items())
        return not any(frozenset({a, b}) in incompatible for i, a in enumerate(items) for b in items[i + 1:])

    rng = random.Random(seed)
    found = {}
    for combo in observed:
        for near in neighbors(combo, slots, max_count):
            if allowed(near):
                found.setdefault(signature(near), near)
    tries = 0
    while len(found) < SAMPLE_SIZE and tries < SAMPLE_SIZE * 5:
        tries += 1
        combo = random_combo(rng, slots, ways, max_count)
        if allowed(combo):
            found.setdefault(signature(combo), combo)
    return list(found.values()), False


# ---------- ガウス過程 ----------

def rbf(a, b, length):
    d2 = (a * a).sum(1)[:, None] + (b * b).sum(1)[None, :] - 2 * a @ b.T
    return np.exp(-np.maximum(d2, 0) / (2 * length * length))


def fit(x, y, noise, length):
    """ガウス過程を当てはめる。戻り値は (コレスキー分解, α, 対数周辺尤度)。"""
    k = rbf(x, x, length) + np.diag(noise) + 1e-8 * np.eye(len(x))
    chol = np.linalg.cholesky(k)
    alpha = np.linalg.solve(chol.T, np.linalg.solve(chol, y))
    log_ml = -0.5 * y @ alpha - np.log(np.diag(chol)).sum() - 0.5 * len(x) * math.log(2 * math.pi)
    return chol, alpha, log_ml


def predict(x_train, chol, alpha, x_new, length, chunk=5000):
    """平均と標準偏差（正規化した単位）。"""
    means, stds = [], []
    for start in range(0, len(x_new), chunk):
        ks = rbf(x_new[start:start + chunk], x_train, length)
        means.append(ks @ alpha)
        v = np.linalg.solve(chol, ks.T)
        stds.append(np.sqrt(np.maximum(1.0 - (v * v).sum(0), 1e-12)))
    return np.concatenate(means), np.concatenate(stds)


_erf = np.frompyfunc(math.erf, 1, 1)


def expected_improvement(mean, std, best, xi=EI_XI):
    z = (mean - best - xi) / std
    cdf = 0.5 * (1 + _erf(z / math.sqrt(2)).astype(float))
    pdf = np.exp(-0.5 * z * z) / math.sqrt(2 * math.pi)
    return (mean - best - xi) * cdf + std * pdf


# ---------- まとめて実行 ----------

def optimize(loadouts, attachments, max_count, unavailable=None, incompatible=None,
             objective="kd", acquisition="ei", kappa=DEFAULT_KAPPA, top=10, seed=0):
    """次に試すカスタムの候補を返す。

    loadouts    : learning_db.search_loadouts() の戻り値（その武器のカスタム。戦績の合計付き）
    attachments : db.fetch_attachments() の戻り値
    max_count   : 付けるアタッチメントの最大数
    unavailable, incompatible : brute_force.load_rules() の戻り値
    objective   : OBJECTIVES のキー
    acquisition : ACQUISITIONS のキー
    kappa       : UCB の探索の強さ（大きいほど、まだよくわからないカスタムを選ぶ）
    top         : 返す候補の数

    戻り値の辞書:
        observed    : 戦績のあるカスタム [{loadout, value, weight, mean, std}, ...]（成績の高い順）
        suggestions : 次に試す候補 [{attachments, mean, std, score}, ...]（獲得関数の高い順）
        candidates  : 候補にした組み合わせの数 / enumerated : 全部を候補にしたか
        length_scale, best : 使ったカーネルの長さ、今までの一番よい成績
    戦績のあるカスタムがなければ ValueError。
    """
    if objective not in OBJECTIVES:
        raise ValueError(f"目的の値が正しくありません: {objective!r}")
    if acquisition not in ACQUISITIONS:
        raise ValueError(f"獲得関数が正しくありません: {acquisition!r}")
    unavailable = unavailable or {}
    incompatible = incompatible or set()

    observed = []
    for lo in loadouts:
        value, weight = objective_value(lo, objective)
        if value is not None:
            observed.append({"loadout": lo, "value": float(value), "weight": weight})
    if not observed:
        label = OBJECTIVES[objective][0]
        raise ValueError(f"この武器には {label} を計算できる戦績がまだありません。学習画面で戦績を記録してください。")

    encoder = Encoder(attachments)
    x = encoder.encode([o["loadout"]["attachments"] for o in observed])
    values = np.array([o["value"] for o in observed])
    weights = np.array([o["weight"] for o in observed], dtype=float)

    # 正規化（平均 0・ばらつき 1）。ばらつきは目安の値より小さくしない
    # （カスタムが少ないと、たまたま近い成績が並んで、予想の自信を持ちすぎるため）
    y_mean = values.mean()
    y_std = max(values.std() if len(values) > 1 else 0.0, OBJECTIVES[objective][1])
    y = (values - y_mean) / y_std
    noise = NOISE_PER_MATCH / weights

    if len(observed) >= 3:
        fits = [(fit(x, y, noise, ls), ls) for ls in LENGTH_SCALES]
        (chol, alpha, _), length = max(fits, key=lambda f: f[0][2])
    else:
        length = DEFAULT_LENGTH_SCALE
        chol, alpha, _ = fit(x, y, noise, length)

    obs_mean, obs_std = predict(x, chol, alpha, x, length)
    for o, m, s in zip(observed, obs_mean, obs_std):
        o["mean"] = float(m * y_std + y_mean)
        o["std"] = float(s * y_std)
    observed.sort(key=lambda o: o["value"], reverse=True)

    tried = {signature(o["loadout"]["attachments"]) for o in observed}
    pool, enumerated = candidates(attachments, max_count, unavailable, incompatible,
                                  [o["loadout"]["attachments"] for o in observed], seed=seed)
    pool = [c for c in pool if signature(c) not in tried]
    if not pool:
        raise ValueError("試していない組み合わせがありません。")
    xc = encoder.encode(pool)
    mean, std = predict(x, chol, alpha, xc, length)
    best = float(y.max())
    if acquisition == "ei":
        score = expected_improvement(mean, std, best)
    else:
        score = mean + kappa * std

    order = np.argsort(-score)[:top]
    suggestions = [{
        "attachments": pool[i],
        "mean": float(mean[i] * y_std + y_mean),
        "std": float(std[i] * y_std),
        "score": float(score[i]),
    } for i in order]

    return {
        "observed": observed,
        "suggestions": suggestions,
        "candidates": len(pool),
        "enumerated": enumerated,
        "length_scale": length,
        "best": float(values.max()),
    }
