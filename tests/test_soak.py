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
    # Judged once: a re-run returns the same record and never rolls back later.
    assert soak.finish_soak(cfg, store, mirror, repo, shas[1], "2026-10-05",
                            soak_doc(repo, shas[1], rounds(cfg, repo, bad={1})))["outcome"] == "missing"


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
    # A worker whose deploy produced no deployment at all, or one that exits at start.
    policy = health.soak_policy(cfg)
    for deploy in (lambda d: (0, []), lambda d: (1, [{"deployment": {"target": "app", "ready": False, "probes": []}}])):
        doc = soak.run_soak(cfg, policy, repo, shas[1], tmp_path, tmp_path / "out", [], sleep=lambda s: None,
                            clock=lambda: 0.0, deploy=deploy)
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
