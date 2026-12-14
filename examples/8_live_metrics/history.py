"""Import a long synthetic history with a known spike for inspecting the chart."""

import argparse
import math

import pyruns as pyr


def point(step: int) -> dict:
    loss = 0.2 + 1.6 * math.exp(-step / 3000) + 0.04 * math.sin(step / 40)
    if step == 12345:
        loss = 4.0
    return {"step": step, "loss": loss, "elapsed_seconds": step / 10}


def main(steps: int) -> None:
    for start in range(1, steps + 1, 1024):
        rows = [point(i) for i in range(start, min(start + 1024, steps + 1))]
        pyr.track(rows, title="Loss history")
    pyr.record("Imported", steps, "samples.", steps=steps, final_loss=point(steps)["loss"])
    print(f"Imported {steps} samples.")
    if steps >= 12345:
        print("Zoom in near step 12345. The loss spike is 4.0 at 1234.5 seconds.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, default=20000)
    args = parser.parse_args()
    if args.steps < 1:
        parser.error("Expected a positive step count")
    main(args.steps)
