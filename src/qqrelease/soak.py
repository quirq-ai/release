"""V1-REL-01: the canary soak, automatic rollback and the circuit breaker (plan §5.8 stages 7-8).

After `finish` promotes a canary, the soak probes the shipped commit again and again for the soak
window in health.toml `[canary]`, on a worker with no write access (`run_soak`). `finish_soak`,
under the executor's lock, judges every `soak_signals` signal over the rounds (`health.judge`):

- clean: the canary is declared good (`soak.outcome = "clean"` in the day's run record), which the
  dev promotion requires, and the repo's breaker count goes back to 0;
- failed: with `on_soak_failure = "rollback"` the executor moves `channels/canary` back to the
  previous canary (`channels.plan_rollback`, keyed like every move), the commit gets a hold record
  (stage `soak`) and the day's outcome becomes `rolled-back`; the breaker counts a failed canary;
- missing: a round did not run or a signal had no data. Nothing is rolled back (there is no
  evidence against the canary) and the canary is not declared good, so dev never takes it.

The circuit breaker (`breaker.json` per repo): `breaker_failed_canaries` failed canaries in a row
(held at a stage, or rolled back after the soak) pause the repo's canary. `canary.select` then
records a no-op until a person resumes it (`resume`, the `canary-resume` workflow). A pause is an
escalation (postmortem.toml `[escalation]`), and so is a rollback that failed.
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from qqrelease import canary, channels, health
from qqrelease.errors import ReleaseError
from qqrelease.health import SoakPolicy
from qqrelease.store import Store

SOAK_SCHEMA = "qq-canary-soak/1"
BREAKER_SCHEMA = "qq-canary-breaker/1"
FAILURES_KEPT = 10


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- on the worker ------------------------------------------------------------------------------

def run_soak(cfg: dict, policy: SoakPolicy, repo: str, commit: str, src: Path, out: Path,
             toolchains: list[str], sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.monotonic, deploy=None) -> dict:
    """Deploy and probe `commit` once per interval for the soak window. Returns the soak document.

    `deploy(round_dir) -> (rc, records)` is qqrecipes' deploy by default; tests pass their own."""
    src, out = Path(src), Path(out)
    required = canary.required_probes(cfg, repo)

    def recipes_deploy(d: Path):
        rc, records, _ = canary._recipes("deploy", src, d, toolchains, timeout=policy.interval_minutes * 60)
        return rc, records

    deploy = deploy or recipes_deploy
    start = clock()
    rounds = []
    doc = {"schema": SOAK_SCHEMA, "repo": repo, "commit": commit, "minutes": policy.minutes,
           "interval_minutes": policy.interval_minutes, "rounds": rounds}
    out.mkdir(parents=True, exist_ok=True)

    def save() -> None:
        # After every round, so a worker that dies (a timeout, a lost runner) still leaves the
        # failures it proved; soak-finish judges what is there (proven failures win).
        tmp = out / "soak.json.tmp"
        tmp.write_text(json.dumps(doc, sort_keys=True, indent=2) + "\n")
        tmp.replace(out / "soak.json")

    for i in range(policy.rounds):
        wait = start + i * policy.interval_minutes * 60 - clock()
        if wait > 0:
            sleep(wait)
        row = {"round": i, "at": _now(), "ran": True, "deploy_ok": False, "probe_ok": False, "detail": ""}
        try:
            rc, records = deploy(out / f"soak-{i}")
            recs = [r for r in records if isinstance(r, dict)]
            deps = [r["deployment"] for r in recs if r.get("deployment")]
            attempted = bool(deps)       # qqrecipes records every deployment it starts, ready or not
            if not attempted:
                # Nothing was deployed because an earlier step (fetch, build) failed or did not run:
                # a package registry that is down for a minute says nothing about the canary. The
                # round did not run (missing), never a failure that rolls a healthy canary back.
                before = [f"{r.get('capability')}:{r.get('name')} (exit {r.get('exit_code')})"
                          for r in recs if canary._failed(r)][:5]
                row.update(ran=False, detail=canary._clip(
                    f"could not run: no deployment was attempted (exit {rc}"
                    + (f"; failed before deploy: {', '.join(before)}" if before else "") + ")"))
            else:
                # A deployment that started and never became ready is a failure (canary-deploy, and
                # canary-probe, whose probes could not pass).
                row["deploy_ok"] = bool(deps) and all(d.get("ready") for d in deps)
                ok, detail = canary.check_probes(records, required)
                row["probe_ok"] = ok and rc == 0
                row["detail"] = canary._clip(detail if rc == 0 or not ok else f"deploy exited {rc}; {detail}")
        except canary.CouldNotRun as e:
            row.update(ran=False, detail=canary._clip(f"could not run: {e}"))
        except Exception as e:   # the soak's own crash is never a pass, and not the commit's fault
            row.update(ran=False, detail=canary._clip(f"could not run: {type(e).__name__}: {e}"))
        rounds.append(row)
        save()
    return doc


