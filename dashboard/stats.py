"""Load a Sleeper league's season and compute the dashboard's stats."""

import collections
import os
import json
import datetime as dt
import statistics as st

import winprob
from dashboard import config
from sleeper import SleeperClient

POSITIONS = ["QB", "RB", "WR", "TE", "K", "DEF"]
FLEX = {"FLEX": ("RB", "WR", "TE"), "SUPER_FLEX": ("QB", "RB", "WR", "TE"),
        "REC_FLEX": ("WR", "TE"), "WRRB_FLEX": ("RB", "WR")}


class League:
    """Everything the dashboard needs about one league, through the last scored week."""

    def __init__(self, league_id, client=None):
        c = self.client = client or SleeperClient()
        self.id = league_id
        self.info = c.league(league_id)
        self.name = self.info["name"]
        self.season = self.info["season"]
        self.scoring = self.info["scoring_settings"]
        self.slots = [s for s in self.info["roster_positions"] if s not in ("BN", "IR", "TAXI")]
        st_ = self.info["settings"]
        last = st_.get("last_scored_leg", 0)
        if st_.get("playoff_week_start"):  # season stats cover the regular season; playoff weeks include teams with no game
            last = min(last, st_["playoff_week_start"] - 1)
        self.weeks = list(range(st_.get("start_week", 1), last + 1))
        self.complete = self.info.get("status") == "complete"
        users = {u["user_id"]: u for u in c.league_users(league_id)}
        self.team, self.roster_now, self.division, self.owner = {}, {}, {}, {}
        self.taxi_now, self.reserve_now = {}, {}
        for r in c.rosters(league_id):
            self.roster_now[r["roster_id"]] = set(r.get("players") or [])
            self.taxi_now[r["roster_id"]] = set(r.get("taxi") or [])
            self.reserve_now[r["roster_id"]] = set(r.get("reserve") or [])
            self.division[r["roster_id"]] = (r.get("settings") or {}).get("division")
            u = users.get(r["owner_id"]) or {}
            self.owner[r["roster_id"]] = r.get("owner_id") or f"roster-{r['roster_id']}"  # the manager, which outlives team names
            self.team[r["roster_id"]] = (u.get("metadata") or {}).get("team_name") or u.get("display_name") or f"Team {r['roster_id']}"
        self.players = c.players()
        self.matchups = {w: c.matchups(league_id, w) for w in self.weeks}
        self.pts = collections.defaultdict(dict)  # player_id -> week -> league-scored points (anyone, rostered or not)
        self.played = collections.defaultdict(set)  # week -> players who were active for a game
        self.raw = {}  # week -> player_id -> Sleeper's raw stat line (players who played)
        for w in self.weeks:
            self.load_points(w)
        self.set_inactive(self.weeks)
        self.transactions = []
        for w in self.weeks + [self.weeks[-1] + 1] if self.weeks else []:
            self.transactions += [dict(t, leg=w) for t in c.transactions(league_id, w)]  # includes failed waiver claims
        drafts = c.league_drafts(league_id)
        self.picks = c.draft_picks(drafts[0]["draft_id"]) if drafts else []
        self.draft_time = (drafts[0].get("last_picked") or drafts[0].get("start_time") or 0) / 1000 if drafts else 0
        self._kickoffs = {}
        st_ = self.info["settings"]
        self.playoff_teams = st_.get("playoff_teams") or 0
        self.faab_budget = st_.get("waiver_budget") or 100  # FAAB per team this season ($100 in 2025, $1000 from 2026)
        self.playoff_start = st_.get("playoff_week_start") or 0
        self.reg_weeks = list(range(st_.get("start_week", 1), self.playoff_start)) if self.playoff_start else self.weeks
        self.next_week = self.weeks[-1] + 1 if self.weeks else 1
        self._proj = {}
        self.champion = None
        if self.complete:
            bracket = winprob._fetch(f"https://api.sleeper.app/v1/league/{league_id}/winners_bracket") or []
            final = next((m for m in bracket if m.get("p") == 1 and m.get("w")), None)
            self.champion = self.team.get(final["w"]) if final else None
        sched = winprob._fetch(f"https://api.sleeper.app/schedule/nfl/regular/{self.season}")
        all_teams = {t for g in sched for t in (g["home"], g["away"])}
        self.bye = {w: all_teams - {t for g in sched if g["week"] == w for t in (g["home"], g["away"])} for w in {g["week"] for g in sched}}

    # ---- helpers
    def set_inactive(self, weeks):
        """Take taxi and IR players out of the lineup math for these weeks (they stay in the roster's "players")."""
        self.inactive = _inactive_players(self)  # (week, roster) -> taxi and IR players, who couldn't have been started
        for w in weeks:
            for m in self.matchups[w]:
                out_ = self.inactive.get((w, m["roster_id"]), set())
                if out_ and m.get("players_points"):
                    m["inactive_points"] = {p: v for p, v in m["players_points"].items() if p in out_ and p not in m["starters"]}
                    m["players_points"] = {p: v for p, v in m["players_points"].items() if p not in m["inactive_points"]}

    def load_points(self, w):
        """Every player's league-scored points for week w, whose matchups must be loaded."""
        rows = winprob._fetch(f"https://api.sleeper.app/stats/nfl/{self.season}/{w}?season_type=regular"
                              + "".join(f"&position[]={p}" for p in POSITIONS))
        for r in rows:
            s = r.get("stats") or {}
            if s.get("gp") or r["player_id"].isalpha():  # gms_active is set for injured players who sat
                self.raw.setdefault(w, {})[r["player_id"]] = s
                self.pts[r["player_id"]][w] = round(winprob.score_stats(s, self.scoring), 2)
                self.played[w].add(r["player_id"])
        for m in self.matchups[w]:  # Sleeper's own numbers win where we have them
            for pid, v in (m.get("players_points") or {}).items():
                self.pts[pid][w] = v

    def name_of(self, pid):
        if pid.isalpha():
            return f"{pid} D/ST"
        return (self.players.get(pid) or {}).get("full_name") or pid

    def pos_of(self, pid):
        return "DEF" if pid.isalpha() else (self.players.get(pid) or {}).get("position")

    def scores(self, w):
        return {m["roster_id"]: m["points"] or 0.0 for m in self.matchups[w]}

    def opponent(self, w):
        ms = self.matchups[w]
        by = collections.defaultdict(list)
        for m in ms:
            if m.get("matchup_id") is not None:
                by[m["matchup_id"]].append(m["roster_id"])
        return {a: b for pair in by.values() if len(pair) == 2 for a, b in (pair, pair[::-1])}

    def proj(self, w):
        """(league-scored projection by player, team by player) for week w."""
        if w not in self._proj:
            self._proj[w] = winprob.projections(self.season, w, self.scoring)
        return self._proj[w]

    def matchups_for(self, w):
        if w not in self.matchups:
            self.matchups[w] = self.client.matchups(self.id, w)
        return self.matchups[w]

    def kickoffs(self, w):
        if w not in self._kickoffs:
            g = winprob.espn_games(self.season, w)
            self._kickoffs[w] = (min(x["kickoff"] for x in g), max(x["kickoff"] for x in g)) if g else (0, 0)
        return self._kickoffs[w]

    def first_week_after(self, ts):
        """First week whose games had not all kicked off by unix time ts."""
        for w in self.weeks:
            if ts < self.kickoffs(w)[1]:
                return w
        return (self.weeks[-1] + 1) if self.weeks else 1


def _inactive_players(lg):
    """{(week, roster): taxi + IR players}. Sleeper's weekly matchups list taxi and IR players with the bench and gives no
    history of those slots, so each build of a current season saves a snapshot of every team's taxi and IR lists for
    the coming week (next to the cached columns), and earlier weeks of the current season fall back to today's taxi lists
    (taxi players can only be promoted, never sent back). IR without a snapshot isn't guessed: a player on IR wasn't
    playing, so he scored nothing that could change a best possible lineup."""
    path = os.path.join(os.environ.get("COMMENTARY_CACHE", os.path.join(".cache", "commentary")), f"inactive-{lg.id}.json")
    log = {}
    if os.path.exists(path):
        with open(path) as f:
            log = json.load(f)
    # once playoff weeks are scored, only the playoff view (whose weeks reach that far) may save the coming week's lists
    behind = (lg.info["settings"].get("last_scored_leg") or 0) > (lg.weeks[-1] if lg.weeks else 0)
    if not lg.complete and lg.weeks is not None and not behind:
        nxt = str((lg.weeks[-1] + 1) if lg.weeks else 1)
        snap = {str(r): sorted(lg.taxi_now.get(r, set()) | lg.reserve_now.get(r, set())) for r in lg.team}
        if log.get(nxt) != snap:
            log[nxt] = snap
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(log, f)
            os.replace(tmp, path)
    out = {}
    for w in lg.weeks:
        for r in lg.team:
            if str(w) in log:
                out[(w, r)] = set(log[str(w)].get(str(r), []))
            elif not lg.complete:
                out[(w, r)] = set(lg.taxi_now.get(r, set()))
    return out


def _result(a, b):
    return 0 if a > b else 1 if a < b else 2


