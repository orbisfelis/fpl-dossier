"""Build the OpenFPL feature vector from our FPL + Understat tables.

The published models want 228 columns: 45 stat families each averaged over the
player's (or team's) last 1, 3, 5, 10 and 38 matches, plus three status scalars.
Definitions that are not obvious from the column names, taken from the paper:

  * "relevant fpl points" is points scored *at the venue of the upcoming match*
    — a home fixture looks back only at previous home games.
  * windows are means over the last N matches, not last N gameweeks, so blanks
    and non-selections do not dilute them.
  * "status player availability" is FPL's chance-of-playing as 0/25/50/75/100.

Match history has to span the season rollover, because in GW2 the 10- and
38-match windows are almost entirely last season. FPL element ids are recycled
each summer, so the join key across seasons is the Understat player id, which
is stable.
"""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from datetime import datetime

WINDOWS = (1, 3, 5, 10, 38)

# family name -> key in the merged per-match record
PLAYER_FPL = {
    "player fpl points": "total_points",
    "player minutes played": "minutes",
    "player influence": "influence",
    "player creativity": "creativity",
    "player threat": "threat",
    "player goals scored": "goals_scored",
    "player assists": "assists",
    "player goals conceded": "goals_conceded",
    "player own goals": "own_goals",
    "player penalties saved": "penalties_saved",
    "player penalties missed": "penalties_missed",
    "player yellow cards": "yellow_cards",
    "player red cards": "red_cards",
    "player saves": "saves",
    "player bps": "bps",
    "player fpl bonus points": "bonus",
}

# FPL's set-piece order, as 1/order (first choice = 1, second = 0.5) and 0 when
# not listed. Past gameweeks use the order as it stood at that deadline, from
# `set_piece_history`; without a record they get None (unknown), not 0.
SET_PIECES = {
    "player penalties order": "penalties_order",
    "player corners order": "corners_order",
    "player direct freekicks order": "direct_freekicks_order",
}
# FPL's injury flag at the deadline, from `flag_history`. Without these the model
# cannot tell a player who was injured from one who was dropped, so it expected
# far too little of players whose flag had just cleared. Backtested 1 Jan 2027.
FLAG_COLUMNS = (
    "player flag share", "player flag doubt", "player flag injured",
    "player flag suspended", "player flag gone", "player flag age",
    "player flag share 1 ago", "player flag share 2 ago", "player flag return date")
NO_FLAG = {"status": "a"}
# A gameweek FPL has not flagged yet: an ordinary fit player, with no recent
# flag. `predict.availability` then fades today's flag over those weeks.
UNFLAGGED = {"status": "a", "earlier": (1.0, 1.0)}
RETURN_WORDS = ("Expected back", "Suspended until")


def flag_share(status: str | None, chance: int | None) -> float:
    """FPL's chance of playing in the coming gameweek, as a share."""
    if status in ("u", "n"):        # left the club, or not in the squad
        return 0.0
    if status not in ("i", "s", "d"):
        return 1.0
    if chance is not None:
        return chance / 100.0
    return 0.5 if status == "d" else 0.0


# FPL (Opta) expected stats read lower than Understat's. Ratios measured on every
# match both sources cover (25/26 and 26/27 to 25 Oct; scratchpad xgcmp.py,
# 22 Dec 2026): player xG 0.90, player xA 0.82 (and only r=0.73: a different
# definition), team xG 0.92. The model learned on Understat's scale, so FPL
# values used in its place are divided by these.
FPL_XG_RATIO = 0.90
FPL_XA_RATIO = 0.82
FPL_TEAM_XG_RATIO = 0.92


# Where expected stats come from. "understat" (default): Understat, with FPL's
# rescaled values after its feed stopped. "fpl": FPL's own values for every
# match in both seasons, unscaled, and the Understat-only families (shots, key
# passes, deep, PPDA) left empty. Set FPL_XG_SOURCE=fpl to
# try it; backtested 22 Dec 2026.
XG_SOURCE = os.environ.get("FPL_XG_SOURCE", "understat")


def _rescale(v, ratio):
    return None if v is None else v / ratio


