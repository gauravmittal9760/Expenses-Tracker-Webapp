"""
SpendWise insights engine.

Pure Python (no Flask, no database, no scikit-learn), so every calculation can
be unit-tested on its own (tests/test_insights_engine.py).

All money values are in the app's BASE currency (INR); the Flask layer converts
them for display. A parameter whose name starts with "m_" is a money value the
Flask layer formats. Functions return reason CODES + numbers, never finished
English sentences, so the Flask layer can write them in the user's language.

Expense input format: {"id", "category", "amount", "date" (datetime.date), "description"}
"""

import calendar
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import date, timedelta

COMMITMENT_KINDS = ("rent", "bill", "emi", "subscription", "income", "goal")
INFLOW_KINDS = {"income"}
_VAGUE_CATEGORIES = {"", "other", "others", "misc", "miscellaneous", "uncategorized", "unknown"}


def _norm(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _month_key(d):
    return (d.year, d.month)


def _prev_month(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _median(values):
    return statistics.median(values) if values else 0.0


def _pct(new, old):
    if not old:
        return None
    return (new - old) / old * 100.0


def monthly_spend_estimate(expenses, today):
    """Average of up to the last 3 COMPLETE months with data; otherwise the
    recorded total scaled to 30 days."""
    if not expenses:
        return 0.0
    cur = _month_key(today)
    totals = defaultdict(float)
    for e in expenses:
        totals[_month_key(e["date"])] += e["amount"]
    complete = sorted((k for k in totals if k < cur), reverse=True)[:3]
    if complete:
        return sum(totals[k] for k in complete) / len(complete)
    first = min(e["date"] for e in expenses)
    days = max((today - first).days + 1, 1)
    return sum(e["amount"] for e in expenses) / days * 30.0


def average_daily_spend(expenses, today, window=30):
    start = today - timedelta(days=window - 1)
    return sum(e["amount"] for e in expenses if start <= e["date"] <= today) / window


# ------------------------------------------------- 1. explainable anomalies
def explain_anomalies(expenses, flagged_ids=None, max_items=100):
    """Reasons for each flagged expense. flagged_ids=None -> transparent
    rule-based detection (works without scikit-learn)."""
    if not expenses:
        return {}
    by_cat = defaultdict(list)
    for e in expenses:
        by_cat[e["category"]].append(e)
    all_amounts = [e["amount"] for e in expenses]
    overall_median = _median(all_amounts)
    overall_threshold = None
    if len(all_amounts) >= 8:
        q1, _, q3 = statistics.quantiles(all_amounts, n=4)
        overall_threshold = q3 + 1.5 * (q3 - q1)

    cat_month = defaultdict(lambda: defaultdict(list))
    desc_month = defaultdict(Counter)
    for e in expenses:
        cat_month[e["category"]][_month_key(e["date"])].append(e["amount"])
        nd = _norm(e["description"])
        if nd:
            desc_month[nd][_month_key(e["date"])] += 1

    flagged = None if flagged_ids is None else set(flagged_ids)
    out = {}
    for e in expenses:
        if flagged is not None and e["id"] not in flagged:
            continue
        reasons = []
        mk = _month_key(e["date"])

        peers = [x["amount"] for x in by_cat[e["category"]] if x["id"] != e["id"]]
        if len(peers) >= 3:
            med = _median(peers)
            if med > 0 and e["amount"] >= 1.5 * med:
                reasons.append({"code": "anom_cat_median", "params": {
                    "category": e["category"], "m_amount": e["amount"],
                    "pct": round((e["amount"] / med - 1) * 100), "m_median": med}})
        else:
            reasons.append({"code": "anom_no_history", "params": {"category": e["category"]}})

        if overall_threshold is not None and e["amount"] > overall_threshold:
            reasons.append({"code": "anom_overall_high", "params": {
                "m_amount": e["amount"], "m_median": overall_median}})

        months = cat_month[e["category"]]
        others = [(k, v) for k, v in months.items() if k != mk]
        if others:
            avg_total = sum(sum(v) for _, v in others) / len(others)
            avg_count = sum(len(v) for _, v in others) / len(others)
            this_total = sum(months[mk])
            if avg_total > 0 and this_total >= 1.25 * avg_total:
                extra = len(months[mk]) - int(round(avg_count))
                reasons.append({"code": "anom_month_cat", "params": {
                    "category": e["category"], "pct": round((this_total / avg_total - 1) * 100),
                    "extra": max(extra, 0)}})

        nd = _norm(e["description"])
        if nd:
            counts = desc_month[nd]
            this_n = counts.get(mk, 0)
            prior = [n for k, n in counts.items() if k != mk]
            avg_prior = sum(prior) / len(prior) if prior else 0.0
            if this_n >= 3 and (this_n >= 1.5 * avg_prior if prior else this_n >= 4):
                reasons.append({"code": "anom_freq", "params": {
                    "merchant": e["description"].strip(), "count": this_n,
                    "usual": round(avg_prior, 1)}})

        informative = [r for r in reasons if r["code"] != "anom_no_history"]
        if flagged is None and not informative:
            continue
        if reasons:
            out[e["id"]] = {"reasons": reasons, "severity": min(len(informative), 3)}
        if len(out) >= max_items:
            break
    return out


def category_month_alerts(expenses, today, min_increase=25, limit=3):
    """Categories already clearly above their usual monthly level this month."""
    cur = _month_key(today)
    cat_month = defaultdict(lambda: defaultdict(list))
    for e in expenses:
        cat_month[e["category"]][_month_key(e["date"])].append(e["amount"])
    alerts = []
    for cat, months in cat_month.items():
        if cur not in months:
            continue
        prior = [(k, v) for k, v in months.items() if k < cur]
        if not prior:
            continue
        avg_total = sum(sum(v) for _, v in prior) / len(prior)
        avg_count = sum(len(v) for _, v in prior) / len(prior)
        this_total = sum(months[cur])
        if avg_total > 0 and (this_total / avg_total - 1) * 100 >= min_increase:
            alerts.append({"code": "anom_month_cat", "params": {
                "category": cat, "pct": round((this_total / avg_total - 1) * 100),
                "extra": max(len(months[cur]) - int(round(avg_count)), 0)},
                "weight": this_total - avg_total})
    alerts.sort(key=lambda a: a["weight"], reverse=True)
    return alerts[:limit]


# ----------------------------------------------- 2. spending change explainer
def spending_change(expenses, today, top_n=5):
    """This month so far vs the SAME NUMBER OF DAYS of last month."""
    prev_y, prev_m = _prev_month(today.year, today.month)
    prev_days = calendar.monthrange(prev_y, prev_m)[1]
    elapsed = today.day
    prev_end = min(elapsed, prev_days)

    cur_rows = [e for e in expenses if e["date"].year == today.year
                and e["date"].month == today.month and e["date"] <= today]
    prev_rows = [e for e in expenses if (e["date"].year, e["date"].month) == (prev_y, prev_m)
                 and e["date"].day <= prev_end]
    cur_total = sum(e["amount"] for e in cur_rows)
    prev_total = sum(e["amount"] for e in prev_rows)
    delta = cur_total - prev_total
    pct = _pct(cur_total, prev_total)
    if pct is not None and abs(pct) < 2:
        direction = "flat"
    else:
        direction = "up" if delta > 0 else ("down" if delta < 0 else "flat")

    cur_cat, prev_cat = defaultdict(float), defaultdict(float)
    for e in cur_rows:
        cur_cat[e["category"]] += e["amount"]
    for e in prev_rows:
        prev_cat[e["category"]] += e["amount"]
    categories = []
    for c in set(cur_cat) | set(prev_cat):
        d = cur_cat[c] - prev_cat[c]
        categories.append({"category": c, "current": cur_cat[c], "previous": prev_cat[c],
                           "delta": d, "share": (d / delta * 100.0) if delta else None})
    categories.sort(key=lambda r: abs(r["delta"]), reverse=True)
    categories = categories[:top_n]

    weeks = []
    for w in range(1, (elapsed - 1) // 7 + 2):
        lo, hi = (w - 1) * 7 + 1, min(w * 7, elapsed)
        cw = sum(e["amount"] for e in cur_rows if lo <= e["date"].day <= hi)
        pw = sum(e["amount"] for e in prev_rows if lo <= e["date"].day <= min(hi, prev_end))
        weeks.append({"week": w, "current": cw, "previous": pw, "delta": cw - pw})

    lead = None
    for c in categories:
        if (delta >= 0 and c["delta"] > 0) or (delta < 0 and c["delta"] < 0):
            lead = c["category"]
            break
    pool = [e for e in cur_rows if lead is None or e["category"] == lead] or cur_rows
    top_tx = [{"id": e["id"], "category": e["category"], "description": e["description"],
               "amount": e["amount"], "date": e["date"].isoformat()}
              for e in sorted(pool, key=lambda r: r["amount"], reverse=True)[:top_n]]
    return {
        "has_data": bool(cur_rows or prev_rows), "comparable": prev_total > 0,
        "elapsed_days": elapsed, "current_total": cur_total, "previous_total": prev_total,
        "delta": delta, "pct": pct, "direction": direction, "categories": categories,
        "weeks": weeks, "top_transactions": top_tx, "lead_category": lead,
        "lead_share": next((c["share"] for c in categories if c["category"] == lead), None),
    }


# ------------------------------------------------------ 3. data-quality score
def data_quality(expenses, today, window=90):
    """Completeness/reliability of the data and forecast confidence.
    Heuristic weights: completeness 40, duplicates 20, descriptions 15,
    categories 15, volume 10."""
    n = len(expenses)
    if n == 0:
        return {"has_data": False, "score": 0, "grade": "low", "confidence": "low",
                "limitations": [{"code": "dq_no_data", "params": {}}], "n": 0}
    first = min(e["date"] for e in expenses)
    history_days = max((today - first).days + 1, 1)
    start = max(first, today - timedelta(days=window - 1))
    days = (today - start).days + 1
    in_window = [e for e in expenses if start <= e["date"] <= today]
    recorded = {e["date"] for e in in_window}
    missing_days = days - len(recorded)
    recorded_ratio = len(recorded) / days if days else 0.0

    gaps, run_start, run_len = [], None, 0
    for i in range(days):
        d = start + timedelta(days=i)
        if d not in recorded:
            run_start = run_start or d
            run_len += 1
        else:
            if run_len >= 3:
                gaps.append({"start": run_start.isoformat(),
                             "end": (d - timedelta(days=1)).isoformat(), "days": run_len})
            run_start, run_len = None, 0
    if run_len >= 3:
        gaps.append({"start": run_start.isoformat(), "end": today.isoformat(), "days": run_len})
    gaps.sort(key=lambda g: g["days"], reverse=True)

    groups = Counter((e["date"], round(e["amount"], 2), _norm(e["category"]), _norm(e["description"]))
                     for e in expenses)
    duplicate_entries = sum(c - 1 for c in groups.values() if c > 1)
    duplicate_groups = [{"date": k[0].isoformat(), "amount": k[1], "category": k[2],
                         "description": k[3], "count": c} for k, c in groups.items() if c > 1]
    duplicate_groups.sort(key=lambda g: g["count"], reverse=True)

    no_desc = sum(1 for e in expenses if not (e["description"] or "").strip())
    total_amount = sum(e["amount"] for e in expenses)
    vague_amount = sum(e["amount"] for e in expenses if _norm(e["category"]) in _VAGUE_CATEGORIES)
    vague_share = vague_amount / total_amount if total_amount else 0.0

    completeness = min(1.0, recorded_ratio / 0.6) * 100
    dup_score = 100 - min(100.0, duplicate_entries / n * 100 * 5)
    desc_score = (1 - no_desc / n) * 100
    cat_score = (1 - min(1.0, vague_share * 2)) * 100
    volume = (min(1.0, n / 30) * 0.5 + min(1.0, history_days / 60) * 0.5) * 100
    score = round(completeness * 0.40 + dup_score * 0.20 + desc_score * 0.15
                  + cat_score * 0.15 + volume * 0.10)
    grade = "good" if score >= 80 else ("fair" if score >= 60 else "low")

    if history_days >= 60 and n >= 40 and recorded_ratio >= 0.5:
        confidence = "high"
    elif history_days >= 30 and n >= 15:
        confidence = "medium"
    else:
        confidence = "low"

    lim = []
    if history_days < 60:
        lim.append({"code": "dq_short_history", "params": {"days": history_days}})
    if n < 30:
        lim.append({"code": "dq_few_tx", "params": {"n": n}})
    if missing_days > 0 and recorded_ratio < 0.5:
        lim.append({"code": "dq_gaps", "params": {"missing": missing_days, "days": days}})
    if duplicate_entries:
        lim.append({"code": "dq_dups", "params": {"n": duplicate_entries}})
    if no_desc:
        lim.append({"code": "dq_nodesc", "params": {"n": no_desc}})
    if vague_share >= 0.2:
        lim.append({"code": "dq_other", "params": {"pct": round(vague_share * 100)}})
    if not lim:
        lim.append({"code": "dq_good", "params": {}})
    return {
        "has_data": True, "n": n, "score": score, "grade": grade, "confidence": confidence,
        "history_days": history_days, "window_days": days, "recorded_days": len(recorded),
        "missing_days": missing_days, "completeness_pct": round(recorded_ratio * 100),
        "gaps": gaps[:3], "duplicate_entries": duplicate_entries,
        "duplicate_groups": duplicate_groups[:5], "no_description": no_desc,
        "vague_pct": round(vague_share * 100),
        "sub": {"completeness": round(completeness), "duplicates": round(dup_score),
                "descriptions": round(desc_score), "categories": round(cat_score),
                "volume": round(volume)},
        "limitations": lim,
    }


# ------------------------------------------------------ 4. what-if simulator
def _simulate(balance, income, spend, cut, extra, delay, horizon):
    bal, series = balance, []
    eff_spend = max(spend - cut, 0.0)
    for month in range(1, horizon + 1):
        inc = 0.0 if month <= delay else income
        bal += inc - eff_spend - (extra if month == 1 else 0.0)
        series.append(bal)
    lowest = min(series) if series else balance
    return {"series": series, "end_balance": series[-1] if series else balance,
            "lowest": lowest, "lowest_month": series.index(lowest) + 1 if series else 0,
            "negative_month": next((i + 1 for i, b in enumerate(series) if b < 0), None),
            "monthly_surplus": income - eff_spend}


def _goal_eta(remaining, surplus, extra, delay):
    need = remaining + extra
    if need <= 0:
        return 0
    if surplus <= 0:
        return None
    return int(math.ceil(need / surplus)) + delay


def what_if(balance, monthly_income, monthly_spend, goals, cut=0.0, extra=0.0,
            delay=0, horizon=6):
    """Current path plus one column per scenario filled in (and a combined
    column when two or more are active). goals: [{"name","target","saved"}]."""
    horizon = max(1, min(int(horizon), 24))
    delay = max(0, min(int(delay), 12))
    cut, extra = max(float(cut), 0.0), max(float(extra), 0.0)
    defs = [("base", 0.0, 0.0, 0)]
    if cut > 0:
        defs.append(("cut", cut, 0.0, 0))
    if extra > 0:
        defs.append(("extra", 0.0, extra, 0))
    if delay > 0:
        defs.append(("delay", 0.0, 0.0, delay))
    if sum(1 for k in (cut > 0, extra > 0, delay > 0) if k) >= 2:
        defs.append(("combo", cut, extra, delay))

    columns, base = [], None
    for key, c, x, d in defs:
        sim = _simulate(balance, monthly_income, monthly_spend, c, x, d, horizon)
        goal_rows = []
        for g in goals:
            remaining = max(g["target"] - g["saved"], 0.0)
            goal_rows.append({"name": g["name"], "delta": None,
                              "eta": _goal_eta(remaining, sim["monthly_surplus"], x, d)})
        col = {"key": key, "cut": c, "extra": x, "delay": d, **sim, "goals": goal_rows}
        if key == "base":
            base = col
        columns.append(col)
    for col in columns:
        col["diff_vs_base"] = col["end_balance"] - base["end_balance"]
        for g, g0 in zip(col["goals"], base["goals"]):
            if col["key"] != "base" and g["eta"] is not None and g0["eta"] is not None:
                g["delta"] = g["eta"] - g0["eta"]
    warnings = []
    if monthly_income <= 0:
        warnings.append("whatif_warn_no_income")
    if monthly_spend <= 0:
        warnings.append("whatif_warn_no_spend")
    return {"horizon": horizon, "columns": columns, "warnings": warnings,
            "monthly_income": monthly_income, "monthly_spend": monthly_spend,
            "start_balance": balance}


# --------------------------------------- 5. commitments calendar + safe-to-spend
def _clip_day(year, month, day):
    return min(max(int(day), 1), calendar.monthrange(year, month)[1])


def events_between(commitments, start, end):
    out = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        for c in commitments:
            if not c.get("active", True):
                continue
            d = date(cur.year, cur.month, _clip_day(cur.year, cur.month, c["day"]))
            if start <= d <= end:
                out.append((d, c))
        cur = date(cur.year + (cur.month == 12), (cur.month % 12) + 1, 1)
    out.sort(key=lambda x: x[0])
    return out


def _signed(c):
    return c["amount"] if c["kind"] in INFLOW_KINDS else -c["amount"]


def safe_to_spend(commitments, balance, today, daily_spend, horizons=(7, 15, 30)):
    rows = []
    for n in horizons:
        evs = events_between(commitments, today, today + timedelta(days=n))
        inflow = sum(c["amount"] for d, c in evs if c["kind"] in INFLOW_KINDS)
        outflow = sum(c["amount"] for d, c in evs if c["kind"] not in INFLOW_KINDS)
        free = balance + inflow - outflow
        rows.append({"days": n, "inflow": inflow, "outflow": outflow, "free": free,
                     "safe": max(free, 0.0), "per_day": max(free, 0.0) / n,
                     "usual": daily_spend * n, "short": free < 0})
    upcoming = [{"date": d.isoformat(), "title": c["title"], "kind": c["kind"],
                 "amount": _signed(c)} for d, c in events_between(
                     commitments, today, today + timedelta(days=30))]
    return {"horizons": rows, "upcoming": upcoming}


def build_calendar(commitments, balance, year, month, today, daily_spend):
    """Month grid with commitments and a projected balance per day (committed
    only, and committed + usual daily spending; tight days use the latter)."""
    dim = calendar.monthrange(year, month)[1]
    first_of_month, last_of_month = date(year, month, 1), date(year, month, dim)
    proj_commit, proj_spend = {}, {}
    if last_of_month >= today:
        b_commit = b_spend = balance
        by_day = defaultdict(list)
        for d, c in events_between(commitments, today, last_of_month):
            by_day[d].append(c)
        d = today
        while d <= last_of_month:
            net = sum(_signed(c) for c in by_day.get(d, []))
            b_commit += net
            b_spend += net - (daily_spend if d > today else 0.0)
            proj_commit[d], proj_spend[d] = b_commit, b_spend
            d += timedelta(days=1)

    month_events = defaultdict(list)
    for d, c in events_between(commitments, first_of_month, last_of_month):
        month_events[d].append({"title": c["title"], "kind": c["kind"], "amount": _signed(c)})

    buffer = daily_spend * 7
    tight, short, cells = [], [], {}
    for day in range(1, dim + 1):
        d = date(year, month, day)
        bal = proj_spend.get(d)
        status = None
        if bal is not None:
            if bal < 0:
                status = "short"
                short.append(day)
            elif bal < buffer:
                status = "tight"
                tight.append(day)
            else:
                status = "ok"
        cells[day] = {"day": day, "date": d.isoformat(), "is_today": d == today,
                      "is_past": d < today, "events": month_events.get(d, []),
                      "balance": bal, "status": status}
    weeks = [[cells[d] if d else None for d in week]
             for week in calendar.Calendar(firstweekday=6).monthdayscalendar(year, month)]
    income = sum(e["amount"] for evs in month_events.values() for e in evs if e["amount"] > 0)
    outflow = -sum(e["amount"] for evs in month_events.values() for e in evs if e["amount"] < 0)
    return {"year": year, "month": month, "weeks": weeks, "income_total": income,
            "outflow_total": outflow, "net": income - outflow,
            "end_balance_commit": proj_commit.get(last_of_month),
            "end_balance_spend": proj_spend.get(last_of_month),
            "tight_days": tight, "short_days": short, "buffer": buffer,
            "is_future_or_current": last_of_month >= today}
