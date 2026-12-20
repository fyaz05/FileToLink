"""Secondary-startup concurrency simulation.

Compares all-at-once startup with a bounded connect pipeline.
"""

import argparse
import heapq
import json
import math
import random
from collections import deque
from dataclasses import dataclass
from typing import Any

# PR-04 latencies (seconds).
CONNECT_BASE = 0.20
CONNECT_JITTER = 0.03
MEMBERSHIP_BASE = 0.12
MEMBERSHIP_JITTER = 0.02
HISTORY_BASE = 0.11
HISTORY_JITTER = 0.02


@dataclass
class Trial:
    connect: list[float]
    member: list[float]
    history: list[float]

    def verify(self, mode: str) -> list[float]:
        if mode == "serial":
            return [m + h for m, h in zip(self.member, self.history, strict=True)]
        return [max(m, h) for m, h in zip(self.member, self.history, strict=True)]


def make_trial(rng: random.Random, tokens: int) -> Trial:
    connect = [CONNECT_BASE + rng.uniform(-CONNECT_JITTER, CONNECT_JITTER)
               for _ in range(tokens)]
    member = [MEMBERSHIP_BASE + rng.uniform(-MEMBERSHIP_JITTER, MEMBERSHIP_JITTER)
              for _ in range(tokens)]
    history = [HISTORY_BASE + rng.uniform(-HISTORY_JITTER, HISTORY_JITTER)
               for _ in range(tokens)]
    return Trial(connect, member, history)


def simulate_unbounded(trial: Trial, verify_mode: str = "overlap") -> dict[str, Any]:
    """All starts overlap; verification and publication happen after all starts finish."""
    all_started = max(trial.connect)
    publish = all_started + max(trial.verify(verify_mode))
    return {
        "first_ready": publish,
        "all_ready": publish,
        "peak_connects": len(trial.connect),
        "peak_verifications": len(trial.connect),
    }


def simulate_bounded(trial: Trial, limit: int, verify_mode: str = "overlap") -> dict[str, Any]:
    """Connect is gated by `limit`; verify and publish start per client as soon as it connects."""
    count = len(trial.connect)
    capacity = count if limit <= 0 else min(limit, count)
    verify_times = trial.verify(verify_mode)
    waiting = deque(range(count))
    active: list[tuple[float, int]] = []  # (connect_end, client index)
    ready: list[float] = []
    verify_spans: list[tuple[float, float]] = []
    peak_connects = 0

    for _ in range(capacity):
        index = waiting.popleft()
        heapq.heappush(active, (trial.connect[index], index))
        peak_connects = max(peak_connects, len(active))

    while active:
        when = active[0][0]
        finishing = []
        while active and active[0][0] <= when:
            end, index = heapq.heappop(active)
            finishing.append((end, index))
        for end, index in finishing:
            verify_end = end + verify_times[index]
            verify_spans.append((end, verify_end))
            ready.append(verify_end)
            if waiting:
                next_index = waiting.popleft()
                heapq.heappush(active, (when + trial.connect[next_index], next_index))
                peak_connects = max(peak_connects, len(active))

    verify_events = []
    for start, end in verify_spans:
        verify_events.append((start, 1))
        verify_events.append((end, -1))
    verify_events.sort(key=lambda item: (item[0], item[1]))
    active_verifications = 0
    peak_verifications = 0
    for _time, delta in verify_events:
        active_verifications += delta
        peak_verifications = max(peak_verifications, active_verifications)
    return {
        "first_ready": min(ready),
        "all_ready": max(ready),
        "peak_connects": min(peak_connects, capacity),
        "peak_verifications": peak_verifications,
    }


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    rank = max(1, math.ceil(len(ordered) * pct / 100))
    return ordered[min(rank, len(ordered)) - 1]


