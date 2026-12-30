"""V1-REL-01 (soak, automatic rollback, circuit breaker), V1-CFG-02 (thresholds from health.toml) and
V1-REL-04 (what reaches a person)."""
import json

import pytest

from qqrelease import canary, channels, cli, health, soak
from qqrelease.errors import ReleaseError

from test_canary import lkgr_to, passed, world  # noqa: F401  (fixture)

SOAK = {"soak_minutes": 120, "soak_probe_interval_minutes": 10, "soak_signals": ["canary-deploy", "canary-probe"],
        "on_soak_failure": "rollback", "breaker_failed_canaries": 2}
ESCALATION = {"label": "qq-escalation", "to_human": ["paused-pipeline", "failed-rollback"],
              "everything_else": "daily-report", "notify": []}


@pytest.fixture
def v1(world):  # noqa: F811
    cfg, store, mirror, repo, shas = world
    cfg["health"]["canary"].update(SOAK)
    cfg["postmortem"]["escalation"] = dict(ESCALATION)
    return cfg, store, mirror, repo, shas


def rounds(cfg, repo, n=13, bad=(), not_run=(), down=()):
    """`bad`: came up, a probe failed; `down`: never became ready (no probe could pass)."""
    return [{"round": i, "at": f"2026-10-05T08:{i:02d}:00Z", "ran": i not in not_run, "deploy_ok": i not in down,
             "probe_ok": i not in bad and i not in down,
             "detail": "probes failed: /health" if i in bad else ("not ready" if i in down else "ok")}
            for i in range(n)]


def soak_doc(repo, commit, rows):
    return {"schema": soak.SOAK_SCHEMA, "repo": repo, "commit": commit, "rounds": rows}


def ship(cfg, store, mirror, repo, sha, date, events=None):
    lkgr_to(store, mirror, repo, sha)
    run = canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), passed(repo, sha), date,
                        events=events)
    assert run.outcome == "shipped"
    return run


def test_an_old_infra_config_pin_keeps_the_v0_canary(world):  # noqa: F811
    cfg, store, mirror, repo, shas = world
    cfg["health"]["canary"] = {k: v for k, v in cfg["health"]["canary"].items() if k not in SOAK}
    assert health.soak_policy(cfg) is None
    assert health.escalation({**cfg, "postmortem": {}}) is None
    lkgr_to(store, mirror, repo, shas[1])
    bad = passed(repo, shas[1])
    bad["stages"][1]["ok"] = False
    assert canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), bad, "2026-10-05").outcome == "held"
    assert not soak.breaker_path(store, repo).exists()          # no breaker without its threshold


def test_part_of_the_soak_settings_is_refused(cfg):
    cfg["health"]["canary"]["soak_minutes"] = 120
    cfg["health"]["canary"].pop("breaker_failed_canaries", None)
    with pytest.raises(ReleaseError, match="only some soak settings"):
        health.soak_policy(cfg)


def test_thresholds_come_from_health_toml(v1):
    cfg, _, _, repo, _ = v1
    p = health.soak_policy(cfg)
    assert (p.minutes, p.interval_minutes, p.rounds, p.breaker) == (120, 10, 13, 2)
    rows = rounds(cfg, repo, bad={3})
    assert health.judge(cfg, "canary-probe", repo, rows)[0] == "fail"       # max_value = 0
    next(s for s in cfg["health"]["signal"] if s["name"] == "canary-probe")["max_value"] = 1
    assert health.judge(cfg, "canary-probe", repo, rows)[0] == "pass"


def test_a_missing_signal_is_never_healthy(v1):
    cfg, _, _, repo, _ = v1
    assert health.judge(cfg, "error-rate", repo, rounds(cfg, repo))[0] == "missing"      # PostHog, not set up
    assert health.judge(cfg, "no-such-signal", repo, rounds(cfg, repo))[0] == "missing"
    assert health.judge(cfg, "canary-probe", repo, rounds(cfg, repo, not_run={4}))[0] == "missing"
    assert health.judge(cfg, "canary-probe", repo, [])[0] == "missing"
    assert health.judge(cfg, "canary-probe", "not-a-repo", rounds(cfg, repo))[0] == "missing"


def test_a_clean_soak_declares_the_canary_good(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    assert got["outcome"] == "clean" and not got["rolled_back"]
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["outcome"] == "shipped" and rec["soak"]["outcome"] == "clean"
    assert rec["stages"][-1] == {"name": "soak", "ok": True, "ran": True, "seconds": 0, "detail": got["detail"]}
    assert store.pointer(repo, "channels/canary").commit == shas[1]
    again = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None)   # a re-run: same answer
    assert again == got


