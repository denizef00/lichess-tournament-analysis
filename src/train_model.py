"""train_model.py - baselines, honest tuning, one test evaluation, model and card.

Pipeline step: runs after validate. Target: white_score - elo_expected.
Every choice is made on the training days; the test days are used once at the end.
"""
import argparse
import json
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from db import connect

REPO_ROOT = Path(__file__).resolve().parent.parent
MODEL_NAME = "ridge_opening"

TEST_DAYS = 5      # last local days with games
FOLDS = 3          # rolling origins inside the training days
FOLD_DAYS = 3
ALPHAS = (1, 10, 100, 1000, 10000)
NUMERIC = ["rating_diff", "avg_elo", "white_berserk", "black_berserk"]
FEATURE_SETS = {
    "no_opening": [],
    "opening": ["opening_key"],
    "opening_by_band": ["opening_band"],
}
MIN_CATEGORY_ROWS = 50   # rarer openings share one column
BAND_EDGES = (1600, 1900)
RESAMPLES = 10_000
SEED = 10

COLUMNS = ["game_id", "tournament_key", "local_date", "target", *NUMERIC, "opening_key"]


def load():
    con = connect()
    try:
        sql = f"SELECT {', '.join(COLUMNS)} FROM training_game ORDER BY game_id"  # column names only
        df = pd.DataFrame([tuple(r) for r in con.execute(sql)], columns=COLUMNS)
    finally:
        con.close()
    df["opening_key"] = df["opening_key"].fillna(-1).astype(int).astype(str)
    band = np.searchsorted(BAND_EDGES, df["avg_elo"], side="right")
    df["opening_band"] = df["opening_key"] + "_" + band.astype(str)
    return df


def make_model(categorical, alpha):
    steps = [("num", StandardScaler(), NUMERIC)]
    if categorical:
        steps.append(("cat", OneHotEncoder(handle_unknown="ignore",
                                           min_frequency=MIN_CATEGORY_ROWS), categorical))
    return Pipeline([
        ("features", ColumnTransformer(steps, sparse_threshold=1.0)),
        ("ridge", Ridge(alpha=alpha, solver="sparse_cg", tol=1e-8)),
    ])


def mse(y, pred):
    return float(np.mean((np.asarray(y) - pred) ** 2))


def development(train, days):
    """Mean rolling-origin MSE of every setting and of both baselines."""
    folds = []
    for k in range(FOLDS, 0, -1):
        stop = len(days) - (k - 1) * FOLD_DAYS
        check_days = days[stop - FOLD_DAYS:stop]
        folds.append((train[train.local_date < check_days[0]],
                      train[train.local_date.isin(check_days)]))
    base = {
        "elo": float(np.mean([mse(b.target, 0.0) for _, b in folds])),
        "train_mean": float(np.mean([mse(b.target, a.target.mean()) for a, b in folds])),
    }
    scores = {}
    for name, cats in FEATURE_SETS.items():
        for alpha in ALPHAS:
            errors = [mse(b.target, make_model(cats, alpha).fit(a, a.target).predict(b))
                      for a, b in folds]
            scores[(name, alpha)] = float(np.mean(errors))
            print(f"train_model: dev {name} alpha={alpha}: {scores[(name, alpha)]:.6f}", flush=True)
    return scores, base


def paired_bootstrap(units, err_model, err_base):
    """MSE(model) - MSE(baseline), resampling whole tournaments."""
    g = pd.DataFrame({"u": units, "d": err_model - err_base}).groupby("u")["d"]
    sums, counts = g.sum().to_numpy(), g.count().to_numpy()
    rng = np.random.default_rng(SEED)
    diffs = []
    for _ in range(RESAMPLES):
        s = rng.integers(0, len(sums), len(sums))
        diffs.append(sums[s].sum() / counts[s].sum())
    low, high = np.percentile(diffs, [2.5, 97.5])
    return float(sums.sum() / counts.sum()), float(low), float(high)


def ceiling(train):
    """Correlation of each single feature with the target, on training rows only."""
    r = {c: float(np.corrcoef(train[c], train.target)[0, 1]) for c in NUMERIC}
    means = train.groupby("opening_key").target.mean()   # in-sample, so optimistic
    r["opening_training_mean"] = float(np.corrcoef(train.opening_key.map(means), train.target)[0, 1])
    best = max(r, key=lambda c: abs(r[c]))
    return {"r": r, "strongest_feature": best,
            "best_mse_ratio_with_it_alone": 1.0 - r[best] ** 2}


