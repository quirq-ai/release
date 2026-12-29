"""V1-REL-03: the weekly dev promotion: evidence prepared by an agent, a person's approval."""
import json
from datetime import datetime, timezone

import pytest

from qqrelease import canary, channels, dev, soak
from qqrelease.errors import ReleaseError

from test_canary import lkgr_to, passed, world  # noqa: F401  (fixture)
from test_soak import ESCALATION, SOAK, rounds, soak_doc

NOW = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)


def approval(login="sharmasuraj0123", env="release-dev", kind="User", state="approved"):
    return [{"state": state, "user": {"login": login, "type": kind}, "environments": [{"name": env}]}]


@pytest.fixture
def ready(world):  # noqa: F811
    """Three canaries shipped with clean soaks on 10-02..10-04 at 08:00, and a no-op on 10-05."""
    cfg, store, mirror, repo, shas = world
    cfg["health"]["canary"].update(SOAK)
    cfg["postmortem"]["escalation"] = dict(ESCALATION)
    channels.channel_cfg(cfg, "dev")["github"] = {"environment": "release-dev"}
    for sha, day in zip(shas, ("02", "03", "04")):
        at = f"2026-10-{day}T08:00:00Z"
        lkgr_to(store, mirror, repo, sha)
        canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), passed(repo, sha), f"2026-10-{day}", at=at)
        soak.finish_soak(cfg, store, mirror, repo, sha, f"2026-10-{day}", soak_doc(repo, sha, rounds(cfg, repo)), at=at)
    canary.finish(cfg, store, mirror, canary.select(cfg, store, repo), None, "2026-10-05", at="2026-10-05T08:00:00Z")
    # dev's health signals include PostHog's error-rate, which release cannot measure yet (missing:
    # hold). These tests judge the CI signal; the real config is checked below.
    channels.channel_cfg(cfg, "dev")["promotion"]["health_signals"] = ["canary-deploy"]
    return cfg, store, mirror, repo, shas


def failing(ev):
    return [c["name"] for c in ev.checks if not c["ok"]]


def test_a_canary_that_meets_every_rule_is_ready(ready):
    cfg, store, _, repo, shas = ready
    ev = dev.evidence(cfg, store, repo, NOW)
    assert ev.ready, failing(ev)
    assert (ev.commit, ev.environment) == (shas[2], "release-dev")
    text = dev.markdown(ev, "2026-10-05")
    assert "**Ready for dev.**" in text and shas[2][:12] in text


def test_dev_is_off_until_channels_toml_names_its_environment(ready):
    cfg, store, mirror, repo, shas = ready
    del channels.channel_cfg(cfg, "dev")["github"]
    ev = dev.evidence(cfg, store, repo, NOW)
    assert not ev.ready and failing(ev) == ["dev channel on"]
    with pytest.raises(ReleaseError, match="not ready for dev"):
        dev.promote(cfg, store, mirror, repo, shas[2], "sha256:" + "a" * 64, approval(), now=NOW)


def test_the_real_dev_rules_hold_on_a_missing_posthog_signal(ready, _cfg):
    """With the error-rate signal channels.toml asks for, nothing is ready until PostHog exists."""
    import copy
    cfg = copy.deepcopy(_cfg)
    _, store, _, repo, _ = ready
    cfg["health"]["canary"].update(SOAK)
    channels.channel_cfg(cfg, "dev")["github"] = {"environment": "release-dev"}
    ev = dev.evidence(cfg, store, repo, NOW)
    assert not ev.ready and "health signal error-rate" in failing(ev)


def test_too_young_too_few_or_not_soaked_is_not_ready(ready):
    cfg, store, mirror, repo, shas = ready
    assert failing(dev.evidence(cfg, store, repo, datetime(2026, 10, 4, 20, 0, tzinfo=timezone.utc))) == \
        ["canary for 24 h"]
    channels.channel_cfg(cfg, "dev")["promotion"]["min_consecutive_green"] = 4
    assert failing(dev.evidence(cfg, store, repo, NOW)) == ["4 green canaries in a row"]


def test_no_canary_run_in_the_window_is_a_missing_signal(ready):
    cfg, store, _, repo, _ = ready
    ev = dev.evidence(cfg, store, repo, datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc))
    assert "health signal canary-deploy" in failing(ev)


def test_promote_needs_a_person_to_approve_the_environment(ready):
    cfg, store, mirror, repo, shas = ready
    digest = "sha256:" + "a" * 64
    for bad in ([], approval(kind="Bot"), approval(login="quirq-gates[bot]"), approval(env="release-executor"),
                approval(state="rejected"), "not a list"):
        with pytest.raises(ReleaseError, match="no person approved"):
            dev.promote(cfg, store, mirror, repo, shas[2], digest, bad, now=NOW)
    with pytest.raises(ReleaseError, match="evidence was for another canary"):
        dev.promote(cfg, store, mirror, repo, shas[1], digest, approval(), now=NOW)
    op, ptr = dev.promote(cfg, store, mirror, repo, shas[2], digest, approval(), now=NOW)
    assert (ptr.ref, ptr.commit, ptr.digest) == ("channels/dev", shas[2], digest)
    assert "approved by sharmasuraj0123" in op.reason
    assert json.loads((store.root / "channels.json").read_text())["repos"][repo]["dev"]["commit"] == shas[2]
    ev = dev.evidence(cfg, store, repo, NOW)
    assert "a new canary" in failing(ev)                          # nothing new for next week


