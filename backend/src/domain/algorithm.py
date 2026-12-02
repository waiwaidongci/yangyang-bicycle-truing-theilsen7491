"""Estimate truing time from intake measurements with a robust linear model."""

import numpy as np
from sklearn.linear_model import TheilSenRegressor
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler

from src.domain.numeric import matrix, number


INPUTS = ("lateral_mm", "radial_mm", "tension_cv_pct", "deep_rim")
SPLIT_SEED = 641


def predict(train_features, train_minutes, target_features):
    scale = StandardScaler().fit(train_features)
    model = TheilSenRegressor(random_state=SPLIT_SEED, max_subpopulation=1500, max_iter=600)
    model.fit(scale.transform(train_features), train_minutes)
    values = np.maximum(1.0, model.predict(scale.transform(target_features)))
    return values, model.coef_ / scale.scale_


def evaluate(rows, params):
    ordered = sorted(rows, key=lambda row: row["id"])
    known = [row for row in ordered if row["observed"]]
    pending = [row for row in ordered if not row["observed"]]
    if len(known) < 30 or any(row["bench_minutes"] <= 0 for row in known):
        raise ValueError("Provide at least 30 completed truing tickets with positive bench minutes.")
    if any(row["bench_minutes"] != 0 for row in pending):
        raise ValueError("Pending tickets must use zero for bench_minutes.")
    train, holdout = train_test_split(known, test_size=0.25, random_state=SPLIT_SEED)
    train_features = matrix(train, INPUTS)
    if np.count_nonzero(np.ptp(train_features, axis=0)) < 2:
        raise ValueError("Completed wheel geometry must vary across at least two measurements.")
    holdout_values, coefficients = predict(train_features, matrix(train, ("bench_minutes",)).ravel(), matrix(holdout, INPUTS))
    actual = matrix(holdout, ("bench_minutes",)).ravel()
    residual = actual - holdout_values
    margin = max(0.0, float(np.quantile(residual, params.prediction_quantile)))
    if pending:
        history = matrix(known, INPUTS)
        prediction, coefficients = predict(history, matrix(known, ("bench_minutes",)).ravel(), matrix(pending, INPUTS))
        candidates = pending
    else:
        history = train_features
        prediction = holdout_values
        candidates = holdout

    low, high = history.min(axis=0), history.max(axis=0)
    records = []
    for row, minutes, measured in zip(candidates, prediction, matrix(candidates, INPUTS)):
        outside = bool(np.any((measured < low) | (measured > high)))
        records.append({
            "id": row["id"],
            "predicted_bench_minutes": number(minutes),
            "reservation_minutes": int(np.ceil((minutes + margin) / 5) * 5),
            "due_hours": row["due_hours"],
            "bench_kind": "deep-rim-stand" if row["deep_rim"] else "standard-stand",
            "review": outside,
        })
    return {
        "metrics": {
            "holdout_bench_mae_min": number(np.mean(np.abs(residual))),
            "holdout_median_baseline_mae_min": number(np.mean(np.abs(actual - np.median([row["bench_minutes"] for row in train])))),
            "holdout_margin_coverage": number(np.mean(residual <= margin)),
        },
        "diagnostics": {
            "release_source": "pending" if pending else "held-out-replay",
            "holdout_rows": len(holdout),
            "positive_residual_margin_minutes": number(margin),
            "residual_quantile": params.prediction_quantile,
            "coefficients_minutes_per_input_unit": dict(zip(INPUTS, map(number, coefficients))),
        },
        "records": records,
    }