# --- under the executor's lock -----------------------------------------------------------------

def _rows(doc, repo: str, commit: str, limit: int) -> list[dict] | None:
    """The worker's rounds reduced to plain values (the worker ran product code). None: no document
    for this commit."""
    if not isinstance(doc, dict) or doc.get("repo") != repo or doc.get("commit") != commit:
        return None
    rows = doc.get("rounds")
    out = []
    for r in (rows if isinstance(rows, list) else [])[:limit]:
        if isinstance(r, dict):
            out.append({"ran": r.get("ran") is True, "deploy_ok": r.get("deploy_ok") is True,
                        "probe_ok": r.get("probe_ok") is True, "at": canary._clip(r.get("at", ""), 40),
                        "detail": canary._clip(r.get("detail", ""))})
    return out


def judge_soak(cfg: dict, policy: SoakPolicy, repo: str, commit: str, doc) -> tuple[str, str, list[dict]]:
    """("clean" | "failed" | "missing", detail, rounds), recomputed from the worker's rows."""
    rows = _rows(doc, repo, commit, policy.rounds * 2)
    if rows is None:
        return "missing", "the worker left no soak results for this commit", []
    verdicts = [(name, *health.judge(cfg, name, repo, rows)) for name in policy.signals]
    failed = [d for _, v, d in verdicts if v == "fail"]
    if failed:                      # proven failures win over rounds that are missing
        return "failed", "; ".join(failed), rows
    if len(rows) < policy.rounds:
        return "missing", f"the soak ran {len(rows)} of {policy.rounds} rounds (missing signal)", rows
    missing = [d for _, v, d in verdicts if v == "missing"]
    if missing:
        return "missing", "; ".join(missing), rows
    return "clean", "; ".join(d for _, _, d in verdicts), rows


def _shipped_entry(rec: dict, commit: str) -> tuple[str, int]:
    """Where the day's record keeps the newest ship of `commit`: ("top", -1), or ("later" | "earlier",
    index). A second canary shipped on the same day is filed under `later` (canary.finish), and a hold
    the same day moves the record that was on top under `earlier`: either ship is still soaked. When
    the commit shipped more than once that day (a re-run of finish), only the newest ship counts: an
    older one that was never judged never hides the newer one's verdict."""
    def ours(e) -> bool:
        return (isinstance(e, dict) and e.get("commit") == commit
                and (e.get("outcome") == "shipped" or isinstance(e.get("soak"), dict)))
    def lst(name):
        v = rec.get(name)
        return v if isinstance(v, list) else []
    # Newest first: later (newest at the end), the top record, then earlier (newest at the end).
    order = ([("later", i) for i in range(len(lst("later")) - 1, -1, -1)] + [("top", -1)]
             + [("earlier", i) for i in range(len(lst("earlier")) - 1, -1, -1)])
    return next(((w, i) for w, i in order if ours(rec if w == "top" else lst(w)[i])), ("", -1))


