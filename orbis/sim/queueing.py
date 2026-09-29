"""
Fast analytical queueing cross-checks (plan Area 3A, layer 1).

These are closed-form formulas, not simulations -- they run in
microseconds and exist to sanity-check the discrete-event simulation and
the LLM-serving model. Per the plan: "if the analytical and DES answers
disagree beyond a threshold, flag the scenario rather than reporting
either number." That check is implemented in decision/search.py; this
module just supplies the ground truth to check against.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class QueueingResult:
    utilization: float
    mean_wait_s: float
    mean_queue_length: float
    is_stable: bool  # False if arrival rate exceeds service capacity


def _erlang_c(c: int, a: float) -> float:
    """Probability an arriving request must wait (Erlang C formula)."""
    if a >= c:
        return 1.0  # unstable; every request queues
    sum_terms = sum((a ** k) / math.factorial(k) for k in range(c))
    last_term = (a ** c) / (math.factorial(c) * (1 - a / c))
    return last_term / (sum_terms + last_term)


def mmc(arrival_rate: float, service_rate_per_server: float, n_servers: int) -> QueueingResult:
    """
    M/M/c: Poisson arrivals, exponential service time, c identical servers.
    Used as the cross-check for a replica pool with roughly-constant
    per-request service time (a reasonable first approximation for a
    fixed-batch inference deployment).
    """
    a = arrival_rate / service_rate_per_server  # offered load in Erlangs
    utilization = a / n_servers
    if utilization >= 1.0:
        return QueueingResult(utilization=utilization, mean_wait_s=float("inf"),
                              mean_queue_length=float("inf"), is_stable=False)

    p_wait = _erlang_c(n_servers, a)
    mean_wait = p_wait / (n_servers * service_rate_per_server - arrival_rate)
    mean_queue_length = arrival_rate * mean_wait
    return QueueingResult(utilization=utilization, mean_wait_s=mean_wait,
                          mean_queue_length=mean_queue_length, is_stable=True)


def mg1(arrival_rate: float, mean_service_time_s: float, service_time_variance: float) -> QueueingResult:
    """
    M/G/1: Poisson arrivals, general (measured) service-time distribution,
    single server. Used when service-time variance is measured (not
    assumed exponential) -- the Pollaczek-Khinchine formula.
    """
    service_rate = 1.0 / mean_service_time_s
    utilization = arrival_rate / service_rate
    if utilization >= 1.0:
        return QueueingResult(utilization=utilization, mean_wait_s=float("inf"),
                              mean_queue_length=float("inf"), is_stable=False)

    # Pollaczek-Khinchine mean wait formula
    mean_wait = (arrival_rate * (service_time_variance + mean_service_time_s ** 2)) / (2 * (1 - utilization))
    mean_queue_length = arrival_rate * mean_wait
    return QueueingResult(utilization=utilization, mean_wait_s=mean_wait,
                          mean_queue_length=mean_queue_length, is_stable=True)


if __name__ == "__main__":
    # Sanity check: 8 replicas, each handling 0.6 req/s, arrival 2 req/s
    r = mmc(arrival_rate=2.0, service_rate_per_server=0.6, n_servers=8)
    print(f"M/M/c: utilization={r.utilization:.2f}  mean_wait={r.mean_wait_s*1000:.1f}ms  "
          f"queue_len={r.mean_queue_length:.2f}  stable={r.is_stable}")