# xGChain and xGBuildup are left out on purpose: they exist only as season
# totals, so a per-match value would describe matches still to come.
PLAYER_US = {
    "player xg": "us_xg",
    "player xa": "us_xa",
    "player shots": "us_shots",
    "player key passes": "us_key_passes",
}
# For the linear member of the model only; the trees were tested without them.
POSITIONS = {1: "gkp", 2: "def", 3: "mid", 4: "fwd"}
LINEAR_COLUMNS = tuple(f"status position {p}" for p in POSITIONS.values()) + ("status home",)
TEAM_FAMS = {
    "xg": "xg", "xga": "xga", "deep": "deep", "deep allowed": "deep_allowed",
    "ppda att": "ppda_att", "ppda def": "ppda_def",
    "ppda allowed att": "ppda_allowed_att", "ppda allowed def": "ppda_allowed_def",
    "goals scored": "scored", "goals conceded": "missed",
}


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _windows(history: list[dict], key: str) -> dict[int, float | None]:
    """Mean of `key` over the last N matches, most recent first."""
    seq = [h.get(key) for h in history]
    return {w: _mean(seq[:w]) for w in WINDOWS}


class FeatureStore:
    """Per-match history for every player and team, across both seasons."""

    def __init__(self, cur_db: str, prev_db: str, cur_season: str, prev_season: str):
        self.cur_season, self.prev_season = cur_season, prev_season
        self.conn = sqlite3.connect(cur_db)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("ATTACH DATABASE ? AS prev", (prev_db,))
        self._load_players()
        self._load_teams()

    # ----- identity ------------------------------------------------------
    def _link(self, season: str, prefix: str) -> dict[int, int]:
        """FPL element id -> Understat player id, for one season.

        `prefix` is "" for the current-season schema or "prev." for the attached
        archive. Best-scoring pairs are assigned first so a squad player who
        never appears cannot claim the record belonging to a regular.
        """
        from .namematch import CLUBS, tokens
        us = [dict(r) for r in self.conn.execute(
            "SELECT player_id, player_name, team_title FROM understat_players WHERE season=?",
            (season,))]
        for u in us:
            u["club"] = CLUBS.get(u["team_title"], u["team_title"])
            u["tok"] = tokens(u["player_name"])
        fpl = [dict(r) for r in self.conn.execute(
            f"""SELECT p.id, p.web_name, p.first_name, p.second_name, t.short_name club
                FROM {prefix}players p JOIN {prefix}teams t ON t.id = p.team_id""")]
        pairs = []
        for f in fpl:
            ftok = tokens(f"{f['first_name']} {f['second_name']}") | tokens(f["web_name"])
            for u in us:
                inter = ftok & u["tok"]
                if not inter:
                    continue
                if ftok == u["tok"]:
                    s = 4.0
                elif u["tok"] <= ftok or ftok <= u["tok"]:
                    s = 3.0
                else:
                    s = 1.0 + len(inter) / max(len(ftok | u["tok"]), 1)
                pairs.append((s + (2.0 if u["club"] == f["club"] else 0.0),
                              f["id"], u["player_id"]))
        pairs.sort(key=lambda x: -x[0])
        out, used = {}, set()
        for s, fid, uid in pairs:
            if fid in out or uid in used:
                continue
            out[fid] = uid
            used.add(uid)
        return out

    # ----- history -------------------------------------------------------
    def _load_players(self):
        self.link_cur = self._link(self.cur_season, "")
        self.link_prev = self._link(self.prev_season, "prev.")

        # Understat per-match, keyed by (understat id, date)
        us = defaultdict(dict)
        for r in self.conn.execute("""SELECT player_id, date, minutes, goals, assists,
                                             shots, key_passes, xg, xa
                                      FROM understat_player_matches"""):
            us[r["player_id"]][r["date"]] = {
                "us_xg": r["xg"], "us_xa": r["xa"], "us_shots": r["shots"],
                "us_key_passes": r["key_passes"],
            }

        self.understat_last = max((d for v in us.values() for d in v), default="")[:10]
        self.hist: dict[int, list[dict]] = defaultdict(list)
        for season, table, link in ((self.cur_season, "player_gameweeks", self.link_cur),
                                    (self.prev_season, "prev.player_gameweeks", self.link_prev)):
            current = season == self.cur_season
            # FPL creates a player_gameweeks row for every fixture in the live
            # gameweek, zeroed, before a ball is kicked. Those rows are not
            # blanks — the match has not happened — and letting them into the
            # short windows reads as a player who has just stopped playing.
            # A fixture that has kicked off has a score, provisional or final.
            for r in self.conn.execute(f"""
                    SELECT g.*, f.kickoff_time ko FROM {table} g
                    JOIN {'fixtures' if season == self.cur_season else 'prev.fixtures'} f
                      ON f.id = g.fixture
                    WHERE f.team_h_score IS NOT NULL"""):
                uid = link.get(r["element"])
                if uid is None:
                    if not current:
                        continue
                    uid = -r["element"]     # see features(): no Understat match
                d = dict(r)
                rec = {fam: d.get(col) for fam, col in PLAYER_FPL.items()}
                rec["date"] = (d.get("kickoff_time") or d.get("ko") or "")[:10]
                rec["home"] = d.get("was_home")
                rec["season"] = season
                m = us.get(uid, {}).get(rec["date"], {})
                rec.update({k: m.get(k) for k in
                            ("us_xg", "us_xa", "us_shots", "us_key_passes")})
                # FPL keeps a zeroed row for matches a player missed; Understat
                # has no row, so its windows skip them. FPL values for those
                # matches must be None too, or a missed game reads as 0 xG.
                played = bool(d.get("minutes"))
                if rec["date"] > self.understat_last and played:
                    # no Understat record (its feed stopped 25 Oct 2026):
                    # fall back to FPL's own expected stats for this match
                    rec["us_xg"] = _rescale(d.get("expected_goals"), FPL_XG_RATIO)
                    rec["us_xa"] = _rescale(d.get("expected_assists"), FPL_XA_RATIO)
                if XG_SOURCE == "fpl":
                    rec.update(us_xg=d.get("expected_goals") if played else None,
                               us_xa=d.get("expected_assists") if played else None,
                               us_shots=None, us_key_passes=None)
                self.hist[uid].append(rec)
        for uid in self.hist:
            self.hist[uid].sort(key=lambda x: x["date"], reverse=True)

        self.position = {
            True: dict(self.conn.execute("SELECT id, element_type FROM players").fetchall()),
            False: dict(self.conn.execute("SELECT id, element_type FROM prev.players").fetchall())}
        self._load_set_pieces()
        self._load_flags()

    def _load_set_pieces(self):
        """Set-piece order now, and as it stood at each past deadline."""
        def shares(r):
            return {fam: (1.0 / r[col] if r[col] else 0.0) for fam, col in SET_PIECES.items()}

        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(players)")}
        self.set_pieces: dict[int, dict[str, float]] = {}
        if all(c in cols for c in SET_PIECES.values()):
            for r in self.conn.execute(
                    f"SELECT id, {', '.join(SET_PIECES.values())} FROM players"):
                self.set_pieces[r["id"]] = shares(r)
        # (is current season) -> event -> element -> shares
        self.set_piece_history: dict[bool, dict[int, dict]] = {True: {}, False: {}}
        for current, schema in ((True, "main"), (False, "prev")):
            if not self.conn.execute(f"""SELECT 1 FROM {schema}.sqlite_master
                                         WHERE name = 'set_piece_history'""").fetchone():
                continue
            for r in self.conn.execute(f"SELECT * FROM {schema}.set_piece_history"):
                self.set_piece_history[current].setdefault(
                    r["event"], {})[r["element"]] = shares(r)

    def _set_piece_shares(self, element: int, event: int | None, current: bool):
        """The order at the deadline of `event`; today's when no event is given.

        A gameweek with no record uses the closest earlier one, never a later
        one, which would leak a change that had not happened yet.
        """
        if event is None:
            return self.set_pieces.get(element) if current else None
        known = [e for e in self.set_piece_history[current] if e <= event]
        if not known:
            return None
        return self.set_piece_history[current][max(known)].get(element)

    def _load_flags(self):
        """Injury flags at each past deadline, for both seasons."""
        # season -> event -> element -> flag
        self.flag_history: dict[str, dict[int, dict]] = defaultdict(dict)
        self.deadlines: dict[bool, dict[int, str]] = {}
        for current, schema in ((False, "prev"), (True, "main")):
            self.deadlines[current] = dict(self.conn.execute(
                f"SELECT id, deadline_time FROM {schema}.gameweeks").fetchall())
            if not self.conn.execute(f"""SELECT 1 FROM {schema}.sqlite_master
                                         WHERE name = 'flag_history'""").fetchone():
                continue
            for r in self.conn.execute(f"SELECT * FROM {schema}.flag_history"):
                self.flag_history[r["season"]].setdefault(r["event"], {})[r["element"]] = dict(r)

    def _flag_inputs(self, element: int, event: int | None, current: bool,
                     flag: dict | None) -> dict[str, float | None]:
        """The flag at the deadline of `event`, and at the two before it.

        `flag` replaces the record for `event` itself: a live flag, or UNFLAGGED
        for a gameweek too far off for FPL to have flagged anybody.
        """
        past = self.flag_history.get(self.cur_season if current else self.prev_season, {})
        if flag is None and event not in past:
            return dict.fromkeys(FLAG_COLUMNS)          # nothing known: leave it empty
        flag = flag or past.get(event, {}).get(element) or NO_FLAG
        status, news = flag.get("status"), flag.get("news") or ""
        share = flag_share(status, flag.get("chance_of_playing"))

        def earlier(weeks):
            record = past.get((event or 0) - weeks, {}).get(element)
            return flag_share(record["status"], record["chance_of_playing"]) if record else None

        age, added = None, flag.get("news_added")
        deadline = self.deadlines[current].get(event)
        if share < 1 and added and deadline:
            age = (datetime.fromisoformat(deadline.replace("Z", "+00:00"))
                   - datetime.fromisoformat(added.replace("Z", "+00:00"))).total_seconds() / 86400
        one_ago, two_ago = flag.get("earlier") or (earlier(1), earlier(2))
        return dict(zip(FLAG_COLUMNS, (
            share, float(status == "d"), float(status == "i"), float(status == "s"),
            float(status in ("u", "n")), age, one_ago, two_ago,
            float(any(w in news for w in RETURN_WORDS)))))

    def _load_teams(self):
        titles = {}
        for r in self.conn.execute("SELECT season, team_id, title FROM understat_teams"):
            titles[(r["season"], r["team_id"])] = r["title"]
        from .namematch import CLUBS
        self.team_hist: dict[str, list[dict]] = defaultdict(list)
        team_rows = ([] if XG_SOURCE == "fpl"
                     else self.conn.execute("SELECT * FROM understat_team_matches"))
        for r in team_rows:
            club = CLUBS.get(titles.get((r["season"], r["team_id"]), ""), None)
            if not club:
                continue
            self.team_hist[club].append({**{k: r[k] for k in r.keys()},
                                         "date": r["date"][:10]})
        self._fill_team_hist_from_fpl()
        for c in self.team_hist:
            self.team_hist[c].sort(key=lambda x: x["date"], reverse=True)

        # League rank is computed as-of a date, not once at load time.
        #
        # Two problems motivated this. Ranking on current-season points alone
        # meant that in GW3 the model was told Hull were 3rd and Liverpool 13th
        # — two gameweeks of noise feeding twelve columns. Worse, because the
        # table was built once from cur_season, every *training* row (drawn from
        # the previous season) received that same constant, leaking a later
        # season's form backwards into older examples. Ranks now derive only
        # from matches before the fixture being predicted, blended with the
        # prior season's final table until enough of the current one is played.
        self._rank_cache: dict[str | None, dict[str, int]] = {}
        self._def_rank_cache: dict[str | None, dict[str, int]] = {}
        self._season_starts: dict[str, str] = {}
        for club, rows in self.team_hist.items():
            for m in rows:
                s, d = m["season"], m["date"]
                if s not in self._season_starts or d < self._season_starts[s]:
                    self._season_starts[s] = d
        self.rank = self._rank_as_of(None)

    def _fill_team_hist_from_fpl(self):
        """Add FPL's results for matches Understat does not have.

        Understat's feed stopped on 25 Oct 2026, and every team feature —
        goals, league rank, defensive rank — froze with it. FPL's fixtures carry
        the score, and its per-player expected stats sum to each side's xG, so
        those families stay current. Understat-only measures (deep, PPDA) are
        left missing for these matches.
        """
        have = {(club, m["date"]) for club, rows in self.team_hist.items() for m in rows}
        for season, prefix in ((self.cur_season, ""), (self.prev_season, "prev.")):
            xg: dict[tuple[int, int], float] = {}
            for r in self.conn.execute(
                    f"""SELECT fixture, was_home, SUM(expected_goals) xg
                        FROM {prefix}player_gameweeks GROUP BY fixture, was_home"""):
                xg[(r["fixture"], r["was_home"])] = r["xg"]
            for r in self.conn.execute(
                    f"""SELECT f.id, f.kickoff_time ko, f.team_h_score hs, f.team_a_score as_,
                               th.short_name h, ta.short_name a
                        FROM {prefix}fixtures f
                        JOIN {prefix}teams th ON th.id = f.team_h
                        JOIN {prefix}teams ta ON ta.id = f.team_a
                        WHERE f.team_h_score IS NOT NULL AND f.team_a_score IS NOT NULL"""):
                date = (r["ko"] or "")[:10]
                if not date:
                    continue
                for club, home, gf, ga in ((r["h"], 1, r["hs"], r["as_"]),
                                           (r["a"], 0, r["as_"], r["hs"])):
                    if (club, date) in have:
                        continue
                    self.team_hist[club].append({
                        "season": season, "date": date, "home": home,
                        "xg": _rescale(xg.get((r["id"], home)), FPL_TEAM_XG_RATIO),
                        "xga": _rescale(xg.get((r["id"], 1 - home)), FPL_TEAM_XG_RATIO),
                        "scored": gf, "missed": ga,
                        "result": "w" if gf > ga else "d" if gf == ga else "l",
                        "source": "fpl"})

    # a newly promoted side has no prior table; start it near the bottom
    PROMOTED_PRIOR = 18
    # matches after which the live table is trusted on its own
    RANK_SETTLES_AFTER = 10

    def _season_for(self, as_of: str | None) -> str:
        """Which season a date falls in — the latest one that had started."""
        if as_of is None:
            return self.cur_season
        best = self.cur_season
        for s, start in sorted(self._season_starts.items(), key=lambda kv: kv[1]):
            if start <= as_of:
                best = s
        return best

    def _points_table(self, season: str, before: str | None):
        pts: dict[str, float] = defaultdict(float)
        played: dict[str, int] = defaultdict(int)
        for club, rows in self.team_hist.items():
            for m in rows:
                if m["season"] != season:
                    continue
                if before and m["date"] >= before:
                    continue
                res = m.get("result")
                pts[club] += 3 if res == "w" else 1 if res == "d" else 0
                played[club] += 1
        return pts, played

    def _rank_as_of(self, as_of: str | None) -> dict[str, int]:
        """Table-to-date blended with last season's finish.

        Early in a season the live table is mostly noise, so it is averaged with
        the previous season's final positions, the live table taking over as
        matches accumulate.
        """
        if as_of in self._rank_cache:
            return self._rank_cache[as_of]
        season = self._season_for(as_of)
        clubs = sorted({c for c, rows in self.team_hist.items()
                        if any(m["season"] == season for m in rows)})
        cur_pts, cur_played = self._points_table(season, as_of)

        prev_rank: dict[str, int] = {}
        if season == self.cur_season:
            prev_pts, _ = self._points_table(self.prev_season, None)
            for i, (c, _) in enumerate(
                    sorted(prev_pts.items(), key=lambda kv: -kv[1]), 1):
                prev_rank[c] = i

        live = {c: i for i, c in enumerate(
            sorted(clubs, key=lambda c: -cur_pts.get(c, 0.0)), 1)}
        n = max(cur_played.values()) if cur_played else 0
        w = min(n / self.RANK_SETTLES_AFTER, 1.0)
        blended = {c: w * live[c] + (1 - w) * prev_rank.get(c, self.PROMOTED_PRIOR)
                   for c in clubs}
        out = {c: i for i, (c, _) in enumerate(
            sorted(blended.items(), key=lambda kv: kv[1]), 1)}
        self._rank_cache[as_of] = out
        return out

    def _xga_table(self, season: str, before: str | None):
        """Mean expected goals conceded per match, per club, up to `before`."""
        tot: dict[str, float] = defaultdict(float)
        played: dict[str, int] = defaultdict(int)
        for club, rows in self.team_hist.items():
            for m in rows:
                if m["season"] != season:
                    continue
                if before and m["date"] >= before:
                    continue
                v = m.get("xga")
                if v is None:
                    continue
                tot[club] += v
                played[club] += 1
        return ({c: tot[c] / played[c] for c in tot if played[c]}, played)

    def _def_rank_as_of(self, as_of: str | None) -> dict[str, int]:
        """Defensive strength as a 1-20 rank, 1 = fewest expected goals conceded.

        The league-position feature already carries overall quality, but a side
        can be mid-table and defend well (or lead the league by outscoring
        everyone). Expected goals conceded is the direct signal for how hard a
        team is to score against, and it was previously only visible to the
        model spread thinly across ten windowed `opponent xga` columns. Blended
        with the prior season on the same schedule as the league table, since
        three matches of xGA is mostly noise.
        """
        if as_of in self._def_rank_cache:
            return self._def_rank_cache[as_of]
        season = self._season_for(as_of)
        clubs = sorted({c for c, rows in self.team_hist.items()
                        if any(m["season"] == season for m in rows)})
        cur_xga, cur_played = self._xga_table(season, as_of)

        prev_rank: dict[str, int] = {}
        if season == self.cur_season:
            prev_xga, _ = self._xga_table(self.prev_season, None)
            for i, (c, _) in enumerate(
                    sorted(prev_xga.items(), key=lambda kv: kv[1]), 1):
                prev_rank[c] = i

        worst = max(cur_xga.values(), default=0.0) + 1.0
        live = {c: i for i, c in enumerate(
            sorted(clubs, key=lambda c: cur_xga.get(c, worst)), 1)}
        n = max(cur_played.values()) if cur_played else 0
        w = min(n / self.RANK_SETTLES_AFTER, 1.0)
        blended = {c: w * live[c] + (1 - w) * prev_rank.get(c, self.PROMOTED_PRIOR)
                   for c in clubs}
        out = {c: i for i, (c, _) in enumerate(
            sorted(blended.items(), key=lambda kv: kv[1]), 1)}
        self._def_rank_cache[as_of] = out
        return out

    # ----- assembly ------------------------------------------------------
    def features(self, element: int, club: str, opponent: str, home: bool,
                 availability: float, as_of: str | None = None,
                 uid: int | None = None,
                 event: int | None = None,
                 flag: dict | None = None) -> dict[str, float | None] | None:
        """Feature vector for one player-fixture.

        `as_of` is the first kickoff date of the gameweek being predicted. Every
        window is then built only from matches strictly before it, which is what
        makes a walk-forward backtest honest: without it the model would be shown
        the result it is being asked to forecast, or the first half of a double
        gameweek while forecasting the second.

        `event` is the gameweek whose deadline the set-piece order and injury
        flags should match. `flag` overrides that gameweek's flag; see
        `_flag_inputs`. `uid` marks a player from the previous season's DB, whose
        element ids are not this season's.
        """
        current_player = uid is None
        if uid is None:
            # players Understat never listed still have FPL history
            uid = self.link_cur.get(element, -element)
        h = [x for x in self.hist.get(uid, []) if x["date"]]
        if as_of:
            h = [x for x in h if x["date"] < as_of]
        if not h:
            return None
        f: dict[str, float | None] = {}
        for fam in PLAYER_FPL:
            for w, v in _windows(h, fam).items():
                f[f"{fam} {w}"] = v
        for fam, col in PLAYER_US.items():
            # the record stores Understat values under us_* keys, not the
            # display family name the model expects
            for w, v in _windows(h, col).items():
                f[f"{fam} {w}"] = v
        sp = self._set_piece_shares(element, event, current_player)
        for fam in SET_PIECES:
            f[fam] = sp.get(fam) if sp else None
        pos = self.position[current_player].get(element)
        for code, name in POSITIONS.items():
            f[f"status position {name}"] = float(pos == code)
        f["status home"] = float(bool(home))
        # venue-specific points
        same_venue = [x for x in h if bool(x.get("home")) == bool(home)]
        for w, v in _windows(same_venue, "player fpl points").items():
            f[f"player relevant fpl points {w}"] = v

        for side, cl in (("team", club), ("opponent", opponent)):
            rows = self.team_hist.get(cl, [])
            if as_of:
                rows = [x for x in rows if x["date"] < as_of]
            for fam, col in TEAM_FAMS.items():
                for w, v in _windows(rows, col).items():
                    f[f"{side} {fam} {w}"] = v
        rank = self._rank_as_of(as_of)
        for w in WINDOWS:
            f[f"team league rank {w}"] = rank.get(club)
            f[f"team opponent league rank {w}"] = rank.get(opponent)
        f["status team league rank"] = rank.get(club)
        f["status opponent league rank"] = rank.get(opponent)
        # How hard each side is to score against, as one ordinal the trees can
        # split on cleanly — see _def_rank_as_of.
        drank = self._def_rank_as_of(as_of)
        f["status team defensive rank"] = drank.get(club)
        f["status opponent defensive rank"] = drank.get(opponent)
        # The paper describes this as a percentage, but the shipped scaler was
        # fit on 0-1 (data_min_=0.0, data_max_=1.0). Passing 0-100 puts every
        # value far outside the trained range, where the trees saturate and the
        # feature stops doing anything at all — a flagged player then scores
        # exactly like a fit one. Accept the percentage callers naturally have
        # and normalise here.
        f["status player availability"] = (availability / 100.0
                                           if availability is not None and availability > 1.0
                                           else availability)
        f.update(self._flag_inputs(element, event, current_player, flag))
        return f
