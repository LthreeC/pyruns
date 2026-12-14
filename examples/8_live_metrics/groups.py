"""One Shell task with two explicit metric groups. No automatic grouping by seed."""

import argparse

import pyruns as pyr
from train import training_steps


def main(steps: int, seed: int) -> None:
    for name, current in [("A", seed), ("B", seed + 1)]:
        best = 0.0
        for step, loss, _, validation, _ in training_steps(steps, current):
            pyr.track({f"{name}/step": step, f"{name}/loss": loss})
            if validation:
                best = max(best, validation[1])
        pyr.record(name, "best", best, **{f"{name}_seed": current, f"{name}_score": best})
        print(name, current, best)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.steps < 1:
        parser.error("Expected at least one step")
    main(args.steps, args.seed)
