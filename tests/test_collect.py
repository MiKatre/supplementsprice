from supps import collect


def test_check_health_full_run_thresholds():
    healthy, _ = collect.check_health(
        {"ok": ["a", "b"], "failed": ["c"], "offers": 120},
    )
    assert healthy is True

    healthy, msg = collect.check_health(
        {"ok": ["a"], "failed": ["b", "c"], "offers": 120},
    )
    assert healthy is False
    assert "ok ratio" in msg

    healthy, msg = collect.check_health(
        {"ok": ["a", "b"], "failed": [], "offers": 50},
        min_sources=3,
    )
    assert healthy is False
    assert "ok sources" in msg

    healthy, msg = collect.check_health(
        {"ok": ["a", "b"], "failed": [], "offers": 50},
        min_offers=100,
    )
    assert healthy is False
    assert "offers 50 < min 100" in msg


def test_check_health_preserves_partial_runs_without_explicit_thresholds():
    healthy, _ = collect.check_health(
        {"ok": ["a"], "failed": ["b", "c", "d"], "offers": 10},
        partial=True,
    )
    assert healthy is True

    # Explicit thresholds still apply even on partial/group runs (e.g. scheduled group runs)
    healthy, msg = collect.check_health(
        {"ok": ["a"], "failed": ["b", "c", "d"], "offers": 10},
        partial=True,
        min_ratio=0.5,
    )
    assert healthy is False
    assert "ok ratio" in msg


def test_main_returns_nonzero_when_unhealthy_and_zero_on_partial(monkeypatch):
    monkeypatch.setattr(
        collect,
        "load_sources",
        lambda: [
            {"id": "s1", "group": "a"},
            {"id": "s2", "group": "a"},
            {"id": "s3", "group": "b"},
        ],
    )
    monkeypatch.setattr(
        collect,
        "run",
        lambda only, skip_browser, budget: {"ok": ["s1"], "failed": ["s2", "s3"], "offers": 20},
    )

    # Full run: 1/3 ok (< 0.5 default ratio) exits non-zero
    assert collect.main([]) == 1
    # Lower explicit ratio passes
    assert collect.main(["--min-ok-ratio", "0.3"]) == 0
    # Manual --only and --group runs preserve partial execution without failing full-catalog gates
    assert collect.main(["--only", "s1"]) == 0
    assert collect.main(["--group", "a"]) == 0
    # Scheduled group run with explicit ratio fails when overall health drops below threshold
    assert collect.main(["--group", "a", "--min-ok-ratio", "0.5"]) == 1
