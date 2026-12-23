"""Written trash talk for the dashboard: a recap of the week just played and a look ahead at the next one.

The stats are boiled down to a fact sheet first. If ANTHROPIC_API_KEY is set, Claude writes the column from it;
otherwise (or if the call fails) a built-in writer does, picking from canned lines.
"""

import collections
import datetime as dt
import statistics
import glob
import hashlib
import html
import json
import os
import random
import re

from dashboard import config, weekly
from dashboard import stats
from dashboard import nemesis
from dashboard import swings
from dashboard import playoffs
from dashboard.stats import _optimal

MODEL = "claude-opus-5-5"
CACHE = os.environ.get("COMMENTARY_CACHE", os.path.join(".cache", "commentary"))  # Claude's columns, keyed by their facts


# ---------------------------------------------------------------- fact sheets
def _records(lg, through):
    rec = collections.defaultdict(lambda: [0, 0, 0])
    seq = collections.defaultdict(list)
    for w in lg.weeks:
        if w > through or w not in lg.reg_weeks:
            continue
        sc = lg.scores(w)
        for a, b in weekly._pairs(lg, w):
            for x, y in ((a, b), (b, a)):
                r = 0 if sc[x] > sc[y] else 1 if sc[x] < sc[y] else 2
                rec[x][r] += 1
                seq[x].append("WLT"[r])
    streak = {}
    for r, s in seq.items():
        n = len(s) - len("".join(s).rstrip(s[-1])) if s else 0
        streak[r] = f"{s[-1]}{n}" if s else ""
    return {r: "-".join(map(str, v[:2])) + (f"-{v[2]}" if v[2] else "") for r, v in rec.items()}, streak


def _p(x):
    return round(x * 100)


def dynasty_facts(lg, w, kind):
    """Each team's dynasty situation (contender, rebuilding, failed tank, failed push...), for the latest recap and the
    coming week's preview only: it describes rosters and trades as they stand today, so older weeks' columns skip it."""
    latest = (w == lg.weeks[-1]) if kind == "recap" else (w == lg.next_week)
    if (lg.complete and not getattr(lg, "current", False)) or not latest:
        return {}
    if "_dyn_tags" not in lg.__dict__:
        from dashboard import dynasty  # late import: dynasty imports render, which the columns don't otherwise need
        try:
            lg._dyn_tags = dynasty.tags_for_columns(getattr(lg, "regular", lg))
        except Exception as e:  # the columns can do without it
            print(f"dynasty tags skipped: {e!r}")
            lg._dyn_tags = {}
    return {"dynasty_situation": lg._dyn_tags} if lg._dyn_tags else {}