def test_a_planted_post_deploy_failure_is_rolled_back_and_the_second_pauses_the_canary(v1):
    """V1-REL-01 done-when."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo)))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    events = []
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={5})), events=events)
    assert got["outcome"] == "failed" and got["rolled_back"] and got["operation"]
    ptr = store.pointer(repo, "channels/canary")
    assert ptr.commit == shas[0] and ptr.rolled_back[-1]["commit"] == shas[1]
    assert json.loads((store.root / "channels.json").read_text())["repos"][repo]["canary"]["commit"] == shas[0]
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["outcome"] == "rolled-back" and rec["previous"] == shas[0] and rec["commit"] == shas[1]
    assert rec["stages"][-1]["name"] == "soak" and rec["stages"][-1]["ok"] is False and rec["stages"][-1]["ran"]
    assert json.loads(canary.held_path(store, repo, shas[1]).read_text())["stage"] == "soak"
    assert soak.breaker(store, repo)["failed_in_row"] == 1 and not events      # one failure: no page yet
    assert canary.select(cfg, store, repo).action == "noop"                     # lkgr still names shas[1]

    ship(cfg, store, mirror, repo, shas[2], "2026-10-06")
    soak.finish_soak(cfg, store, mirror, repo, shas[2], "2026-10-06",
                     soak_doc(repo, shas[2], rounds(cfg, repo, bad={0})), events=events)
    b = soak.breaker(store, repo)
    assert (b["state"], b["failed_in_row"], b["opens"]) == ("open", 2, 1)
    assert [e["kind"] for e in events] == ["paused-pipeline"]
    assert store.pointer(repo, "channels/canary").commit == shas[0]

    # Paused: the next canary is a no-op whatever lkgr names, until a person resumes it.
    assert "paused by the circuit breaker" in canary.select(cfg, store, repo).reason
    with pytest.raises(ReleaseError, match="opened 1 time"):
        soak.resume(store, repo, "fixed", opens=0)
    assert soak.resume(store, repo, "probe fixed in recipes", opens=1)[0] == "resumed"
    assert soak.resume(store, repo, "probe fixed in recipes", opens=1)[0] == "already resumed"
    assert soak.paused(store, repo) == "" and soak.breaker(store, repo)["failed_in_row"] == 0
    assert "paused" not in canary.select(cfg, store, repo).reason


def test_two_held_canaries_in_a_row_pause_too_and_a_clean_soak_resets_the_count(v1):
    cfg, store, mirror, repo, shas = v1
    events = []
    lkgr_to(store, mirror, repo, shas[0])
    bad = passed(repo, shas[0])
    bad["stages"][1]["ok"] = False
    canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), bad, "2026-10-04", events=events)
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[0], ""), bad, "2026-10-04",
                  events=events)                                             # a re-run of that finish
    assert soak.breaker(store, repo)["failed_in_row"] == 1                     # counted once
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    assert soak.breaker(store, repo)["failed_in_row"] == 0
    lkgr_to(store, mirror, repo, shas[2])
    b2 = passed(repo, shas[2])
    b2["stages"][0]["ok"] = False
    canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), b2, "2026-10-06", events=events)
    assert soak.breaker(store, repo)["state"] == "closed" and not events


def test_a_soak_with_missing_data_rolls_nothing_back_and_is_not_good(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, n=4)))
    assert got["outcome"] == "missing" and "4 of 13" in got["detail"]
    assert store.pointer(repo, "channels/canary").commit == shas[1]
    assert soak.breaker(store, repo)["failed_in_row"] == 0
    # A re-run with no new data keeps the verdict; one with data replaces it (see the round 3 tests).
    assert soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None)["outcome"] == "missing"


def test_a_document_for_another_commit_is_no_data(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[0], rounds(cfg, repo, bad={1})))
    assert got["outcome"] == "missing" and store.pointer(repo, "channels/canary").commit == shas[1]


def test_a_failed_rollback_reaches_a_person(v1, monkeypatch):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")

    def boom(*a, **k):
        raise ReleaseError("the ref moved")
    monkeypatch.setattr(channels, "plan_rollback", boom)
    events = []
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})), events=events)
    assert got["outcome"] == "failed" and not got["rolled_back"] and "the ref moved" in got["rollback_error"]
    assert [e["kind"] for e in events] == ["failed-rollback"]


def test_only_the_escalation_kinds_reach_a_person(v1, tmp_path):
    cfg = v1[0]
    out = tmp_path / "e.json"
    cli._write_events(cfg, str(out), [{"kind": "paused-pipeline", "repo": "r"}, {"kind": "held", "repo": "r"}])
    got = json.loads(out.read_text())
    assert [e["kind"] for e in got] == ["paused-pipeline"] and got[0]["label"] == "qq-escalation"
    cfg["postmortem"].pop("escalation")
    cli._write_events(cfg, str(out), [{"kind": "paused-pipeline", "repo": "r"}])
    assert json.loads(out.read_text()) == []


def test_the_worker_probes_every_interval_for_the_window(v1, tmp_path):
    cfg, _, _, repo, shas = v1
    policy = health.soak_policy(cfg)
    paths = [p["path"] for p in canary.required_probes(cfg, repo)]
    t = [0.0]
    slept = []

    def deploy(d):
        i = len(slept)
        ok = i != 6
        return (0 if ok else 1), [{"deployment": {"target": "app", "ready": True,
                                                  "probes": [{"path": p, "ok": ok} for p in paths]}}]

    def sleep(s):
        slept.append(s)
        t[0] += s
    doc = soak.run_soak(cfg, policy, repo, shas[1], tmp_path, tmp_path / "out", [], sleep=sleep,
                        clock=lambda: t[0], deploy=deploy)
    assert len(doc["rounds"]) == 13 and t[0] == 120 * 60
    assert [r["probe_ok"] for r in doc["rounds"]].count(False) == 1
    assert soak.judge_soak(cfg, policy, repo, shas[1], doc)[0] == "failed"

    def broken(d):
        raise canary.CouldNotRun("adapter crashed")
    doc = soak.run_soak(cfg, policy, repo, shas[1], tmp_path, tmp_path / "out", [], sleep=lambda s: None,
                        clock=lambda: 0.0, deploy=broken)
    assert not any(r["ran"] for r in doc["rounds"])
    assert soak.judge_soak(cfg, policy, repo, shas[1], doc)[0] == "missing"


def test_a_hold_names_its_failing_tests(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "tests.test.pytest.log").write_text("..F\nFAILED tests/test_x.py::test_y - AssertionError\n")
    assert "tests/test_x.py::test_y" in canary._failed_tests(tmp_path)
    assert canary._failed_tests(tmp_path / "none") == ""


def test_the_soak_job_outlasts_the_soak(cfg):
    import yaml
    from pathlib import Path
    wf = yaml.safe_load((Path(__file__).parents[1] / ".github/workflows/canary.yml").read_text())["jobs"]
    minutes = (health.soak_policy(cfg) or health.SoakPolicy(**{"minutes": SOAK["soak_minutes"], "interval_minutes": 10,
                                                             "signals": ("canary-probe",), "on_failure": "rollback",
                                                             "breaker": 2})).minutes
    assert wf["soak"]["timeout-minutes"] >= minutes + 30
    assert "QQ_RELEASE_PRIVATE_KEY" not in yaml.safe_dump(wf["soak"])        # it runs product code


def test_the_report_says_what_the_soak_did_and_what_is_paused(v1):
    from qqrelease import report
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    text = report.build(cfg, store, "2026-10-05", [])
    assert "**rolled-back**" in text and "Soak: **rolled back**" in text
    assert "## Paused by the circuit breaker\n\nNone." in text


def test_a_rollback_records_how_long_it_took(world, capsys):  # noqa: F811
    """Item 38: the scorecard's rollback time, from the request to channels.json naming the previous value."""
    cfg, store, mirror, repo, shas = world
    for sha, date in ((shas[0], "2026-10-04"), (shas[1], "2026-10-05")):
        ship(cfg, store, mirror, repo, sha, date)
    op = channels.apply(store, mirror, channels.plan_rollback(cfg, store, repo, "canary", "drill",
                                                              from_commit=shas[1]))[0]
    p = channels.rollback_time(store, op, "2026-10-05T10:00:00Z", "drill", finished_at="2026-10-05T10:01:30Z")
    doc = json.loads(p.read_text())
    assert (doc["schema"], doc["seconds"], doc["trigger"], doc["to_commit"]) == \
        ("qq-rollback-time/1", 90.0, "drill", shas[0])
    with pytest.raises(ReleaseError, match="after the rollback finished"):
        channels.rollback_time(store, op, "2026-10-05T11:00:00Z", "drill", finished_at="2026-10-05T10:01:30Z")


