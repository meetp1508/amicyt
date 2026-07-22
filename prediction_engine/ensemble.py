"""The averaging ensemble — master-plan-v4 "Accuracy 3".

XGBoost + LightGBM + logistic regression, averaged. Shipped for the **6m horizon only**: measured
on walk-forward AUC it beat the single XGBoost in 3 of 4 folds (+0.0155, 0.5165 -> 0.5320), while
at 5d it won only 2 of 4 folds for +0.0001 — no edge, so 5d stays a single XGBoost. model.pkl has
always held one model per horizon, so the two coexist with no special-casing at inference.

**Why a real class and not a closure or a lambda:** joblib pickles model.pkl by reference to the
defining module, so the estimator has to be importable at inference time. Anything defined inside
train.py's `main()` (or in `__main__`) would pickle fine and then fail to load in the web process.

**Calibration happens ONCE, on the averaged score** (train.py wraps this in
CalibratedClassifierCV(FrozenEstimator(...))). Averaging three individually-calibrated
probabilities does NOT give a calibrated probability — the mean of calibrated scores is not itself
calibrated — so the members are deliberately left raw and the average is what gets calibrated. v4
is explicit about this and it is the easiest thing in the whole feature to get subtly wrong.

The logistic member is here for DIVERSITY, not accuracy: it contributes a linear read of the same
features that neither tree model can express. It needs scaling and cannot take NaNs, hence its
pipeline; the trees need neither.
"""

from __future__ import annotations

import numpy as np
from sklearn.base import BaseEstimator, ClassifierMixin
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


def _members(seed: int = 42):
    """The three base learners. Same hyperparameters the walk-forward comparison measured."""
    from lightgbm import LGBMClassifier
    from xgboost import XGBClassifier

    return [
        XGBClassifier(n_estimators=250, max_depth=4, learning_rate=0.05,
                      subsample=0.8, colsample_bytree=0.8, eval_metric="logloss",
                      random_state=seed, n_jobs=-1),
        LGBMClassifier(n_estimators=250, max_depth=4, learning_rate=0.05,
                       subsample=0.8, colsample_bytree=0.8, random_state=seed,
                       n_jobs=-1, verbose=-1),
        make_pipeline(SimpleImputer(strategy="median"), StandardScaler(),
                      LogisticRegression(max_iter=1000, C=0.1)),
    ]


class AveragingEnsemble(ClassifierMixin, BaseEstimator):
    """Mean of the members' P(up). Raw scores — calibration is applied to this by the caller."""

    def __init__(self, seed: int = 42):
        self.seed = seed

    def fit(self, X, y):
        self.classes_ = np.unique(y)
        self.models_ = [m.fit(X, y) for m in _members(self.seed)]
        return self

    def predict_proba(self, X):
        p_up = np.mean([m.predict_proba(X)[:, 1] for m in self.models_], axis=0)
        return np.column_stack([1.0 - p_up, p_up])

    def predict(self, X):
        return (self.predict_proba(X)[:, 1] >= 0.5).astype(int)
