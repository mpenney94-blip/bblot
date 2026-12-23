"""Blown leads and comebacks: how high each team's win probability climbed in the games it lost, and how low it fell in the
games it won, for one season and all-time. The same file is used by the Clampions and BBLOT dashboards."""
import collections

from dashboard.nemesis import _playoff_games
from dashboard.render import esc, signed

BLOWN, COMEBACK = 0.75, 0.25  # a loss after being above BLOWN; a win after being below COMEBACK


def season(lg, load, through=None):
    """({owner: [game]}, [weeks with no win probability]); load(week) gives winprob.win_probability's result or None.
    Regular season plus winners-bracket playoff games. game = {week, opp (owner), pf, pa, won, pre, best, worst, playoff}."""
    pairs = [(w, {frozenset(p) for p in lg.opponent(w).items()}, False) for w in lg.weeks if w in lg.reg_weeks]
    po = collections.defaultdict(set)
    for w, a, b in _playoff_games(lg):
        po[w].add(frozenset((a, b)))
    pairs += [(w, g, True) for w, g in sorted(po.items())]
    if through is not None:  # as things stood after week `through`
        pairs = [p for p in pairs if p[0] <= through]
    out, missing = collections.defaultdict(list), []
    for w, want, playoff in pairs:
        wp = load(w)
        if not wp:
            missing.append(w)
            continue
        for m in wp["matchups"]:
            h, a = m["home"], m["away"]
            if frozenset((h["roster_id"], a["roster_id"])) not in want or h["points"] == a["points"]:
                continue
            ps = [s[1] for s in m["series"]]
            for me, op, p in ((h, a, ps), (a, h, [1 - x for x in ps])):
                out[lg.owner[me["roster_id"]]].append({
                    "week": w, "opp": lg.owner[op["roster_id"]], "pf": round(me["points"], 2), "pa": round(op["points"], 2),
                    "won": me["points"] > op["points"], "pre": round(p[0], 4), "best": round(max(p), 4), "worst": round(min(p), 4),
                    "playoff": playoff})
    return dict(out), missing


def alltime(sums):
    """{owner: [game + season]} from every season's summary."""
    out = collections.defaultdict(list)
    for x in sums:
        for o, games in ((x.get("swings") or {}).get("games") or {}).items():
            out[o] += [dict(g, season=x["season"]) for g in games]
    return dict(out)


def week_facts(lg, w):
    """For the week-w recap: each game that was a blown lead for one side and so a comeback for the other, with both teams'
    counts through week w and where the collapse ranks all-time. Needs lg.load_wp (set by the build with win probability)."""
    load = getattr(lg, "load_wp", None)
    if not load:
        return []
    now, _ = season(lg, load, through=w)
    past = alltime(getattr(lg, "past_sums", None) or [])
    name = {o: lg.team[r] for r, o in lg.owner.items()}
    count = lambda games, k: len(tally(games)[k])
    every = sorted((g["best"] for src in (now, past) for games in src.values() for g in tally(games)["blown"]), reverse=True)
    out = []
    for o, games in now.items():
        for g in tally(games)["blown"]:
            if g["week"] != w:
                continue
            x = g["opp"]
            out.append({"blew_it": name[o], "came_back": name[x], "score": f'{g["pa"]:.1f}-{g["pf"]:.1f}',
                        "loser_peak_win_odds": pct(g["best"]), "winner_lowest_win_odds": pct(1 - g["best"]),
                        "worst_collapse_rank_in_league_history": f'{every.index(g["best"]) + 1} of {len(every)}',
                        "loser_blown_leads": {"this_season": count(now[o], "blown"), "all_time": count(now[o] + past.get(o, []), "blown")},
                        "winner_comebacks": {"this_season": count(now[x], "back"), "all_time": count(now[x] + past.get(x, []), "back")}})
    return sorted(out, key=lambda f: int(f["worst_collapse_rank_in_league_history"].split()[0]))


def pct(p):
    """A chance as text, never rounding a game that was still open to 0% or 100%."""
    return "over 99.9%" if p > .9994 else "under 0.1%" if p < .0006 else f"{100 * p:.1f}%"


def tally(games):
    lost, won = [g for g in games if not g["won"]], [g for g in games if g["won"]]
    return {"lost": lost, "won": won, "favored": [g for g in lost if g["best"] > .5], "trailed": [g for g in won if g["worst"] < .5],
            "blown": [g for g in lost if g["best"] > BLOWN], "back": [g for g in won if g["worst"] < COMEBACK]}