def test_an_automatic_rollback_records_its_time_too(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    doc = json.loads((store.root / "rollbacks" / f"{got['operation']}.json").read_text())
    assert doc["trigger"] == "soak" and doc["seconds"] >= 0


# --- audit 2026-12-28 ------------------------------------------------------------------------------

def test_a_canary_that_never_comes_up_fails_its_soak_and_is_rolled_back(v1, tmp_path):
    """M1: a dead canary is never clean, whichever of the two CI signals health.toml lists."""
    cfg, store, mirror, repo, shas = v1
    dead = rounds(cfg, repo, down=set(range(13)))
    for signals in (["canary-probe"], ["canary-deploy"], ["canary-deploy", "canary-probe"]):
        cfg["health"]["canary"]["soak_signals"] = signals
        assert soak.judge_soak(cfg, health.soak_policy(cfg), repo, shas[1], soak_doc(repo, shas[1], dead))[0] == "failed"
    # A worker whose deployment starts and exits before it is ready.
    policy = health.soak_policy(cfg)
    doc = soak.run_soak(cfg, policy, repo, shas[1], tmp_path, tmp_path / "out", [], sleep=lambda s: None,
                        clock=lambda: 0.0,
                        deploy=lambda d: (1, [{"deployment": {"target": "app", "ready": False, "probes": []}}]))
    assert soak.judge_soak(cfg, policy, repo, shas[1], doc)[0] == "failed"
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], dead))
    assert got["outcome"] == "failed" and got["rolled_back"]
    assert store.pointer(repo, "channels/canary").commit == shas[0]


def test_proven_failures_win_over_a_round_that_did_not_run(v1):
    cfg, _, _, repo, shas = v1
    rows = rounds(cfg, repo, bad=set(range(12)), not_run={12})
    assert health.judge(cfg, "canary-probe", repo, rows)[0] == "fail"
    policy = health.soak_policy(cfg)
    assert soak.judge_soak(cfg, policy, repo, shas[1], soak_doc(repo, shas[1], rows))[0] == "failed"
    # Fewer rounds than the window, but one already failed: failed, not missing.
    assert soak.judge_soak(cfg, policy, repo, shas[1], soak_doc(repo, shas[1], rounds(cfg, repo, n=3, bad={1})))[0] == "failed"
    # No failure among those that ran: still missing.
    assert health.judge(cfg, "canary-probe", repo, rounds(cfg, repo, not_run={12}))[0] == "missing"


def test_a_second_canary_shipped_the_same_day_is_soaked_and_rolled_back(v1):
    """M2: the later ship is filed under `later`; its soak is judged and a failure goes on top."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-05", soak_doc(repo, shas[0], rounds(cfg, repo)))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["commit"] == shas[0] and rec["later"][-1]["commit"] == shas[1]
    events = []
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={4})), events=events)
    assert got["outcome"] == "failed" and got["rolled_back"]
    assert store.pointer(repo, "channels/canary").commit == shas[0]
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert (rec["commit"], rec["outcome"]) == (shas[1], "rolled-back")
    assert rec["earlier"][-1]["commit"] == shas[0] and rec["earlier"][-1]["soak"]["outcome"] == "clean"
    assert soak.breaker(store, repo)["failed_in_row"] == 1
    again = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None)      # a re-run
    assert again == got and store.pointer(repo, "channels/canary").commit == shas[0]


def test_a_second_clean_ship_the_same_day_is_declared_good(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-05", soak_doc(repo, shas[0], rounds(cfg, repo)))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    assert got["outcome"] == "clean"
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["later"][-1]["soak"]["outcome"] == "clean"


def test_a_rollback_during_the_soak_is_never_declared_good(v1):
    """Should 5: a drill (or a person) moved the channel off the commit while it soaked."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    channels.apply(store, mirror, channels.plan_rollback(cfg, store, repo, "canary", "drill", from_commit=shas[1]))
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    assert got["outcome"] == "missing" and "not declared good" in got["detail"]


def test_a_rollback_that_landed_before_the_record_is_not_done_twice(v1):
    """Should 3: the channel already moved back from this commit (an earlier try died after the move)."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    op = channels.apply(store, mirror, channels.plan_rollback(cfg, store, repo, "canary", "soak failed",
                                                              from_commit=shas[1]))[0]
    events = []
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})), events=events)
    assert got["outcome"] == "failed" and got["rolled_back"] and got["operation"] == op.key
    assert not events and store.pointer(repo, "channels/canary").commit == shas[0]
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["outcome"] == "rolled-back"


def test_the_postmortem_says_a_failed_rollback_left_the_commit_live(v1, monkeypatch, tmp_path):
    """Should 4."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")

    def boom(*a, **k):
        raise ReleaseError("the ref moved")
    monkeypatch.setattr(channels, "plan_rollback", boom)
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})))
    run = canary.CanaryRun.from_dict(canary.runs_on(store, repo, "2026-10-05")[0])
    text = canary.postmortem_draft(tmp_path, run)
    assert "may still serve this commit" in text
    assert "Nothing was deployed" not in text and "a held canary is never deployed" not in text