def rounded(value):
    if isinstance(value, dict):
        return {k: rounded(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [rounded(v) for v in value]
    return round(value, 8) if isinstance(value, float) else value


def main():
    parser = argparse.ArgumentParser(description="Train and evaluate the model")
    parser.add_argument("--run-time", default=None, help="Accepted for the runner, unused")
    parser.add_argument("--run-id", required=True, help="Pipeline run that built the table")
    args = parser.parse_args()

    df = load()
    days = sorted(df.local_date.unique())
    if len(days) < TEST_DAYS + FOLD_DAYS * FOLDS + 1:
        print(f"train_model: only {len(days)} days, not enough for the split", file=sys.stderr)
        return 1
    train_days, test_days = days[:-TEST_DAYS], days[-TEST_DAYS:]
    train = df[df.local_date < test_days[0]]
    test = df[df.local_date >= test_days[0]]

    scores, base_dev = development(train, train_days)
    feature_set, alpha = min(scores, key=scores.get)
    best_base = min(base_dev, key=base_dev.get)
    model = make_model(FEATURE_SETS[feature_set], alpha).fit(train, train.target)

    # Guard: outside the training range, fall back to the best baseline.
    fallback = {"elo": 0.0, "train_mean": float(train.target.mean())}
    outside = ((test[NUMERIC] < train[NUMERIC].min()) |
               (test[NUMERIC] > train[NUMERIC].max())).any(axis=1).to_numpy()
    pred = np.where(outside, fallback[best_base], model.predict(test))

    y_train, y_test = train.target.to_numpy(), test.target.to_numpy()
    train_mse = {"model": mse(y_train, model.predict(train)),
                 **{k: mse(y_train, v) for k, v in fallback.items()}}
    test_mse = {"model": mse(y_test, pred),
                **{k: mse(y_test, v) for k, v in fallback.items()}}
    diff, low, high = paired_bootstrap(test.tournament_key.to_numpy(),
                                       (y_test - pred) ** 2, (y_test - fallback[best_base]) ** 2)

    card = rounded({
        "target": "white score (1, 0.5, 0) minus Elo expected score; analysis games with at least 10 plies",
        "unit": "one row = one Hourly Bullet arena game",
        "prediction_time": "right after ply 10",
        "built_from_run_id": args.run_id,
        "rows": {"train": len(train), "test": len(test)},
        "tournaments": {"train": int(train.tournament_key.nunique()),
                        "test": int(test.tournament_key.nunique())},
        "training_window": [train_days[0], train_days[-1]],
        "test_window": [test_days[0], test_days[-1]],
        "days": {"train": len(train_days), "test": len(test_days)},
        "features": NUMERIC + FEATURE_SETS[feature_set],
        "model": "StandardScaler + OneHotEncoder (if openings are used) + Ridge",
        "settings": {"alpha": alpha, "feature_set": feature_set,
                     "min_category_rows": MIN_CATEGORY_ROWS},
        "settings_chosen_by": f"lowest mean MSE over {FOLDS} rolling origins of {FOLD_DAYS} days "
                              "inside the training days",
        "development_mse": {**{f"{n}|alpha={a}": v for (n, a), v in scores.items()}, **base_dev},
        "baselines": {"elo": "predicted residual 0", "train_mean": fallback["train_mean"]},
        "best_baseline": f"{best_base} (chosen on development folds)",
        "metrics": {"metric": "MSE", **test_mse},
        "train_metrics": train_mse,
        "uncertainty": {"difference": f"model - {best_base}", "value": diff,
                        "ci95": [low, high], "unit": "tournament", "resamples": RESAMPLES},
        "guard": {"rule": f"numeric input outside training range -> {best_base}",
                  "test_rows_fell_back": int(outside.sum())},
        "ceiling": ceiling(train),
        "known_limits": "Hourly Bullet arenas only; collection has gaps; the same players appear "
                        "in training and test; openings are matched by move order, not transpositions.",
    })

    folder = REPO_ROOT / "models"
    folder.mkdir(exist_ok=True)
    joblib.dump(model, folder / f"{MODEL_NAME}.joblib")
    (folder / f"{MODEL_NAME}.json").write_text(json.dumps(card, indent=2), encoding="utf-8")
    print(f"train_model: {feature_set} alpha={alpha}; test MSE {test_mse}; "
          f"diff {diff:.6f} [{low:.6f}, {high:.6f}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())