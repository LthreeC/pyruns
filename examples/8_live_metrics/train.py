"""Train a tiny binary classifier on synthetic data. No GPU or ML packages needed."""

import argparse
import json
import math
from pathlib import Path
import random
import time

import pyruns as pyr


def training_steps(steps: int, seed: int, validate_every: int = 5):
    """Use the same model and data generator in both comparison scripts."""
    rng = random.Random(seed)

    def sample():
        x, y = rng.gauss(0, 1), rng.gauss(0, 1)
        return x, y, int(1.6 * x - y + rng.gauss(0, 0.45) > 0.7)

    validation = [sample() for _ in range(400)]
    weights = [-1.0, 0.8, 1.0]

    def observe(batch):
        loss, correct = 0.0, 0
        gradient = [0.0] * 3
        for x, y, target in batch:
            score = x * weights[0] + y * weights[1] + weights[2]
            error = 1 / (1 + math.exp(-score)) - target
            loss += math.log1p(math.exp(score)) - target * score
            correct += (score >= 0) == target
            gradient[0] += x * error
            gradient[1] += y * error
            gradient[2] += error
        return loss / len(batch), correct / len(batch), [g / len(batch) for g in gradient]

    for step in range(1, steps + 1):
        lr = 0.005 + 0.055 * (1 + math.cos(math.pi * step / steps))
        loss, _, gradient = observe([sample() for _ in range(48)])
        for j in range(3):
            weights[j] -= lr * gradient[j]
        metrics = observe(validation)[:2] if step % validate_every == 0 or step == steps else None
        yield step, loss, lr, metrics, tuple(weights)


def main(steps: int, delay: float, seed: int) -> None:
    pyr.record("Training started with seed", seed, "and", steps, "steps.", seed=seed, steps=steps, sampling="dense")
    best = -1.0
    for step, loss, lr, validation, weights in training_steps(steps, seed):
        pyr.track(
            step=step, loss=loss, learning_rate=lr,
            title={"loss": "Training loss", "learning_rate": "Learning rate"} if step == 1 else None,
        )
        if validation is not None:
            val_loss, accuracy = validation
            pyr.track(
                val_step=step, val_loss=val_loss, val_accuracy=accuracy,
                title={"val_loss": "Validation loss", "val_accuracy": "Validation accuracy"} if step <= 5 else None,
            )
            if accuracy > best:
                best = accuracy
                if pyr.get_task_dir():
                    path = Path(pyr.artifact_dir()) / "best.json"
                    path.write_text(json.dumps({"weights": weights, "step": step}), encoding="utf-8")
                    pyr.record(checkpoint=path, step=step, best_accuracy=best)
            print(f"step {step:4d}/{steps}   loss {loss:.4f}   val_loss {val_loss:.4f}   "
                  f"accuracy {accuracy:6.2%}   lr {lr:.5f}", flush=True)
        if delay:
            time.sleep(delay)
    pyr.record("Best validation accuracy:", f"{best:.2%}", best_accuracy=best, final_loss=round(loss, 6))
    print(f"Finished. Best validation accuracy: {best:.2%}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, default=480)
    parser.add_argument("--delay", type=float, default=0.05, help="Seconds per step for a live demo")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.steps < 1 or not 0 <= args.delay <= 60:
        parser.error("Expected positive steps and a delay in [0, 60]")
    main(args.steps, args.delay, args.seed)
