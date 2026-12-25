"""Small helpers around scikit-learn that the generators share."""

from __future__ import annotations

from typing import Any

from sklearn.linear_model import LogisticRegression


def logistic_regression(inverse_strength: float, **options: Any) -> LogisticRegression:
    """A logistic regression with the regularisation that was long called ``C``.

    scikit-learn 1.10 replaced ``C`` by ``alpha = 1 / C`` and removes the old
    name in 1.14. Both spellings train the same model.
    """
    if "alpha" in LogisticRegression().get_params():
        return LogisticRegression(alpha=1.0 / inverse_strength, **options)
    return LogisticRegression(C=inverse_strength, **options)
