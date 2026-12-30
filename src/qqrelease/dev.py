"""V1-REL-03: the weekly dev promotion. An agent prepares the evidence; a human owner approves.

infra-config `channels.toml` says what dev needs: `[channel.promotion]` (approval, min_soak_hours,
min_consecutive_green, health_signals) and, once suraj turns the channel on (V1-CFG-01), the GitHub
environment whose required reviewers approve it (`[channel.github] environment`). Until then dev is
off: `evidence` says so and `promote` refuses.

- `evidence`: is the canary that `channels/canary` names now ready for dev? Ready only if its soak was
  clean, it has named that canary for `min_soak_hours`, the last `min_consecutive_green` canaries that
  were judged all shipped with a clean soak, and every `health_signals` signal passed over its
  window. A signal release cannot measure (a PostHog one before PostHog exists) is missing, so not
  ready: a missing signal holds.
- `promote`: recomputes the evidence, then checks the workflow run's own approvals (GitHub's
  `actions/runs/<id>/approvals`) for an approval of the dev environment by a person, and only then
  moves `channels/dev` to canary's commit and digest through the executor.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from qqrelease import canary, channels, health
from qqrelease.errors import ReleaseError
from qqrelease.store import Store

CHANNEL = "dev"
DAYS_READ = 400         # canary run records read, newest first (a canary can stay months)


def _time(t: str) -> datetime:
    return datetime.fromisoformat(str(t).replace("Z", "+00:00"))


@dataclass
class Evidence:
    repo: str
    ready: bool
    commit: str = ""
    digest: str = ""
    environment: str = ""
    checks: list[dict] = field(default_factory=list)     # [{name, ok, detail}]
    open_records: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"repo": self.repo, "ready": self.ready, "commit": self.commit, "digest": self.digest,
                "environment": self.environment, "checks": self.checks, "open_records": self.open_records}


def environment(cfg: dict) -> str:
    """The GitHub environment whose reviewers approve dev, or "" while dev is off."""
    c = channels.channel_cfg(cfg, CHANNEL)
    return str(c.get("github", {}).get("environment", "") or "")


def dev_repos(cfg: dict) -> list[str]:
    ships = {r["name"] for r in cfg.get("repos", {}).get("repo", []) if CHANNEL in r.get("channels", [])}
    return [r for r in canary.canary_repos(cfg) if r in ships]


JUDGED = ("shipped", "held", "rolled-back")


def _runs(store: Store, repo: str) -> list[dict]:
    """Every canary ship, hold and no-op recorded, newest first: each day's later runs, its top record,
    then its earlier ones (canary.finish files a second run of the day under `later`, and a hold moves
    the record that was on top under `earlier`). Errors are left out (the pipeline failed, so the run
    says nothing); a no-op still says the canary ran."""
    d = store.root / "canary" / repo / "runs"
    out = []
    for p in sorted(d.glob("*.json"), reverse=True)[:DAYS_READ] if d.is_dir() else []:
        try:
            rec = json.loads(p.read_text())
            if not isinstance(rec, dict):
                raise ValueError("not an object")
        except (OSError, ValueError):
            out.append({"date": p.stem, "outcome": "unreadable"})
            continue
        top = {k: v for k, v in rec.items() if k not in ("earlier", "later")}
        later = [e for e in rec.get("later") or [] if isinstance(e, dict)]
        earlier = [e for e in rec.get("earlier") or [] if isinstance(e, dict)]
        for run in list(reversed(later)) + [top] + list(reversed(earlier)):
            if run.get("outcome") != "error":
                out.append({"date": p.stem, **run})
    return out


def _clean(run: dict, rolled_back: set[str] = frozenset()) -> bool:
    """A ship whose soak was judged clean, and that channels/canary was never rolled back from since
    (a person or a drill can roll back a clean canary: it is not green then)."""
    s = run.get("soak")
    return (run.get("outcome") == "shipped" and isinstance(s, dict) and s.get("outcome") == "clean"
            and run.get("commit") not in rolled_back)


def _signal(cfg: dict, name: str, repo: str, runs: list[dict], now: datetime,
            candidate: dict | None = None) -> tuple[bool, str]:
    """Judge a CI health signal over the deploys of its window plus the candidate's own ship (its soak
    is the newest data on it, even when it shipped before the window began)."""
    s = health.signal(cfg, name)
    if s is None or repo not in s.get("repos", []):
        return False, f"{name}: not a health.toml signal for {repo} (missing signal: hold)"
    if s.get("source") != "ci" or name not in health.MEASURED or s.get("compare") != "absolute":
        return False, f"{name}: release cannot measure a {s.get('source')!r} signal yet (missing signal: hold)"
    since = now - timedelta(hours=int(s["window_hours"]))
    window = []
    for r in runs:
        try:
            when = _time(r.get("finished_at") or f"{r['date']}T00:00:00Z")
        except (KeyError, ValueError):
            return False, f"{name}: a canary record has no readable time (missing signal: hold)"
        if when >= since:
            window.append(r)
    if not window:
        return False, f"{name}: the canary did not run in the last {s['window_hours']} h (missing signal: hold)"
    # Only deploys say anything about these signals: no-ops carry no data. A window of no-ops (the
    # usual case, since a canary must be min_soak_hours old) is judged on the candidate's own ship.
    window = [r for r in window if r.get("outcome") in ("shipped", "rolled-back")
              or (r.get("outcome") == "held" and any(st.get("name") in ("deploy-probe", "soak")
                                                     for st in r.get("stages", []) if isinstance(st, dict)))]
    if candidate is not None and not any(r is candidate for r in window):
        window.append(candidate)
    if not window:
        return False, (f"{name}: nothing was deployed in the last {s['window_hours']} h and no ship of the "
                       "candidate was found, so there is no data (missing signal: hold)")
    if name == "canary-deploy":
        bad = sum(1 for r in window if r.get("outcome") == "rolled-back"
                  or any(st.get("name") == "deploy-probe" and st.get("ok") is False for st in r.get("stages", [])))
    else:   # canary-probe: failed soak rounds
        bad = sum(int((r.get("soak") or {}).get("failed_rounds", 0) or 0) for r in window)
    if bad > s["max_value"]:
        return False, f"{name}: {bad} in the last {s['window_hours']} h (health.toml allows {s['max_value']:g})"
    return True, f"{name}: {bad} in the last {s['window_hours']} h (allowed {s['max_value']:g})"


def evidence(cfg: dict, store: Store, repo: str, now: datetime | None = None,
             open_records: list[dict] | None = None) -> Evidence:
    now = now or datetime.now(timezone.utc)
    rules = channels.channel_cfg(cfg, CHANNEL).get("promotion", {})
    ev = Evidence(repo=repo, ready=False, environment=environment(cfg))
    checks = ev.checks

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    channels.check_repo(cfg, repo, CHANNEL)
    check("dev channel on", bool(ev.environment),
          f"approved in the GitHub environment {ev.environment!r}" if ev.environment else
          "channels.toml names no [channel.github] environment for dev yet (V1-CFG-01, suraj): dev is off")
    can = store.pointer(repo, channels.ref_of(canary.CHANNEL))
    dev = store.pointer(repo, channels.ref_of(CHANNEL))
    ev.commit, ev.digest = can.commit, can.digest
    if not can.commit:
        check("a canary to promote", False, "channels/canary names nothing yet")
        return ev
    check("a new canary", (dev.commit, dev.digest) != (can.commit, can.digest),
          f"dev already names {can.commit[:12]}" if (dev.commit, dev.digest) == (can.commit, can.digest)
          else f"canary {can.commit[:12]} {can.digest[:19]}; dev names {dev.commit[:12] or 'nothing yet'}")
    if any(b.get("commit") == can.commit for b in dev.rolled_back):
        check("never rolled back from dev", False, f"dev was rolled back from {can.commit[:12]}")
    runs = _runs(store, repo)
    gone = {b.get("commit") for b in can.rolled_back}
    judged = [r for r in runs if r.get("outcome") in JUDGED or r.get("outcome") == "unreadable"]
    # The newest ship of the canary's commit is the one channels/canary serves: its own soak must be
    # clean, and it must have built the artifact the channel names (a same-day re-ship has another).
    mine = next((r for r in judged if r.get("commit") == can.commit), None)
    ok = mine is not None and _clean(mine, gone) and mine.get("digest") == can.digest
    check("clean soak", ok,
          "soak clean: " + str(mine["soak"].get("detail", "")) if ok
          else f"no clean soak recorded for {can.commit[:12]} {can.digest[:19]} (missing signal: hold)")
    hours = float(rules.get("min_soak_hours", 0))
    try:
        age = (now - _time(can.updated_at)).total_seconds() / 3600
    except ValueError:
        age = -1.0
    check(f"canary for {hours:g} h", age >= hours,
          f"channels/canary has named it for {max(age, 0):.1f} h (channels.toml min_soak_hours = {hours:g})")
    need = int(rules.get("min_consecutive_green", 1))
    streak = 0
    for r in judged:
        if not _clean(r, gone):
            break
        streak += 1
    check(f"{need} green canaries in a row", streak >= need,
          f"the last {streak} judged canaries shipped with a clean soak (channels.toml min_consecutive_green = {need})")
    for name in rules.get("health_signals", []):
        ok, detail = _signal(cfg, name, repo, runs, now, candidate=mine)
        check(f"health signal {name}", ok, detail)
    ev.open_records = [r for r in (open_records or []) if repo in str(r.get("title", ""))]
    # TODO(suraj): plan §5.8 says dev takes a canary with "no open failure record". Records do not
    # name the commit they hold, so they are listed for the approver rather than blocking.
    ev.ready = all(c["ok"] for c in checks)
    return ev


def markdown(ev: Evidence, date: str) -> str:
    from qqrelease.report import _cell
    rows = "\n".join(f"| {'yes' if c['ok'] else '**no**'} | {_cell(c['name'])} | {_cell(c['detail'])} |"
                     for c in ev.checks)
    records = ("\n".join(f"- [#{r.get('number')}]({r.get('url')}) {_cell(r.get('title', ''))}" for r in ev.open_records)
               or "None.")
    verdict = ("**Ready for dev.** Approve the waiting deployment of the dev-promotion run to promote it."
               if ev.ready else "**Not ready:** dev stays where it is.")
    return f"""# Dev promotion {date}: {ev.repo}