def _finish_cli(cfg, store, mirror, repo, sha, tmp_path, monkeypatch):
    from dataclasses import asdict
    from qqrelease import config
    monkeypatch.setattr(config, "load", lambda p: cfg)
    monkeypatch.setattr(cli, "_mirror", lambda args, c: mirror)
    lkgr_to(store, mirror, repo, sha)
    (tmp_path / "plan.json").write_text(json.dumps([asdict(canary.select(cfg, store, repo))]))
    (tmp_path / "stages" / repo).mkdir(parents=True)
    (tmp_path / "stages" / repo / "stages.json").write_text(json.dumps(passed(repo, sha)))
    cli.main(["canary", "finish", "--config", str(tmp_path), "--state", str(store.root), "--plan",
              str(tmp_path / "plan.json"), "--stages-dir", str(tmp_path / "stages"), "--shipped-out",
              str(tmp_path / "shipped.json"), "--date", "2026-10-05"])
    return json.loads((tmp_path / "shipped.json").read_text())


def test_an_old_pin_soaks_nothing(world, tmp_path, monkeypatch):  # noqa: F811
    """Should 6: the gate that keeps the soak dormant at an infra-config pin without its settings."""
    cfg, store, mirror, repo, shas = world
    cfg["health"]["canary"] = {k: v for k, v in cfg["health"]["canary"].items() if k not in SOAK}
    assert _finish_cli(cfg, store, mirror, repo, shas[1], tmp_path, monkeypatch) == []


def test_a_pin_with_the_soak_hands_the_ship_to_it(v1, tmp_path, monkeypatch):
    cfg, store, mirror, repo, shas = v1
    got = _finish_cli(cfg, store, mirror, repo, shas[1], tmp_path, monkeypatch)
    assert [(s["repo"], s["commit"]) for s in got] == [(repo, shas[1])]


def test_a_soak_nobody_judged_reaches_a_person(v1, tmp_path, monkeypatch):
    """Should 2: soak-finish died before judging; the escalate job files a failed-rollback event."""
    from qqrelease import config
    cfg, store, mirror, repo, shas = v1
    monkeypatch.setattr(config, "load", lambda p: cfg)
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo)))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    shipped = tmp_path / "shipped.json"
    out = tmp_path / "e.json"
    for date, sha, want in (("2026-10-05", shas[1], 1), ("2026-10-04", shas[0], 0)):
        shipped.write_text(json.dumps([{"repo": repo, "commit": sha}]))
        cli.main(["canary", "soak-unjudged", "--config", str(tmp_path), "--state", str(store.root), "--shipped",
                  str(shipped), "--result", "cancelled", "--date", date, "--escalate-out", str(out)])
        got = json.loads(out.read_text())
        assert len(got) == want
        if want:
            assert got[0]["kind"] == "failed-rollback" and "cancelled" in got[0]["body"]


def test_escalation_text_is_made_inert(v1, tmp_path):
    cfg = v1[0]
    out = tmp_path / "e.json"
    cli._write_events(cfg, str(out), [{"kind": "paused-pipeline", "repo": "r", "body": "<script>x</script> @someone"}])
    body = json.loads(out.read_text())[0]["body"]
    assert "<script>" not in body


# --- audit 2026-12-28, round 2 ---------------------------------------------------------------------

def _soak_with(cfg, repo, sha, tmp_path, per_round):
    policy = health.soak_policy(cfg)
    n = [0]

    def deploy(d):
        i = n[0]
        n[0] += 1
        return per_round(i)
    return soak.run_soak(cfg, policy, repo, sha, tmp_path, tmp_path / "out", [], sleep=lambda s: None,
                         clock=lambda: 0.0, deploy=deploy)


def _healthy(cfg, repo):
    paths = [p["path"] for p in canary.required_probes(cfg, repo)]
    return (0, [{"capability": "deploy", "deployment": {"target": "app", "ready": True,
                                                        "probes": [{"path": p, "ok": True} for p in paths]}}])


def test_a_registry_outage_before_deploy_is_a_round_that_did_not_run(v1, tmp_path):
    """A1: a fetch that fails (no deployment attempted) never rolls a healthy canary back."""
    cfg, store, mirror, repo, shas = v1
    fetch_down = (1, [{"capability": "fetch", "name": "pip", "exit_code": 1}])
    doc = _soak_with(cfg, repo, shas[1], tmp_path, lambda i: fetch_down if i == 0 else _healthy(cfg, repo))
    assert doc["rounds"][0]["ran"] is False and "fetch:pip" in doc["rounds"][0]["detail"]
    assert all(r["ran"] and r["deploy_ok"] and r["probe_ok"] for r in doc["rounds"][1:])
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", doc)
    assert got["outcome"] == "missing" and not got["rolled_back"]
    assert store.pointer(repo, "channels/canary").commit == shas[1]
    assert soak.breaker(store, repo)["failed_in_row"] == 0
    # Nothing recorded at all: not run either.
    doc = _soak_with(cfg, repo, shas[1], tmp_path, lambda i: (0, []))
    assert not any(r["ran"] for r in doc["rounds"])


def test_the_adapters_exit_code_counts(v1, tmp_path):
    cfg, _, _, repo, shas = v1
    healthy = _healthy(cfg, repo)
    doc = _soak_with(cfg, repo, shas[1], tmp_path, lambda i: (1, healthy[1]) if i == 3 else healthy)
    assert doc["rounds"][3]["probe_ok"] is False
    assert soak.judge_soak(cfg, health.soak_policy(cfg), repo, shas[1], doc)[0] == "failed"


