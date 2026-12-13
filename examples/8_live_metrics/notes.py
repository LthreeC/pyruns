"""Edit My notes while this task appends messages to Script records."""

import argparse
import time

import pyruns as pyr


def main(delay: float) -> None:
    print("Open this task's Notes tab and start typing a draft.", flush=True)
    pyr.record("开始验证 📝", split="validation")
    pyr.record({"model": "tiny", "samples": 100})  # Summary only
    for epoch, score in enumerate([0.79, 0.92, 0.88], start=1):
        time.sleep(delay)
        print(f"Epoch {epoch} accuracy {score:.2%}", flush=True)
        pyr.record("第", epoch, "轮，准确率", f"{score:.0%}", last_accuracy=score)
    pyr.record("验证结束。\n保留第 2 轮的结果。", best_epoch=2, best_accuracy=0.92)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=8.0, help="Seconds between messages")
    args = parser.parse_args()
    if not 0 <= args.delay <= 60:
        parser.error("Expected a delay in [0, 60]")
    main(args.delay)