{verdict}

Candidate: canary `{ev.commit[:12] or '(none)'}`, artifact `{ev.digest or '(none)'}`.

| Met | Check | Evidence |
|---|---|---|
{rows}

## Open failure records for {ev.repo}

{records}

_Prepared by the dev-promotion workflow (V1-REL-03) from `release-state` and infra-config
`channels.toml` / `health.toml`. Only a person's approval of the `{ev.environment or 'dev'}` environment
promotes; the promote job checks that approval itself._
"""


@dataclass(frozen=True)
class Vetted:
    """A dev promotion's evidence and approval, checked by `vet`: what `channels.plan_promote` needs
    for a channel whose rules no automatic promotion meets."""
    repo: str
    channel: str
    commit: str
    digest: str
    approved_by: str


def approver(approvals, env: str) -> str:
    """The login of a person who approved `env` in this run (GitHub's run approvals list), or ""."""
    for a in approvals if isinstance(approvals, list) else []:
        if not isinstance(a, dict) or a.get("state") != "approved":
            continue
        user = a.get("user") if isinstance(a.get("user"), dict) else {}
        login = str(user.get("login", ""))
        if user.get("type") != "User" or not login or login.endswith("[bot]"):
            continue
        if any(isinstance(e, dict) and e.get("name") == env for e in a.get("environments", []) or []):
            return login
    return ""


def vet(cfg: dict, store: Store, repo: str, commit: str, digest: str, approvals,
        now: datetime | None = None) -> Vetted:
    ev = evidence(cfg, store, repo, now)
    if not ev.ready:
        raise ReleaseError(f"{repo} is not ready for dev: "
                           + "; ".join(c["detail"] for c in ev.checks if not c["ok"]))
    if (ev.commit, ev.digest) != (commit, digest):
        raise ReleaseError(f"{repo}'s canary names {ev.commit[:12]} {ev.digest} now, not {commit[:12]} {digest}: "
                           "the evidence was for another canary; prepare it again")
    rule = channels.channel_cfg(cfg, CHANNEL).get("promotion", {}).get("approval", "none")
    login = approver(approvals, ev.environment)
    if rule != "none" and not login:
        raise ReleaseError(f"dev needs approval = {rule!r}, and no person approved the {ev.environment!r} "
                           "environment in this run: not promoting")
    return Vetted(repo, CHANNEL, commit, digest, login)


def promote(cfg: dict, store: Store, mirror, repo: str, commit: str, digest: str, approvals,
            reason: str = "", now: datetime | None = None, at: str | None = None):
    v = vet(cfg, store, repo, commit, digest, approvals, now)
    op = channels.plan_promote(cfg, store, repo, CHANNEL, commit, digest, actor=mirror.actor(), vetted=v,
                               reason=reason or f"weekly dev promotion, approved by {v.approved_by}")
    return channels.apply(store, mirror, op, at=at)