def allplay(lg):
    rows = []
    for r, name in lg.team.items():
        ap, real, pf, pa = [0, 0, 0], [0, 0, 0], 0.0, 0.0
        for w in lg.weeks:
            sc, opp = lg.scores(w), lg.opponent(w)
            pf += sc[r]
            for o, v in sc.items():
                if o != r:
                    ap[_result(sc[r], v)] += 1
            if r in opp:
                pa += sc[opp[r]]
                real[_result(sc[r], sc[opp[r]])] += 1
        games = sum(real)
        pct = (ap[0] + ap[2] / 2) / sum(ap) if sum(ap) else 0
        rows.append({"team": name, "roster_id": r, "allplay": ap, "pct": pct, "record": real, "pf": pf, "pa": pa,
                     "luck": real[0] + real[2] / 2 - pct * games})
    rows.sort(key=lambda x: (-x["pct"], -x["pf"]))
    return rows


def schedule_swap(lg, order):
    """grid[i][j] = wins team order[i] would have with order[j]'s schedule."""
    def wins(t, u):
        n = 0
        for w in lg.weeks:
            sc, opp = lg.scores(w), lg.opponent(w)
            o = opp.get(u)
            if o is None:
                continue
            if o == t:
                o = u
            n += sc[t] > sc[o]
        return n
    return [[wins(t, u) for u in order] for t in order]


def _optimal(lg, pp):
    avail = sorted(pp.items(), key=lambda kv: -kv[1])
    used, tot = [], 0.0
    for s in sorted(lg.slots, key=lambda s: s in FLEX):
        ok = FLEX.get(s, (s,))
        for pid, v in avail:
            if pid not in used and lg.pos_of(pid) in ok:
                used.append(pid)
                tot += v
                break
    return tot, used


def bench(lg):
    out = {r: {"team": n, "lost": 0.0, "flips": [], "worst": None, "perfect": []} for r, n in lg.team.items()}
    for w in lg.weeks:
        sc, opp = lg.scores(w), lg.opponent(w)
        for m in lg.matchups[w]:
            r = m["roster_id"]
            opt, used = _optimal(lg, m.get("players_points") or {})
            out[r]["lost"] += opt - sc[r]
            if perfect_lineup(lg, m):
                out[r]["perfect"].append(w)
            if r in opp and sc[r] < sc[opp[r]] < opt:
                out[r]["flips"].append(w)
            for pid in used:
                if pid not in m["starters"]:
                    v = m["players_points"][pid]
                    if not out[r]["worst"] or v > out[r]["worst"]["pts"]:
                        out[r]["worst"] = {"player": lg.name_of(pid), "pts": v, "week": w}
    return sorted(out.values(), key=lambda x: -x["lost"])


def pickups(lg):
    """Waiver and free-agent adds, with points per game while on the adding team's roster."""
    roster = {(m["roster_id"], w): (set(m.get("players") or []), m.get("players_points") or {})
              for w in lg.weeks for m in lg.matchups[w]}
    seen, out = set(), []
    for t in sorted(lg.transactions, key=lambda t: t["status_updated"]):
        if t["type"] not in ("waiver", "free_agent") or t["status"] != "complete":
            continue
        for pid, r in (t.get("adds") or {}).items():
            if (r, pid) in seen or lg.pos_of(pid) not in POSITIONS:
                continue
            seen.add((r, pid))
            weeks = [w for w in lg.weeks if w >= t["leg"] and pid in roster.get((r, w), (set(), {}))[0] and w in lg.pts.get(pid, {})]
            if not weeks:
                continue
            total = sum(roster[(r, w)][1].get(pid, 0) for w in weeks)
            # flipped in a trade: what he scored for the rest of the season after it is value the pickup created
            traded = next((x for x in sorted(lg.transactions, key=lambda x: x["status_updated"])
                           if x["type"] == "trade" and x["status"] == "complete" and (x.get("drops") or {}).get(pid) == r
                           and x["status_updated"] > t["status_updated"]), None)
            after = sum(lg.pts[pid].get(w, 0) for w in lg.weeks if traded and w >= traded["leg"] and pid in lg.played[w]
                        and pid not in roster.get((r, w), (set(), {}))[0])
            out.append({"player": lg.name_of(pid), "pos": lg.pos_of(pid), "team": lg.team[r],
                        "bid": (t.get("settings") or {}).get("waiver_bid", 0) if t["type"] == "waiver" else 0, "budget": lg.faab_budget,
                        "how": "waiver" if t["type"] == "waiver" else "free agent",
                        "games": len(weeks), "total": total, "ppg": total / len(weeks),
                        "traded_wk": traded["leg"] if traded else None,
                        "traded_to": lg.team.get((traded.get("adds") or {}).get(pid)) if traded else None,
                        "after_trade": after})
    return out


def stints(lg):
    """Every stretch a player spent on a roster this season: {"owner", "rid", "pid", "how" (draft/waiver/free_agent/trade),
    "start", "end" (unix seconds; end None = still there / season over), "ended" (drop/trade/None)}. Draft-day stints start
    when the draft finished. Transactions carry exact timestamps, so short stays are measured to the hour."""
    events = []  # (time, order, kind, roster, pid, how)
    for p in lg.picks:
        if p.get("roster_id"):
            events.append((lg.draft_time, 0, "add", p["roster_id"], p["player_id"], "draft"))
    for t in lg.transactions:
        if t["status"] != "complete":
            continue
        ts = t["status_updated"] / 1000
        for pid, r in (t.get("drops") or {}).items():
            events.append((ts, 1, "drop", r, pid, t["type"]))
        for pid, r in (t.get("adds") or {}).items():
            events.append((ts, 2, "add", r, pid, t["type"]))
    open_, out = {}, []
    for ts, _, kind, r, pid, how in sorted(events):
        key = (r, pid)
        if kind == "add":
            if key not in open_:
                open_[key] = {"rid": r, "owner": lg.owner.get(r), "pid": pid, "how": how, "start": ts, "end": None, "ended": None}
        elif key in open_:
            st_ = open_.pop(key)
            st_["end"], st_["ended"] = ts, "trade" if how == "trade" else "drop"
            out.append(st_)
    out += list(open_.values())
    return out


