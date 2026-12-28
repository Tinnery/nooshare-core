"""LU-01 pure computation: sample construction, features, arms, evaluation.

No I/O here.  The runner (``scripts/lu01_run.py``) supplies DataFrames extracted
read-only from the primary database and persists the manifest this module returns.

Exclusion discipline: every dropped sample is counted with a reason; no silent
imputation, no silent fallback.  Text fields (limit_up_reason, market_type,
limit_up_detail) are never read — bulk backfill without capture-time proof.
All arms are fitted and scored on the identical complete-case sample.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score
from sklearn.preprocessing import StandardScaler


@dataclass(frozen=True)
class Lu01Config:
    missing_limit_up_days: tuple[date, ...] = (date(2024, 9, 9), date(2024, 12, 5), date(2025, 5, 26))
    lookback_days: int = 20
    forward_days: int = 5
    train_end: date = date(2024, 6, 30)
    val_end: date = date(2025, 3, 31)
    c_grid: tuple[float, ...] = (0.01, 0.1, 1.0, 10.0)
    bootstrap_reps: int = 1000
    block_size_days: int = 10
    seed: int = 20261228


@dataclass
class Manifest:
    counts: dict[str, int] = field(default_factory=dict)

    def add(self, reason: str, n: int) -> None:
        if n:
            self.counts[reason] = self.counts.get(reason, 0) + int(n)


def _limit_price(close: float) -> float:
    from decimal import ROUND_HALF_UP, Decimal

    return float((Decimal(str(close)) * Decimal("1.1")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# --------------------------------------------------------------------------- #
# sample construction
# --------------------------------------------------------------------------- #

def build_samples(
    limit_up: pd.DataFrame,
    bars: dict[str, dict[str, np.ndarray]],
    cal: list[date],
    cal_pos: dict[date, int],
    cfg: Lu01Config,
    manifest: Manifest,
) -> pd.DataFrame:
    """Main-board, non-ST limit-up events with a tradable t+1 entry and complete labels."""
    lu = limit_up.copy()
    manifest.add("raw_limit_up_rows", len(lu))
    lu = lu[lu["stock_code"].str[:2].isin(["00", "60"])]
    manifest.add("excluded_non_main_board", manifest.counts["raw_limit_up_rows"] - len(lu))
    st = lu["stock_name"].astype(str).str.upper().str.contains("ST")
    manifest.add("excluded_st", int(st.sum()))
    lu = lu[~st]

    n, fwd, L = len(cal), cfg.forward_days, cfg.lookback_days
    missing_pos = {cal_pos[d] for d in cfg.missing_limit_up_days if d in cal_pos}
    rows = []
    for r in lu.itertuples(index=False):
        a = bars.get(r.stock_code)
        if a is None:
            manifest.add("excluded_no_listing_match", 1)
            continue
        p = cal_pos.get(r.trade_date)
        if p is None or a["has"][p] != 1:
            manifest.add("excluded_event_day_no_bar", 1)
            continue
        if p < L + 1:
            manifest.add("excluded_insufficient_lookback", 1)
            continue
        if any(p - L <= mp <= p for mp in missing_pos):
            manifest.add("excluded_lookback_touches_missing_day", 1)
            continue
        if p + fwd >= n or a["has"][p + 1 : p + fwd + 1].sum() != fwd:
            manifest.add("excluded_label_window_incomplete", 1)
            continue
        close_t = a["close"][p]
        if not (np.isfinite(close_t) and close_t > 0):
            manifest.add("excluded_bad_event_close", 1)
            continue
        open_t1 = a["open"][p + 1]
        if open_t1 >= _limit_price(close_t) - 1e-9:
            manifest.add("excluded_t1_open_at_limit_up_untradable", 1)
            continue
        pc = a["close"][p - 1] if a["has"][p - 1] == 1 else np.nan
        nan = float("nan")
        f = lambda x: float(x) if x is not None else nan  # noqa: E731
        rows.append(
            {
                "stock_code": r.stock_code,
                "trade_date": r.trade_date,
                "pos": p,
                "continuous_days": int(r.continuous_days),
                "open_count": int(r.limit_up_open_count),
                "seal_amount": f(r.limit_up_seal_amount),
                "seal_vol_ratio": f(r.seal_vol_ratio),
                "seal_cap_ratio": f(r.seal_cap_ratio),
                "first_time": r.first_limit_up_time,
                "mcap": f(r.circulating_market_cap),
                "change_pct": f(r.change_pct),
                "ret_t": float(close_t / pc - 1) if pc > 0 else np.nan,
                "amt_t": float(a["amount"][p]),
                "l1_fwd_ret": float(a["close"][p + fwd] / open_t1 - 1),
                "l3_t1_premium": int(a["close"][p + 1] > close_t),
            }
        )
    df = pd.DataFrame(rows)
    manifest.add("samples_kept", len(df))
    df["l1_pos"] = (df["l1_fwd_ret"] > 0).astype(int)
    return df


# --------------------------------------------------------------------------- #
# features
# --------------------------------------------------------------------------- #

def _minutes_after_open(t: object) -> float:
    try:
        h, m, s = (int(x) for x in str(t).split(":"))
        return float(h * 60 + m + s / 60 - 570.0)
    except Exception:
        return np.nan


B1A_COLS = [
    "continuous_days",
    "open_count",
    "log_seal_amount",
    "seal_vol_ratio",
    "seal_cap_ratio",
    "first_time_min",
    "log_mcap",
    "log_change_pct",
    "hist_cnt20",
    "hist_cnt60",
    "days_since_last",
    "hist_max_board60",
]


def add_b1a(df: pd.DataFrame, limit_up: pd.DataFrame, cal_pos: dict[date, int]) -> pd.DataFrame:
    """Own limit-up history (strictly before t) and event-day characteristics."""
    out = df.copy()
    out["first_time_min"] = out["first_time"].map(_minutes_after_open)
    out["log_seal_amount"] = np.log1p(out["seal_amount"].clip(lower=0))
    out["log_mcap"] = np.log1p(out["mcap"].clip(lower=0))
    out["log_change_pct"] = np.log1p(out["change_pct"].clip(lower=0))

    codes = set(out["stock_code"])
    ev = limit_up[limit_up["stock_code"].isin(codes)].copy()
    ev["pos"] = ev["trade_date"].map(cal_pos)
    ev = ev.dropna(subset=["pos"])
    ev["pos"] = ev["pos"].astype(int)
    ev = ev.sort_values(["stock_code", "pos"])

    hist20: dict = {}
    hist60: dict = {}
    since: dict = {}
    max60: dict = {}
    for code, g in ev.groupby("stock_code", sort=False):
        ps = g["pos"].to_numpy()
        cd = g["continuous_days"].to_numpy()
        for i, p in enumerate(ps):
            prev = ps[:i]
            h20 = int(((prev >= p - 20)).sum())
            in60 = prev >= p - 60
            hist20[(code, p)] = h20
            hist60[(code, p)] = int(in60.sum())
            since[(code, p)] = int(p - prev[-1]) if len(prev) else 999
            max60[(code, p)] = int(cd[:i][in60].max()) if in60.any() else 0
    keys = list(zip(out["stock_code"], out["pos"]))
    out["hist_cnt20"] = [hist20.get(k, 0) for k in keys]
    out["hist_cnt60"] = [hist60.get(k, 0) for k in keys]
    out["days_since_last"] = [since.get(k, 999) for k in keys]
    out["hist_max_board60"] = [max60.get(k, 0) for k in keys]
    return out


B1B_COLS = ["mom5", "mom20", "vol20", "vol_ratio_5_20", "amt_ratio_1_20", "day_volume_surge", "gap_open"]


def add_b1b(df: pd.DataFrame, bars: dict[str, dict[str, np.ndarray]], cfg: Lu01Config) -> pd.DataFrame:
    """Own price/volume history from daily bars.  Requires a gap-free window t-21..t."""
    out = df.copy()
    L = cfg.lookback_days
    vals = {c: [] for c in B1B_COLS}
    for r in out.itertuples(index=False):
        a = bars[r.stock_code]
        p = r.pos
        if a["has"][p - L - 1 : p + 1].sum() != L + 2:
            for k in vals:
                vals[k].append(np.nan)
            continue
        c, v, amt = a["close"], a["volume"], a["amount"]
        c_t1 = c[p - 1]
        w = c[p - L - 1 : p]  # closes t-21 .. t-1
        rets = w[1:] / w[:-1] - 1  # 20 returns, strictly before t
        vals["mom5"].append(c_t1 / c[p - 6] - 1)
        vals["mom20"].append(c_t1 / c[p - 21] - 1)
        vals["vol20"].append(float(np.std(rets, ddof=1)))
        base_v, base_a = v[p - L : p].mean(), amt[p - L : p].mean()
        vals["vol_ratio_5_20"].append(v[p - 5 : p].mean() / base_v if base_v > 0 else np.nan)
        vals["amt_ratio_1_20"].append(amt[p - 1] / base_a if base_a > 0 else np.nan)
        vals["day_volume_surge"].append(v[p] / base_v if base_v > 0 else np.nan)
        vals["gap_open"].append(a["open"][p] / c_t1 - 1)
    for k, v in vals.items():
        out[k] = v
    return out


B2_COLS = [
    "lu_count_loo",
    "lu_max_board_loo",
    "lu_cnt_2plus_loo",
    "lu_open_rate_loo",
    "lu_count_ma5",
    "up_ratio_loo",
    "mean_ret_loo",
    "disp_loo",
    "amt_total_loo",
    "amt_chg_loo",
    "top5_share_loo",
]


def add_b2(
    df: pd.DataFrame,
    limit_up: pd.DataFrame,
    bars: dict[str, dict[str, np.ndarray]],
    market: pd.DataFrame,
    cal: list[date],
) -> pd.DataFrame:
    """Leave-one-out limit-up ecosystem + whole-market state at t (self excluded)."""
    out = df.copy()
    g = limit_up.groupby("trade_date")
    lu_daily = pd.DataFrame(
        {
            "count": g.size(),
            "max_board": g["continuous_days"].max(),
            "second_max": g["continuous_days"].apply(lambda s: s.nlargest(2).iloc[-1] if len(s) > 1 else 0),
            "n_at_max": g["continuous_days"].apply(lambda s: int((s == s.max()).sum())),
            "cnt_2plus": g["continuous_days"].apply(lambda s: int((s >= 2).sum())),
            "sum_open": g["limit_up_open_count"].sum(),
        }
    )
    mk = market.set_index("trade_date").apply(pd.to_numeric, errors="coerce")
    vals = {c: [] for c in B2_COLS}
    for r in out.itertuples(index=False):
        d = lu_daily.loc[r.trade_date]
        a = bars[r.stock_code]
        p = r.pos
        vals["lu_count_loo"].append(d["count"] - 1)
        if r.continuous_days < d["max_board"] or d["n_at_max"] > 1:
            vals["lu_max_board_loo"].append(d["max_board"])
        else:
            vals["lu_max_board_loo"].append(d["second_max"])
        vals["lu_cnt_2plus_loo"].append(d["cnt_2plus"] - (1 if r.continuous_days >= 2 else 0))
        vals["lu_open_rate_loo"].append((d["sum_open"] - r.open_count) / max(d["count"] - 1, 1))
        prev = [lu_daily["count"].get(cal[k], np.nan) for k in range(p - 5, p)]
        vals["lu_count_ma5"].append(float(np.mean(prev)) if not any(np.isnan(prev)) else np.nan)

        m = mk.loc[r.trade_date]
        n, ret_self = m["n"], r.ret_t
        mean_loo = (m["sum_ret"] - ret_self) / (n - 1)
        var_loo = (m["sum_ret2"] - ret_self**2) / (n - 1) - mean_loo**2
        vals["up_ratio_loo"].append((m["up_count"] - (1 if ret_self > 0 else 0)) / (n - 1))
        vals["mean_ret_loo"].append(mean_loo)
        vals["disp_loo"].append(np.sqrt(max(var_loo, 0.0)))
        amt_loo = m["sum_amount"] - r.amt_t
        vals["amt_total_loo"].append(np.log(amt_loo) if amt_loo > 0 else np.nan)
        mp = mk.loc[cal[p - 1]]
        amt_prev = mp["sum_amount"] - a["amount"][p - 1]
        vals["amt_chg_loo"].append(amt_loo / amt_prev - 1 if amt_prev > 0 and amt_loo > 0 else np.nan)
        top5 = m["top5_amount"] - (r.amt_t if r.amt_t >= m["p95_amount"] else 0.0)
        vals["top5_share_loo"].append(top5 / amt_loo if amt_loo > 0 else np.nan)
    for k, v in vals.items():
        out[k] = v
    return out


ARMS = {"B1a": B1A_COLS, "B1b": B1A_COLS + B1B_COLS, "B2": B1A_COLS + B1B_COLS + B2_COLS}


# --------------------------------------------------------------------------- #
# segments, fitting, evaluation
# --------------------------------------------------------------------------- #

def assign_segments(df: pd.DataFrame, cal: list[date], cfg: Lu01Config, manifest: Manifest) -> pd.DataFrame:
    out = df.copy()
    out["segment"] = np.where(
        out["trade_date"] <= cfg.train_end, "train", np.where(out["trade_date"] <= cfg.val_end, "val", "test")
    )
    fwd = cfg.forward_days
    keep = np.ones(len(out), dtype=bool)
    bounds = {"train": cfg.train_end, "val": cfg.val_end}
    for i, r in enumerate(out.itertuples(index=False)):
        if r.segment in bounds and cal[min(r.pos + fwd, len(cal) - 1)] > bounds[r.segment]:
            keep[i] = False
            manifest.add("purged_label_window_crosses_segment", 1)
    out = out[keep].reset_index(drop=True)
    for s in ("train", "val", "test"):
        seg = out[out["segment"] == s]
        manifest.add(f"segment_{s}_n", len(seg))
        manifest.add(f"segment_{s}_pos", int(seg["l1_pos"].sum()))
    return out


def complete_cases(df: pd.DataFrame, manifest: Manifest) -> pd.DataFrame:
    mask = df[ARMS["B2"]].notna().all(axis=1)
    manifest.add("excluded_feature_nan", int((~mask).sum()))
    return df[mask].reset_index(drop=True)


def fit_arm(df: pd.DataFrame, cols: list[str], cfg: Lu01Config) -> dict:
    tr, va, te = (df[df["segment"] == s] for s in ("train", "val", "test"))
    sc = StandardScaler().fit(tr[cols].to_numpy(dtype=float))
    Xtr, Xva, Xte = (sc.transform(x[cols].to_numpy(dtype=float)) for x in (tr, va, te))
    best = None
    for C in cfg.c_grid:
        m = LogisticRegression(alpha=1.0 / C, max_iter=5000).fit(Xtr, tr["l1_pos"].to_numpy())
        ll = log_loss(va["l1_pos"].to_numpy(), m.predict_proba(Xva)[:, 1])
        if best is None or ll < best[1]:
            best = (C, ll, m)
    C, ll, model = best
    coefs = dict(zip(cols, model.coef_[0].round(4).tolist()))
    return {"C": C, "val_logloss": ll, "p_test": model.predict_proba(Xte)[:, 1], "coefs": coefs}


def evaluate(y: np.ndarray, p: dict[str, np.ndarray], pos: np.ndarray, cfg: Lu01Config) -> dict:
    res: dict = {"n": int(len(y)), "base_rate": float(y.mean())}
    for name, pp in p.items():
        res[name] = {
            "brier": float(brier_score_loss(y, pp)),
            "logloss": float(log_loss(y, pp)),
            "pr_auc": float(average_precision_score(y, pp)),
            "roc_auc": float(roc_auc_score(y, pp)),
        }
    blocks = pos // cfg.block_size_days
    uniq = np.unique(blocks)
    rng = np.random.default_rng(cfg.seed)
    pairs = [("B1a", "B0"), ("B1b", "B1a"), ("B2", "B1b")]
    boot = {f"{a}-{b}": {"brier": [], "logloss": []} for a, b in pairs}
    members = {b: np.where(blocks == b)[0] for b in uniq}
    for _ in range(cfg.bootstrap_reps):
        idx = np.concatenate([members[b] for b in rng.choice(uniq, size=len(uniq), replace=True)])
        yy = y[idx]
        for a, b in pairs:
            boot[f"{a}-{b}"]["brier"].append(brier_score_loss(yy, p[a][idx]) - brier_score_loss(yy, p[b][idx]))
            boot[f"{a}-{b}"]["logloss"].append(log_loss(yy, p[a][idx]) - log_loss(yy, p[b][idx]))
    for k, v in boot.items():
        res[f"delta_{k}"] = {
            m: {
                "point": float(np.mean(v[m])),
                "ci95": [float(np.percentile(v[m], 2.5)), float(np.percentile(v[m], 97.5))],
                "p_improve": float(np.mean(np.array(v[m]) < 0)),
            }
            for m in ("brier", "logloss")
        }
    return res


def run(df: pd.DataFrame, cal: list[date], cfg: Lu01Config) -> dict:
    te = df[df["segment"] == "test"].reset_index(drop=True)
    y = te["l1_pos"].to_numpy()
    pos = te["pos"].to_numpy()
    base = float(df[df["segment"] == "train"]["l1_pos"].mean())
    preds = {"B0": np.full(len(y), base)}
    fits = {}
    for arm, cols in ARMS.items():
        fits[arm] = fit_arm(df, cols, cfg)
        preds[arm] = fits[arm]["p_test"]
    res = evaluate(y, preds, pos, cfg)
    res["fits"] = {a: {"C": f["C"], "val_logloss": f["val_logloss"], "top_coefs": _top(f["coefs"], 8)} for a, f in fits.items()}
    return res


def _top(coefs: dict, k: int) -> list:
    return sorted(coefs.items(), key=lambda kv: -abs(kv[1]))[:k]
