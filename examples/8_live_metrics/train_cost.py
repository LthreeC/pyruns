"""Train the same classifier, reporting loss as cost every other step."""

import argparse
import time

import pyruns as pyr
from train import training_steps


def main(steps: int, delay: float, seed: int) -> None:
    pyr.record("Sparse training with seed", seed, seed=seed, steps=steps, sampling="sparse")
    best = 0.0
    for step, cost, lr, validation, _ in training_steps(steps, seed, validate_every=10):
        if step % 2 == 0 or step == steps:
            # Same title as train.py, different key. Map loss to cost in Compare metrics.
            pyr.track(step=step, cost=cost, learning_rate=lr, title="Training loss" if step <= 2 else None)
        if validation is not None:
            val_cost, accuracy = validation
            pyr.track(val_step=step, val_cost=val_cost, val_accuracy=accuracy)
            best = max(best, accuracy)
            print(f"step {step:4d}/{steps}   cost {cost:.4f}   val_cost {val_cost:.4f}   accuracy {accuracy:.2%}")
        if delay:
            time.sleep(delay)
    pyr.record("Best validation accuracy:", f"{best:.2%}", best_accuracy=best, final_loss=round(cost, 6))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, default=480)
    parser.add_argument("--delay", type=float, default=0.05)
    parser.add_argument("--seed", type=int, default=21)
    args = parser.parse_args()
    if args.steps < 1 or not 0 <= args.delay <= 60:
        parser.error("Expected positive steps and a delay in [0, 60]")
    main(args.steps, args.delay, args.seed)