def churn(lg, top=10):
    """Roster churn lists for one season (see stints)."""
    ss = stints(lg)
    end_of = (lg.kickoffs(lg.weeks[-1])[1] + 4 * 3600) if lg.complete and lg.weeks else dt.datetime.now(dt.timezone.utc).timestamp()
    on = {(m["roster_id"], w): set(m.get("players") or []) for w in lg.weeks for m in lg.matchups[w]}

    def row(x):
        secs = max(0, (x["end"] or end_of) - x["start"])
        w0 = lg.first_week_after(x["start"])
        w1 = lg.first_week_after(x["end"]) if x["end"] else 99  # first week he was gone for
        weeks = [w for w in lg.weeks if w0 <= w < w1 and x["pid"] in on.get((x["rid"], w), ())]
        pts = sum(lg.pts.get(x["pid"], {}).get(w, 0) for w in weeks)
        return {"owner": x["owner"], "team": lg.team.get(x["rid"]), "player": lg.name_of(x["pid"]), "pos": lg.pos_of(x["pid"]),
                "secs": round(secs), "games": len(weeks), "pts": round(pts, 1), "start_wk": w0, "ongoing": x["end"] is None,
                "season_over": lg.complete}

    draft_cuts = sorted((row(x) for x in ss if x["how"] == "draft" and x["ended"] == "drop"), key=lambda r: r["secs"])[:top]
    quick = sorted((row(x) for x in ss if x["how"] in ("waiver", "free_agent") and x["ended"] == "drop"), key=lambda r: r["secs"])[:top]
    held = sorted((row(x) for x in ss if x["how"] in ("waiver", "free_agent")), key=lambda r: (-(r["secs"] // 86400), -r["pts"]))[:top]
    def stint(x):
        r = row(x)
        return {"team": r["team"], "owner": x["owner"], "how": x["how"], "added": round(x["start"]),
                "left": round(x["end"]) if x["end"] else None, "ended": x["ended"], "start_wk": r["start_wk"],
                "games": r["games"], "pts": r["pts"]}

    adds = collections.Counter((x["owner"], x["pid"]) for x in ss if x["how"] in ("waiver", "free_agent"))
    repeat = [{"owner": o, "team": next((lg.team[r] for r in lg.team if lg.owner[r] == o), None), "player": lg.name_of(p),
               "pos": lg.pos_of(p), "adds": n,
               "stints": [stint(x) for x in sorted(ss, key=lambda x: x["start"]) if x["owner"] == o and x["pid"] == p]}
              for (o, p), n in adds.most_common() if n >= 2][:top]
    teams = collections.defaultdict(list)
    for x in sorted(ss, key=lambda x: x["start"]):
        if not teams[x["pid"]] or teams[x["pid"]][-1] != x["owner"]:
            teams[x["pid"]].append(x["owner"])
    travel = {p: {"player": lg.name_of(p), "pos": lg.pos_of(p), "owners": os_,
                  "stints": [stint(x) for x in sorted(ss, key=lambda x: x["start"]) if x["pid"] == p]}
              for p, os_ in teams.items()
              if len(set(os_)) >= 2 and lg.pos_of(p) not in ("K", "DEF")}  # streamed kickers and defenses would swamp it
    return {"draft_cuts": draft_cuts, "quick_cuts": quick, "longest_held": held, "repeat_adds": repeat, "travel": travel}


def perfect_bids(lg):
    """Contested waiver claims won by exactly $1 over the next-highest bid."""
    claims, _ = waiver_wars(lg)
    owner = {n: lg.owner[r] for r, n in lg.team.items()}
    out = []
    for c in claims:
        top = c["losers"][0]["bid"]
        if c["win_bid"] - top != 1:
            continue
        out.append({"player": c["player"], "pos": c["pos"], "week": c["week"], "team": c["winner"], "owner": owner.get(c["winner"]), "budget": c["budget"],
                    "bid": c["win_bid"], "runner_bid": top,
                    "runners": sorted({x["team"] for x in c["losers"] if x["bid"] == top}),
                    "runner_owners": sorted({owner.get(x["team"]) for x in c["losers"] if x["bid"] == top} - {None}),
                    "bidders": 1 + len({x["team"] for x in c["losers"]}), "since": round(c["since"], 1), "games": c["games"]})
    return sorted(out, key=lambda x: -x["since"])


def fractalverse(lg):
    """First-round what-ifs: for every team and every other first-round pick B, the team's record had B been its first-
    rounder all season instead of its own pick A.
      - B starts every week he plays: in A's spot when A started, otherwise in place of the lowest-scoring starter in a
        slot B is eligible for (A was out or on bye).
      - B doesn't play: A's spot (if A started) goes to the best eligible bench player.
      - Against the team that actually drafted B, that team's score loses B's points (if he started for it) and gets the
        average first-rounder's weekly score instead (over games first-rounders actually played).
    Regular season only."""
    r1 = sorted((p for p in lg.picks if p["round"] == 1 and p.get("roster_id") in lg.team), key=lambda p: p["pick_no"])
    if not r1 or not lg.weeks:
        return None
    pick_of = {p["roster_id"]: p["player_id"] for p in r1}
    drafter = {p["player_id"]: p["roster_id"] for p in r1}
    r1_games = [lg.pts[p["player_id"]].get(w, 0) for p in r1 for w in lg.weeks if p["player_id"] in lg.played[w]]
    avg_r1 = sum(r1_games) / len(r1_games) if r1_games else 0.0
    weeks = [w for w in lg.weeks if w in lg.reg_weeks]
    mu = {w: {m["roster_id"]: m for m in lg.matchups[w]} for w in weeks}
    opp = {w: lg.opponent(w) for w in weeks}

    def ok(slot, pid):
        return lg.pos_of(pid) in FLEX.get(slot, (slot,))

    def score_with(r, w, A, B):
        m = mu[w][r]
        score = m["points"] or 0.0
        st, sp = m["starters"], m.get("starters_points") or []
        pts = {p: (v or 0.0) for p, v in zip(st, sp)}
        bench = {p: v for p, v in (m.get("players_points") or {}).items() if p not in st}
        b_played = B in lg.played[w]
        b_pts = lg.pts.get(B, {}).get(w, 0.0) if b_played else 0.0
        note = ""
        if B in st:  # already in this lineup (came over in a trade): nothing to add
            return score, "already in the lineup"
        if A in st:
            slot = lg.slots[st.index(A)]
            if b_played:
                return score - pts[A] + b_pts, f"{lg.name_of(B)} {b_pts:.1f} for {lg.name_of(A)} {pts[A]:.1f}"
            fill = max(((v, p) for p, v in bench.items() if p != A and ok(slot, p)), default=(0.0, None))
            return score - pts[A] + fill[0], (f"{lg.name_of(B)} out: {lg.name_of(fill[1])} {fill[0]:.1f} off the bench for "
                                              f"{lg.name_of(A)} {pts[A]:.1f}" if fill[1] else f"{lg.name_of(B)} out, empty slot")
        if b_played:
            spots = [(pts[p], p) for i, p in enumerate(st) if p != "0" and ok(lg.slots[i], B)]
            spots += [(0.0, None) for i, p in enumerate(st) if p == "0" and ok(lg.slots[i], B)]
            if spots:
                low = min(spots, key=lambda t: t[0])
                return score - low[0] + b_pts, (f"{lg.name_of(B)} {b_pts:.1f} for {lg.name_of(low[1])} {low[0]:.1f}"
                                                if low[1] else f"{lg.name_of(B)} {b_pts:.1f} in an empty slot")
        return score, note

    def result(a, b):
        return "W" if a > b else "L" if a < b else "T"

    teams, out = [], {}
    for r in lg.team:
        A = pick_of.get(r)
        if not A:
            continue
        actual = [0, 0, 0]
        pf = 0.0
        for w in weeks:
            o = opp[w].get(r)
            if o is None:
                continue
            a_, b_ = mu[w][r]["points"] or 0, mu[w][o]["points"] or 0
            actual["WLT".index(result(a_, b_))] += 1
            pf += a_
        teams.append({"rid": r, "team": lg.team[r], "own": lg.name_of(A), "own_pos": lg.pos_of(A), "record": actual, "pf": round(pf, 1)})
        out[r] = {}
        for p in r1:
            B = p["player_id"]
            if B == A:
                continue
            rec, npf, rows = [0, 0, 0], 0.0, []
            for w in weeks:
                o = opp[w].get(r)
                if o is None:
                    continue
                act, oact = mu[w][r]["points"] or 0.0, mu[w][o]["points"] or 0.0
                new, note = score_with(r, w, A, B)
                onew = oact
                if o == drafter.get(B):
                    om = mu[w][o]
                    if B in om["starters"]:
                        bpts = (om.get("starters_points") or [])[om["starters"].index(B)] or 0.0
                        onew = oact - bpts + avg_r1
                rec["WLT".index(result(new, onew))] += 1
                npf += new
                rows.append([w, lg.team[o], round(act, 2), round(new, 2), round(oact, 2), round(onew, 2),
                             result(act, oact), result(new, onew), note])
            out[r][B] = {"record": rec, "pf": round(npf, 1), "weeks": rows}
    players = [{"pid": p["player_id"], "name": lg.name_of(p["player_id"]), "pos": lg.pos_of(p["player_id"]), "pick": p["pick_no"],
                "by": lg.team[p["roster_id"]], "rid": p["roster_id"],
                "ppg": round(sum(lg.pts[p["player_id"]].get(w, 0) for w in lg.weeks if p["player_id"] in lg.played[w])
                             / max(1, sum(1 for w in lg.weeks if p["player_id"] in lg.played[w])), 1)} for p in r1]
    return {"teams": teams, "players": players, "results": out, "avg_r1": round(avg_r1, 2), "through": weeks[-1]}


def waiver_wars(lg):
    """Waiver claims more than one team made for the same player, and what the losers missed."""
    runs = collections.defaultdict(list)  # (player, waiver run time) -> every claim on him in that run
    for t in lg.transactions:
        if t["type"] == "waiver" and t.get("adds"):
            for pid in t["adds"]:
                runs[(pid, t["status_updated"] // 60000)].append(t)
    out = []
    for (pid, _), ts in runs.items():
        losers = [{"team": lg.team[t["adds"][pid]], "bid": (t.get("settings") or {}).get("waiver_bid", 0)} for t in ts
                  if t["status"] == "failed" and "claimed by another" in ((t.get("metadata") or {}).get("notes") or "")]
        win = next((t for t in ts if t["status"] == "complete"), None)
        if not losers or not win:
            continue
        leg = win["leg"]  # claims made earlier in the week can carry an earlier leg; the run counts from the winner's
        weeks = [w for w in lg.weeks if w >= leg and w in lg.pts.get(pid, {})]
        out.append({"player": lg.name_of(pid), "pos": lg.pos_of(pid), "week": leg, "budget": lg.faab_budget,
                    "winner": lg.team[win["adds"][pid]], "win_bid": (win.get("settings") or {}).get("waiver_bid", 0),
                    "losers": sorted(losers, key=lambda x: -x["bid"]), "since": sum(lg.pts[pid][w] for w in weeks), "games": len(weeks)})
    out.sort(key=lambda x: -x["since"])
    per_team = collections.defaultdict(lambda: {"lost": 0, "missed": 0.0, "best": None, "claims": []})
    for c in out:
        for lo in {x["team"]: x for x in c["losers"]}.values():
            t = per_team[lo["team"]]
            t["lost"] += 1
            t["claims"].append({"claim": c, "bid": lo["bid"]})
            t["missed"] += c["since"]
            if not t["best"] or c["since"] > t["best"]["since"]:
                t["best"] = c
    return out, dict(per_team)


def waiver_bids(lg):
    """Every team's waiver claims: how many bids, how many won, and how far each win was over the next-highest bid
    (the whole bid when nobody else claimed him, since the league minimum is $0)."""
    floor = lg.info["settings"].get("waiver_bid_min", 0)
    runs = collections.defaultdict(list)
    for t in lg.transactions:
        if t["type"] == "waiver" and t.get("adds"):
            for pid in t["adds"]:
                runs[(pid, t["status_updated"] // 60000)].append(t)
    budget = lg.faab_budget
    out = {r: {"team": n, "bids": 0, "won": 0, "spent": 0, "over": 0, "fa": 0, "claims": [], "budget": budget,
               "biggest": {"bid": 0, "player": None, "week": None, "budget": budget}}
           for r, n in lg.team.items()}
    for t in lg.transactions:  # free agent adds: no bid, but still a roster move
        if t["type"] == "free_agent" and t["status"] == "complete":
            for pid, r in (t.get("adds") or {}).items():
                if r in out:
                    out[r]["fa"] += 1
    for (pid, _), ts in runs.items():
        bid = lambda t: (t.get("settings") or {}).get("waiver_bid", 0)
        win = next((t for t in ts if t["status"] == "complete"), None)
        for t in ts:
            r = t["adds"][pid]
            others = [bid(o) for o in ts if o is not t and o["adds"][pid] != r]
            note = (t.get("metadata") or {}).get("notes") or ""
            c = {"week": t["leg"], "player": lg.name_of(pid), "pos": lg.pos_of(pid), "bid": bid(t), "won": t["status"] == "complete",
                 "next": max(others, default=None), "dropped": [lg.name_of(d) for d in (t.get("drops") or {})], "over": 0, "budget": budget}
            if c["won"]:
                c["over"] = bid(t) - max(others + [floor])
                out[r]["won"] += 1
                out[r]["spent"] += bid(t)
                out[r]["over"] += c["over"]
                if bid(t) > out[r]["biggest"]["bid"]:
                    out[r]["biggest"] = {"bid": bid(t), "player": c["player"], "week": c["week"], "budget": budget}
            elif win is not None and "claimed by another" in note:
                c["why"] = f'{lg.team[win["adds"][pid]]} won at {config.money_text(bid(win), budget)}'
            else:
                c["why"] = "roster would have been too full" if "too many players" in note else (note.rstrip(".") or "failed")
            out[r]["bids"] += 1
            out[r]["claims"].append(c)
    for x in out.values():
        x["moves"] = x["won"] + x["fa"]  # players actually added: waiver claims won plus free agent pickups
        x["claims"].sort(key=lambda c: (c["week"], -c["bid"]))
    return sorted(out.values(), key=lambda x: -x["over"])


def drop_regrets(lg, top=10, skip=("K", "DEF"), min_games=2):
    """Players a team cut who then outscored both what he gave that team and a replacement-level starter at his position.
    Kickers and defenses are left out: streaming them is a plan, not a mistake. A team re-adding the player ends that
    drop's window."""
    rostered = {(m["roster_id"], w): set(m.get("players") or []) for w in lg.weeks for m in lg.matchups[w]}
    started = {(m["roster_id"], w): set(m.get("starters") or []) for w in lg.weeks for m in lg.matchups[w]}
    adds = collections.defaultdict(list)  # (team, player) -> times the team added him
    for t in lg.transactions:
        if t["status"] == "complete":
            for p, r in (t.get("adds") or {}).items():
                adds[(r, p)].append(t["status_updated"])
    out = []
    for t in sorted(lg.transactions, key=lambda t: t["status_updated"]):
        if t["status"] != "complete" or t["type"] == "trade":
            continue
        for p, r in (t.get("drops") or {}).items():
            if lg.pos_of(p) in skip:
                continue
            eff = lg.first_week_after(t["status_updated"] / 1000)
            back = min((a for a in adds[(r, p)] if a > t["status_updated"]), default=None)
            end = lg.first_week_after(back / 1000) if back else lg.weeks[-1] + 1
            nfl = lambda w: lg.proj(w)[1].get(p) or (lg.players.get(p) or {}).get("team")
            # every week on the roster counts, bench and did-not-play weeks included (they scored 0 for the team); byes don't
            before = [w for w in lg.weeks if w < eff and p in rostered.get((r, w), ()) and nfl(w) not in lg.bye.get(w, set())]
            after = [w for w in lg.weeks if eff <= w < end and p in lg.played[w]]
            if not after:
                continue
            pts_after = sum(lg.pts[p].get(w, 0) for w in after)
            homes = collections.Counter(next((lg.team[o] for (o, ww), ps in rostered.items() if ww == w and p in ps), "free agent") for w in after)
            now = next((lg.team[o] for o, ps in lg.roster_now.items() if p in ps), None)
            out.append({"player": lg.name_of(p), "pid": p, "pos": lg.pos_of(p), "team": lg.team[r], "week": eff,
                        "before_games": len(before), "before": sum(lg.pts[p].get(w, 0) for w in before),
                        "after_games": len(after), "after": pts_after,
                        "best": max((lg.pts[p].get(w, 0), w) for w in after),
                        "kept_by": [h for h, _ in homes.most_common() if h != "free agent"],
                        "now": now, "readded": bool(back),
                        # points he scored while in another team's starting lineup, ie. the damage done elsewhere
                        "started_elsewhere": sum(lg.pts[p].get(w, 0) for w in after
                                                 if any(p in started.get((o, w), ()) for o in lg.team if o != r))})
    repl = _replacement(lg)
    for x in out:
        x["before_ppg"] = x["before"] / x["before_games"] if x["before_games"] else 0.0
        x["after_ppg"] = x["after"] / x["after_games"]
        x["repl"] = repl.get(x["pos"], 0.0)
        # how much better he's been per game than whatever the team could have had anyway: what he gave them, or a
        # replacement-level starter at his position, whichever is higher. Per game, so time on waivers doesn't count,
        # and against replacement level, so quarterbacks' bigger numbers don't crowd everyone else out.
        x["gain"] = x["after_ppg"] - max(x["before_ppg"], x["repl"])
    out = [x for x in out if x["after_games"] >= min_games and x["gain"] > 0]
    out.sort(key=lambda x: -x["gain"])
    return out[:top]


def carry(lg):
    """Where each team's starting-lineup points came from, by position and by player."""
    out = []
    for r, name in lg.team.items():
        by_pos, by_player = collections.Counter(), collections.Counter()
        for w in lg.weeks:
            m = next(m for m in lg.matchups[w] if m["roster_id"] == r)
            for pid, v in zip(m["starters"], m["starters_points"]):
                if pid != "0":
                    by_pos[lg.pos_of(pid) or "?"] += v
                    by_player[pid] += v
        total = sum(by_pos.values()) or 1
        top = by_player.most_common(1)[0] if by_player else (None, 0)
        out.append({"team": name, "total": total, "by_pos": dict(by_pos),
                    "top": {"player": lg.name_of(top[0]) if top[0] else "", "pts": top[1], "share": top[1] / total}})
    return sorted(out, key=lambda x: -x["top"]["share"])


def starts(lg, min_starts=4):
    """Every player started at least min_starts times: average and spread of his started scores."""
    seen = collections.defaultdict(list)  # pid -> [(team, pts)]
    for w in lg.weeks:
        for m in lg.matchups[w]:
            for pid, v in zip(m["starters"], m["starters_points"]):
                if pid != "0":
                    seen[pid].append((lg.team[m["roster_id"]], v))
    out = []
    for pid, xs in seen.items():
        if len(xs) < min_starts:
            continue
        vals = [v for _, v in xs]
        team = collections.Counter(t for t, _ in xs).most_common(1)[0][0]
        keeper = any(p["player_id"] == pid and p.get("is_keeper") and lg.team[p["roster_id"]] == team for p in lg.picks)
        out.append({"player": lg.name_of(pid), "pos": lg.pos_of(pid), "team": team, "starts": len(vals), "keeper": keeper,
                    "avg": st.mean(vals), "sd": st.pstdev(vals), "low": min(vals), "high": max(vals)})
    return out


def team_grid(lg, r):
    """Every player on roster r by week: (points, started?) for weeks he was on the roster and played."""
    rows = collections.defaultdict(dict)
    for w in lg.weeks:
        m = next(m for m in lg.matchups[w] if m["roster_id"] == r)
        pp = m.get("players_points") or {}
        for pid in m.get("players") or []:
            if w in lg.pts.get(pid, {}) or pid in m["starters"]:
                rows[pid][w] = (pp.get(pid, 0.0), pid in m["starters"])
    keepers = {p["player_id"] for p in lg.picks if p.get("is_keeper") and p["roster_id"] == r}
    out = [{"player": lg.name_of(pid), "pos": lg.pos_of(pid), "weeks": wk, "keeper": pid in keepers,
            "started": sum(v for v, s in wk.values() if s), "benched": sum(v for v, s in wk.values() if not s)}
           for pid, wk in rows.items() if any(s for _, s in wk.values()) or sum(v for v, _ in wk.values()) >= 5]
    return sorted(out, key=lambda x: (-x["started"], -x["benched"]))


def week_totals(lg, r):
    """{week: (starting-lineup score, best possible lineup score)} for roster r."""
    out = {}
    for w in lg.weeks:
        m = next(m for m in lg.matchups[w] if m["roster_id"] == r)
        out[w] = (m["points"] or 0.0, _optimal(lg, m.get("players_points") or {})[0])
    return out


def acquisition_log(lg):
    """{(owner, player): [(key, kind, season)]}: every way a manager got a player across the dynasty seasons up to this one,
    so a player kept from an earlier season is still credited to how he first arrived. kind is "startup" (the first
    dynasty draft), "expansion" (a later annual draft), "waiver" (waiver claim or free agent) or "trade". key orders the
    events: (season, week it took effect, time)."""
    if "_acq" in lg.__dict__:
        return lg._acq
    log = collections.defaultdict(list)
    for lid, info in config.league_chain(lg.client, lg.id):
        season = int(info["season"])
        current = lid == lg.id
        if current:
            owner, picks, txs, dtime = lg.owner, lg.picks, lg.transactions, lg.draft_time
        else:
            owner = {r["roster_id"]: r.get("owner_id") for r in lg.client.rosters(lid)}
            drafts = lg.client.league_drafts(lid)
            picks = lg.client.draft_picks(drafts[0]["draft_id"]) if drafts else []
            dtime = (drafts[0].get("last_picked") or drafts[0].get("start_time") or 0) / 1000 if drafts else 0
            last = (info["settings"].get("last_scored_leg") or 18) + 1
            txs = [dict(t, leg=w) for w in range(1, last + 1) for t in lg.client.transactions(lid, w)]
        kind = "startup" if season == config.FIRST_SEASON else "expansion"
        for pk in picks:
            log[(owner.get(pk["roster_id"]), pk["player_id"])].append(((season, 1, dtime * 1000), kind, season))
        for t in txs:
            if t["status"] != "complete" or t["type"] not in ("waiver", "free_agent", "trade", "commissioner"):
                continue
            k = "trade" if t["type"] == "trade" else "waiver"
            if current:
                eff = t["leg"] if t["type"] == "waiver" else lg.first_week_after(t["status_updated"] / 1000)
            else:
                eff = t["leg"]
            for pid, r in (t.get("adds") or {}).items():
                log[(owner.get(r), pid)].append(((season, eff, t["status_updated"]), k, season))
    for v in log.values():
        v.sort()
    lg._acq = log
    return log


def source_kinds(seasons):
    """[(key, label, color)] for the acquisition split: startup draft, each expansion draft, pickups, trades."""
    first = config.FIRST_SEASON
    exp = [y for y in sorted(set(int(s) for s in seasons)) if y > first]
    cols = ["var(--c4)", "var(--c5)", "var(--c6)", "var(--c1)"]
    return ([("startup", f"{first} startup draft", "var(--c1)")]
            + [(f"exp{y}", f"{y} expansion draft", cols[i % 3]) for i, y in enumerate(exp)]
            + [("waiver", "Waiver / free agent", "var(--c2)"), ("trade", "Trade", "var(--c3)")])


def sources(lg):
    """Starting-lineup points per team split by how the manager got the player: the startup draft, an expansion draft
    (by year), a waiver/free-agent pickup or a trade, looking back through every dynasty season."""
    log = acquisition_log(lg)
    season = int(lg.season)
    out = {}
    for r, name in lg.team.items():
        o = lg.owner[r]
        row = {"team": name, "by": collections.Counter(), "rounds": collections.Counter(),
               "round_players": collections.defaultdict(collections.Counter), "this_draft": 0.0,
               "players": collections.defaultdict(lambda: [0.0, 0, None, None])}  # pid -> [pts, starts, key, how]
        for w in lg.weeks:
            m = next(m for m in lg.matchups[w] if m["roster_id"] == r)
            for pid, v in zip(m["starters"], m["starters_points"]):
                if pid == "0":
                    continue
                evs = log.get((o, pid), [])
                ev = [e for e in evs if e[0][:2] <= (season, w)] or evs
                if ev:
                    _, kind, yr = ev[-1]
                else:
                    kind, yr = "waiver", season  # no record of how he arrived (shouldn't happen); call it a pickup
                key = "startup" if kind == "startup" else f"exp{yr}" if kind == "expansion" else kind
                how = (f"{yr} pickup" if kind == "waiver" else f"{yr} trade" if kind == "trade" else "")
                row["by"][key] += v
                if kind in ("startup", "expansion") and yr == season:  # this season's draft, by round
                    rnd = next((p["round"] for p in lg.picks if p["player_id"] == pid and p["roster_id"] == r), None)
                    if rnd:
                        row["rounds"][rnd] += v
                        row["round_players"][rnd][lg.name_of(pid)] += v
                        row["this_draft"] += v
                pl = row["players"][pid]
                pl[0] += v
                pl[1] += 1
                pl[2], pl[3] = key, how
        row["total"] = sum(row["by"].values())
        row["detail"] = {}
        for pid, (v, n, key, how) in row["players"].items():
            row["detail"].setdefault(key, []).append((lg.name_of(pid), lg.pos_of(pid), round(v, 1), n, how))
        for k in row["detail"]:
            row["detail"][k].sort(key=lambda x: -x[2])
        row["best"] = {k: (xs[0][0], xs[0][2]) for k, xs in row["detail"].items()}
        del row["players"]
        row["round_notes"] = {p["round"]: _pick_note(lg, r, p["player_id"]) for p in lg.picks
                              if p["roster_id"] == r and row["rounds"].get(p["round"], 0) <= 0}
        out[name] = row
    return out


def _departure(lg, r, pid):
    """How a player left roster r and where he is now, e.g. 'traded to X, wk 7' or 'dropped wk 1 · now on Y'."""
    left = None
    for t in sorted(lg.transactions, key=lambda t: t["status_updated"]):
        if t["status"] == "complete" and (t.get("drops") or {}).get(pid) == r:
            left = t
    now = next((lg.team[o] for o, ps in lg.roster_now.items() if pid in ps), None)
    if left and left["type"] == "trade" and pid in (left.get("adds") or {}):
        got = [lg.name_of(p) for p, rr in (left.get("adds") or {}).items() if rr == r]
        got += [f"a {dp['season']} round {dp['round']} pick" for dp in (left.get("draft_picks") or []) if dp.get("owner_id") == r]
        for_ = (" for " + (", ".join(got[:-1]) + " and " + got[-1] if len(got) > 1 else got[0])) if got else ""
        return (f"traded to {lg.team[left['adds'][pid]]}, wk {min(left['leg'], lg.weeks[-1])}{for_}"
                + (f" · now on {now}" if now and now != lg.team[left['adds'][pid]] else ""))
    wk = f" wk {min(left['leg'], lg.weeks[-1])}" if left else ""
    return f"dropped{wk} · " + (f"now on {now}" if now else "free agent")


def _pick_note(lg, r, pid):
    """Why a draft pick has no starting-lineup points for the team that drafted him."""
    name = lg.name_of(pid)
    starts = bench = 0
    for w in lg.weeks:
        m = next(m for m in lg.matchups[w] if m["roster_id"] == r)
        if pid in m["starters"]:
            starts += 1
        elif pid in (m.get("players") or []):
            bench += (m.get("players_points") or {}).get(pid, 0)
    if starts:
        return f"{name}: started {starts}× for 0 points"
    left = next((t for t in sorted(lg.transactions, key=lambda t: t["status_updated"])
                 if t["status"] == "complete" and (t.get("drops") or {}).get(pid) == r), None)
    now = next((lg.team[m["roster_id"]] for m in lg.matchups[lg.weeks[-1]] if pid in (m.get("players") or [])), None)
    if left:
        how = f"traded to {lg.team[left['adds'][pid]]}" if left["type"] == "trade" and pid in (left.get("adds") or {}) else "dropped"
        wk = min(left["leg"], lg.weeks[-1])
        if now == lg.team[r]:
            tail = "; picked back up later (those points count as a pickup)"
        elif now:
            tail = f"; now on {now}" if how == "dropped" else ""
        else:
            tail = "; now a free agent"
        return f"{name}: {how} in week {wk} without starting{f' ({bench:.1f} pts on the bench)' if bench else ''}{tail}"
    return f"{name}: on the roster but never started ({bench:.1f} pts on the bench)"


def trades(lg):
    out = []
    for t in sorted((t for t in lg.transactions if t["type"] == "trade" and t["status"] == "complete"), key=lambda t: t["status_updated"]):
        eff = lg.first_week_after(t["status_updated"] / 1000)
        weeks = [w for w in lg.weeks if w >= eff]
        sides = []
        for r in t["roster_ids"]:
            got = [{"player": lg.name_of(p), "pid": p, "pos": lg.pos_of(p), "since": sum(lg.pts.get(p, {}).get(w, 0) for w in weeks)}
                   for p, rr in (t.get("adds") or {}).items() if rr == r]
            pick_list = [{"season": str(dp["season"]), "round": dp["round"], "orig": lg.owner.get(dp.get("roster_id"))}
                         for dp in (t.get("draft_picks") or []) if dp.get("owner_id") == r]
            picks, pick_got = [], []
            for pk in pick_list:  # a pick from this season's draft already has a player on it, whose points count too
                who = drafted_with(lg, pk) if pk["season"] == str(lg.season) else None
                if who:
                    pick_got.append({"player": lg.name_of(who), "pid": who, "pos": lg.pos_of(who), "via": f"{pk['season']} round {pk['round']} pick",
                                     "since": sum(lg.pts.get(who, {}).get(w, 0) for w in weeks)})
                else:
                    picks.append(f"{pk['season']} round {pk['round']} pick (not used yet)")
            sides.append({"team": lg.team[r], "got": got, "picks": picks, "pick_got": pick_got, "pick_list": pick_list,
                          "total": sum(g["since"] for g in got) + sum(g["since"] for g in pick_got)})
        out.append({"weeks": weeks, "when": dt.datetime.fromtimestamp(t["status_updated"] / 1000, dt.timezone.utc), "sides": sides})
    return out


def draft_slots(lg):
    """[{round, orig (owner whose pick it originally was), pid, by (owner who made it)}] for this season's draft. The
    draft's slot_to_roster_id says whose pick each slot was, so a traded pick can be matched to the player taken with it."""
    if "_slots" in lg.__dict__:
        return lg._slots
    drafts = lg.client.league_drafts(lg.id)
    out = []
    if drafts:
        d = lg.client.draft(drafts[0]["draft_id"])
        slot_owner = {int(k): v for k, v in ((d.get("slot_to_roster_id") or {}).items())}
        for p in lg.picks:
            orig_roster = slot_owner.get(p.get("draft_slot"))
            out.append({"round": p["round"], "orig": lg.owner.get(orig_roster), "pid": p["player_id"], "by": lg.owner.get(p.get("roster_id")),
                        "pick_no": p["pick_no"]})
    lg._slots = out
    return out


def drafted_with(lg, pk):
    """The player taken with a traded pick {season, round, orig}, if that draft has happened in this league season."""
    return next((x["pid"] for x in draft_slots(lg) if x["round"] == pk["round"] and x["orig"] == pk["orig"]), None)


def draft(lg, window=15):
    rows = []
    for p in lg.picks:
        pid = p["player_id"]
        gone = pid not in lg.roster_now.get(p["roster_id"], set())
        rows.append({"pick": p["pick_no"], "round": p["round"], "player": lg.name_of(pid), "keeper": bool(p.get("is_keeper")),
                     "gone": _departure(lg, p["roster_id"], pid) if gone else None,
                     "pos": lg.pos_of(pid) or (p.get("metadata") or {}).get("position"),
                     "team": lg.team.get(p["roster_id"], "?"), "pts": sum(lg.pts.get(pid, {}).get(w, 0) for w in lg.weeks),
                     "rid": p["roster_id"], "slot": p.get("draft_slot"), "pid": pid})
    for x in rows:
        x["exp"] = st.median(y["pts"] for y in rows if abs(y["pick"] - x["pick"]) <= window)
        x["value"] = x["pts"] - x["exp"]
    return rows


def recap(lg, w):
    sc, opp = lg.scores(w), lg.opponent(w)
    games = sorted({tuple(sorted((a, b))) for a, b in opp.items()})
    gl = [{"a": lg.team[a], "b": lg.team[b], "pa": sc[a], "pb": sc[b], "margin": abs(sc[a] - sc[b])} for a, b in games]
    hi = max(sc, key=sc.get)
    lo = min(sc, key=sc.get)
    return {"week": w, "games": gl, "high": (lg.team[hi], sc[hi]), "low": (lg.team[lo], sc[lo]),
            "closest": min(gl, key=lambda g: g["margin"]), "blowout": max(gl, key=lambda g: g["margin"]),
            "median": st.median(sc.values())}


# ---------------------------------------------------------------- season summary (feeds the all-time page)
def _finishes(lg):
    """roster_id -> final place from Sleeper's winners and consolation brackets.

    The consolation bracket can be a toilet bowl, where the loser of each game moves on and the team that loses
    every game finishes last. Sleeper still records the team that moves on as "w", so the real scores decide
    which way the bracket runs."""
    place, n = {}, len(lg.team)
    for m in winprob._fetch(f"https://api.sleeper.app/v1/league/{lg.id}/winners_bracket") or []:
        if m.get("p") and m.get("w") and m.get("l"):
            place[m["w"]], place[m["l"]] = m["p"], m["p"] + 1
    losers = [m for m in winprob._fetch(f"https://api.sleeper.app/v1/league/{lg.id}/losers_bracket") or [] if m.get("w") and m.get("l")]
    toilet = False
    if losers and lg.playoff_start:
        m = min(losers, key=lambda m: m["r"])
        sc = {x["roster_id"]: x["points"] or 0.0 for x in lg.client.matchups(lg.id, lg.playoff_start + m["r"] - 1)}
        toilet = sc.get(m["w"], 0) < sc.get(m["l"], 0)  # the team that moved on lost the game
    for m in losers:
        if m.get("p"):
            if toilet:  # p=1 is the toilet bowl final: whoever moved on (lost it) is last
                place[m["w"]], place[m["l"]] = n - m["p"] + 1, n - m["p"]
            else:
                place[m["w"]], place[m["l"]] = lg.playoff_teams + m["p"], lg.playoff_teams + m["p"] + 1
    return place


def _slates(lg):
    """[(week, matchups, playoff?)]: regular season plus winners-bracket playoff games (not the 5th-place game)."""
    slates = [(w, lg.matchups[w], False) for w in lg.weeks]
    if lg.complete and lg.playoff_start:
        rounds = collections.defaultdict(set)
        for m in winprob._fetch(f"https://api.sleeper.app/v1/league/{lg.id}/winners_bracket") or []:
            if m.get("t1") and m.get("t2") and m.get("p") != 5:
                rounds[lg.playoff_start + m["r"] - 1] |= {m["t1"], m["t2"]}
        for w, teams in sorted(rounds.items()):
            slates.append((w, [m for m in lg.client.matchups(lg.id, w) if m["roster_id"] in teams], True))
    return slates


def score_lineups(lg, top=5):
    """Full rosters for the season's highest and lowest team scores, keyed "week:owner" (all-time record book dropdowns).
    Each: {"starters": [[slot, name, pos, pts]], "bench": [[name, pos, pts]]}."""
    rows = [(m["points"] or 0.0, w, m) for w, ms, _ in _slates(lg) for m in ms]
    rows.sort(key=lambda t: -t[0])
    out = {}
    for _, w, m in rows[:top] + rows[-top:]:
        pp = m.get("players_points") or {}
        starters = [[sl, lg.name_of(p), lg.pos_of(p), round(v or 0, 2)] if p != "0" else [sl, None, None, 0]
                    for sl, p, v in zip(lg.slots, m["starters"], m.get("starters_points") or [])]
        bench_ = sorted(([lg.name_of(p), lg.pos_of(p), round(pp.get(p, 0), 2)] for p in m.get("players") or [] if p not in m["starters"]),
                        key=lambda b: -b[2])
        out[f"{w}:{lg.owner[m['roster_id']]}"] = {"starters": starters, "bench": bench_}
    return out


def week_stats(lg, w):
    """Raw stat lines for week w (fetched for playoff weeks, which the season load skips)."""
    if w not in lg.raw:
        rows = winprob._fetch(f"https://api.sleeper.app/stats/nfl/{lg.season}/{w}?season_type=regular"
                              + "".join(f"&position[]={p}" for p in POSITIONS))
        lg.raw[w] = {r["player_id"]: r.get("stats") or {} for r in rows}
    return lg.raw[w]


_STAT_GROUPS = [("Passing", ("pass_",)), ("Rushing", ("rush_",)), ("Receiving", ("rec",)), ("Returns", ("kr_", "pr_", "st_")),
                ("Kicking", ("fg", "xp")), ("Fumbles", ("fum",))]


def stat_line(st, scoring, pos):
    """[[group, text, points]] for one player's game: what he did, and what each part was worth under the league's scoring."""
    pts = collections.Counter()
    for k, v in st.items():
        w = scoring.get(k, 0)
        if not w or not isinstance(v, (int, float)):
            continue
        base = k[len("bonus_"):] if k.startswith("bonus_") else k
        g = "Defense" if pos == "DEF" else next((name for name, pre in _STAT_GROUPS if base.startswith(pre)), "Other")
        pts[g] += v * w
    n = lambda k: int(st.get(k, 0) or 0)
    def join(*parts):
        return ", ".join(p for p in parts if p)
    two = lambda k: f"{n(k)} two-point" if n(k) else ""
    text = {
        "Passing": join(f"{n('pass_cmp')}/{n('pass_att')}", f"{n('pass_yd')} yds", f"{n('pass_td')} TD" if n("pass_td") else "",
                        f"{n('pass_int')} INT" if n("pass_int") else "", two("pass_2pt")) if n("pass_att") else "",
        "Rushing": join(f"{n('rush_att')} car" if n("rush_att") else "", f"{n('rush_yd')} yds" if n("rush_att") or n("rush_yd") else "",
                        f"{n('rush_td')} TD" if n("rush_td") else "", f"long {n('rush_lng')}" if n("rush_lng") >= 20 else "", two("rush_2pt"))
                   if n("rush_att") or n("rush_yd") or n("rush_td") or n("rush_2pt") else "",
        "Receiving": join(f"{n('rec')}/{n('rec_tgt')} catches" if n("rec_tgt") else f"{n('rec')} catches", f"{n('rec_yd')} yds",
                          f"{n('rec_td')} TD" if n("rec_td") else "", f"long {n('rec_lng')}" if n("rec_lng") >= 20 else "",
                          two("rec_2pt")) if n("rec") or n("rec_tgt") else "",
        "Returns": join(f"{n('kr_yd')} kick return yds" if n("kr_yd") else "", f"{n('pr_yd')} punt return yds" if n("pr_yd") else "",
                        f"{n('st_td') or n('kr_td') + n('pr_td')} return TD" if n("st_td") or n("kr_td") or n("pr_td") else ""),
        "Kicking": join((f"{n('fgm')}/{n('fga')} FG" + (f" (long {n('fgm_lng')})" if n("fgm") else "")) if n("fga") else "", f"{n('xpm')}/{n('xpa')} XP" if n("xpa") else "")
                   if n("fga") or n("xpa") else "",
        "Fumbles": f"{n('fum_lost')} lost" if n("fum_lost") else "",
        "Defense": join(f"{n('pts_allow')} pts allowed", f"{n('yds_allow')} yds allowed" if "yds_allow" in st else "",
                        f"{st['sack']:g} sack{'' if st['sack'] == 1 else 's'}" if st.get("sack") else "", f"{n('int')} INT" if n("int") else "",
                        f"{n('fum_rec')} fumble rec" if n("fum_rec") else "", f"{n('def_td')} TD" if n("def_td") else "",
                        f"{n('safe')} safety" if n("safe") else "", f"{n('blk_kick')} blocked kick" if n("blk_kick") else "") if pos == "DEF" else "",
    }
    out = [[g, text.get(g, ""), round(pts[g], 2)] for g in [g for g, _ in _STAT_GROUPS] + ["Defense", "Other"] if text.get(g) or abs(pts[g]) >= 0.005]
    return out


def _right_calls(lg, m):
    """Lineup spots in matchup m filled with a player from the best possible lineup (ties go to the player started)."""
    pp = {p: v for p, v in (m.get("players_points") or {}).items() if lg.pos_of(p)}
    starters = [p for p in m["starters"] if p != "0"]
    avail = sorted(pp.items(), key=lambda kv: (-kv[1], kv[0] not in starters))
    used = []
    for sl in sorted(lg.slots, key=lambda sl: sl in FLEX):
        ok = FLEX.get(sl, (sl,))
        for pid, _ in avail:
            if pid not in used and lg.pos_of(pid) in ok:
                used.append(pid)
                break
    return sum(1 for p in starters if p in used)


def perfect_lineup(lg, m):
    return _right_calls(lg, m) == len(lg.slots)


def flex_usage(lg):
    """{roster_id: [(week, player id or None, position or None, points)]} for every flex-type slot started in the regular
    season (None = the slot was left empty)."""
    idx = [i for i, sl in enumerate(lg.slots) if sl in FLEX]
    out = {r: [] for r in lg.team}
    for w in lg.weeks:
        for m in lg.matchups[w]:
            pts = m.get("starters_points") or []
            for i in idx:
                pid = m["starters"][i] if i < len(m["starters"]) else "0"
                if pid == "0":
                    out[m["roster_id"]].append((w, None, None, 0.0))
                else:
                    out[m["roster_id"]].append((w, pid, lg.pos_of(pid), round(pts[i] or 0, 2) if i < len(pts) else 0.0))
    return out


def _flex_totals(rows):
    """{position: [starts, points]} from flex_usage rows ("" = empty slot)."""
    t = {}
    for _, _, pos, v in rows:
        c = t.setdefault(pos or "", [0, 0.0])
        c[0] += 1
        c[1] = round(c[1] + v, 2)
    return t


def start_sit(lg):
    """{owner: [right calls, lineup spots, perfect weeks, weeks, perfect playoff games, playoff games]}. A lineup spot is a
    right call when the player started there belongs in the best possible lineup from that week's roster (ties go to the
    player started); an empty spot is a wrong call. The first four cover the regular season; the last two every playoff
    game of a finished season, winners bracket, toilet bowl and placement games alike."""
    out = {}
    for w in lg.weeks:
        for m in lg.matchups[w]:
            right = _right_calls(lg, m)
            c = out.setdefault(lg.owner[m["roster_id"]], [0, 0, 0, 0, 0, 0])
            c[0] += right
            c[1] += len(lg.slots)
            c[2] += right == len(lg.slots)
            c[3] += 1
    if lg.complete and lg.playoff_start:
        played = collections.defaultdict(set)  # week -> rosters with a playoff game
        for kind in ("winners_bracket", "losers_bracket"):
            for g in winprob._fetch(f"https://api.sleeper.app/v1/league/{lg.id}/{kind}") or []:
                if g.get("t1") and g.get("t2"):
                    played[lg.playoff_start + g["r"] - 1] |= {g["t1"], g["t2"]}
        for w, teams in sorted(played.items()):
            for m in lg.client.matchups(lg.id, w):
                if m["roster_id"] in teams:
                    c = out.setdefault(lg.owner[m["roster_id"]], [0, 0, 0, 0, 0, 0])
                    c[4] += _right_calls(lg, m) == len(lg.slots)
                    c[5] += 1
    return out


def big_days(lg, top=20):
    """The season's best single-game starter scores and worst bench weeks, regular season plus winners-bracket playoff games
    (not the 5th-place game). Bench gap = best possible lineup minus the one started."""
    own = lg.owner
    games, bench_ = [], []
    for w, ms, pl in _slates(lg):
        by_mid = collections.defaultdict(list)
        for m in ms:
            by_mid[m.get("matchup_id")].append(m)
        for m in ms:
            r, me = m["roster_id"], m["points"] or 0.0
            opp = [x for x in by_mid[m.get("matchup_id")] if x is not m and m.get("matchup_id")]
            them = (opp[0]["points"] or 0.0) if opp else None
            for pid, v in zip(m["starters"], m.get("starters_points") or []):
                if pid != "0" and v is not None:
                    games.append({"week": w, "playoff": pl, "owner": own[r], "team": lg.team[r], "pid": pid, "player": lg.name_of(pid),
                                  "pos": lg.pos_of(pid), "pts": round(v, 2), "score": round(me, 2),
                                  "opp": round(them, 2) if them is not None else None})
            pp = m.get("players_points") or {}
            opt, used = _optimal(lg, pp)
            gap = opt - me
            if gap < 0.05:
                continue
            benched = sorted((p for p in used if p not in m["starters"]), key=lambda p: -pp[p])
            bench_.append({"week": w, "playoff": pl, "owner": own[r], "team": lg.team[r], "gap": round(gap, 2), "score": round(me, 2),
                           "best": round(opt, 2), "opp": round(them, 2) if them is not None else None,
                           "benched": [[lg.name_of(p), lg.pos_of(p), round(pp[p], 2)] for p in benched[:3]]})
    games = sorted(games, key=lambda g: -g["pts"])[:top]
    for g in games:
        g["line"] = stat_line(week_stats(lg, g["week"]).get(g["pid"], {}), lg.scoring, g["pos"])
    return (games, sorted(bench_, key=lambda b: -b["gap"])[:top])


def game_list(lg):
    """[week, owner, points, owner, points, playoff?] for every regular-season game, plus winners-bracket playoff games of a
    finished season (not the 5th-place game, often two knocked-out teams with empty lineups)."""
    own = lg.owner
    games = []
    for w in lg.weeks:
        sc = lg.scores(w)
        for a, b in {tuple(sorted(pair)) for pair in lg.opponent(w).items()}:
            games.append([w, own[a], round(sc[a], 2), own[b], round(sc[b], 2), False])
    if lg.complete and lg.playoff_start:
        for m in winprob._fetch(f"https://api.sleeper.app/v1/league/{lg.id}/winners_bracket") or []:
            a, b, w = m.get("t1"), m.get("t2"), lg.playoff_start + m["r"] - 1
            if a and b and m.get("p") != 5:
                sc = {x["roster_id"]: x["points"] or 0.0 for x in lg.client.matchups(lg.id, w)}
                games.append([w, own[a], round(sc.get(a, 0), 2), own[b], round(sc.get(b, 0), 2), True])
    return games


def season_summary(lg):
    """Everything the all-time page needs from one season, keyed by manager (Sleeper owner id), as plain JSON."""
    rec = {r: [0, 0, 0] for r in lg.team}
    pf, pa = collections.Counter(), collections.Counter()
    for w in lg.weeks:
        sc, opp = lg.scores(w), lg.opponent(w)
        for r, o in opp.items():
            rec[r][_result(sc[r], sc[o])] += 1
            pf[r] += sc[r]
            pa[r] += sc[o]
    reg_rank = {r: i for i, r in enumerate(sorted(lg.team, key=lambda r: (-(rec[r][0] + rec[r][2] / 2), -pf[r])), 1)}
    finish = _finishes(lg) if lg.complete else {}
    in_playoffs = set()
    if lg.complete:
        for m in winprob._fetch(f"https://api.sleeper.app/v1/league/{lg.id}/winners_bracket") or []:
            in_playoffs |= {m.get("t1"), m.get("t2")} - {None}
    own = lg.owner
    if lg.complete:  # anyone the brackets didn't place falls back to regular-season standing
        for r in sorted((r for r in lg.team if r not in finish), key=lambda r: reg_rank[r]):
            finish[r] = min(set(range(1, len(lg.team) + 1)) - set(finish.values()))
    teams = {own[r]: {"team": lg.team[r], "wins": rec[r][0], "losses": rec[r][1], "ties": rec[r][2],
                      "pf": round(pf[r], 2), "pa": round(pa[r], 2), "reg_rank": reg_rank[r],
                      "playoffs": (r in in_playoffs) if lg.complete else None,
                      "finish": finish.get(r) if lg.complete else None} for r in lg.team}
    by_name = {n: own[r] for r, n in lg.team.items()}
    keepers = [{"player": z["player"], "pid": z["pid"], "pos": z["pos"], "owner": by_name.get(z["team"]), "team": z["team"], "round": z["round"],
                "pick": z["pick"], "pts": round(z["pts"], 1), "value": round(z["value"], 1)} for z in draft(lg) if z["keeper"]]
    held = collections.defaultdict(collections.Counter)  # owner -> player -> regular-season weeks on the roster
    started = collections.defaultdict(collections.Counter)  # owner -> player -> weeks in the starting lineup
    start_pts = collections.defaultdict(collections.Counter)  # owner -> player -> points scored while starting
    for w in lg.weeks:
        for m in lg.matchups[w]:
            o = own[m["roster_id"]]
            for p in m.get("players") or []:
                held[o][p] += 1
            for p, v in zip(m["starters"], m.get("starters_points") or []):
                if p != "0":
                    started[o][p] += 1
                    start_pts[o][p] += v or 0
    rostered = {o: {p: [n, lg.name_of(p), lg.pos_of(p), started[o][p], round(start_pts[o][p], 2)] for p, n in c.items()}
                for o, c in held.items()}
    trade_rows = []
    for t in trades(lg):
        sides = [{"owner": by_name.get(sd["team"]), "team": sd["team"], "total": round(sd["total"], 1), "picks": sd["picks"],
                  "pick_list": sd["pick_list"],
                  "got": [{"player": g["player"], "pid": g["pid"], "pos": g["pos"], "since": round(g["since"], 1)} for g in sd["got"]]}
                 for sd in t["sides"]]
        trade_rows.append({"week": t["weeks"][0] if t["weeks"] else None, "sides": sides})
    games = game_list(lg)
    pickups_ = sorted(pickups(lg), key=lambda a: -(a["total"] + a["after_trade"]))[:15]
    big_games, bench_weeks = big_days(lg)
    return {
        "season": lg.season, "complete": lg.complete, "weeks": len(lg.weeks), "playoff_teams": lg.playoff_teams, "teams": teams,
        "keepers": keepers, "trades": trade_rows, "games": games, "rostered": rostered,
        "big_games": big_games, "bench_weeks": bench_weeks, "startsit": start_sit(lg),
        "churn": churn(lg),
        "perfect_bids": perfect_bids(lg),
        # every rostered player's regular-season points and games, and who each pick turned into: lets the all-time page
        # follow trades, picks and drops into later seasons
        "season_pts": {p: [round(sum(lg.pts[p].get(w, 0) for w in lg.weeks if p in lg.played[w]), 1), sum(1 for w in lg.weeks if p in lg.played[w])]
                       for p in {p for w in lg.weeks for m in lg.matchups[w] for p in m.get("players") or []}},
        "draft_slots": [dict(x, name=lg.name_of(x["pid"]), pos=lg.pos_of(x["pid"])) for x in draft_slots(lg)],
        "flex": {lg.owner[r]: _flex_totals(rows) for r, rows in flex_usage(lg).items()}, "lineups": score_lineups(lg),
        "draft": [{"owner": by_name.get(z["team"]), "team": z["team"], "round": z["round"], "pick": z["pick"], "player": z["player"],
                   "pos": z["pos"], "pts": round(z["pts"], 1), "value": round(z["value"], 1), "keeper": z["keeper"]} for z in draft(lg)],
        "faab": {by_name[x["team"]]: dict({k: x[k] for k in ("bids", "won", "spent", "over", "fa", "moves", "biggest")}, budget=x["budget"],
                                          spent_pct=round(100 * x["spent"] / x["budget"], 2), over_pct=round(100 * x["over"] / x["budget"], 2))
                 for x in waiver_bids(lg)},
        "bench": {by_name[x["team"]]: round(x["lost"], 1) for x in bench(lg)},
        "pickups": [{"player": a["player"], "pos": a["pos"], "owner": by_name.get(a["team"]), "team": a["team"], "bid": a["bid"], "budget": a["budget"], "how": a["how"],
                     "traded_wk": a["traded_wk"], "traded_to": a["traded_to"], "after_trade": round(a["after_trade"], 1),
                     "games": a["games"], "total": round(a["total"], 1)} for a in pickups_],
        "drops": [{"player": d["player"], "pid": d["pid"], "pos": d["pos"], "owner": by_name.get(d["team"]), "team": d["team"], "week": d["week"],
                   "before": round(d["before"], 1), "after": round(d["after"], 1), "after_games": d["after_games"],
                   "before_games": d["before_games"], "gain": round(d["gain"], 2),
                   "started_elsewhere": round(d["started_elsewhere"], 1)} for d in drop_regrets(lg, top=15)],
    }


# ---------------------------------------------------------------- more draft views
def _replacement(lg):
    """Points per game of a replacement-level starter at each position: the Nth best, where N is how many the league starts."""
    teams = len(lg.team)
    need = collections.Counter()
    for sl in lg.slots:
        if sl in FLEX:
            share = {"FLEX": {"RB": .45, "WR": .45, "TE": .1}, "SUPER_FLEX": {"QB": .8, "RB": .1, "WR": .1},
                     "REC_FLEX": {"WR": .8, "TE": .2}, "WRRB_FLEX": {"RB": .5, "WR": .5}}.get(sl, {})
            for pos, f in share.items():
                need[pos] += f
        else:
            need[sl] += 1
    games = {p: [w for w in lg.weeks if p in lg.played[w]] for p in lg.pts}
    ppg = collections.defaultdict(list)
    for p, ws in games.items():
        if len(ws) >= max(1, len(lg.weeks) // 3):
            ppg[lg.pos_of(p)].append(sum(lg.pts[p][w] for w in ws) / len(ws))
    return {pos: (sorted(v, reverse=True)[min(len(v) - 1, max(0, round(need[pos] * teams) - 1))] if v else 0)
            for pos, v in ppg.items() if pos in need}


def pre_draft_rostered(lg):
    """Players on a roster when this season's draft started: today's rosters with every add and drop since the draft
    undone, minus the players drafted. Everyone else was in the draft pool. (Checked against the previous season's
    final rosters rolled forward through the offseason moves: same 310 players for 2026.)"""
    held = set().union(*lg.roster_now.values()) if lg.roster_now else set()
    for t in sorted((t for t in lg.transactions if t["status"] == "complete"), key=lambda t: -t["status_updated"]):
        if t["status_updated"] / 1000 <= lg.draft_time:
            break
        held -= set(t.get("adds") or {})
        held |= set(t.get("drops") or {})
    return held - {p["player_id"] for p in lg.picks}


def draft_extras(lg):
    """Grades, board, redraft and position payoff for this season's draft."""
    rows = draft(lg)
    if not rows:
        return None
    starts = collections.Counter()
    for w in lg.weeks:
        for m in lg.matchups[w]:
            for p in m["starters"]:
                starts[(m["roster_id"], p)] += 1
    for x in rows:
        x["starts"] = starts[(x["rid"], x["pid"])]
    # grades
    by_team = collections.defaultdict(list)
    for x in rows:
        by_team[x["rid"]].append(x)
    tot = {r: sum(x["value"] for x in v) for r, v in by_team.items()}
    mu, sd = st.mean(tot.values()), (st.pstdev(tot.values()) or 1)
    cut = [(1.5, "A+"), (1, "A"), (.6, "A-"), (.3, "B+"), (0, "B"), (-.3, "B-"), (-.6, "C+"), (-1, "C"), (-1.5, "D")]
    grades = []
    for r, v in by_team.items():
        z = (tot[r] - mu) / sd
        grades.append({"team": lg.team[r], "value": tot[r], "grade": next((g for c, g in cut if z >= c), "F"),
                       "pts": sum(x["pts"] for x in v), "picks": len(v),
                       "hits": sum(1 for x in v if x["value"] > 0), "kept": sum(1 for x in v if not x["gone"]),
                       "starts": sum(x["starts"] for x in v),
                       "best": max(v, key=lambda x: x["value"]), "worst": min(v, key=lambda x: x["value"])})
    grades.sort(key=lambda g: -g["value"])
    # redraft: everyone who played, ranked by points per game above a replacement starter at the position, times games
    repl = _replacement(lg)
    taken = {x["pid"]: x for x in rows}
    # the startup draft took from everyone; an expansion draft only from players who weren't already on a team
    expansion = int(lg.season) != config.FIRST_SEASON
    held = pre_draft_rostered(lg) if expansion else set()
    pool = []
    for p, wk in lg.pts.items():
        pos = lg.pos_of(p)
        if p in held or pos not in ("QB", "RB", "WR", "TE"):  # kickers and defenses are left out
            continue
        ws = [w for w in lg.weeks if p in lg.played[w]]
        if pos not in repl or not ws:
            continue
        total = sum(wk[w] for w in ws)
        pool.append({"player": lg.name_of(p), "pos": pos, "pts": total, "games": len(ws),
                     "var": total - repl[pos] * len(ws), "orig": taken.get(p)})
    # an expansion pool is mostly rookies and backups, so points over a starter would bury anyone who isn't one yet: rank by
    # points scored instead; the startup draft (everyone) keeps points above replacement so quarterbacks don't take over
    pool.sort(key=lambda z: -(z["pts"] if expansion else z["var"]))
    redraft = pool[:2 * len(lg.team)]
    # position payoff by round band
    bands = [(1, 2), (3, 5), (6, 9), (10, 99)]
    payoff = {}
    for pos in ("QB", "RB", "WR", "TE"):
        for lo, hi in bands:
            xs = [x for x in rows if x["pos"] == pos and lo <= x["round"] <= hi]
            if xs:
                payoff[(pos, lo)] = {"n": len(xs), "avg": st.mean(x["value"] for x in xs), "hit": sum(1 for x in xs if x["value"] > 0) / len(xs)}
    return {"rows": rows, "grades": grades, "redraft": redraft, "payoff": payoff, "bands": bands, "expansion": expansion,
            "slots": sorted({x["slot"] for x in rows if x["slot"]}), "rounds": max(x["round"] for x in rows)}