def test_the_worker_leaves_its_rounds_after_each_one(v1, tmp_path):
    """Should 1: a worker killed mid-soak still leaves the failures it proved."""
    cfg, _, _, repo, shas = v1
    bad = (1, [{"capability": "deploy", "deployment": {"target": "app", "ready": False, "probes": []}}])

    def per_round(i):
        if i == 4:
            raise SystemExit("runner lost")
        return bad
    with pytest.raises(SystemExit):
        _soak_with(cfg, repo, shas[1], tmp_path, per_round)
    doc = json.loads((tmp_path / "out" / "soak.json").read_text())
    assert len(doc["rounds"]) == 4
    assert soak.judge_soak(cfg, health.soak_policy(cfg), repo, shas[1], doc)[0] == "failed"


def test_a_re_run_raises_the_pause_again(v1):
    """Should 2: the job that saved the verdict may have died before it handed on its events."""
    cfg, store, mirror, repo, shas = v1
    for i, date in enumerate(("2026-10-04", "2026-10-05", "2026-10-06")):
        ship(cfg, store, mirror, repo, shas[i], date)
        if i:
            soak.finish_soak(cfg, store, mirror, repo, shas[i], date,
                             soak_doc(repo, shas[i], rounds(cfg, repo, bad={1})))
        else:
            soak.finish_soak(cfg, store, mirror, repo, shas[i], date, soak_doc(repo, shas[i], rounds(cfg, repo)))
    assert soak.breaker(store, repo)["state"] == "open"
    events = []
    soak.finish_soak(cfg, store, mirror, repo, shas[2], "2026-10-06", None, events=events)
    assert [e["kind"] for e in events] == ["paused-pipeline"]
    events = []
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None, events=events)
    assert events == []                                  # that day did not open it


def test_a_failed_rollback_is_retried_on_a_re_run_and_names_the_manual_way(v1):
    """Should 3, and the settle before it (a write that landed but reported failure)."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")

    class Timeout:
        def actor(self):
            return mirror.actor()

        def read_ref(self, *a):
            return mirror.read_ref(*a)

        def write_ref(self, *a):
            mirror.write_ref(*a)
            raise ReleaseError("timed out")
    events = []
    got = soak.finish_soak(cfg, store, Timeout(), repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})), events=events)
    assert got["rollback_error"] and not got["rolled_back"]
    assert [e["kind"] for e in events] == ["failed-rollback"]
    assert "channel-rollback workflow" in events[0]["body"] and shas[1] in events[0]["body"]
    events = []
    again = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None, events=events)
    assert again["rolled_back"] and "rollback_error" not in again and not events
    assert store.pointer(repo, "channels/canary").commit == shas[0]
    assert len(store.pointer(repo, "channels/canary").rolled_back) == 1          # rolled back once
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["outcome"] == "rolled-back"


def test_a_rollback_that_keeps_failing_keeps_paging(v1, monkeypatch):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")

    def boom(*a, **k):
        raise ReleaseError("HTTP 502")
    monkeypatch.setattr(channels, "plan_rollback", boom)
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})))
    events = []
    again = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None, events=events)
    assert again["rollback_error"] and [e["kind"] for e in events] == ["failed-rollback"]


def test_on_soak_failure_hold_rolls_nothing_back(v1):
    cfg, store, mirror, repo, shas = v1
    cfg["health"]["canary"]["on_soak_failure"] = "hold"
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})))
    assert got["outcome"] == "failed" and not got["rolled_back"]
    assert store.pointer(repo, "channels/canary").commit == shas[1]
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["outcome"] == "held" and "on_soak_failure = hold" in rec["reason"]


def test_a_rollback_from_another_commit_is_not_this_soaks(v1):
    cfg, store, mirror, repo, shas = v1
    for sha, date in ((shas[0], "2026-10-04"), (shas[1], "2026-10-05"), (shas[2], "2026-10-06")):
        ship(cfg, store, mirror, repo, sha, date)
    channels.apply(store, mirror, channels.plan_rollback(cfg, store, repo, "canary", "bad", from_commit=shas[2]))
    got = soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04",
                           soak_doc(repo, shas[0], rounds(cfg, repo, bad={2})))
    assert got["outcome"] == "failed" and not got["rolled_back"] and not got["operation"]


def test_the_breaker_threshold_comes_from_health_toml(v1):
    cfg, store, mirror, repo, shas = v1
    cfg["health"]["canary"]["breaker_failed_canaries"] = 3
    for i, date in enumerate(("2026-10-04", "2026-10-05")):
        ship(cfg, store, mirror, repo, shas[i], date)
        soak.finish_soak(cfg, store, mirror, repo, shas[i], date, soak_doc(repo, shas[i], rounds(cfg, repo, bad={1})))
    assert soak.breaker(store, repo)["state"] == "closed" and soak.breaker(store, repo)["failed_in_row"] == 2


def test_an_unreadable_breaker_pauses(v1):
    cfg, store, mirror, repo, shas = v1
    p = soak.breaker_path(store, repo)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not json")
    assert "unreadable" in soak.paused(store, repo)
    lkgr_to(store, mirror, repo, shas[1])
    assert canary.select(cfg, store, repo).action == "noop"


def test_soak_finish_goes_red_when_the_rollback_failed(v1, tmp_path, monkeypatch):
    from qqrelease import config
    cfg, store, mirror, repo, shas = v1
    monkeypatch.setattr(config, "load", lambda p: cfg)
    monkeypatch.setattr(cli, "_mirror", lambda args, c: mirror)
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")

    def boom(*a, **k):
        raise ReleaseError("HTTP 502")
    monkeypatch.setattr(channels, "plan_rollback", boom)
    (tmp_path / "soak" / repo).mkdir(parents=True)
    (tmp_path / "soak" / repo / "soak.json").write_text(json.dumps(soak_doc(repo, shas[1], rounds(cfg, repo, bad={2}))))
    (tmp_path / "shipped.json").write_text(json.dumps([{"repo": repo, "commit": shas[1]}]))
    rc = cli.main(["canary", "soak-finish", "--config", str(tmp_path), "--state", str(store.root), "--shipped",
                   str(tmp_path / "shipped.json"), "--soak-dir", str(tmp_path / "soak"), "--date", "2026-10-05"])
    assert rc == 2


def test_a_rolled_back_day_stays_the_days_verdict(v1):
    """`rolled-back` is terminal: a later no-op run the same day goes under `later`."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})))
    canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), None, "2026-10-05")
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["outcome"] == "rolled-back" and rec["later"]


