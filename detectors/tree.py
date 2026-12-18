"""A decision tree as inline detector, and the pieces every learned detector needs.

Nothing in this file looks at test homes. A detector is fitted on training
rows, its settings and its alarm threshold are chosen on validation rows, and
only then is it applied elsewhere.
"""
import math
from collections import defaultdict

import numpy as np
from sklearn.tree import DecisionTreeClassifier

from features.extract import CATEGORICAL, NUMERIC

ORIGIN_FEATURES = {"origin", "usual_origin", "origin_never_seen"}
# Settings tried for the tree. Small on purpose: the tree is the first, simple model.
GRID = [
    {"max_depth": depth, "min_samples_leaf": leaf}
    for depth in (4, 6, 8, 12)
    for leaf in (20, 50)
]


class Encoder:
    """Turns feature rows into a table of numbers. What it needs to know
    (the categories, which columns never vary) is learned from training rows."""

    def __init__(self, drop: set[str] = frozenset(), extra_categorical: tuple[str, ...] = ()):
        self.drop = set(drop)
        # Columns that are not features of the system, added for an
        # experiment only (the presence oracle).
        self.extra_categorical = tuple(extra_categorical)

    def fit(self, rows: list[dict]) -> "Encoder":
        self.categories = {
            name: sorted({row[name] for row in rows})
            for name in [*CATEGORICAL, *self.extra_categorical]
            if name not in self.drop
        }
        self.numeric = [
            name for name in NUMERIC if name not in self.drop and len({row[name] for row in rows}) > 1
        ]
        self.names = [f"{name}={value}" for name, values in self.categories.items() for value in values] + self.numeric
        return self

    def transform(self, rows: list[dict]) -> np.ndarray:
        table = np.empty((len(rows), len(self.names)))
        for position, row in enumerate(rows):
            values = [float(row[name] == value) for name, known in self.categories.items() for value in known]
            # A value that does not exist (no earlier request, no temperature
            # for a lamp) stays missing; the tree handles missing values itself.
            values += [math.nan if row[name] is None else row[name] for name in self.numeric]
            table[position] = values
        return table


def fit_tree(table: np.ndarray, target: np.ndarray, settings: dict) -> DecisionTreeClassifier:
    return DecisionTreeClassifier(class_weight="balanced", random_state=0, **settings).fit(table, target)


def scores(tree: DecisionTreeClassifier, table: np.ndarray) -> np.ndarray:
    return tree.predict_proba(table)[:, 1]


def threshold_for_budget(score: np.ndarray, labels: list[dict], days: dict[str, int], budget: float) -> float:
    """The most sensitive threshold that keeps false alarms, averaged over the
    homes given, at or under the budget. A false alarm is a normal session
    with at least one request at or above the threshold. Returns infinity
    (flag nothing) if even the strictest threshold is over budget."""
    highest: dict[tuple[str, str], float] = defaultdict(float)
    homes = sorted({label["home"] for label in labels})
    for value, label in zip(score, labels):
        if label["ground_truth"] == 0:
            key = (label["home"], label["session_id"])
            highest[key] = max(highest[key], float(value))
    chosen = math.inf
    for candidate in sorted({float(value) for value in score}, reverse=True):
        alarms = defaultdict(int)
        for (home, _), value in highest.items():
            alarms[home] += value >= candidate
        if sum(alarms[home] / days[home] for home in homes) / len(homes) > budget:
            break
        chosen = candidate
    return chosen