def _to_top(rec: dict, where: str, i: int) -> dict:
    """Move entry `i` of `where` (later or earlier) on top, so a failed soak is the day's verdict the
    report shows (a hold always goes on top); the record that was on top is kept under `earlier`."""
    lists = {n: list(rec.get(n, [])) for n in ("earlier", "later")}
    entry = lists[where].pop(i)
    prior = {k: v for k, v in rec.items() if k not in ("earlier", "later")}
    earlier = (lists["earlier"] + [prior])[-canary.RUN_IDS_KEPT:]
    return {**entry, "earlier": earlier, "later": lists["later"]}


def _rollback_failed_text(repo: str, commit: str, detail: str, error: str, names: str) -> str:
    return (f"The soak of {commit[:12]} failed ({detail}) and moving channels/canary back failed: {error}. "
            f"channels/canary still names {names[:12]}.\n\nRoll it back: rerun this run's failed jobs "
            f"(soak-finish tries the rollback again), or run the channel-rollback workflow with repo {repo}, "
            f"channel canary and from {commit}. If either says there is no previous value, every earlier "
            f"canary was rolled back from or failed its own soak: ship a fixed commit (once lkgr moves, the "
            f"next canary replaces it), or release an earlier good commit's hold with the canary-release-hold "
            f"workflow and roll back again.")


def _untested(repo: str, commit: str, date: str, run_url: str, detail: str) -> dict:
    return _event("untested-canary", repo, commit, date, run_url,
                  f"The soak of {commit[:12]} could not judge it ({detail}). Nothing was rolled back, and "
                  f"channels/canary keeps serving a canary nobody could test; it is never promoted to dev. "
                  f"Look at the run, then re-run its soak job (and soak-finish after it), or roll {repo} canary back by hand "
                  f"with the channel-rollback workflow (channel canary, from {commit}).")


def _replay(store: Store, repo: str, commit: str, date: str, soak: dict, run_url: str, events: list) -> None:
    """Events a judged soak raised, raised again on a re-run: the job that saved the verdict may have
    died before it handed them on. The escalate job comments on the open issue, never files twice."""
    try:
        b = breaker(store, repo)
    except (OSError, ValueError, AttributeError):
        b = {}
    last = (b.get("failures") or [{}])[-1]
    if (b.get("state") == "open" and isinstance(last, dict)
            and (last.get("commit"), last.get("date")) == (commit, date)):
        events.append(_event("paused-pipeline", repo, commit, date, run_url,
                             f"The {repo} canary is paused: {b.get('failed_in_row')} failed canaries in a row. "
                             f"Latest: {commit[:12]} on {date}: {canary._clip(str(last.get('why', '')), 300)}"
                             f"\n\nResume it once the cause is fixed: run the canary-resume workflow with repo "
                             f"{repo} and opens {b.get('opens')}."))
    if soak.get("outcome") == "missing" and store.pointer(repo, channels.ref_of(canary.CHANNEL)).commit == commit:
        events.append(_untested(repo, commit, date, run_url, str(soak.get("detail", ""))))
    if soak.get("rollback_error") and not soak.get("rolled_back"):
        events.append(_event("failed-rollback", repo, commit, date, run_url, _rollback_failed_text(
            repo, commit, str(soak.get("detail", "")), str(soak["rollback_error"]),
            store.pointer(repo, channels.ref_of(canary.CHANNEL)).commit)))