def test_a_ship_moved_under_earlier_by_a_hold_is_still_soaked(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    lkgr_to(store, mirror, repo, shas[2])
    bad = passed(repo, shas[2])
    bad["stages"][1]["ok"] = False
    assert canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), bad, "2026-10-05").outcome == "held"
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["commit"] == shas[2] and rec["earlier"][-1]["commit"] == shas[1]
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={2})))
    assert got["rolled_back"] and store.pointer(repo, "channels/canary").commit == shas[0]


# --- audit 2026-12-28, round 3 (before the pin moves) ----------------------------------------------

def test_a_soak_nobody_could_judge_reaches_a_person(v1):
    """SHOULD 1: a missing soak leaves a live canary nobody tested: one untested-canary event."""
    cfg, store, mirror, repo, shas = v1
    cfg["postmortem"]["escalation"]["to_human"].append("untested-canary")
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    events = []
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, not_run=set(range(13)))), events=events)
    assert got["outcome"] == "missing" and [e["kind"] for e in events] == ["untested-canary"]
    assert "channel-rollback" in events[0]["body"]
    # Rolled back by a drill during the soak: missing, but it serves nothing untested, so no page.
    ship(cfg, store, mirror, repo, shas[2], "2026-10-06")
    channels.apply(store, mirror, channels.plan_rollback(cfg, store, repo, "canary", "drill", from_commit=shas[2]))
    events = []
    soak.finish_soak(cfg, store, mirror, repo, shas[2], "2026-10-06", soak_doc(repo, shas[2], rounds(cfg, repo)),
                     events=events)
    assert events == []


def test_the_report_keeps_listing_a_live_canary_no_soak_judged(v1):
    from qqrelease import report
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04",
                     soak_doc(repo, shas[0], rounds(cfg, repo, not_run=set(range(13)))))
    text = report.build(cfg, store, "2026-10-05", [])          # the next day: nothing new ran
    assert "### Serving a canary no soak judged clean" in text and shas[0][:12] in text
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo)))
    assert "Serving a canary no soak judged clean" not in report.build(cfg, store, "2026-10-05", [])


def test_the_report_shows_each_ships_own_soak(v1):
    from qqrelease import report
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-05", soak_doc(repo, shas[0], rounds(cfg, repo)))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                     soak_doc(repo, shas[1], rounds(cfg, repo, not_run=set(range(13)))))
    row = next(l for l in report.build(cfg, store, "2026-10-05", []).splitlines() if l.startswith(f"| {repo} | **"))
    assert "Soak: **clean**" in row and f"shipped `{shas[1][:12]}`. Soak: **missing**" in row


def test_a_missing_verdict_gives_way_to_a_soak_with_data(v1):
    """SHOULD 2: new results after a missing soak are judged, and a bad canary rolls back."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, n=2)))
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad=set(range(13)))))
    assert got["outcome"] == "failed" and got["rolled_back"]
    assert store.pointer(repo, "channels/canary").commit == shas[0]


def test_a_second_ship_of_the_same_commit_is_judged_on_its_own(v1):
    """SHOULD 2: finish re-run ships the commit again; the new soak is judged, not the old verdict."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[1], shas[0]), passed(repo, shas[1]),
                  "2026-10-05")                                 # re-run of finish: ships it again
    rec = json.loads(canary.run_path(store, repo, "2026-10-05").read_text())
    assert rec["later"][-1]["outcome"] == "shipped" and "soak" not in rec["later"][-1]
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad=set(range(13)))))
    assert got["outcome"] == "failed" and got["rolled_back"]
    assert store.pointer(repo, "channels/canary").commit == shas[0]


def test_soak_unjudged_raises_what_a_saved_verdict_raised(v1, tmp_path, monkeypatch):
    """SHOULD 3: soak-finish died after saving: the pause and the failed rollback still reach a person."""
    from qqrelease import config
    cfg, store, mirror, repo, shas = v1
    monkeypatch.setattr(config, "load", lambda p: cfg)
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo, bad={1})))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")

    def boom(*a, **k):
        raise ReleaseError("HTTP 502")
    monkeypatch.setattr(channels, "plan_rollback", boom)
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    shipped, out = tmp_path / "shipped.json", tmp_path / "e.json"
    shipped.write_text(json.dumps([{"repo": repo, "commit": shas[1]}]))
    cli.main(["canary", "soak-unjudged", "--config", str(tmp_path), "--state", str(store.root), "--shipped",
              str(shipped), "--result", "failure", "--date", "2026-10-05", "--escalate-out", str(out)])
    assert sorted(e["kind"] for e in json.loads(out.read_text())) == ["failed-rollback", "paused-pipeline"]


def test_a_retried_rollback_counts_the_canary_once(v1, monkeypatch):
    """A retried rollback of B does not count B again after another canary (C) failed since."""
    cfg, store, mirror, repo, shas = v1
    cfg["health"]["canary"]["breaker_failed_canaries"] = 3
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo)))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    real = channels.plan_rollback

    def boom(*a, **k):
        raise ReleaseError("HTTP 502")
    monkeypatch.setattr(channels, "plan_rollback", boom)
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    monkeypatch.setattr(channels, "plan_rollback", real)
    ship(cfg, store, mirror, repo, shas[2], "2026-10-06")
    soak.finish_soak(cfg, store, mirror, repo, shas[2], "2026-10-06", soak_doc(repo, shas[2], rounds(cfg, repo, bad={1})))
    assert soak.breaker(store, repo)["failed_in_row"] == 2
    assert store.pointer(repo, "channels/canary").commit == shas[0]     # skipped held B
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None)   # a re-run of B's day
    assert soak.breaker(store, repo)["failed_in_row"] == 2


