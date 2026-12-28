"""V1-CFG-02: the health thresholds release acts on, read from infra-config `health.toml` and the
escalation rules from `postmortem.toml` (V1-REL-04). Release keeps no threshold of its own.

- `soak_policy`: health.toml `[canary]` soak and circuit-breaker settings (V1-REL-01). An infra-config
  pin from before these settings gives None, and the canary keeps its v0 behaviour: hold before
  promote, no soak, no breaker.
- `judge`: one health signal over a window of soak rounds. Release can measure only the CI signals
  whose measure it knows (`canary-probe`, `canary-deploy`); any other signal, a PostHog one, or a
  window with no data is `missing`, and a missing signal is never a healthy one.
- `escalation`: which events reach a person; everything else goes only into the daily report.
"""
from __future__ import annotations

from dataclasses import dataclass

from qqrelease.errors import ReleaseError

# The CI signals release measures itself, from the soak rounds it ran: the name in health.toml and
# what counts against it in one round.
MEASURED = {
    "canary-probe": "probe",     # a round whose probes did not all pass, or did not run at all
    "canary-deploy": "deploy",   # a round whose deployment did not come up
}
ESCALATION_KINDS = ("paused-pipeline", "failed-rollback", "untested-canary", "p0-record", "p1-record",
                    "approval-waiting", "postmortem-review")


@dataclass(frozen=True)
class SoakPolicy:
    minutes: int
    interval_minutes: int
    signals: tuple[str, ...]
    on_failure: str          # "rollback" or "hold"
    breaker: int             # failed canaries in a row that pause the repo's canary

    @property
    def rounds(self) -> int:
        """Probe rounds a full soak runs: one at the start, then one per interval to the end."""
        return self.minutes // self.interval_minutes + 1


def soak_policy(cfg: dict) -> SoakPolicy | None:
    c = cfg.get("health", {}).get("canary", {})
    keys = ("soak_minutes", "soak_probe_interval_minutes", "soak_signals", "on_soak_failure",
            "breaker_failed_canaries")
    present = [k for k in keys if k in c]
    if not present:
        return None
    if len(present) != len(keys):
        raise ReleaseError("health.toml [canary] sets only some soak settings ("
                           + ", ".join(present) + "): refusing to guess the rest")
    p = SoakPolicy(int(c["soak_minutes"]), int(c["soak_probe_interval_minutes"]),
                   tuple(str(s) for s in c["soak_signals"]), str(c["on_soak_failure"]),
                   int(c["breaker_failed_canaries"]))
    if p.minutes < 1 or p.interval_minutes < 1 or p.interval_minutes > p.minutes or p.breaker < 1:
        raise ReleaseError(f"health.toml [canary] soak settings out of range: {p}")
    if p.on_failure not in ("rollback", "hold"):
        raise ReleaseError(f"health.toml [canary] on_soak_failure = {p.on_failure!r} is not rollback or hold")
    if not p.signals:
        raise ReleaseError("health.toml [canary] soak_signals is empty: a soak must judge something")
    return p


def signal(cfg: dict, name: str) -> dict | None:
    return next((s for s in cfg.get("health", {}).get("signal", []) if s.get("name") == name), None)


def judge(cfg: dict, name: str, repo: str, rounds: list[dict]) -> tuple[str, str]:
    """Judge health signal `name` for `repo` over soak `rounds` ([{deploy_ok, probe_ok, ran}]).

    Returns ("pass" | "fail" | "missing", detail)."""
    s = signal(cfg, name)
    if s is None:
        return "missing", f"{name}: not a health.toml signal"
    if repo not in s.get("repos", []):
        return "missing", f"{name}: health.toml does not apply it to {repo}"
    if s.get("source") != "ci" or name not in MEASURED:
        return "missing", f"{name}: release cannot measure a {s.get('source')!r} signal yet (missing signal: hold)"
    if s.get("compare") != "absolute" or "max_value" not in s:
        return "missing", f"{name}: only absolute thresholds can be judged over a soak"
    if not rounds:
        return "missing", f"{name}: no soak round ran (missing signal)"
    ran = [r for r in rounds if r.get("ran")]
    what = MEASURED[name]
    # A probe that never ran (the deployment did not come up, or no deployment at all) is not a
    # passed probe: canary-probe counts every round that ran without passing its probes, so a canary
    # that is down outright fails it.
    if what == "deploy":
        bad = sum(1 for r in ran if not r.get("deploy_ok"))
    else:
        bad = sum(1 for r in ran if not r.get("probe_ok"))
    limit = s["max_value"]
    if bad > limit:
        # Proven failures win over missing rounds: rounds that did not run cannot undo them.
        return "fail", f"{name}: {bad} of {len(rounds)} rounds failed (health.toml allows {limit:g})"
    if len(ran) < len(rounds):
        return "missing", (f"{name}: {len(rounds) - len(ran)} of {len(rounds)} soak rounds did not run "
                           f"(missing signal; {bad} of those that ran failed)")
    return "pass", f"{name}: {bad} of {len(rounds)} rounds failed (allowed {limit:g})"


def escalation(cfg: dict) -> dict | None:
    """postmortem.toml [escalation], or None on an infra-config pin from before it (nothing is filed)."""
    e = cfg.get("postmortem", {}).get("escalation")
    if not e:
        return None
    kinds = [str(k) for k in e.get("to_human", [])]
    unknown = sorted(set(kinds) - set(ESCALATION_KINDS))
    if unknown or not e.get("label"):
        raise ReleaseError(f"postmortem.toml [escalation] is not one release reads (unknown: {unknown})")
    return {"label": str(e["label"]), "to_human": kinds,
            "notify": [str(n) for n in e.get("notify", [])]}


def reaches_human(cfg: dict, kind: str) -> bool:
    e = escalation(cfg)
    return e is not None and kind in e["to_human"]
