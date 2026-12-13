import pytest

from verify_capacity import (
    DEFAULT_RATES,
    build_step_schedule,
    evaluate_step,
    select_capacity,
    summarize_repeatability,
)


def _step(number, target, achieved, non_2xx_share, p95):
    return {
        "step": number,
        "target_rps": target,
        "achieved_completed_rps": achieved,
        "non_2xx_share": non_2xx_share,
        "latency_ms": {"p95": p95},
    }


def test_default_step_schedule_is_open_loop_and_ordered():
    schedule = build_step_schedule()

    assert [step["target_rps"] for step in schedule] == list(DEFAULT_RATES)
    assert all(step["offering_seconds"] == 15 for step in schedule)
    assert [step["requests"] for step in schedule] == [rate * 15 for rate in DEFAULT_RATES]


def test_custom_step_schedule_uses_the_requested_duration():
    schedule = build_step_schedule((10, 25, 50), 4)

    assert [(step["target_rps"], step["requests"]) for step in schedule] == [
        (10, 40),
        (25, 100),
        (50, 200),
    ]


@pytest.mark.parametrize(
    ("rates", "seconds"),
    [([], 15), ((20, 20), 15), ((40, 20), 15), ((20, 0), 15), ((20,), 16), ((20,), 0)],
)
def test_invalid_step_schedules_are_rejected(rates, seconds):
    with pytest.raises(ValueError):
        build_step_schedule(rates, seconds)


def test_ceiling_uses_inclusive_throughput_and_exclusive_error_and_latency_limits():
    passing = _step(1, 100, 95, 0.009, 499.999)
    failing_error = _step(2, 200, 190, 0.01, 499)
    failing_latency = _step(3, 300, 285, 0, 500)

    assert evaluate_step(passing) == {"passed": True, "failure_reasons": []}
    assert evaluate_step(failing_error)["failure_reasons"] == ["non-2xx share was not below 1%"]
    assert evaluate_step(failing_latency)["failure_reasons"] == ["p95 latency was not below 500 ms"]


def test_capacity_reports_highest_passing_and_first_failure():
    steps = [
        _step(1, 20, 20, 0, 100),
        _step(2, 40, 37, 0, 100),
        _step(3, 80, 78, 0, 200),
    ]

    result = select_capacity(steps)

    assert result["ceiling_rps"] == 80
    assert result["ceiling_step"] == 3
    assert result["first_failing_step"] == {
        "step": 2,
        "target_rps": 40,
        "failure_reasons": ["achieved completed RPS was below 95% of target"],
    }


def test_capacity_is_none_when_no_step_passes():
    result = select_capacity([_step(1, 20, 10, 0.02, 700)])

    assert result["ceiling_rps"] is None
    assert result["ceiling_step"] is None
    assert len(result["first_failing_step"]["failure_reasons"]) == 3


def test_repeatability_reports_variance_for_shared_rates_only():
    runs = [
        {"steps": [_step(1, 20, 19, 0, 100), _step(2, 40, 38, 0, 200)]},
        {"steps": [_step(1, 20, 21, 0, 500)]},
    ]

    result = summarize_repeatability(runs)

    assert result["runs_compared"] == 2
    assert result["by_target_rps"] == [
        {
            "target_rps": 20,
            "achieved_completed_rps": {
                "values": [19, 21],
                "mean": 20,
                "range": 2,
                "population_variance": 1,
            },
            "p95_latency_ms": {
                "values": [100, 500],
                "mean": 300,
                "range": 400,
                "population_variance": 40000,
            },
        }
    ]
