#!/usr/bin/env python3
"""Routing-quality aggregates for the shadow router, scoped to one generation and one engine.

What this answers
-----------------
The shadow telemetry records what the decision engine recommended (``route``) and what the
router policy would have executed (``would_execute``). Those are two different things, and
the gap between them is the policy's own decision, not the service's:

* ``DIRECT_ROUTE_DISTRIBUTION`` — routes the selected engine recommended
* ``POLICY_WOULD_EXECUTE`` — the route the router policy would have used, given its
  confidence and margin gates and the routes this deployment declares as available

Override reasons are **not** inferred from field names. The frozen policy functions
(``router.shadow._preferred_route`` / ``_executable_route``) are imported from a runtime root
and replayed on each recorded decision, with the thresholds the caller states. The replay is
also checked against what the deployment actually recorded (``POLICY_REPLAY_FIDELITY``), so a
taxonomy that no longer matches production shows up instead of being trusted.

Generation separation is mandatory
----------------------------------
Legacy and canonical records disagree on the meaning of ``would_execute`` and on how route
availability is resolved, so routing-policy figures are always reported for exactly one
deployment generation and one known decision engine. The default engine is JEV;
use ``--engine`` to select another. ``--generation all``, ``--engine all`` and
``--engine unknown`` report record counts only.

This tool writes nothing. It never opens the production database for writing, never touches a
counter file, and refuses a ``--json`` destination inside the deployment's own directories.
No prompt, dossier, turn identifier, session identifier or tool argument is ever printed;
correlations are hashed and only aggregates leave the process.
"""
from __future__ import annotations

import argparse
import collections
import datetime
import glob
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import statistics
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

FEATURES = ["coding", "debugging", "research", "tool_use", "shell", "long_context",
            "destructive_action", "production_change"]
CONF_THRESHOLDS = [0.55, 0.60, 0.65, 0.70, 0.75]
MARGIN_THRESHOLDS = [0.10, 0.15, 0.20, 0.30]
QUANTILES = (0.10, 0.25, 0.50, 0.75, 0.90, 0.95)
_SCORE_KINDS = {"jev": "provider", "deepseek_flash": "self_report", "rules": "heuristic", "local": "self_report"}
_ROUTE_LABELS = ("deepseek_flash", "mimo_pro")
_PRIVACY_FALLBACK = "LOCAL_PRIVACY_FALLBACK"
_MODEL_LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_DAY_LABEL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


