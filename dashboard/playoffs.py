"""Playoff weeks for the weekly columns: a view of the league that includes them, plus which bracket each game is in and
what's riding on it. Season stats never use the view; they stay regular season only. Same file in both repos."""
import collections
import copy

import winprob
from dashboard import stats

ORD = {1: "1st", 2: "2nd", 3: "3rd"}


def _ord(n):
    return ORD.get(n, f"{n}th")


def _bracket(lg, which):
    key = f"_{which}_bracket"
    if key not in lg.__dict__:
        setattr(lg, key, winprob._fetch(f"https://api.sleeper.app/v1/league/{lg.id}/{which}_bracket") or [])
    return getattr(lg, key)


def rounds(lg):
    return max((m["r"] for m in _bracket(lg, "winners")), default=3)


def is_playoff(lg, w):
    return bool(lg.playoff_start) and lg.playoff_start <= w < lg.playoff_start + rounds(lg)


def toilet(lg):
    """Does the bottom bracket run backwards, with the losers moving on toward last place?"""
    return (lg.info["settings"].get("playoff_type") or 0) == 0


def _describe(lg, m, which):
    """(name of the game, what's riding on it)."""
    n, left, p = len(lg.team), rounds(lg) - m["r"], m.get("p")
    last = lambda place: " (last place)" if place == n else ""
    if which == "winners":
        if p == 1:
            return "Championship", "winner takes the title"
        if p:
            return f"{_ord(p)}-place game", f"winner finishes {_ord(p)}, loser {_ord(p + 1)}"
        if left == 1:
            return "Semifinal", f"winner plays for the title, loser plays for {_ord(3)}"
        return "First round", "winner reaches the semifinals, loser is out of the title race"
    if toilet(lg):  # the loser moves on: losing every game is last place
        if p:
            hi, lo = n - p, n - p + 1
            return ("Last-place game" if p == 1 else f"{_ord(hi)}-place game"), f"winner finishes {_ord(hi)}, loser {_ord(lo)}{last(lo)}"
        if left == 1:
            return "Toilet bowl semifinal", "loser goes to the last-place game, winner escapes it"
        return "Toilet bowl first round", "loser stays in the hunt for last place, winner is safe from it"
    if p:
        hi, lo = lg.playoff_teams + p, lg.playoff_teams + p + 1
        return ("Last-place game" if lo == n else f"{_ord(hi)}-place game"), f"winner finishes {_ord(hi)}, loser {_ord(lo)}{last(lo)}"
    if left == 1:
        return "Consolation semifinal", f"winner plays for {_ord(lg.playoff_teams + 1)}, loser for {_ord(lg.playoff_teams + 3)}"
    return "Consolation first round", "winner stays alive in the consolation bracket, loser goes to the last-place game"


def games(lg, w):
    """{frozenset of two rosters: {bracket, game, stakes}} for playoff week w."""
    out = {}
    if not is_playoff(lg, w):
        return out
    for which in ("winners", "losers"):
        for m in _bracket(lg, which):
            if m.get("t1") and m.get("t2") and lg.playoff_start + m["r"] - 1 == w:
                name, stakes = _describe(lg, m, which)
                out[frozenset((m["t1"], m["t2"]))] = {
                    "bracket": "championship bracket" if which == "winners" else "toilet bowl" if toilet(lg) else "consolation bracket",
                    "game": name, "stakes": stakes}
    return out


def next_game(lg, w, r):
    """The team's game the week after playoff week w, once Sleeper has set it: {opponent, game, stakes}."""
    for pair, g in games(lg, w + 1).items():
        if r in pair:
            (o,) = pair - {r}
            return {"opponent": lg.team[o], "game": g["game"], "stakes": g["stakes"]}
    return None


def on_bye(lg, w):
    """Teams sitting out week w with games still to come (first-round byes)."""
    playing = {r for pair in games(lg, w) for r in pair}
    later = {r for x in range(w + 1, lg.playoff_start + rounds(lg)) for pair in games(lg, x) for r in pair}
    return [lg.team[r] for r in lg.team if r in later - playing] if playing else []


def facts(lg, w):
    """The playoff picture for a column about week w."""
    if not is_playoff(lg, w):
        return {}
    k = w - lg.playoff_start + 1
    out = {"round": f"playoff week {k} of {rounds(lg)}",
           "bottom_bracket": ("a toilet bowl: the loser of each game moves on and whoever loses every game finishes last, so winning there means escaping"
                              if toilet(lg) else "a normal consolation bracket: winners move on, and the first-round losers meet to decide last place")}
    if on_bye(lg, w):
        out["teams_on_a_bye_this_week"] = on_bye(lg, w)
    return {"playoffs": out}


def view(lg):
    """A copy of the league whose weeks also include the playoff weeks scored so far, holding only the teams that had a
    game (byes and knocked-out teams often leave dead lineups in). None before the playoffs. `.regular` is the original."""
    done = lg.info["settings"].get("last_scored_leg") or 0
    extra = [w for w in range(lg.playoff_start, done + 1) if is_playoff(lg, w)] if lg.playoff_start and lg.weeks else []
    if not extra:
        return None
    v = copy.copy(lg)
    v.regular = lg
    v.weeks, v.next_week = lg.weeks + extra, extra[-1] + 1
    v.matchups = dict(lg.matchups)
    v.pts = collections.defaultdict(dict, {p: dict(x) for p, x in lg.pts.items()})
    v.played = collections.defaultdict(set, lg.played)
    v.transactions = list(lg.transactions)
    seen = {t["leg"] for t in lg.transactions} | {lg.weeks[-1] + 1}
    v.transactions += [dict(t, leg=w) for w in extra + [v.next_week] if w not in seen for t in lg.client.transactions(lg.id, w)]
    for w in extra:
        v.matchups[w] = lg.client.matchups(lg.id, w)
        v.load_points(w)
    if hasattr(stats, "_inactive_players"):
        v.set_inactive(extra)
    for w in extra:
        playing = {r for pair in games(lg, w) for r in pair}
        v.matchups[w] = [m for m in v.matchups[w] if m["roster_id"] in playing and m.get("matchup_id") is not None]
    return v