def week_facts(lg, w, wp=None, odds_now=None, odds_prev=None):
    proj, _ = lg.proj(w)
    sc = lg.scores(w)
    rec, streak = _records(lg, w)
    ms = {m["roster_id"]: m for m in lg.matchups[w]}
    wpm = {}
    for mm in (wp or {}).get("matchups", []):
        series = mm["series"]
        for side, i in ((mm["home"]["team"], 1), (mm["away"]["team"], None)):
            vals = [s[1] if i else 1 - s[1] for s in series]
            wpm[side] = {"pregame": _p(vals[0]), "low": _p(min(vals)), "high": _p(max(vals))}

    reg, rw = _regular(lg, w)
    habits = season_habits(reg, rw)
    form = recent_form(reg, rw)
    vs_hist = season_vs_history(reg, rw)
    bracket = playoffs.games(lg, w)

    def side(r):
        m = ms[r]
        st = [(p, v) for p, v in zip(m["starters"], m["starters_points"]) if p != "0"]
        opt, used = _optimal(lg, m.get("players_points") or {})
        benched = sorted(((p, m["players_points"][p]) for p in used if p not in m["starters"]), key=lambda x: -x[1])
        flops = sorted(st, key=lambda x: x[1] - proj.get(x[0], 0))[:2]
        empty = [lg.name_of(p) for p in m["starters"] if p == "0"] + [lg.name_of(p) for p, _ in st if p not in lg.played[w]]
        return {
            "team": lg.team[r], "score": round(sc[r], 1), "projected": round(sum(proj.get(p, 0) for p, _ in st), 1),
            "record_after": rec.get(r), "streak": streak.get(r),
            "best_possible_lineup": round(opt, 1), "left_on_bench": round(opt - sc[r], 1),
            "should_have_started": [f"{lg.name_of(p)} ({v:.1f})" for p, v in benched[:2]],
            "top_starters": [{"player": lg.name_of(p), "points": v, "projected": round(proj.get(p, 0), 1)} for p, v in sorted(st, key=lambda x: -x[1])[:2]],
            "biggest_flops": [{"player": lg.name_of(p), "points": v, "projected": round(proj.get(p, 0), 1)} for p, v in flops if proj.get(p, 0) - v > 4],
            "started_players_who_did_not_play": empty,
            "win_probability": wpm.get(lg.team[r]),
            "season_habits": habits.get(r), "recent_form": form.get(r), "season_vs_history": vs_hist.get(r),
        }

    games = []
    for a, b in weekly._pairs(lg, w):
        x, y = side(a), side(b)
        if bracket:
            for s, r in ((x, a), (y, b)):  # the record stops at the regular season
                s["regular_season_record"] = s.pop("record_after")
                s.pop("streak")
                s["next_week"] = playoffs.next_game(lg, w, r)
        win, lose = (x, y) if x["score"] >= y["score"] else (y, x)
        games.append({"winner": win, "loser": lose, "margin": round(win["score"] - lose["score"], 1),
                      "bench_would_have_flipped_it": lose["best_possible_lineup"] > win["score"],
                      **({"playoff_game": bracket[frozenset((a, b))]} if frozenset((a, b)) in bracket else {})})
    games.sort(key=lambda g: g["margin"])
    aw = weekly.awards(lg, w, wp)
    facts = {
        "season": lg.season, "week": w, "league": lg.name, **playoffs.facts(lg, w), "median_score": round(sorted(sc.values())[len(sc) // 2], 1),
        "high_score": [lg.team[max(sc, key=sc.get)], round(max(sc.values()), 1)],
        "low_score": [lg.team[min(sc, key=sc.get)], round(min(sc.values()), 1)],
        "games_closest_first": games,
        "awards": {k: [v[0], round(v[1], 2) if isinstance(v[1], float) else v[1], v[2]] for k, v in aw.items()},
        "records_broken": records_broken(lg, w),
        # players who hit a team this week and rank among its three worst all-time nemeses (most points scored against it)
        **({"nemesis_watch": nw} if (nw := nemesis.week_facts(lg, w)) else {}),
        # games lost after being above 75% to win, which are the winner's comebacks from below 25%
        **({"blown_leads_and_comebacks": sw} if (sw := swings.week_facts(lg, w)) else {}),
        **trade_facts(lg, w, "recap"),
        **dynasty_facts(lg, w, "recap"),
        **({"team_renames_this_week": rename_facts(lg, w)} if rename_facts(lg, w) else {}),
    }
    if bracket and w == lg.playoff_start + playoffs.rounds(lg) - 1:
        place = stats._finishes(lg)
        facts["playoffs"]["final_standings"] = {place[r]: lg.team[r] for r in sorted(place, key=place.get)}
    if odds_now and odds_prev:
        prev = {x["team"]: x["playoffs"] for x in odds_prev}
        moves = sorted(((x["team"], _p(prev.get(x["team"], 0)), _p(x["playoffs"])) for x in odds_now), key=lambda t: t[2] - t[1])
        facts["playoff_odds_moves"] = {"biggest_drop": moves[0], "biggest_rise": moves[-1]}
    return facts


def _regular(lg, w):
    """(league, week) to use for season-long background: the regular season's last week once the playoffs start."""
    reg = getattr(lg, "regular", lg)
    return reg, min(w, reg.weeks[-1]) if reg.weeks else w


def _ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def week_history(lg):
    """Every regular-season game of the dynasty era by week of the season, keyed by manager:
    {owner: {week: [(season, won 1/0/0.5, points, opponent's points, opponent owner)]}}, plus {week: [all scores]}."""
    if "_week_hist" in lg.__dict__:
        return lg._week_hist
    games = collections.defaultdict(lambda: collections.defaultdict(list))
    scores = collections.defaultdict(list)
    for lid, info in config.league_chain(lg.client, lg.id):
        own = {r["roster_id"]: r.get("owner_id") or f"roster-{r['roster_id']}" for r in lg.client.rosters(lid)}
        if lid == lg.id:
            weeks = [x for x in lg.reg_weeks if x < lg.next_week]
        else:
            start = (info.get("settings") or {}).get("playoff_week_start") or 15
            weeks = range(1, start)
        for w in weeks:
            ms = lg.matchups[w] if lid == lg.id and w in lg.matchups else lg.client.matchups(lid, w)
            by_mid = collections.defaultdict(list)
            for m in ms or []:
                if m.get("matchup_id"):
                    by_mid[m["matchup_id"]].append(m)
            for pair in by_mid.values():
                if len(pair) != 2:
                    continue
                for me, them in (pair, pair[::-1]):
                    a, b = me.get("points") or 0.0, them.get("points") or 0.0
                    if not a and not b:
                        continue  # not played yet
                    games[own[me["roster_id"]]][w].append((info["season"], 1 if a > b else 0 if a < b else .5, a, b, own[them["roster_id"]]))
                    scores[w].append(a)
    lg._week_hist = (games, scores)
    return lg._week_hist


SHE = config.SHE  # Sleeper owner ids of managers who go by she/her; empty here (everyone is he/him)


def _his(lg, r):
    return "her" if lg.owner.get(r) in SHE else "his"


def week_number_facts(lg, w, rid):
    """How this team's manager has done in week w of past seasons, with the notable bits spelled out for the writer."""
    games, _ = week_history(lg)
    # only what was known before week w: this season's games from week w on haven't happened yet as far as the preview knows
    seen = {o_: {x: [g for g in gs if g[0] != lg.season or x < w] for x, gs in by_w.items()} for o_, by_w in games.items()}
    scores = collections.defaultdict(list)
    for by_w in seen.values():
        for x, gs in by_w.items():
            scores[x] += [g[2] for g in gs]
    o = lg.owner[rid]
    mine = {x: gs for x, gs in seen.get(o, {}).items() if gs}
    here = mine.get(w) or []
    if not here:
        return None
    lavg = {x: statistics.mean(v) for x, v in scores.items() if v}
    diff = {x: statistics.mean(p for _, _, p, _, _ in g) - lavg[x] for x, g in mine.items() if g}
    order = sorted(diff, key=lambda x: -diff[x])
    rank = order.index(w) + 1
    wins = sum(r for _, r, _, _, _ in here)
    losses = sum(1 for _, r, _, _, _ in here if r == 0)
    ties = sum(1 for _, r, _, _, _ in here if r == .5)
    avg = statistics.mean(p for _, _, p, _, _ in here)
    rate = {x: sum(r for _, r, _, _, _ in g) / len(g) for x, g in mine.items() if g}
    notable = []
    if len(here) >= 2 and losses == len(here):
        notable.append(f"has never won a week {w} game ({len(here)} tries)")
    if len(here) >= 2 and losses == 0 and not ties:
        notable.append(f"has never lost a week {w} game ({len(here)}-0)")
    if rank == 1:
        notable.append(f"week {w} is {_his(lg, rid)} best-scoring week of the season relative to the league ({diff[w]:+.1f} vs. the league average)")
    elif rank == len(order):
        notable.append(f"week {w} is {_his(lg, rid)} worst-scoring week of the season relative to the league ({diff[w]:+.1f} vs. the league average)")
    if len(here) >= 2 and 0 < losses < len(here) and rate[w] == min(rate.values()):
        notable.append(f"week {w} is tied for {_his(lg, rid)} worst record of any week of the season")
    return {"record_in_this_week_of_past_seasons": f"{int(wins - ties / 2)}-{losses}" + (f"-{ties}" if ties else ""),
            "avg_points_in_this_week": round(avg, 1), "vs_league_avg_in_this_week": round(diff[w], 1),
            "this_week_rank_among_the_managers_weeks": f"{_ordinal(rank)} of {len(order)} weeks, best first (by points vs. the league average)",
            "past_games_this_week": [f"{season}: {'W' if r == 1 else 'L' if r == 0 else 'T'} {a:.1f}-{b:.1f}"
                                     for season, r, a, b, _ in sorted(here, reverse=True)],
            "notable": notable}


# ---------------------------------------------------------------- background facts (optional colour for the columns)
# lg.past_sums: summary.json of every earlier season (set by build_all; empty when only this season is built).
def _past(lg):
    return getattr(lg, "past_sums", None) or []


def _owner_name(lg, o):
    return next((n for r, n in lg.team.items() if lg.owner[r] == o), None) or next(
        (x["teams"][o]["team"] for x in _past(lg) if o in x["teams"]), "?")


def _all_games(lg, before):
    """[(season, week, owner a, score a, owner b, score b, playoff?)]: earlier seasons (regular and winners-bracket playoff
    games) plus this season's regular-season games before week `before`."""
    out = [(x["season"], w, a, sa, b, sb, pl) for x in _past(lg) for w, a, sa, b, sb, pl in x.get("games", [])]
    for w in lg.weeks:
        if w >= before or w not in lg.reg_weeks:
            continue
        sc = lg.scores(w)
        for a, b in {tuple(sorted(p)) for p in lg.opponent(w).items()}:
            out.append((lg.season, w, lg.owner[a], round(sc[a], 2), lg.owner[b], round(sc[b], 2), False))
    for w, a, b in nemesis._playoff_games(lg):
        if w < before and w in lg.weeks:
            sc = lg.scores(w)
            out.append((lg.season, w, lg.owner[a], round(sc[a], 2), lg.owner[b], round(sc[b], 2), True))
    return out


def head_to_head(lg, ra, rb, before):
    """All-time meetings between two managers, from team a's side, before week `before` of this season."""
    oa, ob = lg.owner[ra], lg.owner[rb]
    meet = []
    for season, w, a, sa, b, sb, pl in _all_games(lg, before):
        if {a, b} == {oa, ob}:
            mine, theirs = (sa, sb) if a == oa else (sb, sa)
            meet.append((season, w, mine, theirs, pl))
    if not meet:
        return None
    wins = sum(1 for *_, m, t, _ in meet if m > t)
    losses = sum(1 for *_, m, t, _ in meet if m < t)
    po = [x for x in meet if x[4]]
    last = max(meet, key=lambda x: (x[0], x[1]))
    big_a = max(meet, key=lambda x: x[2] - x[3])
    big_b = min(meet, key=lambda x: x[2] - x[3])
    ta, tb = lg.team[ra], lg.team[rb]
    fmt = lambda x: f"{x[0]} wk {x[1]}{' (playoffs)' if x[4] else ''}"
    out = {"meetings": len(meet), "record": f"{ta} {wins}-{losses} vs {tb}" + (f" ({len(meet) - wins - losses} ties)" if len(meet) - wins - losses else ""),
           "last_meeting": f"{fmt(last)}: {ta} {last[2]:.1f}, {tb} {last[3]:.1f}"}
    if po:
        pw = sum(1 for x in po if x[2] > x[3])
        out["playoff_meetings"] = f"{ta} {pw}-{len(po) - pw} in the playoffs"
    if big_a[2] > big_a[3]:
        out[f"biggest_win_for_{ta}"] = f"{fmt(big_a)}, by {big_a[2] - big_a[3]:.1f}"
    if big_b[3] > big_b[2]:
        out[f"biggest_win_for_{tb}"] = f"{fmt(big_b)}, by {big_b[3] - big_b[2]:.1f}"
    # current streak in the series
    run, who = 0, None
    for x in sorted(meet, key=lambda x: (x[0], x[1]), reverse=True):
        w_ = ta if x[2] > x[3] else tb if x[3] > x[2] else None
        if who is None:
            who = w_
        if w_ != who or w_ is None:
            break
        run += 1
    if who and run >= 2:
        out["series_streak"] = f"{who} has won the last {run}"
    return out


def trophy_case(lg, r):
    """Finished seasons only: titles, last places, playoff trips."""
    o = lg.owner[r]
    seasons = [(x["season"], x["teams"][o]) for x in _past(lg) if x.get("complete") and o in x["teams"]]
    if not seasons:
        return None
    n = max(len(x["teams"]) for x in _past(lg))
    titles = [f"{s_} (as {z['team']})" for s_, z in seasons if z.get("finish") == 1]
    lasts = [f"{s_} (as {z['team']})" for s_, z in seasons if z.get("finish") == n]
    seconds = [s_ for s_, z in seasons if z.get("finish") == 2]
    out = {"seasons": len(seasons), "titles": titles or "none", "last_places": lasts or "none",
           "playoff_trips": f"{sum(1 for _, z in seasons if z.get('playoffs'))} of {len(seasons)}",
           "finishes": ", ".join(f"{s_}: {z.get('finish')}" for s_, z in sorted(seasons))}
    if seconds:
        out["runner_up"] = seconds
    names = [f"{x['season']}: {x['teams'][o]['team'].strip()}" for x in sorted(_past(lg), key=lambda x: x["season"]) if o in x["teams"]]
    out["past_team_names"] = names
    return out


def season_habits(lg, through):
    """{roster: habits} over this season's regular-season weeks up to `through`, with league ranks (1 = most)."""
    weeks = [w for w in lg.weeks if w <= through]
    if not weeks:
        return {}
    flex_i = [i for i, sl in enumerate(lg.slots) if sl in stats.FLEX]
    acc = {r: {"bench": 0.0, "perfect": 0, "right": 0, "spots": 0, "flex": 0.0, "pts": 0.0, "by": collections.Counter()} for r in lg.team}
    for w in weeks:
        for m in lg.matchups[w]:
            a = acc[m["roster_id"]]
            opt, _ = _optimal(lg, m.get("players_points") or {})
            sc = m["points"] or 0.0
            a["bench"] += opt - sc
            a["pts"] += sc
            rc = stats._right_calls(lg, m)
            a["right"] += rc
            a["spots"] += len(lg.slots)
            a["perfect"] += rc == len(lg.slots)
            pts = m.get("starters_points") or []
            for i in flex_i:
                if i < len(pts):
                    a["flex"] += pts[i] or 0
            for p, v in zip(m["starters"], pts):
                if p != "0":
                    a["by"][p] += v or 0
    rank = lambda k: {r: i for i, r in enumerate(sorted(acc, key=lambda r: -acc[r][k]), 1)}
    rb, rp, rf = rank("bench"), rank("perfect"), rank("flex")
    out = {}
    for r, a in acc.items():
        pid, v = a["by"].most_common(1)[0] if a["by"] else (None, 0)
        out[r] = {"points_left_on_bench": f"{a['bench']:.1f} (#{rb[r]} most of {len(acc)})",
                  "perfect_lineups": f"{a['perfect']} (#{rp[r]})", "start_sit_accuracy": f"{a['right'] / a['spots']:.0%}" if a["spots"] else None,
                  "flex_points": f"{a['flex']:.1f} (#{rf[r]})",
                  "carried_by": f"{lg.name_of(pid)}: {v:.1f} of {a['pts']:.1f} team points ({v / a['pts']:.0%})" if pid and a["pts"] else None}
    return out


def recent_form(lg, through):
    """{roster: power rank, its move since last week, last-3 average vs season average}."""
    if through not in lg.weeks:
        return {}
    now = {x["team"]: x["rank"] for x in weekly.power(lg, through)}
    prev = {x["team"]: x["rank"] for x in weekly.power(lg, through - 1)} if through - 1 in lg.weeks else {}
    weeks = [w for w in lg.weeks if w <= through]
    out = {}
    for r, t in lg.team.items():
        sc = [lg.scores(w)[r] for w in weeks]
        last3 = sc[-3:]
        out[r] = {"power_rank": now.get(t), "power_rank_last_week": prev.get(t),
                  "last_3_avg": round(statistics.mean(last3), 1), "season_avg": round(statistics.mean(sc), 1)}
    return out


def season_vs_history(lg, through):
    """{roster: this season so far against the manager's earlier seasons}, only for teams where something stands out: a big
    change from the usual (a historically bad team winning, a contender collapsing, a best or worst start) or the same old
    story (still bad, still good, back at the bottom). Other teams get nothing."""
    weeks = [w for w in lg.weeks if w <= through]
    past = [x for x in _past(lg) if x.get("teams")]
    if len(weeks) < 4 or not past:  # three games is too small a sample to call anything a trend
        return {}
    n_wk = len(weeks)
    rec = {r: [0, 0, 0] for r in lg.team}
    pf = collections.Counter()
    for w in weeks:
        sc, opp = lg.scores(w), lg.opponent(w)
        for r, o in opp.items():
            rec[r][0 if sc[r] > sc[o] else 1 if sc[r] < sc[o] else 2] += 1
            pf[r] += sc[r]
    pct = lambda wl: (wl[0] + wl[2] / 2) / max(1, sum(wl))
    order = sorted(lg.team, key=lambda r: (-pct(rec[r]), -pf[r]))
    pf_rank = {r: i for i, r in enumerate(sorted(lg.team, key=lambda r: -pf[r]), 1)}
    out = {}
    for r in lg.team:
        o = lg.owner[r]
        mine = [x for x in past if o in x["teams"]]
        if not mine:
            continue
        his = _his(lg, r)
        # record through the same number of weeks in each earlier season
        same = {}
        for x in mine:
            wl = [0, 0, 0]
            for w, a, sa, b, sb, pl in x.get("games", []):
                if pl or w > max(weeks) or o not in (a, b):
                    continue
                m, t = (sa, sb) if a == o else (sb, sa)
                wl[0 if m > t else 1 if m < t else 2] += 1
            same[x["season"]] = wl
        tot = [sum(x["teams"][o][k] for x in mine) for k in ("wins", "losses", "ties")]
        done = [x for x in mine if x.get("complete")]
        finishes = [(x["season"], x["teams"][o]["finish"]) for x in sorted(done, key=lambda x: x["season"]) if x["teams"][o].get("finish")]
        trips = sum(1 for x in done if x["teams"][o].get("playoffs"))
        past_rank = [sorted(x["teams"], key=lambda u: -x["teams"][u]["pf"]).index(o) + 1 for x in done]
        now = pct(rec[r])
        hist = pct(tot)
        notable = []
        if len(same) >= 2 and all(now > pct(v) for v in same.values()):
            notable.append(f"his best record through {n_wk} weeks of any season since 2025".replace("his", his))
        if len(same) >= 2 and all(now < pct(v) for v in same.values()):
            notable.append(f"his worst record through {n_wk} weeks of any season since 2025".replace("his", his))
        if now - hist >= .25:
            notable.append(f"winning far more than usual: {now:.0%} this season vs {hist:.0%} all-time")
        if hist - now >= .25:
            notable.append(f"winning far less than usual: {now:.0%} this season vs {hist:.0%} all-time")
        if past_rank and pf_rank[r] < min(past_rank):
            notable.append(f"{_ordinal(pf_rank[r])} in points, "
                           f"better than any of {his} past seasons (best before: {_ordinal(min(past_rank))})")
        if done and trips == 0 and order.index(r) < lg.playoff_teams:
            notable.append(f"has never made the playoffs, and is currently {_ordinal(order.index(r) + 1)} in the standings")
        if done and finishes and min(f for _, f in finishes) <= 2 and order.index(r) >= len(lg.team) - 3:
            notable.append(f"a past finalist now near the bottom of the standings")
        # same old story
        n_teams = len(lg.team)
        lasts = [k for k, f in finishes if f == n_teams]
        if hist <= .40 and now <= .40:
            notable.append(f"same old story: {now:.0%} this season after {hist:.0%} all-time")
        if hist >= .60 and now >= .60:
            notable.append(f"same old story, the good kind: {now:.0%} this season after {hist:.0%} all-time")
        if lasts and order.index(r) >= n_teams - 2:
            notable.append(f"finished last in {', '.join(lasts)} and is near the bottom again")
        if not notable:
            continue  # nothing new or same-old worth saying about this team this week
        out[r] = {"this_season": f"{rec[r][0]}-{rec[r][1]}" + (f"-{rec[r][2]}" if rec[r][2] else "")
                                 + f", {pf[r] / n_wk:.1f} a game (#{pf_rank[r]} in points), #{order.index(r) + 1} by record",
                  "all_time_before_this_season": f"{tot[0]}-{tot[1]}" + (f"-{tot[2]}" if tot[2] else "") + f" ({hist:.0%})"
                                                 + (f", playoffs {trips} of {len(done)}, finishes " + ", ".join(f"{k}: {_ordinal(f)}" for k, f in finishes) if done else ""),
                  "record_through_same_week": ", ".join(f"{k}: {v[0]}-{v[1]}" for k, v in sorted(same.items())),
                  "notable": notable}
    return out


def _trade_list(lg):
    """Completed trades: (effective week, transaction), oldest first."""
    return [(lg.first_week_after(t["status_updated"] / 1000), t)
            for t in sorted((t for t in lg.transactions if t["type"] == "trade" and t["status"] == "complete"),
                            key=lambda t: t["status_updated"])]


def team_name_log(lg):
    """{owner: [[name, week first seen]]}, kept next to the cached columns. Sleeper has no history of team names, so each
    build of the current season notes any manager whose name differs from the last one seen, against the coming week."""
    if "_name_log" in lg.__dict__:
        return lg._name_log
    path = os.path.join(CACHE, f"team-names-{lg.id}.json")
    log = {}
    if os.path.exists(path):
        with open(path) as f:
            log = json.load(f)
    changed = False
    for r, name in lg.team.items():
        o = lg.owner[r]
        if not log.get(o) or log[o][-1][0] != name:
            log.setdefault(o, []).append([name, lg.next_week if log.get(o) else 0])  # week 0 = first seen, not a rename
            changed = True
    if changed and not lg.complete:
        os.makedirs(CACHE, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(log, f, ensure_ascii=False)
        os.replace(tmp, path)
    lg._name_log = log
    return log


def rename_facts(lg, w):
    """Renames first seen going into week w: ["Old Name is now New Name"]."""
    out = []
    for o, names in team_name_log(lg).items():
        for i in range(1, len(names)):
            if names[i][1] == w:
                out.append(f"{names[i - 1][0]} is now {names[i][0]}")
    return out


def trade_facts(lg, w, kind):
    """Trades for the columns. kind="preview": trades taking effect in week w (made since the last games), with each player's
    season average and week-w projection. kind="recap": trades that took effect in week w and how the players did in
    their first game for their new teams. Plus, at most one older trade where one side is clearly winning so far."""
    ppg = weekly._ppg(lg)
    proj = lg.proj(w)[0] if kind == "preview" else {}
    starters = {m["roster_id"]: set(m["starters"]) for m in lg.matchups.get(w, [])} if kind == "recap" else {}
    out = {}
    fresh = []
    for eff, t in _trade_list(lg):
        if eff != w:
            continue
        sides = []
        for r in t["roster_ids"]:
            got = []
            for p, rr in (t.get("adds") or {}).items():
                if rr != r:
                    continue
                g = {"player": lg.name_of(p), "pos": lg.pos_of(p), "season_avg": round(ppg.get(p, 0), 1)}
                if kind == "preview":
                    g["projected_this_week"] = round(proj.get(p, 0), 1)
                else:
                    g["debut"] = (f"{lg.pts.get(p, {}).get(w, 0):.1f}" + (" as a starter" if p in starters.get(r, ()) else " on the bench")
                                  if p in lg.played[w] else "didn't play")
                got.append(g)
            picks = [f"{dp['season']} round {dp['round']} pick" for dp in (t.get("draft_picks") or []) if dp.get("owner_id") == r]
            sides.append({"team": lg.team[r], "got": got, "draft_picks_got": picks})
        fresh.append({"sides": sides})
    if fresh:
        out["trades_this_week"] = fresh
    # an older trade that's clearly one-sided so far
    through = w - 1 if kind == "preview" else w
    best = None
    for eff, t in _trade_list(lg):
        weeks = [x for x in lg.weeks if eff <= x <= through]
        if eff >= w or len(weeks) < 3:
            continue
        tot = {}
        for r in t["roster_ids"]:
            tot[r] = sum(lg.pts.get(p, {}).get(x, 0) for p, rr in (t.get("adds") or {}).items() if rr == r for x in weeks)
        if len(tot) != 2:
            continue
        (a, va), (b, vb) = sorted(tot.items(), key=lambda kv: -kv[1])
        if va - vb >= 40 and (best is None or va - vb > best[0]):
            got = lambda r: ", ".join(lg.name_of(p) for p, rr in (t.get("adds") or {}).items() if rr == r) or "draft picks"
            best = (va - vb, f"week {eff} trade: {lg.team[a]} got {got(a)} ({va:.1f} pts since), {lg.team[b]} got {got(b)} "
                             f"({vb:.1f} pts since), {len(weeks)} weeks in")
    if best:
        out["lopsided_trade_so_far"] = best[1]
    return out


def records_broken(lg, w):
    """Notable records set in week w: team scores (season and all-time), single-game player scores, bench disasters."""
    out = []
    sc = lg.scores(w)
    earlier = [v for x in lg.weeks if x < w for v in lg.scores(x).values()]
    hist = [v for g in _all_games(lg, w) for v in (g[3], g[5])]
    for r, v in sc.items():
        t = lg.team[r]
        if earlier and v > max(earlier):
            out.append(f"{t}'s {v:.1f} is the highest score of the season so far")
        if earlier and v < min(earlier):
            out.append(f"{t}'s {v:.1f} is the lowest score of the season so far")
        if len(hist) >= 20:
            hi = sum(1 for x in hist if x > v) + 1
            lo = sum(1 for x in hist if x < v) + 1
            if hi <= 10:
                out.append(f"{t}'s {v:.1f} is the #{hi} highest score in league history (since 2025, {len(hist)} scores)")
            if lo <= 10:
                out.append(f"{t}'s {v:.1f} is the #{lo} lowest score in league history (since 2025)")
    # single-game player scores
    past_big = sorted((g["pts"] for x in _past(lg) for g in x.get("big_games", [])), reverse=True)
    cur = [v for x in lg.weeks if x < w for m in lg.matchups[x] for p, v in zip(m["starters"], m.get("starters_points") or []) if p != "0" and v]
    pool = sorted(past_big + cur, reverse=True)
    for m in lg.matchups[w]:
        for p, v in zip(m["starters"], m.get("starters_points") or []):
            if p != "0" and v and pool:
                rk = sum(1 for x in pool if x > v) + 1
                if rk <= 20:
                    out.append(f"{lg.name_of(p)}'s {v:.1f} for {lg.team[m['roster_id']]} is the #{rk} single-game score by a starter in league history")
    # bench disasters
    past_bench = [b["gap"] for x in _past(lg) for b in x.get("bench_weeks", [])]
    past_bench += [_optimal(lg, m.get("players_points") or {})[0] - (m["points"] or 0) for x in lg.weeks if x < w for m in lg.matchups[x]]
    if past_bench:
        for m in lg.matchups[w]:
            opt, _ = _optimal(lg, m.get("players_points") or {})
            gap = opt - (m["points"] or 0)
            rk = sum(1 for x in past_bench if x > gap) + 1
            if rk <= 15 and gap > 0:
                out.append(f"{lg.team[m['roster_id']]} left {gap:.1f} on the bench, the #{rk} worst bench week in league history")
    return out


def preview_facts(lg, w, odds=None, min_ppg=8.0):
    """Facts for week w's look-ahead, as things stood after week w - 1 (rosters that week; injury news only for the real next week)."""
    games = weekly.preview(lg, w)
    if not games:
        return None
    ppg = weekly._ppg(lg)
    rec, streak = _records(lg, w - 1)
    upcoming = w >= lg.next_week
    roster = (lg.roster_now if upcoming else {m["roster_id"]: set(m.get("players") or []) for m in lg.matchups_for(w)})
    rid = {n: r for r, n in lg.team.items()}
    od = {x["team"]: x for x in odds or []}
    standing = {x["team"]: i for i, x in enumerate(sorted(odds or [], key=lambda x: (-x["wins"], -x["pf"])), 1)}

    def trouble(team):
        r = rid[team]
        byes, hurt = [], []
        for p in roster.get(r, ()):
            if ppg.get(p, 0) < min_ppg:
                continue
            if weekly._nfl_team(lg, p, None if upcoming else w) in lg.bye.get(w, set()):
                byes.append(f"{lg.name_of(p)} ({ppg[p]:.1f}/gm)")
            st = (lg.players.get(p) or {}).get("injury_status") if upcoming else None  # today's injury report means nothing for old weeks
            if st in ("Out", "IR", "Doubtful", "Questionable", "PUP", "Sus"):
                hurt.append(f"{lg.name_of(p)} ({st}, {ppg[p]:.1f}/gm)")
        return byes, hurt

    reg, rw = _regular(lg, w - 1)
    habits = season_habits(reg, rw)
    form = recent_form(reg, rw)
    vs_hist = season_vs_history(reg, rw)
    bracket = playoffs.games(lg, w)
    out = []
    for g in games:
        sides = []
        for s in (g["fav"], g["dog"]):
            byes, hurt = trouble(s["team"])
            o = od.get(s["team"]) or {}
            sides.append({"team": s["team"], "record": rec.get(rid[s["team"]]), "streak": streak.get(rid[s["team"]]),
                          "standing": standing.get(s["team"]), "projected": round(s["proj"], 1),
                          "key_player": f"{s['key'][0]} (proj {s['key'][1]:.1f})" if s["key"] else None,
                          "on_bye": byes, "injured": hurt, "empty_lineup_slots": s["empty"],
                          "playoff_odds": _p(o.get("playoffs", 0)), "first_round_bye_odds": _p(o.get("bye", 0)),
                          "last_place_odds": _p(o.get("last", 0)),
                          "division": lg.division.get(rid[s["team"]]),
                          "history_in_week_number": week_number_facts(lg, w, rid[s["team"]]),
                          "trophy_case": trophy_case(lg, rid[s["team"]]),
                          "season_habits": habits.get(rid[s["team"]]), "recent_form": form.get(rid[s["team"]]),
                          "season_vs_history": vs_hist.get(rid[s["team"]])})
        ids = frozenset(rid[s["team"]] for s in sides)
        if bracket:  # no odds left to quote, and the record stops at the regular season
            for s in sides:
                s["regular_season_record"] = s.pop("record")
                s["regular_season_finish"] = s.pop("standing")
                for k in ("streak", "playoff_odds", "first_round_bye_odds", "last_place_odds", "history_in_week_number"):
                    s.pop(k)
        same_div = sides[0]["division"] is not None and sides[0]["division"] == sides[1]["division"]
        out.append({"favorite": sides[0], "underdog": sides[1], "favorite_win_chance": _p(g["p"]),
                    "spread": round(g["spread"], 1), "division_game": same_div,
                    **({"playoff_game": bracket[ids]} if ids in bracket else {}),
                    "head_to_head": head_to_head(lg, rid[sides[0]["team"]], rid[sides[1]["team"]], w)})
    left = [x for x in lg.reg_weeks if x >= w]
    return {"season": lg.season, "week": w, "league": lg.name, **playoffs.facts(lg, w),
            **({} if bracket else {"regular_season_weeks_left_including_this_one": len(left)}),
            "playoff_teams": lg.playoff_teams, "games_closest_first": out, **trade_facts(lg, w, "preview"),
            **dynasty_facts(lg, w, "preview"),
            **({"team_renames_this_week": rename_facts(lg, w)} if rename_facts(lg, w) else {})}


# ---------------------------------------------------------------- Claude writer
SYSTEM = """You are the resident trash-talk columnist for a fantasy football league's weekly dashboard. The managers are friends who
roast each other all season, and they asked for this column specifically because they want to be roasted. Be genuinely funny,
savage and specific: mock bad lineup decisions, players who flopped, teams that got lucky, managers who left points on the bench,
blown leads, and whoever is circling the drain. Give credit where it's due too, but backhanded compliments are encouraged.
Don't hold back. Profanity is fine in moderation. Keep it about fantasy football and the decisions people made - no jokes about
real players' personal lives, health or off-field legal troubles, and nothing hateful.

This is a dynasty league: managers keep their players year to year, add players in an annual expansion draft each summer (rookies plus
any unrostered veterans) and trade future draft picks,
so not every team is trying to win this season. Some are contending and some are rebuilding (tanking for better picks and
building around young players). Judge each team by what it is trying to do, and call out the ones failing at it: a contender
that keeps losing or a team that traded for veterans and is still sinking (a failed push), and a rebuilder that sold off
its vets and keeps winning anyway, which only costs it draft position (a failed tank). When dynasty_situation is in the
facts, it tags each team and lists this season's trades; a contender facing a rebuilder is a fine angle for a preview.

Use only the facts and league notes you're given; never invent stats, scores, players or events. Team names are the managers' identities - roast the
team/manager by team name. Write 5 to 7 short paragraphs, each 1-3 sentences, punchy, with no headings, no bullet points, no emoji,
and no preamble or sign-off. Wrap each team name in **double asterisks** the first time it appears in a paragraph."""
NOTES_PATH = os.path.join(os.path.dirname(__file__), "league_notes.md")
if os.path.exists(NOTES_PATH):  # league lore and real-life news the managers want worked in now and then
    with open(NOTES_PATH) as _f:
        SYSTEM += "\n\nLeague notes (traditions, style and news to draw on when they fit):\n" + _f.read()


def _claude(kind, facts):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
        client = anthropic.Anthropic()
        ask = {"recap": "Write this week's recap column. Hit the best and worst performances, lineup blunders, flops, lucky and unlucky "
                        "results and anything that collapsed late.",
               "preview": "Write the look-ahead column for next week. Hype the big games, flag teams wrecked by byes or injuries, and spell out "
                          "the playoff stakes (who is desperate, who is coasting, who is cooked). Each team's history_in_week_number is how its "
                          "manager has done in this same week of past seasons; work in a couple of its notable items (a week the manager has never "
                          "won, a best or worst scoring week of the year) where they add to the trash talk.",
               "rivalry": "This column only runs every couple of months, so make it longer than the weekly ones: 8 to 10 paragraphs "
                          "(this overrides the usual length). Write an all-time rivalries column for the league's history page. Roast the managers who keep losing to the same "
                          "person, rub in the most one-sided head-to-head records, hype the dead-even rivalries, and work in playoff "
                          "meetings and titles where they make it sting. Team names in the facts are each manager's current team name.",
               }[kind]
        if facts.get("playoffs"):
            ask += (" This is a playoff week, so lead with the championship bracket and give the bottom bracket its own paragraph or two. Every "
                    "game's playoff_game says which bracket it is in and what was riding on it; get the stakes right, including which way "
                    "the bottom bracket runs (playoffs.bottom_bracket). Teams on a bye didn't play. ")
            ask += ("Say who moves on to what (next_week). If playoffs.final_standings is there, the season is over: crown the champion, bury last "
                    "place, and wrap up the year." if kind == "recap" else "There are no playoff odds any more: it's win or go home, or in the "
                    "bottom bracket, whatever its stakes say.")
        if kind == "preview" and "since_earlier_column" in facts:
            ask += (" This is an update of the earlier column for the same week (in since_earlier_column), written a few days ago. "
                    "Write a fresh column rather than repeating its jokes, and call out what changed since then where it's worth it "
                    "(a manager who finally fixed a lineup hole, one who still hasn't, injury news, a flipped favorite). If nothing "
                    "much changed, you can needle the managers who still haven't touched their lineups.")
        if kind in ("recap", "preview") and facts.get("team_renames_this_week"):
            ask += (" Someone changed his team name this week (team_renames_this_week): roast the new name or what it says about "
                    "his season.")
        if kind in ("recap", "preview") and facts.get("trades_this_week"):
            ask += (" There were trades this week (trades_this_week): give them a mention - who won on paper, who's panicking or "
                    "going all in" + (", and how the new arrivals did in their debuts." if kind == "recap" else "."))
        if kind in ("recap", "preview"):
            ask += (" Background facts (head_to_head, trophy_case, season_habits, recent_form, season_vs_history, history_in_week_number) "
                    "are optional colour: work in one or two when they are genuinely interesting or sharpen a joke this week, and skip the "
                    "rest - never recite stats. lopsided_trade_so_far, when present, is fair game for a dig at the losing side. season_vs_history notables are good for giving a historically bad team its flowers when it's "
                    "finally good (or burying a usual contender who's collapsing). If records_broken has anything, give it a mention. Past punishments in the league notes are fair game "
                    "when a trophy case shows a last place.")
        resp = client.beta.messages.create(
            model=MODEL, max_tokens=16000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "medium"}, system=SYSTEM,
            messages=[{"role": "user", "content": f"{ask}\n\nFacts (JSON):\n{json.dumps(facts, ensure_ascii=False)}"}])
        if resp.stop_reason not in ("end_turn", "max_tokens"):
            print(f"commentary: Claude stopped with {resp.stop_reason}")
            return None
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()] or None
    except Exception as e:  # never let the column take the site down
        print(f"commentary: Claude call failed ({e}); using the built-in writer")
        return None


# ---------------------------------------------------------------- built-in writer
def _b(team):
    return f"**{team}**"


def _recap_lines(f, rnd):
    g = f["games_closest_first"]
    pick = rnd.choice
    out = []
    blow = g[-1]
    out.append(pick([
        f"{_b(blow['winner']['team'])} dropped {blow['winner']['score']} on {_b(blow['loser']['team'])} and won by {blow['margin']}. "
        f"That wasn't a matchup, it was a public service announcement.",
        f"{_b(blow['loser']['team'])} got beaten by {blow['margin']} by {_b(blow['winner']['team'])}. Somebody check on them; "
        f"actually, don't, they need to sit with this.",
    ]))
    for x in [x for x in g if (x.get("playoff_game") or {}).get("game") in ("Championship", "Last-place game")]:
        out.append(f"{x['playoff_game']['game']}: {_b(x['winner']['team'])} beat {_b(x['loser']['team'])}, "
                   f"{x['winner']['score']} to {x['loser']['score']} ({x['playoff_game']['stakes']}).")
    lo, hi = f["low_score"], f["high_score"]
    out.append(f"{_b(hi[0])} led the league with {hi[1]}, while {_b(lo[0])} put up {lo[1]}, which is technically a score in the "
               f"same way a participation trophy is technically a trophy.")
    close = g[0]
    out.append(f"Closest game: {_b(close['winner']['team'])} edged {_b(close['loser']['team'])} by {close['margin']}"
               + (f", and {_b(close['loser']['team'])} had a lineup on its bench that would have won. Read that twice." if close["bench_would_have_flipped_it"] else
                  ". Heartbreak by a rounding error."))
    flipped = [x for x in g[1:] if x["bench_would_have_flipped_it"]]
    for x in flipped[:1]:
        l = x["loser"]
        out.append(f"{_b(l['team'])} lost to {_b(x['winner']['team'])} while {' and '.join(l['should_have_started']) or 'a pile of points'} "
                   f"sat on the bench. The best lineup would have scored {l['best_possible_lineup']}. The actual one scored {l['score']}. Incredible stuff.")
    aw = f["awards"]
    if "worst_call" in aw and not flipped:
        t, gap, why = aw["worst_call"]
        out.append(f"Lineup-setter of the week goes, sadly, to {_b(t)}, who {why}. Autodraft has better instincts.")
    flops = [(x[s]["team"], fl) for x in g for s in ("winner", "loser") for fl in x[s]["biggest_flops"][:1]]
    if flops:
        t, fl = max(flops, key=lambda x: x[1]["projected"] - x[1]["points"])
        out.append(f"Flop of the week: {fl['player']} was projected for {fl['projected']} and gave {_b(t)} {fl['points']}. "
                   f"Projections are a suggestion, apparently.")
    if "player" in aw:
        p, v, why = aw["player"]
        out.append(f"{p} went off for {v} for {_b(why.removeprefix('for '))}, single-handedly carrying a roster that did not deserve it.")
    lucky = min(g, key=lambda x: x["winner"]["score"])
    if lucky["winner"]["score"] < f["median_score"]:
        out.append(f"{_b(lucky['winner']['team'])} scored a below-median {lucky['winner']['score']} and still won, because "
                   f"{_b(lucky['loser']['team'])} somehow managed only {lucky['loser']['score']}. Buy a lottery ticket, then hide it from your league mates.")
    mv = f.get("playoff_odds_moves")
    if mv and mv["biggest_drop"][1] - mv["biggest_drop"][2] >= 8:
        t, a, b = mv["biggest_drop"]
        out.append(f"{_b(t)}'s playoff odds fell from {a}% to {b}%. Start practicing your ‘it's a rebuilding year’ speech.")
    if f.get("records_broken"):
        out.append(f"For the record books: {f['records_broken'][0]}.")
    return out


def _preview_lines(f, rnd):
    g = f["games_closest_first"]
    out = []
    top = g[0]
    a, b = top["favorite"], top["underdog"]
    rec = lambda s: s.get("record") or s.get("regular_season_record")
    for x in g:
        if x.get("playoff_game"):
            p = x["playoff_game"]
            out.append(f"{p['game']}: {_b(x['favorite']['team'])} ({x['favorite_win_chance']}%) vs. {_b(x['underdog']['team'])}; {p['stakes']}.")
    out.append(f"Game of the week: {_b(a['team'])} ({rec(a)}) vs. {_b(b['team'])} ({rec(b)}), a {top['favorite_win_chance']}–"
               f"{100 - top['favorite_win_chance']} coin flip" + (" between division rivals" if top["division_game"] else "")
               + ". Somebody's group chat is about to get very quiet.")
    big = g[-1]
    out.append(f"{_b(big['favorite']['team'])} is a {big['favorite_win_chance']}% favorite over {_b(big['underdog']['team'])}, "
               f"projected to win by {big['spread']}. {_b(big['underdog']['team'])}, the good news is nobody expects anything.")
    sides = [s for x in g for s in (x["favorite"], x["underdog"])]
    worst = max(sides, key=lambda s: len(s["on_bye"]) + len(s["injured"]))
    if worst["on_bye"] or worst["injured"]:
        bits = []
        if worst["on_bye"]:
            bits.append(f"{', '.join(x.split(' (')[0] for x in worst['on_bye'][:3])} on bye")
        if worst["injured"]:
            bits.append(f"{', '.join(x.split(' (')[0] for x in worst['injured'][:3])} on the injury report")
        out.append(f"{_b(worst['team'])} has {' and '.join(bits)}. Hope you like digging through the waiver wire at midnight.")
    empty = [s for s in sides if s["empty_lineup_slots"]]
    if empty:
        s = empty[0]
        who = s["empty_lineup_slots"][:2]
        out.append(f"{_b(s['team'])} has {' and '.join(who)} in the starting lineup, projected for zero. Bold strategy.")
    streaks = [x["head_to_head"]["series_streak"] for x in g if (x.get("head_to_head") or {}).get("series_streak")]
    if streaks:
        out.append(f"Series watch: {streaks[0]} in this matchup. Some rivalries are just ownership.")
    hist = [(s, n) for s in sides for n in ((s.get("history_in_week_number") or {}).get("notable") or [])]
    if hist:
        s, n = hist[0]
        out.append(f"History lesson: {_b(s['team'])} {n}. Calendars don't lie.")
    if f.get("playoffs"):
        return out  # nobody has playoff odds any more
    bubble = sorted((s for s in sides if 25 <= s["playoff_odds"] <= 75), key=lambda s: abs(s["playoff_odds"] - 50))
    if bubble:
        s = bubble[0]
        out.append(f"{_b(s['team'])} sits at {s['playoff_odds']}% to make the playoffs, which in fantasy terms means ‘one bad Sunday from irrelevance’.")
    cooked = [s for s in sides if s["playoff_odds"] <= 10]
    if cooked:
        s = min(cooked, key=lambda s: s["playoff_odds"])
        out.append(f"And {_b(s['team'])}: {s['playoff_odds']}% playoff odds. In a dynasty league that's either a plan or a problem; "
                   f"the expansion draft will tell us which.")
    return out


def _rivalry_lines(f, rnd):
    out = []
    for r in f["rivalries"][:6]:
        a, b, rec = r["leader"], r["trailer"], r["record"]
        if r["leader_wins"] == r["trailer_wins"]:
            out.append(f"{_b(a)} and {_b(b)} are dead even at {rec} after {r['games']} meetings. Somebody please break the tie before Thanksgiving.")
        elif r["trailer_wins"] == 0:
            out.append(f"{_b(a)} is {rec} all-time against {_b(b)}. That's not a rivalry, that's a subscription.")
        else:
            out.append(f"{_b(a)} leads {_b(b)} {rec} all-time" + (f", including {r['playoff_record']} in the playoffs" if r.get("playoff_record") else "")
                       + ". The scoreboard has spoken.")
    return out


RIVALRY_EVERY_DAYS = 55  # about two months: every 8th weekly Tuesday run


def _load_meta(path):
    with open(path) as f:
        d = json.load(f)
    return d if isinstance(d, dict) else {}


def _load(path):
    """(paragraphs, facts) from a cached column; older cache files hold just the paragraphs."""
    with open(path) as f:
        d = json.load(f)
    return (d, None) if isinstance(d, list) else (d.get("paras"), d.get("facts"))


def _preview_changes(old, new):
    """What moved between two fact sheets for the same week's preview: lineup holes filled or opened, injury news,
    projections and win chances."""
    def sides(f):
        out = {}
        for g in f.get("games_closest_first") or []:
            for k in ("favorite", "underdog"):
                out[g[k]["team"]] = (g[k], g)
        return out
    a, b = sides(old), sides(new)
    out = []
    for x in set(new.get("team_renames_this_week") or []) - set(old.get("team_renames_this_week") or []):
        out.append(f"team renamed since the earlier column: {x}")
    seen = {json.dumps(x, sort_keys=True) for x in old.get("trades_this_week") or []}
    for x in new.get("trades_this_week") or []:
        if json.dumps(x, sort_keys=True) not in seen:
            out.append("new trade since the earlier column: " + "; ".join(
                f"{sd['team']} got " + (", ".join(g["player"] for g in sd["got"]) or "draft picks") for sd in x["sides"]))
    for team, (s, g) in b.items():
        if team not in a:
            continue
        o, og = a[team]
        name = lambda x: x.split(" (")[0]
        for key, label in (("empty_lineup_slots", "in the starting lineup projected for zero"), ("on_bye", "on bye"), ("injured", "on the injury report")):
            was = {name(x) for x in o.get(key) or []}
            now = {name(x) for x in s.get(key) or []}
            if was - now:
                out.append(f"{team}: {', '.join(sorted(was - now))} no longer {label}" + (" (lineup fixed)" if key == "empty_lineup_slots" else ""))
            if now - was:
                out.append(f"{team}: {', '.join(sorted(now - was))} now {label}")
        if abs((s.get("projected") or 0) - (o.get("projected") or 0)) >= 3:
            out.append(f"{team}: projection {o.get('projected')} -> {s.get('projected')}")
        if g["favorite"]["team"] == team:
            if og["favorite"]["team"] != team:
                out.append(f"{team} is now the favorite (was the underdog)")
            elif abs(g["favorite_win_chance"] - og["favorite_win_chance"]) >= 8:
                out.append(f"{team}'s win chance {og['favorite_win_chance']}% -> {g['favorite_win_chance']}%")
    return out


def _written_for(kind, facts):
    """Columns already written for this week of this season, oldest first. The cache outlives a season, so one written for
    the same week number of an earlier season doesn't count."""
    def season(path):
        d = _load_meta(path)
        when = (d.get("written") or "")[:7]
        return (d.get("facts") or {}).get("season") or (str(int(when[:4]) - (when[5:] < "06")) if when else None)
    done = sorted(glob.glob(os.path.join(CACHE, f"{kind}-{facts['week']}-*.json")), key=os.path.getmtime)
    return [p for p in done if not facts.get("season") or season(p) in (None, str(facts["season"]))]


def has_column(kind, season, week):
    return bool(_written_for(kind, {"season": season, "week": week}))


def write(kind, facts, use_claude=True, final=False):
    """Paragraphs of HTML for 'recap', 'preview' or 'rivalry', plus who wrote them. use_claude=False sticks to the built-in writer.

    Columns cost money to write, so once one exists it is reused unless there's a reason to redo it: a recap, or a
    preview whose week has been played (final=True), never changes again; the live preview and the rivalry column are
    rewritten only when COMMENTARY_REFRESH=1 (the scheduled Tuesday/Thursday runs and manual runs), not on code pushes."""
    if not facts:
        return None, None
    key = hashlib.sha256(json.dumps([MODEL, SYSTEM, kind, facts], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    path = os.path.join(CACHE, f"{kind}-{facts['week']}-{key}.json")
    paras = None
    keep = kind == "recap" or final or os.environ.get("COMMENTARY_REFRESH") != "1"
    if kind == "rivalry":
        # the all-time column is rewritten on a Tuesday run once the last one is RIVALRY_EVERY_DAYS old (every 8th Tuesday)
        done = sorted(glob.glob(os.path.join(CACHE, f"{kind}-{facts['week']}-*.json")), key=os.path.getmtime)
        written = _load_meta(done[-1]).get("written") if done else None
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(written)).days if written else None
        keep = os.environ.get("RIVALRY_REFRESH") != "1" or (age is not None and age < RIVALRY_EVERY_DAYS)
    if use_claude and keep and not os.path.exists(path):
        # reuse the latest column written for this week, even if the stats behind it have shifted since.
        done = _written_for(kind, facts)
        if done:
            path = done[-1]
    if os.path.exists(path):
        paras = _load(path)[0]
    else:
        ask_facts = facts
        if kind == "preview" and use_claude:
            # a rewrite of this week's preview (Thursday after Tuesday's): show the writer what it said and what changed since
            earlier = _written_for(kind, facts)
            if earlier:
                old_paras, old_facts = _load(earlier[-1])
                if old_paras:
                    ask_facts = dict(facts, since_earlier_column={"earlier_column": old_paras,
                                                                  "changes_since_then": _preview_changes(old_facts, facts) if old_facts else None})
        paras = _claude(kind, ask_facts) if use_claude else None
        if paras:
            os.makedirs(CACHE, exist_ok=True)
            with open(path, "w") as f:
                json.dump({"paras": paras, "facts": facts, "written": dt.datetime.now(dt.timezone.utc).isoformat()}, f, ensure_ascii=False)
    by = "Claude"
    if not paras:
        rnd = random.Random(f"{kind}-{facts['week']}")
        paras, by = {"recap": _recap_lines, "preview": _preview_lines, "rivalry": _rivalry_lines}[kind](facts, rnd), "the robot"
    out = []
    for p in paras:
        p = html.escape(p)
        out.append(re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", p))
    return out, by
