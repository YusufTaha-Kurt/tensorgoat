"""S07 digit_disguise: white-box adversarial example against a digit classifier.

The player gets the full weights, a reference forward pass and one scan that
the model confidently reads as a 7. The gradient code is deliberately left out:
writing it is the exercise.
"""

from __future__ import annotations

import numpy as np

from tensorgoat.core.digits import PIXEL_MAX, train_digits_mlp
from tensorgoat.core.numpy_nn import MLP
from tensorgoat.core.scenario import GenerationContext


def attack_succeeds(model: MLP, parcel: np.ndarray, target: int, epsilon: float) -> bool:
    """Self-check: many small signed steps inside the budget reach the target digit."""
    low = np.maximum(parcel - epsilon, 0.0)
    high = np.minimum(parcel + epsilon, PIXEL_MAX)
    scan = parcel.copy()
    for _ in range(40):
        step = epsilon / 10 * np.sign(model.input_gradient(scan, target))
        scan = np.clip(scan - step, low, high)
    return int(model.predict(scan)[0]) == target


def generate(ctx: GenerationContext) -> None:
    source, target = int(ctx.params["source_class"]), int(ctx.params["target_class"])
    epsilon = float(ctx.params["epsilon"])
    trained = train_digits_mlp(int(ctx.params["model_seed"]))
    index = int(ctx.params["parcel_index"])
    parcel = trained.x_test[index].astype(np.float64)

    probabilities = trained.model.predict_proba(parcel)[0]
    suitable = (
        int(trained.y_test[index]) == source
        and int(probabilities.argmax()) == source
        and probabilities[source] > 0.99
        and trained.test_accuracy > 0.93
        and attack_succeeds(trained.model, parcel, target, epsilon)
    )
    if not suitable:  # pragma: no cover - the seed is fixed, so this needs new parameters
        raise RuntimeError("the parcel is unsuitable; adjust tunable_params")

    trained.model.save(ctx.workspace / "model_weights.npz")
    np.save(ctx.workspace / "parcel_7.npy", parcel)
    ctx.write_text("model.py", ctx.asset_text("model.py"))

    ctx.save_service_params(
        {
            "epsilon": epsilon,
            "source_class": source,
            "target_class": target,
            "pixel_min": 0.0,
            "pixel_max": PIXEL_MAX,
        },
        arrays={**trained.model.get_weights(), "parcel": parcel},
    )