def finish_soak(cfg: dict, store: Store, mirror, repo: str, commit: str, date: str, doc,
                run_url: str = "", at: str | None = None, events: list | None = None) -> dict:
    """Record the soak of the canary shipped on `date` and act on it. Returns the `soak` record.

    A re-run returns the recorded verdict and raises its events again; a failed soak whose rollback
    failed tries the rollback again."""
    from qqrelease import executor

    policy = health.soak_policy(cfg)
    if policy is None:
        raise ReleaseError("health.toml [canary] sets no soak: nothing to judge (pin an infra-config with it)")
    at = at or executor.now_iso()
    events = events if events is not None else []
    path = canary.run_path(store, repo, date)
    if not path.is_file():
        raise ReleaseError(f"{repo} has no canary run on {date}: nothing soaked")
    rec = json.loads(path.read_text())
    where, idx = _shipped_entry(rec, commit)
    if not where:
        raise ReleaseError(f"{repo}'s canary on {date} did not ship {commit[:12]}; refusing to judge a soak of it")
    entry = rec if where == "top" else rec[where][idx]
    prior = entry.get("soak") if isinstance(entry.get("soak"), dict) else None
    retry = False
    if prior is not None and prior.get("outcome") in ("clean", "failed", "missing"):
        retry = bool(prior["outcome"] == "failed" and not prior.get("rolled_back")
                     and prior.get("rollback_error") and policy.on_failure == "rollback")
        # A "missing" verdict gives way to a later soak that has data (a re-run with results).
        fresh = judge_soak(cfg, policy, repo, commit, doc) if prior["outcome"] == "missing" else None
        if fresh is not None and fresh[0] != "missing":
            outcome, detail, rows = fresh
        elif not retry:
            _replay(store, repo, commit, date, prior, run_url, events)
            return prior                         # already judged (a re-run of this job)
        else:
            outcome, detail, rows = "failed", str(prior.get("detail", "")), None
    else:
        outcome, detail, rows = judge_soak(cfg, policy, repo, commit, doc)
    # Settle a channel move a killed run left pending, as every channel move does first, so the
    # pointer read below is what the channel names now.
    channels.settle(store, mirror, repo, canary.CHANNEL, at=at)
    cur = store.pointer(repo, channels.ref_of(canary.CHANNEL))
    landed = store.op(cur.op) if cur.op and cur.commit != commit else None
    if not (landed is not None and landed.kind == "rollback" and landed.from_commit == commit
            and landed.to_commit != commit):
        landed = None
    if outcome == "clean" and cur.commit != commit:
        # Rolled back (a drill, a person) while it soaked: never declare it good for dev.
        outcome = "missing"
        detail = f"channels/canary names {cur.commit[:12]} now, not {commit[:12]}, so it is not declared good; {detail}"
    if rows is None:                             # retrying a failed rollback: keep the recorded verdict
        soak = {k: v for k, v in prior.items() if k != "rollback_error"}
    else:
        soak = {"outcome": outcome, "detail": canary._clip(detail), "rounds": len(rows),
                "failed_rounds": sum(1 for r in rows if r["ran"] and not (r["deploy_ok"] and r["probe_ok"])),
                "minutes": policy.minutes, "signals": list(policy.signals), "run_url": run_url,
                "finished_at": at, "operation": "", "rolled_back": False}
    files: dict[Path, str] = {}
    stage = {"name": "soak", "ok": outcome == "clean", "ran": outcome != "missing", "seconds": 0,
             "detail": soak["detail"]}
    if outcome == "clean":
        b = breaker_after_success(store, repo)
        if b:
            files[b[0]] = b[1]
    elif outcome == "missing" and cur.commit == commit:
        events.append(_untested(repo, commit, date, run_url, soak["detail"]))
    elif outcome == "failed":
        if landed is not None:
            # A rollback from this commit already landed (an earlier try of this job that died after
            # moving the channel, or a person's): record it, never roll back twice.
            soak.update(operation=landed.key, rolled_back=True)
            entry["outcome"] = "rolled-back"
            entry["reason"] = canary._clip(f"rolled back after the soak: {detail}")
        elif policy.on_failure == "rollback" and cur.commit == commit:
            try:
                op = channels.plan_rollback(cfg, store, repo, canary.CHANNEL,
                                            reason=canary._clip(f"soak failed {date}: {detail}", 500),
                                            actor=mirror.actor(), from_commit=commit)
                op, ptr = channels.apply(store, mirror, op, at=at)
                if ptr.commit == commit:     # never: rollback_target skips this commit; checked anyway
                    raise ReleaseError(f"the rollback left channels/canary on {commit[:12]}")
                soak.update(operation=op.key, rolled_back=True)
                try:
                    channels.rollback_time(store, op, at, "soak", run_url=run_url)
                except Exception:
                    pass                    # the rollback landed; only its timing record is missing
                entry["outcome"] = "rolled-back"
                entry["reason"] = canary._clip(f"rolled back after the soak: {detail}")
            except Exception as e:
                soak["rollback_error"] = canary._clip(f"{type(e).__name__}: {e}")
                entry["outcome"] = "held"
                entry["reason"] = canary._clip(f"the soak failed and the rollback failed: {e}")
                events.append(_event("failed-rollback", repo, commit, date, run_url, _rollback_failed_text(
                    repo, commit, detail, soak["rollback_error"],
                    store.pointer(repo, channels.ref_of(canary.CHANNEL)).commit)))
        else:
            entry["outcome"] = "held"
            why = ("health.toml on_soak_failure = hold" if policy.on_failure != "rollback"
                   else f"channels/canary names {cur.commit[:12]} now, not {commit[:12]}")
            entry["reason"] = canary._clip(f"soak failed, nothing rolled back ({why}): {detail}")
        sel = canary.Selection(repo, "build", commit, str(entry.get("previous", "")))
        files[canary.held_path(store, repo, commit)] = canary._hold_record(
            store, sel, date, "soak", str(entry.get("digest", "")), run_url)
        if not retry:                            # counted when the soak was first judged
            files.update(breaker_after_failure(cfg, store, policy, repo, commit, date, entry["reason"], run_url,
                                               events))
    entry["stages"] = [s for s in entry.get("stages", []) if s.get("name") != "soak"] + [stage]
    entry["soak"] = soak
    if where != "top" and outcome == "failed":
        rec = _to_top(rec, where, idx)
    files[path] = json.dumps(rec, sort_keys=True, indent=2) + "\n"
    store.save(files, f"canary soak {repo} {date}: {outcome} {commit[:12]}")
    return soak