def test_dev_still_refuses_an_unvetted_promotion(ready):
    cfg, store, _, repo, shas = ready
    with pytest.raises(ReleaseError, match="v0 cannot"):
        channels.plan_promote(cfg, store, repo, "dev", shas[2], "sha256:" + "a" * 64)
    v = dev.Vetted(repo, "dev", shas[1], "sha256:" + "a" * 64, "someone")
    with pytest.raises(ReleaseError, match="were for"):
        channels.plan_promote(cfg, store, repo, "dev", shas[2], "sha256:" + "a" * 64, vetted=v)


def test_a_rolled_back_canary_counts_against_canary_deploy(ready):
    cfg, store, mirror, repo, shas = ready
    rec_path = canary.run_path(store, repo, "2026-10-05")
    rec = json.loads(rec_path.read_text())
    rec.update(outcome="rolled-back", finished_at="2026-10-05T09:00:00Z")
    rec_path.write_text(json.dumps(rec))
    ev = dev.evidence(cfg, store, repo, NOW)
    assert "health signal canary-deploy" in failing(ev)


# --- audit 2026-12-29 (release #108) ---------------------------------------------------------------

def _set_pointer(store, repo, ref, **kw):
    from qqrelease.operations import Pointer
    ptr = store.pointer(repo, ref)
    store.save({store.pointer_path(repo, ref): Pointer(**{**ptr.to_dict(), **kw}).to_json()}, f"test {ref}")


def test_the_clean_soak_must_be_of_the_artifact_canary_serves(ready):
    cfg, store, mirror, repo, shas = ready
    # The same commit shipped again with another digest, its soak not judged yet.
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[2], shas[1]),
                  passed(repo, shas[2], digest="sha256:" + "b" * 64), "2026-10-04", at="2026-10-04T09:00:00Z")
    assert "clean soak" in failing(dev.evidence(cfg, store, repo, NOW))


def test_a_clean_soak_of_another_artifact_is_not_this_ones(ready):
    """The clean-soak check alone: the newest ship's record names another digest than the channel."""
    cfg, store, _, repo, shas = ready
    p = canary.run_path(store, repo, "2026-10-04")
    rec = json.loads(p.read_text())
    rec["digest"] = "sha256:" + "c" * 64
    p.write_text(json.dumps(rec))
    assert failing(dev.evidence(cfg, store, repo, NOW)) == ["clean soak"]


def test_a_second_ship_with_a_missing_soak_breaks_the_streak(ready):
    cfg, store, mirror, repo, shas = ready
    canary.finish(cfg, store, mirror, canary.Selection(repo, "build", shas[2], shas[1]),
                  passed(repo, shas[2], digest="sha256:" + "b" * 64), "2026-10-04", at="2026-10-04T09:00:00Z")
    soak.finish_soak(cfg, store, mirror, repo, shas[2], "2026-10-04",
                     soak_doc(repo, shas[2], rounds(cfg, repo, n=2)), at="2026-10-04T09:00:00Z")
    got = failing(dev.evidence(cfg, store, repo, NOW))
    assert "clean soak" in got and "3 green canaries in a row" in got


def test_a_canary_rolled_back_by_hand_is_not_green(ready):
    cfg, store, mirror, repo, shas = ready
    channels.apply(store, mirror, channels.plan_rollback(cfg, store, repo, "canary", "by hand", from_commit=shas[2]))
    ev = dev.evidence(cfg, store, repo, NOW)
    assert not ev.ready and ev.commit == shas[1]
    assert "3 green canaries in a row" in failing(ev)


def test_dev_refuses_a_commit_it_was_rolled_back_from(ready):
    cfg, store, _, repo, shas = ready
    _set_pointer(store, repo, "channels/dev", commit=shas[0], digest="sha256:" + "a" * 64,
                 rolled_back=[{"commit": shas[2], "digest": "sha256:" + "a" * 64}])
    assert "never rolled back from dev" in failing(dev.evidence(cfg, store, repo, NOW))


def test_a_new_artifact_of_the_same_commit_is_a_new_canary(ready):
    cfg, store, _, repo, shas = ready
    can = store.pointer(repo, "channels/canary")
    _set_pointer(store, repo, "channels/dev", commit=shas[2], digest=can.digest)
    assert "a new canary" in failing(dev.evidence(cfg, store, repo, NOW))
    _set_pointer(store, repo, "channels/dev", commit=shas[2], digest="sha256:" + "f" * 64)
    assert "a new canary" not in failing(dev.evidence(cfg, store, repo, NOW))


def test_no_ops_are_no_data_for_the_ci_signals(ready):
    cfg = ready[0]
    noop = {"date": "2026-10-05", "outcome": "noop", "finished_at": "2026-10-05T08:00:00Z"}
    ok, detail = dev._signal(cfg, "canary-deploy", ready[3], [noop], NOW)
    assert not ok and "no data" in detail
    ok, _ = dev._signal(cfg, "canary-deploy", ready[3], [noop], NOW,
                        candidate={"outcome": "shipped", "date": "2026-10-04", "stages": []})
    assert ok