def test_a_hold_policy_never_retries_a_rollback(v1):
    cfg, store, mirror, repo, shas = v1
    cfg["health"]["canary"]["on_soak_failure"] = "hold"
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    events = []
    again = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None, events=events)
    assert not again["rolled_back"] and store.pointer(repo, "channels/canary").commit == shas[1]
    assert all(e["kind"] != "failed-rollback" for e in events)


def test_the_worker_never_leaves_a_half_written_file(v1, tmp_path, monkeypatch):
    from pathlib import Path
    cfg, _, _, repo, shas = v1
    writes = []
    real = Path.replace

    def spy(self, target):
        writes.append((self.name, Path(target).name))
        return real(self, target)
    monkeypatch.setattr(Path, "replace", spy)
    _soak_with(cfg, repo, shas[1], tmp_path, lambda i: _healthy(cfg, repo))
    assert writes and all(w == ("soak.json.tmp", "soak.json") for w in writes)


# --- audit 2026-12-29 (release #108) ---------------------------------------------------------------

def test_a_rollback_never_lands_on_the_same_commit_or_a_held_one():
    from qqrelease.operations import Pointer
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    d = lambda x: "sha256:" + x * 64   # noqa: E731
    ptr = Pointer(repo="r", ref="channels/canary", commit=c, digest=d("2"),
                  history=[{"commit": c, "digest": d("1")}, {"commit": b, "digest": d("3")},
                           {"commit": a, "digest": d("4")}])
    assert channels.rollback_target(ptr)["commit"] == b            # not c again with another digest
    assert channels.rollback_target(ptr, held=lambda x: x == b)["commit"] == a
    ptr.rolled_back = [{"commit": a, "digest": d("9")}]
    assert channels.rollback_target(ptr, held=lambda x: x == b) is None


def test_a_rebuilt_commit_rolls_back_past_its_other_artifact(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    # The same commit built again with another digest and shipped (a promote whose record was lost).
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[1], shas[0]),
                  passed(repo, shas[1], digest="sha256:" + "b" * 64), "2026-10-06")
    assert store.pointer(repo, "channels/canary").digest == "sha256:" + "b" * 64
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-06",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    assert got["rolled_back"] and store.pointer(repo, "channels/canary").commit == shas[0]


def test_a_rollback_skips_a_canary_whose_own_soak_failed(v1, monkeypatch):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    real = channels.plan_rollback

    def boom(*a, **k):
        raise ReleaseError("HTTP 502")
    monkeypatch.setattr(channels, "plan_rollback", boom)
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    monkeypatch.setattr(channels, "plan_rollback", real)
    ship(cfg, store, mirror, repo, shas[2], "2026-10-06")
    soak.finish_soak(cfg, store, mirror, repo, shas[2], "2026-10-06", soak_doc(repo, shas[2], rounds(cfg, repo, bad={1})))
    assert store.pointer(repo, "channels/canary").commit == shas[0]


def test_an_older_unjudged_ship_never_hides_a_newer_verdict(v1, tmp_path, monkeypatch):
    from qqrelease import config
    cfg, store, mirror, repo, shas = v1
    monkeypatch.setattr(config, "load", lambda p: cfg)
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")             # never judged
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[1], shas[0]),
                  passed(repo, shas[1], digest="sha256:" + "b" * 64), "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    assert soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", None)["outcome"] == "clean"
    shipped, out = tmp_path / "shipped.json", tmp_path / "e.json"
    shipped.write_text(json.dumps([{"repo": repo, "commit": shas[1]}]))
    cli.main(["canary", "soak-unjudged", "--config", str(tmp_path), "--state", str(store.root), "--shipped",
              str(shipped), "--result", "failure", "--date", "2026-10-05", "--escalate-out", str(out)])
    assert json.loads(out.read_text()) == []


def test_soak_unjudged_replays_an_untested_canary(v1, tmp_path, monkeypatch):
    from qqrelease import config
    cfg, store, mirror, repo, shas = v1
    cfg["postmortem"]["escalation"]["to_human"].append("untested-canary")
    monkeypatch.setattr(config, "load", lambda p: cfg)
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04",
                     soak_doc(repo, shas[0], rounds(cfg, repo, not_run=set(range(13)))))
    shipped, out = tmp_path / "shipped.json", tmp_path / "e.json"
    shipped.write_text(json.dumps([{"repo": repo, "commit": shas[0]}]))
    cli.main(["canary", "soak-unjudged", "--config", str(tmp_path), "--state", str(store.root), "--shipped",
              str(shipped), "--result", "cancelled", "--date", "2026-10-04", "--escalate-out", str(out)])
    assert [e["kind"] for e in json.loads(out.read_text())] == ["untested-canary"]


def test_a_missing_verdict_stays_when_the_new_results_are_missing_too(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo, n=2)))
    got = soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo, n=4)))
    assert got["outcome"] == "missing" and "2 of 13" in got["detail"]


def test_a_canary_soaked_long_ago_is_still_judged(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-01-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-01-04", soak_doc(repo, shas[0], rounds(cfg, repo)))
    for i in range(70):            # 70 later no-op days
        d = f"2026-{3 + i // 28:02d}-{1 + i % 28:02d}"
        canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), None, d)
    assert soak.verdict(store, repo, shas[0])["outcome"] == "clean"


# --- audit 2026-12-29 (release #109) ---------------------------------------------------------------

def _hold(store, repo, commit, stage, date="2026-10-05"):
    sel = canary.Selection(repo, "build", commit, "")
    store.save({canary.held_path(store, repo, commit): canary._hold_record(store, sel, date, stage, "", "")}, "hold")