def _event(kind: str, repo: str, commit: str, date: str, run_url: str, body: str) -> dict:
    return {"kind": kind, "repo": repo, "commit": commit, "date": date, "run_url": run_url,
            "title": f"[qq escalation] {kind}: {repo} canary", "body": body}


# --- the circuit breaker -----------------------------------------------------------------------

def breaker_path(store: Store, repo: str) -> Path:
    store.pointer_path(repo, "x")            # validates the repo name
    return store.root / "canary" / repo / "breaker.json"


def breaker(store: Store, repo: str) -> dict:
    p = breaker_path(store, repo)
    if not p.is_file():
        return {"schema": BREAKER_SCHEMA, "repo": repo, "state": "closed", "failed_in_row": 0,
                "opens": 0, "failures": [], "resumes": []}
    doc = json.loads(p.read_text())
    if not isinstance(doc, dict) or doc.get("schema") != BREAKER_SCHEMA:
        raise ValueError("not a breaker record")
    return doc


def paused(store: Store, repo: str) -> str:
    """Why the repo's canary is paused, or "" if it is not. An unreadable breaker pauses."""
    try:
        b = breaker(store, repo)
    except (OSError, ValueError, AttributeError):
        return "its circuit breaker record is unreadable (fix canary/<repo>/breaker.json by hand)"
    if b.get("state") != "closed":
        return (f"paused by the circuit breaker after {b.get('failed_in_row')} failed canaries in a row; "
                "a person resumes it with the canary-resume workflow")
    return ""


def _dump(doc: dict) -> str:
    return json.dumps(doc, sort_keys=True, indent=2) + "\n"


def breaker_after_failure(cfg: dict, store: Store, policy: SoakPolicy, repo: str, commit: str, date: str,
                          why: str, run_url: str, events: list) -> dict[Path, str]:
    try:
        b = breaker(store, repo)
    except (OSError, ValueError, AttributeError):
        return {}                                   # already paused: unreadable
    last = (b.get("failures") or [{}])[-1]
    if isinstance(last, dict) and (last.get("commit"), last.get("date")) == (commit, date):
        return {}                                   # a re-run of the same day's finish counts once
    b["failed_in_row"] = int(b.get("failed_in_row", 0)) + 1
    b["failures"] = (b.get("failures", []) + [{"commit": commit, "date": date, "why": canary._clip(why, 300),
                                               "run_url": run_url}])[-FAILURES_KEPT:]
    if b["state"] == "closed" and b["failed_in_row"] >= policy.breaker:
        b["state"] = "open"
        b["opens"] = int(b.get("opens", 0)) + 1
        b["opened_at"] = _now()
        b["opened_by"] = run_url
        events.append(_event("paused-pipeline", repo, commit, date, run_url,
                             f"The {repo} canary is paused: {b['failed_in_row']} failed canaries in a row "
                             f"(health.toml breaker_failed_canaries = {policy.breaker}). Latest: {commit[:12]} "
                             f"on {date}: {canary._clip(why, 300)}\n\nResume it once the cause is fixed: run "
                             f"the canary-resume workflow with repo {repo} and opens {b['opens']}."))
    return {breaker_path(store, repo): _dump(b)}


