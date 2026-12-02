"""Fixed synthetic wheel-truing intake and completed service records."""

import numpy as np


def sample_rows():
    rng = np.random.default_rng(61129)
    rows = []
    for index in range(180):
        lateral = round(float(rng.uniform(0.5, 5.4)), 2)
        if index in {152, 160}:
            lateral = 7.2
        radial = round(float(rng.uniform(0.4, 4.8)), 2)
        tension = round(float(rng.uniform(5, 38)), 1)
        deep = int(rng.integers(0, 2))
        extra = 22 if index % 21 == 0 else 0
        minutes = 5.0 + 4.8 * lateral + 2.5 * radial + 0.46 * tension + 5.5 * deep + rng.normal(0, 2.1) + extra
        observed = index < 150
        rows.append({
            "id": f"wheel-{index + 1:03d}",
            "lateral_mm": lateral,
            "radial_mm": radial,
            "tension_cv_pct": tension,
            "deep_rim": deep,
            "due_hours": round(float(rng.uniform(0.5, 36)), 1),
            "bench_minutes": round(float(minutes), 2) if observed else 0.0,
            "observed": int(observed),
        })
    return rows