def html(data, name_of, key, missing=()):
    """data: {owner: games}. One row per team, with a dropdown of the games behind the counts."""
    if not data:
        return '<div class="panel muted">No win probability data yet.</div>'
    rows = [(name_of(o), tally(g)) for o, g in data.items()]
    rows.sort(key=lambda r: (len(r[1]["back"]) - len(r[1]["blown"]), -len(r[1]["blown"]), r[0].lower()))

    def when(g):
        return (f'{g["season"]} ' if g.get("season") else "") + f'wk {g["week"]}' + (" (playoffs)" if g["playoff"] else "")

    def games_table(title, games, k, cut, over):
        if not games:
            return f'<div style="flex:1;min-width:min(380px,100%)"><b>{title}</b><div class="muted">None</div></div>'
        body = "".join(
            f'<tr><td class="muted" style="white-space:nowrap">{when(g)}</td><td>{esc(name_of(g["opp"]))}'
            f'<div class="muted" style="font-size:12px;white-space:nowrap">{g["pf"]:.1f}–{g["pa"]:.1f}</div></td>'
            f'<td class="n" style="white-space:nowrap">' + (f'<b class="{"neg" if over else "pos"}">{pct(g[k])}</b>' if (g[k] > cut) == over else pct(g[k]))
            + '</td></tr>' for g in sorted(games, key=lambda g: -g[k] if over else g[k]))
        return (f'<div style="flex:1;min-width:min(380px,100%)"><b>{title}</b><table class="picks"><tr><td class="muted">Week</td><td class="muted">Opponent</td>'
                f'<td class="n muted">{"Best" if over else "Worst"} odds</td></tr>{body}</table></div>')
    trs = []
    for i, (name, t) in enumerate(rows):
        nb, nc = len(t["blown"]), len(t["back"])
        top = max(t["lost"], key=lambda g: g["best"], default=None)
        low = min(t["won"], key=lambda g: g["worst"], default=None)

        def ext(g, k):
            return (f'<td data-v="{g[k]:.4f}" style="min-width:130px">{pct(g[k])}<div class="muted" style="font-size:12px">{when(g)} vs. '
                    f'{esc(name_of(g["opp"]))}</div></td>') if g else '<td class="muted">–</td>'
        trs.append(
            f'<tr class="xrow" tabindex="0" role="button" aria-expanded="false" aria-controls="{key}-{i}">'
            f'<td class="team" style="white-space:nowrap" data-v="{esc(name.lower())}"><span class="chev" aria-hidden="true">▸</span> {esc(name)}</td>'
            f'<td class="n" data-v="{nb}">{nb}</td><td class="n" data-v="{nc}">{nc}</td>'
            f'<td class="n team {"pos" if nc > nb else "neg" if nc < nb else ""}" data-v="{nc - nb}">{signed(nc - nb, 0)}</td>'
            f'<td class="n" data-v="{len(t["favored"]) / max(1, len(t["lost"])):.4f}" style="white-space:nowrap">{len(t["favored"])} of {len(t["lost"])}</td>'
            f'{ext(top, "best")}{ext(low, "worst")}</tr>'
            f'<tr class="xdetail" id="{key}-{i}" hidden><td colspan="7"><div class="xpin" style="display:flex;flex-wrap:wrap;gap:24px;width:min(860px,calc(100vw - 64px))">'
            + games_table("Lost after being favored", t["favored"], "best", BLOWN, True)
            + games_table("Won after being the underdog", t["trailed"], "worst", COMEBACK, False) + '</div></td></tr>')
    gap = f' No win probability was available for week{"s" if len(missing) > 1 else ""} {", ".join(map(str, missing))}.' if missing else ""
    return ('<div class="panel scroll"><table class="sortable expand"><thead><tr><th>Team</th><th class="n">Blown leads</th><th class="n">Comebacks</th>'
            '<th class="n">Net</th><th class="n">Losses when favored</th><th>Best odds in a loss</th><th>Worst odds in a win</th></tr></thead>'
            f'<tbody>{"".join(trs)}</tbody></table></div>'
            f'<p class="note">Blown lead = a loss after being above {BLOWN:.0%} to win at any point; comeback = a win after dropping below {COMEBACK:.0%}. '
            'Losses when favored = losses where the team was above 50% at some point, before kickoff included. Odds come from the win '
            'probability model (projections plus ESPN play-by-play). Regular season and winners-bracket playoff games, not the 5th-place '
            f'game. Click a team for the games; blown leads and comebacks are in color.{gap}</p>')