def breaker_after_success(store: Store, repo: str) -> tuple[Path, str] | None:
    try:
        b = breaker(store, repo)
    except (OSError, ValueError, AttributeError):
        return None
    if b["state"] != "closed" or not b.get("failed_in_row"):
        return None
    b["failed_in_row"] = 0
    return breaker_path(store, repo), _dump(b)


def _resume_key(repo: str, opens: int) -> str:
    blob = json.dumps({"kind": "resume-canary", "repo": repo, "opens": opens}, sort_keys=True,
                      separators=(",", ":")).encode()
    return hashlib.sha256(b"qq-canary-resume/1\n" + blob).hexdigest()[:32]


def resume(store: Store, repo: str, reason: str, opens: int, actor: str = "local",
           requested_by: str = "local", at: str | None = None) -> tuple[str, str]:
    """Close the repo's open breaker. `opens` names the pause (the breaker's `opens` count), so a
    retried dispatch is a no-op and an old dispatch never resumes a later pause."""
    from qqrelease import executor
    from qqrelease.operations import Operation

    reason = canary._one_line(reason, "why the canary may run again (--reason)")
    requested_by = canary._one_line(requested_by, "who asked for the resume (--requested-by)")
    try:
        b = breaker(store, repo)
    except (OSError, ValueError, AttributeError) as e:
        raise ReleaseError(f"canary/{repo}/breaker.json is unreadable ({e}); fix it by hand") from None
    key = _resume_key(repo, opens)
    if opens != b.get("opens"):
        raise ReleaseError(f"this dispatch resumes pause {opens}, but {repo}'s breaker has opened "
                           f"{b.get('opens')} time(s): look at the breaker record and dispatch again")
    if b["state"] == "closed":
        if store.op(key) is not None:
            return "already resumed", key
        raise ReleaseError(f"{repo}'s canary is not paused")
    at = at or executor.now_iso()
    op = Operation(kind="resume-canary", repo=repo, ref=f"{canary.CHANNEL}/breaker", from_commit="",
                   to_commit="", generation=opens, reason=reason,
                   actor=f"{actor} (requested by {requested_by})", state="applied", recorded_at=at,
                   applied_at=at, key=key, mirror="skipped: no ref moves; the next canary runs again")
    b.update(state="closed", failed_in_row=0,
             resumes=b.get("resumes", []) + [{"operation": key, "at": at, "actor": actor,
                                               "requested_by": requested_by, "reason": reason}])
    store.save({store.op_path(key): op.to_json(), breaker_path(store, repo): _dump(b)},
               f"resume canary {repo} ({key[:12]})")
    return "resumed", key


def verdict(store: Store, repo: str, commit: str, days: int = 400) -> dict | None:
    """The soak verdict of the newest ship of `commit` in the repo's canary records, or None when that
    ship was never judged (a re-ship with a new artifact is not judged by an older ship's soak)."""
    d = store.root / "canary" / repo / "runs"
    for p in sorted(d.glob("*.json"), reverse=True)[:days] if d.is_dir() else []:
        try:
            rec = json.loads(p.read_text())
            where, idx = _shipped_entry(rec, commit)
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        if not where:
            continue
        entry = rec if where == "top" else rec[where][idx]
        return entry["soak"] if isinstance(entry.get("soak"), dict) else None
    return None