def test_only_a_failed_soak_keeps_a_rollback_off_an_earlier_canary(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    _hold(store, repo, shas[1], "build")            # a later rebuild of B was held: a flaky build
    ship(cfg, store, mirror, repo, shas[2], "2026-10-06")
    soak.finish_soak(cfg, store, mirror, repo, shas[2], "2026-10-06", soak_doc(repo, shas[2], rounds(cfg, repo, bad={1})))
    assert store.pointer(repo, "channels/canary").commit == shas[1]
    assert canary.failed_soak(store, repo, shas[2]) and not canary.failed_soak(store, repo, shas[1])


def test_with_no_rollback_target_the_alert_says_what_works(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    _hold(store, repo, shas[0], "soak", "2026-10-04")          # A failed its own soak earlier
    events = []
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})), events=events)
    assert not got["rolled_back"] and shas[0][:12] in got["rollback_error"]
    assert "canary-release-hold" in got["rollback_error"]
    body = next(e["body"] for e in events if e["kind"] == "failed-rollback")
    assert "no previous value" in body and "canary-release-hold" in body and "fixed commit" in body


def test_the_newest_ship_decides_the_verdict(v1):
    from qqrelease import report
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04", soak_doc(repo, shas[0], rounds(cfg, repo)))
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[0], ""),
                  passed(repo, shas[0], digest="sha256:" + "b" * 64), "2026-10-05")   # re-shipped, new artifact
    assert soak.verdict(store, repo, shas[0]) is None
    assert "Serving a canary no soak judged clean" in report.build(cfg, store, "2026-10-05", [])


def test_a_rollback_onto_the_same_commit_is_never_taken_as_done(v1, monkeypatch):
    """The two backups of the target rule: the rollback left the commit serving, and a landed
    rollback that did not change the commit is not this soak's."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[0], ""),
                  passed(repo, shas[0], digest="sha256:" + "b" * 64), "2026-10-05")
    monkeypatch.setattr(channels, "rollback_target",
                        lambda cur, held=None: next(h for h in cur.history if h["commit"] == cur.commit))
    got = soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-05",
                           soak_doc(repo, shas[0], rounds(cfg, repo, bad={1})))
    assert not got["rolled_back"] and "left channels/canary on" in got["rollback_error"]
    monkeypatch.undo()
    again = soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-05", None)
    assert not again["rolled_back"]


# --- audit 2026-12-30 (release #112): the mutations the tests above let through -----------------------

def test_dev_reads_a_ship_older_than_sixty_days_of_records(v1):
    from qqrelease import dev
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-01-04")
    for i in range(70):            # 70 later no-op days
        d = f"2026-{3 + i // 28:02d}-{1 + i % 28:02d}"
        canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), None, d)
    assert any(r.get("commit") == shas[0] and r.get("outcome") == "shipped" for r in dev._runs(store, repo))


def test_the_verdict_of_a_second_ship_that_day_is_its_own(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-05")
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-05", soak_doc(repo, shas[0], rounds(cfg, repo)))
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")       # filed under `later`, not judged yet
    assert soak.verdict(store, repo, shas[1]) is None
    soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05", soak_doc(repo, shas[1], rounds(cfg, repo)))
    assert soak.verdict(store, repo, shas[1])["outcome"] == "clean"


def test_an_unreadable_hold_keeps_a_rollback_off_its_commit(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    store.save({canary.held_path(store, repo, shas[0]): "{not json"}, "a damaged hold")
    assert canary.failed_soak(store, repo, shas[0])
    with pytest.raises(ReleaseError, match=f"skipped, held after a failed soak: {shas[0][:12]}"):
        channels.plan_rollback(cfg, store, repo, "canary", from_commit=shas[1])


def test_the_no_target_error_never_lists_the_commit_being_rolled_back(v1):
    """A re-ship of the same commit leaves its older artifact in history: that is the commit being
    rolled back, never one a person should release a hold of."""
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[0], ""),
                  passed(repo, shas[0], digest="sha256:" + "b" * 64), "2026-10-05")   # re-shipped, new artifact
    _hold(store, repo, shas[0], "soak", "2026-10-05")
    with pytest.raises(ReleaseError) as e:
        channels.plan_rollback(cfg, store, repo, "canary", from_commit=shas[0])
    assert "skipped" not in str(e.value) and "canary-release-hold" not in str(e.value)


def test_with_nothing_skipped_the_error_never_advises_releasing_a_hold(v1):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    with pytest.raises(ReleaseError) as e:
        channels.plan_rollback(cfg, store, repo, "canary", from_commit=shas[0])
    assert "canary-release-hold" not in str(e.value) and "skipped" not in str(e.value)


def test_a_landed_rollback_onto_this_commit_is_not_its_rollback(v1, monkeypatch):
    """Only a rollback that moved the channel off this commit counts as this soak's."""
    from types import SimpleNamespace
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    ship(cfg, store, mirror, repo, shas[1], "2026-10-05")
    ship(cfg, store, mirror, repo, shas[2], "2026-10-06")
    fake = SimpleNamespace(kind="rollback", from_commit=shas[1], to_commit=shas[1], key="k")
    monkeypatch.setattr(store, "op", lambda key: fake)
    got = soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                           soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))
    assert got["outcome"] == "failed" and not got["rolled_back"]


def test_the_failed_rollback_alert_gives_its_own_advice(v1, monkeypatch):
    cfg, store, mirror, repo, shas = v1
    ship(cfg, store, mirror, repo, shas[0], "2026-10-04")
    def boom(*a, **k):
        raise ReleaseError("the executor App could not write")
    monkeypatch.setattr(channels, "apply", boom)
    events = []
    soak.finish_soak(cfg, store, mirror, repo, shas[0], "2026-10-04",
                     soak_doc(repo, shas[0], rounds(cfg, repo, bad={1})), events=events)
    body = next(e["body"] for e in events if e["kind"] == "failed-rollback")
    assert "If either says there is no previous value" in body and "canary-release-hold" in body