def run_tokens(tokens: int, limits: list[int], trials: int, seed: int,
               verify_modes: tuple[str, ...] = ("serial", "overlap")) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples = [make_trial(rng, tokens) for _ in range(trials)]

    rows: list[dict[str, Any]] = []
    for mode in verify_modes:
        current = [simulate_unbounded(sample, mode) for sample in samples]
        rows.append({
            "label": "barrier",
            "limit": None,
            "verify": mode,
            "first_ready_p95": percentile([r["first_ready"] for r in current], 95),
            "all_ready_p95": percentile([r["all_ready"] for r in current], 95),
            "peak_connects": max(r["peak_connects"] for r in current),
            "peak_verifications": max(r["peak_verifications"] for r in current),
        })

        for limit in limits:
            if limit >= tokens:
                continue  # same as unbounded for this token count
            bounded = [simulate_bounded(sample, limit, mode) for sample in samples]
            label = "pipelined/unbounded" if limit <= 0 else f"limit={limit}"
            rows.append({
                "label": label,
                "limit": limit,
                "verify": mode,
                "first_ready_p95": percentile([r["first_ready"] for r in bounded], 95),
                "all_ready_p95": percentile([r["all_ready"] for r in bounded], 95),
                "peak_connects": max(r["peak_connects"] for r in bounded),
                "peak_verifications": max(r["peak_verifications"] for r in bounded),
            })
    return rows


def print_markdown(trials: int, seed: int,
                   limits: list[int], by_tokens: list[tuple[int, list[dict[str, Any]]]]) -> None:
    token_label = ",".join(str(token_count) for token_count, _rows in by_tokens)
    print(f"# secondary startup simulation — tokens={token_label}, trials={trials}, seed={seed}")
    print(f"latencies: connect {CONNECT_BASE}s ±{CONNECT_JITTER}s, "
          f"membership {MEMBERSHIP_BASE}s ±{MEMBERSHIP_JITTER}s, "
          f"history {HISTORY_BASE}s ±{HISTORY_JITTER}s "
          "(serial = member + history; overlap = max(member, history))")
    print(f"limits: {', '.join(str(limit) for limit in limits)}")
    for token_count, rows in by_tokens:
        print()
        print(f"## secondary tokens = {token_count}")
        print("| scenario | verify | first secondary ready p95 s | all clients ready p95 s | "
              "peak concurrent starts | peak concurrent verifications |")
        print("| :--- | :--- | ---: | ---: | ---: | ---: |")
        for row in rows:
            print(f"| {row['label']} | {row.get('verify', 'serial')} | "
                  f"{row['first_ready_p95']:.3f} | "
                  f"{row['all_ready_p95']:.3f} | {row['peak_connects']} | "
                  f"{row['peak_verifications']} |")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokens", default="7,16",
                        help="comma-separated secondary token counts")
    parser.add_argument("--limits", default="1,2,3,4,7,0",
                        help="comma-separated connect limits (0 means unbounded)")
    parser.add_argument("--verify", choices=("serial", "overlap", "both"), default="both",
                        help="verify model (default: both)")
    parser.add_argument("--trials", type=int, default=200)
    parser.add_argument("--seed", type=int, default=20261216)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        token_counts = [int(value) for value in args.tokens.split(",") if value.strip()]
    except ValueError:
        parser.error("--tokens must be comma-separated positive whole numbers")
    if not token_counts or any(value <= 0 for value in token_counts):
        parser.error("--tokens must be comma-separated positive whole numbers")
    if args.trials <= 0:
        parser.error("--trials must be a positive whole number")
    try:
        limits = [int(value) for value in args.limits.split(",") if value.strip()]
    except ValueError:
        parser.error("--limits must be comma-separated non-negative whole numbers")
    if not limits or any(value < 0 for value in limits):
        parser.error("--limits must be comma-separated non-negative whole numbers")
    args.token_counts = token_counts
    args.limits_list = limits
    args.verify_modes = ("serial", "overlap") if args.verify == "both" else (args.verify,)
    return args


def main() -> None:
    args = parse_args()
    limits = args.limits_list
    by_tokens = [(tokens, run_tokens(tokens, limits, args.trials, args.seed, args.verify_modes))
                 for tokens in args.token_counts]
    if args.json:
        print(json.dumps({"trials": args.trials, "seed": args.seed,
                          "by_tokens": {str(t): rows for t, rows in by_tokens}},
                         indent=2, sort_keys=True))
    else:
        print_markdown(args.trials, args.seed, limits, by_tokens)


if __name__ == "__main__":
    main()