# --------------------------------------------------------------------------- helpers
def _load_sibling(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {filename}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_records(logdir: pathlib.Path):
    recs = []
    for p in sorted(logdir.glob("shadow-*.jsonl")):
        day = p.stem.removeprefix("shadow-")
        try:
            day = datetime.date.fromisoformat(day).isoformat() if _DAY_LABEL.fullmatch(day) else "unknown"
        except ValueError:
            day = "unknown"
        for line in p.read_text(errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(r, dict):
                continue
            r["_day"] = day
            recs.append(r)
    return recs


def quantiles(values, qs=QUANTILES):
    xs = sorted(float(v) for v in values)
    if not xs:
        return {f"p{int(q*100)}": None for q in qs}
    if len(xs) == 1:
        return {f"p{int(q*100)}": round(xs[0], 4) for q in qs}
    out = {}
    for q in qs:
        k = (len(xs) - 1) * q
        lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
        out[f"p{int(q*100)}"] = round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 4)
    return out


def margin_of(rec):
    a, b = rec.get("p_deepseek"), rec.get("p_mimo")
    return None if a is None or b is None else round(abs(float(a) - float(b)), 4)


def decision_of(rec):
    """Rebuild the decision dict the policy saw, from content-free recorded fields."""
    choice = rec.get("route")
    if isinstance(choice, str) and choice.startswith("ERROR:"):
        choice = None
    probs = {}
    if rec.get("p_deepseek") is not None:
        probs["deepseek_flash"] = rec["p_deepseek"]
    if rec.get("p_mimo") is not None:
        probs["mimo_pro"] = rec["p_mimo"]
    return {"ok": bool(rec.get("success")), "confidence": rec.get("confidence") or 0.0,
            "probabilities": probs, "choice": choice, "error": rec.get("error")}


def session_key(rec: dict) -> str:
    """The session a record belongs to. ``turn_id`` is ``<session>:<turn>[:<attempt>]``; the
    session is everything before the first separator, so consecutive turns of one conversation
    are recognised as consecutive (the same rule the telemetry reader uses)."""
    tid = str(rec.get("turn_id") or rec.get("session_id") or "")
    return tid.split(":")[0]


# --------------------------------------------------------------------------- policy replay
class Policy:
    """The frozen router policy, imported from a runtime root and replayed."""

    def __init__(self, runtime_root: pathlib.Path, conf: float, margin: float,
                 available: tuple | None):
        sys.path.insert(0, str(runtime_root))
        package_dir = runtime_root / "router"
        pkg_spec = importlib.util.spec_from_file_location(
            "rq_router", package_dir / "__init__.py", submodule_search_locations=[str(package_dir)])
        spec = importlib.util.spec_from_file_location("rq_router.shadow", package_dir / "shadow.py")
        if pkg_spec is None or spec is None or pkg_spec.loader is None or spec.loader is None:
            raise RuntimeError("policy module not found")
        pkg = importlib.util.module_from_spec(pkg_spec)
        shadow = importlib.util.module_from_spec(spec)
        sys.modules["rq_router"] = pkg
        pkg_spec.loader.exec_module(pkg)
        sys.modules["rq_router.shadow"] = shadow
        spec.loader.exec_module(shadow)
        self.shadow = shadow
        self.config = shadow.config
        self.conf_default = conf
        self.margin_default = margin
        self.available = available
        self.source_digest = hashlib.sha256(
            (runtime_root / "router" / "shadow.py").read_bytes()).hexdigest()[:16]

    def replay(self, decision, conf=None, margin=None, available=None):
        conf = self.conf_default if conf is None else conf
        margin = self.margin_default if margin is None else margin
        if available is not None:
            avail = tuple(available)
        elif self.available is not None:
            avail = tuple(self.available)
        else:
            avail = tuple(self.shadow.config.available_routes())
        oc, om = self.config.min_confidence, self.config.min_margin
        oa = self.shadow.config.available_routes
        self.config.min_confidence = lambda: conf
        self.config.min_margin = lambda: margin
        self.shadow.config.available_routes = lambda: tuple(avail)
        try:
            preferred = self.shadow._preferred_route(decision)
            return preferred, self.shadow._executable_route(preferred)
        finally:
            self.config.min_confidence, self.config.min_margin = oc, om
            self.shadow.config.available_routes = oa


def override_reason(decision, preferred, policy, *, conf_threshold, margin_threshold):
    """Classify DIRECT != POLICY through the canonical code path, never through a name guess."""
    if not decision.get("ok"):
        return "FAIL_CLOSED_ESCALATION" if policy != decision.get("choice") else "FAIL_CLOSED"
    probs = sorted((decision.get("probabilities") or {}).values(), reverse=True)
    p1 = probs[0] if probs else 0.0
    p2 = probs[1] if len(probs) > 1 else 0.0
    low_conf = (decision.get("confidence") or 0.0) < conf_threshold
    low_margin = (p1 - p2) < margin_threshold
    unavailable = preferred != policy
    if low_conf and low_margin:
        base = "CONFIDENCE_AND_MARGIN_ESCALATION"
    elif low_conf:
        base = "LOW_CONFIDENCE_ESCALATION"
    elif low_margin:
        base = "LOW_MARGIN_ESCALATION"
    else:
        base = "ROUTE_UNAVAILABLE"
    return "ROUTE_UNAVAILABLE_AFTER_ESCALATION" if (unavailable and base != "ROUTE_UNAVAILABLE") else base


def reason_class(reason: str) -> str:
    if reason.startswith("LOW_CONFIDENCE_ESCALATION"):
        return "LOW_CONFIDENCE_ONLY"
    if reason.startswith("LOW_MARGIN_ESCALATION"):
        return "LOW_MARGIN_ONLY"
    if reason.startswith("CONFIDENCE_AND_MARGIN"):
        return "BOTH"
    return reason


# --------------------------------------------------------------------------- analysis
def _metric(value, maximum):
    return value if type(value) in (int, float) and 0 <= value <= maximum else None


def _model_label(rec, engine):
    value = rec.get("decision_model")
    if value is None and engine == "jev":
        value = rec.get("jev_model")
    return value if isinstance(value, str) and _MODEL_LABEL.fullmatch(value) else "unknown"


def cohort(recs, generation, sources, shadow_stats, engine="jev"):
    """Use real human turns from exactly one deployment generation and one engine."""
    out = []
    selected = [r for r in recs if shadow_stats.generation_of(r) == generation
                and shadow_stats.decision_engine(r) == engine]
    counts = collections.Counter(r["turn_id"] for r in selected if isinstance(r.get("turn_id"), str))
    for r in selected:
        if not shadow_stats.is_feishu_shadow(r, sources):
            continue
        row = dict(r)
        row["_duplicate"] = counts[r["turn_id"]] > 1
        expected = _SCORE_KINDS[engine]
        score_compatible = row.get("score_kind", expected) == expected
        for field in ("confidence", "p_deepseek", "p_mimo"):
            row[field] = _metric(row.get(field), 1) if score_compatible else None
        if row.get("would_execute") not in _ROUTE_LABELS:
            row["would_execute"] = None
        out.append(row)
    return out


def analyse(rows, policy, conf_threshold, margin_threshold, generation, with_sensitivity,
            with_features, with_longitudinal, engine="jev"):
    score_kind = _SCORE_KINDS[engine]
    duplicates = [r for r in rows if r.get("_duplicate")]
    rows = [r for r in rows if not r.get("_duplicate")]
    attempts = [r for r in rows if r.get("route") != _PRIVACY_FALLBACK]
    succeeded = [r for r in attempts if r.get("success") is True and r.get("route") in _ROUTE_LABELS]
    scored = [r for r in succeeded if r.get("score_kind", score_kind) == score_kind]
    timeouts = sum(1 for r in attempts if r.get("success") is not True
                   and "timeout" in str(r.get("error") or "").lower())
    errors = len(attempts) - len(succeeded) - timeouts
    lat = [v for r in attempts if (v := _metric(r.get("latency_ms"), 2**53 - 1)) is not None]
    models = dict(collections.Counter(_model_label(r, engine) for r in attempts))
    latency = {"n": len(lat), "mean": round(statistics.fmean(lat), 1) if lat else None, **quantiles(lat)}

    days = collections.Counter(r["_day"] for r in rows)
    undated = days.pop("unknown", 0)
    res = {
        "GENERATION": generation,
        "DECISION_ENGINE": engine,
        "SCORE_KIND": score_kind,
        "HUMAN_TURNS": len(rows),
        "DUPLICATE_SHADOW_ROWS_EXCLUDED": len(duplicates),
        "DECISION_ATTEMPTS": len(attempts),
        "PRIVACY_FALLBACKS": len(rows) - len(attempts),
        "SAMPLE_DAYS": len(days),
        "DAYS": sorted(days),
        "UNDATED_TURNS": undated,
        "DAY_CONCENTRATION": round(max(days.values()) / len(rows), 4) if rows and not undated else None,
        "SUCCESSFUL_DECISIONS": len(succeeded),
        "DECISION_TIMEOUTS": timeouts,
        "DECISION_ERRORS": errors,
        "DECISION_LATENCY_MS": latency,
        "DECISION_MODEL_DISTRIBUTION": models,
    }
    if engine == "jev":
        res.update(SUCCESSFUL_JEV_DECISIONS=len(succeeded), JEV_TIMEOUTS=timeouts, JEV_ERRORS=errors,
                   JEV_LATENCY_MS=latency, JEV_RESOLVED_VERSION=models)

    direct = collections.Counter(r["route"] for r in succeeded)
    policy_dist = collections.Counter(r.get("would_execute") for r in succeeded)
    res["DIRECT_ROUTE_DISTRIBUTION"] = {(k or "null"): v for k, v in direct.items()}
    res["POLICY_ROUTE_DISTRIBUTION"] = {(k or "null"): v for k, v in policy_dist.items()}
    matrix = collections.Counter((r["route"], r.get("would_execute") or "null") for r in succeeded)
    res["DIRECT_TO_POLICY_MATRIX"] = {f"{a} -> {b}": v for (a, b), v in sorted(matrix.items())}

    reasons = collections.Counter()
    escalation = collections.Counter()
    overrides = replay_matches = replayed = 0
    for r in scored:
        d = decision_of(r)
        preferred, policy_route = policy.replay(d)
        replayed += 1
        if (policy_route or None) == (r.get("would_execute") or None):
            replay_matches += 1
        if (r.get("route") or None) != (policy_route or None):
            overrides += 1
            reason = override_reason(d, preferred, policy_route,
                                     conf_threshold=conf_threshold, margin_threshold=margin_threshold)
            reasons[reason] += 1
            if r.get("route") == "deepseek_flash" and policy_route == "mimo_pro":
                escalation[reason_class(reason)] += 1
    res["POLICY_OVERRIDE_COUNT"] = overrides
    res["POLICY_OVERRIDE_RATE"] = round(overrides / replayed, 4) if replayed else None
    res["OVERRIDE_REASON_COUNTS"] = dict(reasons)
    res["DEEPSEEK_TO_MIMO_OVERRIDE"] = {"total": sum(escalation.values()), "breakdown": dict(escalation)}
    res["POLICY_REPLAY_FIDELITY"] = {
        "replayed": replayed,
        "matches_recorded_would_execute": replay_matches,
        "fidelity": round(replay_matches / replayed, 4) if replayed else None,
        "note": "below 1.0 means the replay (thresholds / availability / code) differs from what "
                "produced the records; treat the override taxonomy as approximate then",
    }

    confs = [r["confidence"] for r in scored if r.get("confidence") is not None]
    margins = [m for m in (margin_of(r) for r in scored) if m is not None]
    res["CONFIDENCE_DISTRIBUTION"] = {"n": len(confs), **quantiles(confs)}
    res["MARGIN_DISTRIBUTION"] = {"n": len(margins), **quantiles(margins)}
    if confs:
        res["CONFIDENCE_VALUES"] = sorted(round(float(c), 4) for c in confs)
    res["CONFIDENCE_BINS"] = bin_counts(confs, [(None, 0.50), (0.50, 0.60), (0.60, 0.65), (0.65, 0.75),
                                                (0.75, 0.90), (0.90, None)],
                                        ["<0.50", "0.50-<0.60", "0.60-<0.65", "0.65-<0.75", "0.75-<0.90", ">=0.90"])
    res["MARGIN_BINS"] = bin_counts(margins, [(None, 0.10), (0.10, 0.15), (0.15, 0.30), (0.30, 0.50), (0.50, None)],
                                    ["<0.10", "0.10-<0.15", "0.15-<0.30", "0.30-<0.50", ">=0.50"])
    res["NEAR_THRESHOLD_DEFINITION"] = (f"successful decisions with |confidence-{conf_threshold}| < 0.05 "
                                        f"OR |margin-{margin_threshold}| < 0.05")
    res["NEAR_THRESHOLD_COUNT"] = sum(
        1 for r in scored
        if (r.get("confidence") is not None
            and round(abs(float(r["confidence"]) - conf_threshold), 6) < 0.05)
        or (margin_of(r) is not None
            and round(abs(margin_of(r) - margin_threshold), 6) < 0.05))

    if with_sensitivity:
        res["POLICY_SENSITIVITY_TABLE"] = sensitivity(policy, scored)

    if with_features:
        res["TASK_FEATURE_BREAKDOWN"] = feature_breakdown(succeeded)
        res["TASK_FEATURE_MULTILABEL"] = True

    if with_longitudinal:
        res.update(longitudinal(attempts, {session_key(r) for r in duplicates}))

    res["QUALITY_GROUND_TRUTH_AVAILABLE"] = "NO"
    res["QUALITY_GROUND_TRUTH_NOTE"] = ("confidence, margin, task features and would_execute are model "
                                        "signals, not correctness labels; the telemetry carries no outcome "
                                        "that says whether the chosen route actually performed better")
    return res


def bin_counts(values, edges, labels):
    c = collections.Counter()
    for v in values:
        v = float(v)
        for (lo, hi), lab in zip(edges, labels):
            if (lo is None or v >= lo) and (hi is None or v < hi):
                c[lab] += 1
                break
    return {lab: c.get(lab, 0) for lab in labels}


def sensitivity(policy, succ):
    table = []
    for ct in CONF_THRESHOLDS:
        for mt in MARGIN_THRESHOLDS:
            dist = collections.Counter()
            ov = esc = 0
            for r in succ:
                _, pol = policy.replay(decision_of(r), conf=ct, margin=mt)
                dist[pol or "null"] += 1
                if (pol or None) != (r.get("route") or None):
                    ov += 1
                if r.get("route") == "deepseek_flash" and pol == "mimo_pro":
                    esc += 1
            n = len(succ) or 1
            table.append({"confidence_threshold": ct, "margin_threshold": mt,
                          "deepseek_share": round(dist.get("deepseek_flash", 0) / n, 4),
                          "mimo_share": round(dist.get("mimo_pro", 0) / n, 4),
                          "null_share": round(dist.get("null", 0) / n, 4),
                          "override_rate": round(ov / n, 4),
                          "deepseek_to_mimo_escalation_rate": round(esc / n, 4)})
    return table


def feature_breakdown(succ):
    out = {}
    for f in FEATURES:
        sub = [r for r in succ if r.get(f)]
        if not sub:
            out[f] = {"sample_count": 0}
            continue
        dd = collections.Counter(r.get("would_execute") or "null" for r in sub)
        dr = collections.Counter(r.get("route") or "null" for r in sub)
        n = len(sub)
        out[f] = {"sample_count": n,
                  "direct_share_deepseek": round(dr.get("deepseek_flash", 0) / n, 4),
                  "direct_share_mimo": round(dr.get("mimo_pro", 0) / n, 4),
                  "policy_share_deepseek": round(dd.get("deepseek_flash", 0) / n, 4),
                  "policy_share_mimo": round(dd.get("mimo_pro", 0) / n, 4),
                  "policy_share_null": round(dd.get("null", 0) / n, 4),
                  "override_rate": round(sum(1 for r in sub if (r.get("route") or None) != (r.get("would_execute") or None)) / n, 4),
                  "median_confidence": quantiles([r["confidence"] for r in sub if r.get("confidence") is not None])["p50"],
                  "median_margin": quantiles([m for m in (margin_of(r) for r in sub) if m is not None])["p50"],
                  "timeout_rate": round(sum(1 for r in sub if not r.get("success")) / n, 4)}
    return out


def longitudinal(rows, ambiguous_sessions=()):
    """Only compare ordered, observed attempts. Never emit identifiers or timestamps."""
    sess = collections.defaultdict(list)
    unordered = set(ambiguous_sessions)
    for r in rows:
        sid = session_key(r)
        stamp = r.get("timestamp")
        try:
            instant = datetime.datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
        except ValueError:
            instant = None
        if instant is None or instant.tzinfo is None:
            unordered.add(sid)
        sess[sid].append((instant, r))
    sizes = collections.Counter(len(v) for v in sess.values())
    trans = collections.Counter()
    conf_d, margin_d = [], []
    flips = pairs = 0
    ordered_lengths = []
    for sid, observations in sess.items():
        if sid in unordered or len({t for t, _ in observations}) != len(observations):
            continue
        ordered_lengths.append(len(observations))
        rs = [r for _, r in sorted(observations, key=lambda item: item[0])]
        for a, b in zip(rs, rs[1:]):
            pairs += 1
            pa, pb = a.get("would_execute") or "null", b.get("would_execute") or "null"
            trans[f"{pa} -> {pb}"] += 1
            if pa != pb:
                flips += 1
            if a.get("confidence") is not None and b.get("confidence") is not None:
                conf_d.append(abs(float(a["confidence"]) - float(b["confidence"])))
            ma, mb = margin_of(a), margin_of(b)
            if ma is not None and mb is not None:
                margin_d.append(abs(ma - mb))
    return {
        "SESSIONS_OBSERVED": len(sess),
        "UNORDERED_SESSIONS": len(sess) - len(ordered_lengths),
        "TURNS_PER_SESSION_DISTRIBUTION": {str(k): v for k, v in sorted(sizes.items())},
        "CONSECUTIVE_TURN_PAIRS": pairs,
        "POLICY_ROUTE_TRANSITION_MATRIX": dict(trans),
        "POLICY_ROUTE_FLIP_RATE": round(flips / pairs, 4) if pairs else None,
        "CONFIDENCE_VOLATILITY_MEDIAN": quantiles(conf_d)["p50"],
        "MARGIN_VOLATILITY_MEDIAN": quantiles(margin_d)["p50"],
        "LONGITUDINAL_SAMPLE": ("AVAILABLE" if len(ordered_lengths) >= 5 and max(ordered_lengths) >= 3
                                else "INSUFFICIENT"),
        "LONGITUDINAL_NOTE": "Ordered observed attempts only. Missing turns are possible. Availability "
                             "does not establish routing readiness.",
    }


# --------------------------------------------------------------------------- signals
def outcome_correlation(path: pathlib.Path, cohort_out: dict, generation: str) -> dict:
    """Pair the routing cohort with a privacy-safe outcome aggregate, read only.

    The pair is deliberately weak, because the historical data is weak: struggle values are not
    exactly attributable to a turn outside the single-turn subset, so this view reports join
    coverage and attribution quality next to the routing distribution instead of inventing a
    per-turn correlation that the data cannot support.
    """
    try:
        agg = json.loads(path.read_text())
    except Exception as exc:
        return {"status": "OUTCOME_AGGREGATE_UNREADABLE", "error": str(exc)}
    coverage = (agg.get("HISTORICAL_OUTCOME_JOIN_COVERAGE") or {}).get(generation) or {}
    structure = agg.get("STRUGGLE_STRUCTURE") or {}
    prospective = agg.get("PROSPECTIVE_OUTCOME_TELEMETRY") or {}
    prospective_gen = (prospective.get("PER_GENERATION") or {}).get(generation) or {}
    conf_buckets = (cohort_out.get("CONFIDENCE") or {}).get("distribution") \
        or (cohort_out.get("CONFIDENCE_DISTRIBUTION") or {})
    return {
        "status": "READ_ONLY_VIEW",
        "CORRELATION_NOT_CAUSATION": "YES",
        "generation": generation,
        "routing_confidence_distribution": conf_buckets,
        "outcome_join_coverage": {k: v for k, v in coverage.items() if k != "PER_SIGNAL"},
        "outcome_per_signal_join": coverage.get("PER_SIGNAL"),
        "hard_struggle_signal_available": structure.get("HARD_STRUGGLE_SIGNAL_AVAILABLE"),
        "soft_struggle_features": [f.get("signal") for f in
                                   (structure.get("SOFT_STRUGGLE_FEATURES") or [])],
        "single_turn_session_subset": structure.get("SINGLE_TURN_SESSION_SUBSET"),
        # Structural outcome features, when a future deployment has recorded them. These are
        # request counts, durations and token buckets per turn — never a verdict about routing.
        # Exact and partially attributed turns are never merged into one number.
        "prospective_structural_outcomes": {
            "available": bool(prospective_gen),
            "terminal_coverage": {k: prospective_gen.get(k) for k in
                                  ("ADMITTED_SHADOW_TURNS", "TERMINAL_OUTCOMES",
                                   "MATCHED_TERMINAL_OUTCOMES", "MISSING_TERMINAL_OUTCOMES",
                                   "UNMATCHED_TERMINAL_OUTCOMES", "MISSING_TERMINAL_IS_SUCCESS")},
            "matched_count_is_never_len_all_rows": "YES",
            "duration_semantic": prospective_gen.get("DURATION_SEMANTIC"),
            "structural_metrics_by_attribution_quality":
                prospective_gen.get("metrics_by_attribution_quality"),
            "exact_and_partial_mixing_forbidden":
                prospective_gen.get("EXACT_AND_PARTIAL_MIXING_FORBIDDEN"),
            "note": "structural execution facts only; they cannot rank two models, and a "
                    "PARTIAL_PROSPECTIVE turn may never be pooled with an EXACT one",
        },
        "selection_bias": "the single-turn session subset is biased and exploratory only",
        "what_this_cannot_say": [
            "that the executing model struggled on a given turn, unless the turn sits in the "
            "single-turn subset",
            "that the other model would have performed better: no counterfactual exists",
            "that the router policy is right or wrong: no ground truth exists",
        ],
    }


def signal_inventory(db_path: pathlib.Path) -> dict:
    """Probe which outcome/context/cache signals already exist (schema level, read only)."""
    import sqlite3
    res = {"STATE_DB_PRESENT": db_path.exists(), "SIGNALS": []}
    cols = {}
    if db_path.exists():
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for t in ("sessions", "session_model_usage", "messages"):
                cols[t] = {c[1] for c in con.execute(f"PRAGMA table_info({t})")}
            populated = {}
            for t, col, sql in (("session_model_usage", "cache_read_tokens",
                                 "select count(*) from session_model_usage where cache_read_tokens > 0"),
                                ("sessions", "input_tokens", "select count(*) from sessions where input_tokens > 0"),
                                ("messages", "token_count", "select count(*) from messages where token_count is not null")):
                try:
                    populated[f"{t}.{col}"] = con.execute(sql).fetchone()[0]
                except Exception:
                    populated[f"{t}.{col}"] = None
            res["POPULATED_ROWS"] = populated
        finally:
            con.close()

    def has(table, col):
        return col in cols.get(table, set())

    def add(name, avail, source, joinable, privacy, reliability, note=""):
        res["SIGNALS"].append({"signal": name, "available": avail, "source_class": source,
                               "joinable_to_turn": joinable, "privacy_risk": privacy,
                               "reliability": reliability, "note": note})

    add("context_size_tokens", "PARTIAL" if has("session_model_usage", "input_tokens") else "NO",
        "usage table (per session x model)", "PARTIAL", "LOW", "MEDIUM",
        "session/model totals, not a per-request context snapshot")
    add("input_tokens", "YES" if has("sessions", "input_tokens") else "NO", "sessions table",
        "PARTIAL", "LOW", "HIGH", "")
    add("output_tokens", "YES" if has("sessions", "output_tokens") else "NO", "sessions table",
        "PARTIAL", "LOW", "HIGH", "")
    add("cache_read_tokens", "YES" if has("session_model_usage", "cache_read_tokens") else "NO",
        "usage table (per session x model)", "PARTIAL", "LOW", "HIGH", "")
    add("cache_write_tokens", "YES" if has("session_model_usage", "cache_write_tokens") else "NO",
        "usage table (per session x model)", "PARTIAL", "LOW", "HIGH", "")
    add("prompt_cache_hit_miss", "PARTIAL", "derived from cache_read vs input tokens", "PARTIAL",
        "LOW", "MEDIUM", "ratio only; no explicit hit/miss flag exists")
    add("tool_call_count", "YES" if has("sessions", "tool_call_count") else "NO", "sessions table",
        "PARTIAL", "LOW", "HIGH", "")
    add("tool_error_count", "NO", "-", "NO", "LOW", "LOW",
        "tool results are message content; counting errors would require reading content")
    add("model_retry_count", "PARTIAL" if has("sessions", "api_call_count") else "NO",
        "api_call_count vs turn count", "PARTIAL", "LOW", "LOW", "")
    add("provider_retry_count", "NO", "-", "NO", "LOW", "LOW", "")
    add("turn_duration", "PARTIAL" if has("messages", "timestamp") else "NO", "message timestamps",
        "YES", "LOW", "MEDIUM", "")
    add("model_latency", "NO", "not recorded for the executing model", "NO", "LOW", "LOW",
        "the router records JEV service latency, not provider latency")
    add("final_status", "YES" if has("sessions", "end_reason") else "NO", "sessions table",
        "YES", "LOW", "HIGH", "")
    add("cancellation", "PARTIAL", "end_reason / message disposition", "PARTIAL", "LOW", "MEDIUM", "")
    add("exception", "PARTIAL", "handoff_error, compression_failure_error", "PARTIAL", "LOW", "MEDIUM", "")
    add("user_followup_timing", "YES" if has("messages", "timestamp") else "NO",
        "derived from message timestamps", "YES", "MEDIUM", "MEDIUM",
        "timing only, no content; a short gap is an ambiguous dissatisfaction proxy")
    add("per_message_token_count", "NO" if not has("messages", "token_count") else "PARTIAL",
        "messages table", "PARTIAL", "LOW", "LOW",
        "column exists but is not populated in this deployment")
    add("conversation_rewind", "PARTIAL" if has("sessions", "rewind_count") else "NO",
        "sessions table", "YES", "MEDIUM", "MEDIUM", "a rewind is a strong negative signal when present")

    res["REAL_CONTEXT_SIZE_SIGNAL_AVAILABLE"] = "PARTIAL"
    res["REAL_CONTEXT_SIZE_SIGNAL_NOTE"] = ("available as session/model token totals (input + cache read) and "
                                            "message timestamps, but there is no per-request context snapshot, "
                                            "so the router's dossier_token_estimate must not be read as the "
                                            "conversation context size")
    res["PROMPT_CACHE_SIGNAL_AVAILABLE"] = "PARTIAL"
    res["PROMPT_CACHE_SIGNAL_NOTE"] = ("cache_read_tokens / cache_write_tokens exist per session and per "
                                       "session x model with first_seen/last_seen windows, so a cache reuse "
                                       "ratio can be derived per window; there is no explicit per-turn hit/miss "
                                       "flag")
    res["OUTCOME_PROXY_CANDIDATES"] = [
        {"signal": "abnormal session end", "available_now": "YES", "semantic_meaning":
         "the session ended for a reason other than a clean finish",
         "false_positive_risk": "MEDIUM", "privacy_risk": "LOW", "use_for_quality_label": "EXPERIMENTAL"},
        {"signal": "handoff / compression failure recorded", "available_now": "YES",
         "semantic_meaning": "a runtime failure surfaced during the session",
         "false_positive_risk": "LOW", "privacy_risk": "LOW", "use_for_quality_label": "EXPERIMENTAL"},
        {"signal": "user follow-up gap after an assistant turn", "available_now": "YES",
         "semantic_meaning": "how quickly the user came back; a very short gap can mean the previous "
                             "answer did not land", "false_positive_risk": "HIGH", "privacy_risk": "MEDIUM",
         "use_for_quality_label": "EXPERIMENTAL"},
        {"signal": "tool call pressure per turn", "available_now": "PARTIAL",
         "semantic_meaning": "more tool calls for the same task can mean the model struggled",
         "false_positive_risk": "HIGH", "privacy_risk": "LOW", "use_for_quality_label": "EXPERIMENTAL"},
        {"signal": "provider retries per turn", "available_now": "PARTIAL",
         "semantic_meaning": "transport instability rather than answer quality",
         "false_positive_risk": "MEDIUM", "privacy_risk": "LOW", "use_for_quality_label": "NO"},
        {"signal": "cache reuse ratio drop", "available_now": "PARTIAL",
         "semantic_meaning": "switching models invalidates the prompt cache, so escalation has a cost that "
                             "this ratio can price", "false_positive_risk": "MEDIUM", "privacy_risk": "LOW",
         "use_for_quality_label": "NO"},
        {"signal": "conversation rewind", "available_now": "PARTIAL",
         "semantic_meaning": "the user undid the conversation", "false_positive_risk": "MEDIUM",
         "privacy_risk": "MEDIUM", "use_for_quality_label": "EXPERIMENTAL"},
        {"signal": "task-completion verdict", "available_now": "NO",
         "semantic_meaning": "whether the chosen model actually solved the task",
         "false_positive_risk": "LOW", "privacy_risk": "LOW", "use_for_quality_label": "NO"},
    ]
    return res


# --------------------------------------------------------------------------- cli
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Shadow routing-quality aggregates (read only)")
    ap.add_argument("--engine", default="jev", choices=(*_SCORE_KINDS, "all", "unknown"),
                    help="decision engine to analyse (default: jev), or all/unknown for record counts only")
    ap.add_argument("--generation", default=None,
                    help="deployment generation to analyse, or 'all' for record counts only")
    ap.add_argument("--log-dir", default=os.environ.get("JEV_LOG_DIR")
                    or str(pathlib.Path(os.environ.get("HERMES_HOME") or "/opt/data") / "logs" / "router"))
    ap.add_argument("--runtime-root", default=os.environ.get("JEV_ROUTER_ROOT")
                    or str(pathlib.Path(__file__).resolve().parents[1]))
    ap.add_argument("--confidence-threshold", type=float,
                    default=float(os.environ.get("JEV_MIN_CONFIDENCE") or 0.65))
    ap.add_argument("--margin-threshold", type=float,
                    default=float(os.environ.get("JEV_MIN_MARGIN") or 0.15))
    ap.add_argument("--available-routes", default=os.environ.get("JEV_AVAILABLE_ROUTES") or "")
    ap.add_argument("--sensitivity", action="store_true")
    ap.add_argument("--features", action="store_true")
    ap.add_argument("--longitudinal", action="store_true")
    ap.add_argument("--signals", action="store_true")
    ap.add_argument("--outcome-aggregate", default=None,
                    help="optional privacy-safe outcome-signal aggregate from tools/outcome_signals.py; "
                         "adds a correlation view without changing any other output")
    ap.add_argument("--state-db", default=os.environ.get("HERMES_STATE_DB")
                    or str(pathlib.Path(os.environ.get("HERMES_HOME") or "/opt/data") / "state.db"))
    ap.add_argument("--contamination-ledger", default=None)
    ap.add_argument("--json", default=None, help="write the aggregate JSON here (never inside the deployment)")
    args = ap.parse_args(argv)

    try:
        shadow_stats = _load_sibling("rq_shadow_stats", "shadow_stats.py")
    except Exception as exc:                       # pragma: no cover
        print(f"cannot load shadow_stats.py: {exc}", file=sys.stderr)
        return 2

    logdir = pathlib.Path(args.log_dir)
    recs = load_records(logdir)
    if not recs:
        print(f"no shadow telemetry found under {logdir.name}/", file=sys.stderr)
        return 2
    engine_counts_by_generation = collections.defaultdict(collections.Counter)
    for r in recs:
        engine_counts_by_generation[shadow_stats.generation_of(r)][shadow_stats.decision_engine(r)] += 1
    selected = recs if args.engine == "all" else [
        r for r in recs if shadow_stats.decision_engine(r) == args.engine
    ]
    gens = collections.Counter(shadow_stats.generation_of(r) for r in selected)
    configured_routes = args.available_routes.replace(",", " ").split()
    available = tuple(route for route in configured_routes if route in _ROUTE_LABELS) if configured_routes else None
    out = {"RECORDS_TOTAL": len(selected), "GENERATION_DISTRIBUTION": dict(gens),
           "DECISION_ENGINE": args.engine,
           "ENGINE_DISTRIBUTION_BY_GENERATION": {g: dict(c) for g, c in engine_counts_by_generation.items()},
           "THRESHOLDS_IN_EFFECT": {"confidence": args.confidence_threshold,
                                    "margin": args.margin_threshold,
                                    "available_routes": list(available or ())}}

    if args.generation in (None, "all"):
        out["GENERATION_SEPARATION_REQUIRED"] = True
        if args.generation is None and len(gens) == 1 and args.engine in _SCORE_KINDS:
            args.generation = next(iter(gens))
            out["ROUTING_FIGURES"] = f"single generation present; analysed {args.generation}"
    if args.generation == "all" or args.engine not in _SCORE_KINDS:
        if args.generation not in (None, "all"):
            if args.generation not in gens:
                print(f"generation not present for engine {args.engine}; found {sorted(gens)}", file=sys.stderr)
                return 2
            out["RECORDS_TOTAL"] = gens[args.generation]
            out["GENERATION_DISTRIBUTION"] = {args.generation: gens[args.generation]}
        out["ROUTING_FIGURES"] = "WITHHELD: select one known decision engine and one deployment generation"
        print(json.dumps(out, indent=2))
        return 0
    if args.generation not in gens:
        print(f"select a generation for engine {args.engine}; found {sorted(gens)}", file=sys.stderr)
        return 2

    shadow_stats.DB = args.state_db
    sources = shadow_stats.session_sources()
    rows = cohort(selected, args.generation, sources, shadow_stats, engine=args.engine)
    if not rows:
        print(f"no real human turns in generation {args.generation} for engine {args.engine}", file=sys.stderr)
        return 2

    try:
        policy = Policy(pathlib.Path(args.runtime_root), args.confidence_threshold,
                        args.margin_threshold, available)
    except Exception as exc:
        print(f"cannot replay the router policy: {exc}", file=sys.stderr)
        return 3
    out["POLICY_SOURCE"] = {"class": "immutable runtime root" if "generations" in str(args.runtime_root)
                            else "repository checkout",
                            "shadow_module_digest_16": policy.source_digest}
    out["COHORT"] = analyse(rows, policy, args.confidence_threshold, args.margin_threshold,
                            args.generation, args.sensitivity, args.features, args.longitudinal, engine=args.engine)

    if args.contamination_ledger:
        try:
            led = json.loads(pathlib.Path(args.contamination_ledger).read_text())
            out["COUNTER_CONTAMINATION"] = {
                "status": "KNOWN_SYNTHETIC_COUNTER_CONTAMINATION",
                "event_type": led.get("event_type"),
                "affected_source": led.get("affected_source"),
                "shadow_telemetry_affected": led.get("shadow_telemetry_affected"),
                "confidence": led.get("confidence"),
                "window_classification": led.get("window_classification"),
                "RECONSTRUCTED_SYNTHETIC_COUNTER_DELTA_PER_RUN": led.get("reconstruction", {}).get(
                    "synthetic_delta_per_run"),
                "REAL_REJECTION_TOTAL": "NOT_DERIVABLE (no subtraction of a synthetic delta from raw totals)",
            }
        except Exception as exc:
            out["COUNTER_CONTAMINATION"] = {"status": "LEDGER_UNREADABLE", "error": str(exc)}
    if args.signals:
        out["OUTCOME_SIGNAL_INVENTORY"] = signal_inventory(pathlib.Path(args.state_db))
    if args.outcome_aggregate:
        if args.engine == "jev" and set(engine_counts_by_generation[args.generation]) == {"jev"}:
            out["OUTCOME_CORRELATION"] = outcome_correlation(
                pathlib.Path(args.outcome_aggregate), out["COHORT"], args.generation)
        else:
            out["OUTCOME_CORRELATION"] = {
                "status": "WITHHELD_ENGINE_COVERAGE",
                "note": "the outcome aggregate has generation-level coverage without decision engine attribution",
            }

    payload = json.dumps(out, indent=2, sort_keys=True, default=str)
    if args.json:
        dest = pathlib.Path(args.json).resolve()
        forbidden = [pathlib.Path(args.log_dir).resolve(), pathlib.Path(args.runtime_root).resolve(),
                     pathlib.Path(os.environ.get("HERMES_HOME") or "/opt/data").resolve()]
        for f in forbidden:
            if f == dest or f in dest.parents:
                print(f"refusing to write inside the deployment: {dest}", file=sys.stderr)
                return 4
        dest.write_text(payload + "\n")
        print(f"aggregate written to {dest}")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
