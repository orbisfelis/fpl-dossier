"""Train and apply the points model that sits on top of the OpenFPL features.

The published OpenFPL weights are not redistributable, so this trains an
equivalent on our own history instead: the same feature vector from
`openfpl_features`, fitted to the FPL points each player actually scored.

Training is walk-forward. Every row is built with `as_of` set to the first
kickoff of its gameweek, so a match is only ever described by matches known
before that deadline — without that the windows would summarise the result being
predicted and the model would look far better than it is.

The projection is the plain average of three models that make different
mistakes: boosted trees, a random forest and a linear model. Over 45 backtested
gameweeks the average had a lower squared error than any one of them, for likely
starters and for everyone. Each is built the same way:

  1. Two stages: the chance of playing 60+ minutes, then the points expected
     with and without that. Minutes are the strongest signal in the data, and
     the two kinds of match score very differently.
  2. Calibration: a simple fit on the most recent matches, held out of
     training, because raw projections above about 4 points ran high.
  3. Ownership: a small correction learned on the same held-out matches. The
     features hold neither price nor ownership, and over 45 backtested
     gameweeks the players most managers own beat their projection.

The inputs include FPL's injury flag at the deadline and at the two deadlines
before it (`flag_history`). Over 47 backtested gameweeks that cut the squared
error for all players by 0.047, mostly on players whose flag had just cleared:
without it the model could not tell an injured player from a dropped one.

Then the average is scaled by availability: FPL's chance of playing for the
coming gameweek, fading over the weeks after it (see `availability`). The flag
inputs do not replace this: regulars with a 75% flag still reached 60 minutes
less often than the model expected. A double gameweek is projected match by
match and added up.

Train with `fpl train` after each gameweek, so the current season is included.
The artefacts land under `data/` (git-ignored) rather than in the tree.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    event            INTEGER NOT NULL,
    element          INTEGER NOT NULL,
    model            TEXT    NOT NULL,
    predicted_points REAL,
    opponent         TEXT,
    was_home         INTEGER,
    created_at       TEXT    NOT NULL,
    PRIMARY KEY (event, element, model)
);
CREATE INDEX IF NOT EXISTS idx_pred_event ON predictions(event);

-- Append-only: `predictions` keeps just the latest run, so this is the record
-- of what was known before each deadline, for scoring the model afterwards.
CREATE TABLE IF NOT EXISTS prediction_log (
    taken_at            TEXT    NOT NULL,
    event               INTEGER NOT NULL,
    element             INTEGER NOT NULL,
    model               TEXT    NOT NULL,
    predicted_points    REAL,
    unflagged_points    REAL,
    start_chance        REAL,
    availability        REAL,
    status              TEXT,
    chance_of_playing   INTEGER,
    news                TEXT,
    ep_next             REAL,
    selected_by_percent REAL,
    now_cost            INTEGER,
    net_transfers       INTEGER,
    PRIMARY KEY (taken_at, event, element, model)
);
CREATE INDEX IF NOT EXISTS idx_pred_log_event ON prediction_log(event);

CREATE TABLE IF NOT EXISTS bookmaker_odds (
    taken_at     TEXT NOT NULL,
    event        INTEGER NOT NULL,
    market       TEXT NOT NULL,      -- e.g. anytime_scorer, clean_sheet
    subject      TEXT NOT NULL,      -- player web_name or team short name
    element      INTEGER,            -- set when the subject is a known player
    decimal_odds REAL NOT NULL,
    source       TEXT,
    PRIMARY KEY (taken_at, event, market, subject)
);
"""

DEFAULT_MODEL = Path("data/models/openfpl.json")

# Not trained on: see the module docstring.
UNTRAINED_COLUMNS = {"status player availability"}
START_MINUTES = 60
HOLDOUT_SHARE = 0.2
# The ownership weight is small, so it is learned from three held-out blocks:
# on the latest one alone it swung between 0.03 and 0.57 from week to week.
OWNERSHIP_BLOCKS = ((0.4, 0.6), (0.6, 0.8))
MIN_BLOCK_ROWS = 1000
STAGE_PARAMS = dict(n_estimators=300, max_depth=5, learning_rate=0.03,
                    subsample=0.8, colsample_bytree=0.6, min_child_weight=8,
                    reg_lambda=2.0, n_jobs=4, random_state=0)
STAGES = ("start", "points_start", "points_other")
MEMBERS = ("boosted", "forest", "linear")
FOREST_PARAMS = dict(n_estimators=150, min_samples_leaf=15, max_features=0.2,
                     max_samples=0.6, n_jobs=4, random_state=0)
LINEAR_POINTS_ALPHA = 3000
LINEAR_START_C = 0.01
CALIBRATION_KNOT = 3.0

# Flags beyond the coming gameweek; see `availability`. Rounded, because each
# comes from only about 50 to 200 players. Measured again on 1 Jan 2027 with the
# flag inputs in the model (fades.py in the research notes): regulars came out
# within 0.05 of these, so they stand. Fringe players with a doubt flag score
# more than projected, not less, which is why they are not marked down.
REGULAR_START_CHANCE = 0.4
OUT_REGULAR = (0.10, 0.25, 0.40, 0.50, 0.60)    # no return date: 1, 2, ... weeks on
OUT_FRINGE = (0.20, 0.50, 0.90, 1.0)
DOUBT_NEXT_WEEK = {25: 0.40, 50: 0.55, 75: 0.80}
BEFORE_RETURN = 0.05
JUST_BACK, JUST_BACK_DAYS = 0.60, 14
RETURN_NOTE = re.compile(r"(?:Expected back|Suspended until) (\d{1,2}) ([A-Z][a-z]{2})")
STALE_RETURN_DAYS = 90
MIN_CALIBRATION_SLOPE = 0.2


def _store(cur_db, prev_db, cur_season, prev_season):
    from .openfpl_features import FeatureStore
    return FeatureStore(str(cur_db), str(prev_db), cur_season, prev_season)


def _season_rows(fs, db, current: bool, before_event: int | None = None):
    """Feature rows and outcomes for the completed matches in one season's DB."""
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    short = {r["id"]: r["short_name"] for r in con.execute("SELECT id, short_name FROM teams")}
    # What was known at the deadline: a second match in a double gameweek must
    # not be described by the first.
    first_kickoff = {e: ko[:10] for e, ko in con.execute(
        """SELECT event, MIN(kickoff_time) FROM fixtures
           WHERE event IS NOT NULL AND kickoff_time IS NOT NULL GROUP BY event""")}
    rows, info = [], []
    # Every manager owns 15 players, so the summed ownership gives the manager count.
    managers = dict(con.execute("""SELECT event, SUM(selected) / 15.0 FROM (
        SELECT DISTINCT event, element, selected FROM player_gameweeks) GROUP BY event"""))
    query = """SELECT g.element, g.event, g.total_points, g.minutes, g.was_home, g.selected,
                      g.fixture, g.opponent_team, f.kickoff_time ko,
                      -- the club on the day: players.team_id is today's club
                      CASE WHEN g.was_home THEN f.team_h ELSE f.team_a END AS team_id
               FROM player_gameweeks g
               JOIN fixtures f ON f.id = g.fixture
               WHERE (f.finished = 1
                  -- FPL can take days to mark a played gameweek as finished
                  OR julianday(f.kickoff_time) < julianday('now') - 0.5)"""
    params: tuple = ()
    if before_event is not None:
        query += " AND g.event < ?"
        params = (before_event,)
    for r in con.execute(query, params):
        uid = None
        if not current:
            uid = fs.link_prev.get(r["element"])
            if uid is None:
                continue
        as_of = first_kickoff.get(r["event"])
        club, opp = short.get(r["team_id"]), short.get(r["opponent_team"])
        if not (as_of and club and opp):
            continue
        f = fs.features(r["element"], club, opp, bool(r["was_home"]),
                        100.0, as_of=as_of, uid=uid, event=r["event"])
        if not f:
            continue
        rows.append(f)
        info.append({"season": "current" if current else "previous",
                     "event": r["event"], "element": r["element"], "fixture": r["fixture"],
                     "points": r["total_points"], "minutes": r["minutes"] or 0,
                     "date": as_of,
                     "own": 100.0 * (r["selected"] or 0) / (managers.get(r["event"]) or 1)})
    con.close()
    return rows, info


def build_training_set(cur_db, prev_db, cur_season: str, prev_season: str,
                       before_event: int | None = None):
    """Features and outcomes from last season plus this season's completed matches."""
    import pandas as pd

    fs = _store(cur_db, prev_db, cur_season, prev_season)
    prev_rows, prev_info = _season_rows(fs, prev_db, current=False)
    cur_rows, cur_info = _season_rows(fs, cur_db, current=True, before_event=before_event)
    X = pd.DataFrame(prev_rows + cur_rows).astype(float)
    X = X.drop(columns=[c for c in UNTRAINED_COLUMNS if c in X.columns])
    return X, pd.DataFrame(prev_info + cur_info)


def _member_inputs(member: str, X):
    """The columns one member uses, in the form its library accepts."""
    from .openfpl_features import LINEAR_COLUMNS

    if member == "linear":
        return X                    # its pipeline fills the gaps itself
    X = X.drop(columns=[c for c in LINEAR_COLUMNS if c in X.columns])
    return X.fillna(-1) if member == "forest" else X


def _new_stage(member: str, stage: str):
    if member == "boosted":
        from xgboost import XGBClassifier, XGBRegressor
        return (XGBClassifier if stage == "start" else XGBRegressor)(**STAGE_PARAMS)
    if member == "forest":
        from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
        return (RandomForestClassifier if stage == "start"
                else RandomForestRegressor)(**FOREST_PARAMS)
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression, Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    return make_pipeline(
        SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(),
        LogisticRegression(C=LINEAR_START_C, max_iter=300) if stage == "start"
        else Ridge(alpha=LINEAR_POINTS_ALPHA))


def _fit_stages(member: str, X, info) -> dict:
    started = (info["minutes"] >= START_MINUTES).to_numpy()
    y = info["points"].to_numpy(dtype=float)
    X = _member_inputs(member, X)
    return {
        "start": _new_stage(member, "start").fit(X, started.astype(int)),
        "points_start": _new_stage(member, "points_start").fit(X[started], y[started]),
        "points_other": _new_stage(member, "points_other").fit(X[~started], y[~started]),
    }


def _expected(member: str, stages: dict, X):
    """Chance of playing 60+, and the points that implies before calibration."""
    X = _member_inputs(member, X)
    chance = stages["start"].predict_proba(X)[:, 1]
    points = (chance * stages["points_start"].predict(X)
              + (1 - chance) * stages["points_other"].predict(X))
    return chance, points


def fit_model(X, info, members=MEMBERS) -> dict:
    """Fit every member, and score the average on the latest matches."""
    import numpy as np

    fitted, held_out = {}, {}
    for member in members:
        fitted[member], held_out[member], y, cut = _fit_member(member, X, info)
    error = {m: float(abs(p - y).mean()) for m, p in held_out.items()}
    average = np.mean(list(held_out.values()), axis=0)
    return {"members": fitted,
            "holdout": {"rows": len(y), "from": cut, "mae_members": error,
                        "mae": float(abs(average - y).mean())}}


def project(model: dict, X, own):
    """Average the members: chance of 60+ minutes and points, before any flag."""
    import numpy as np

    chances, points = [], []
    for member, fit in model["members"].items():
        chance, raw = _expected(member, fit["stages"], X)
        chances.append(chance)
        points.append(_project(raw, chance, own, fit["calibration"]))
    return np.mean(chances, axis=0), np.mean(points, axis=0)


def _fit_member(member: str, X, info):
    """Fit on everything, with calibration learned from the latest matches.

    The calibration has to see predictions for matches its model never trained
    on, so a first fit stops short of the most recent matches and scores them.
    """
    import numpy as np

    order = info["date"].sort_values(kind="stable")
    cut = order.iloc[int(len(order) * (1 - HOLDOUT_SHARE))]
    older = (info["date"] < cut).to_numpy()
    chance, held_out = _expected(member, _fit_stages(member, X[older], info[older]), X[~older])
    y = info["points"].to_numpy(dtype=float)[~older]
    own = info["own"].to_numpy(dtype=float)[~older]
    calibration = _fit_calibration(held_out, y)
    blocks = [(held_out, chance, own, y)]
    for start, end in OWNERSHIP_BLOCKS:
        lo, hi = (order.iloc[int(len(order) * s)] for s in (start, end))
        before = (info["date"] < lo).to_numpy()
        block = ((info["date"] >= lo) & (info["date"] < hi)).to_numpy()
        if before.sum() < MIN_BLOCK_ROWS or not block.any():
            continue
        c, r = _expected(member, _fit_stages(member, X[before], info[before]), X[block])
        blocks.append((r, c, info["own"].to_numpy(dtype=float)[block],
                       info["points"].to_numpy(dtype=float)[block]))
    raw_b, chance_b, own_b, y_b = (np.concatenate(v) for v in zip(*blocks))
    calibration["ownership"] = _fit_ownership(
        _calibrate(raw_b, calibration), chance_b, own_b, y_b)
    fit = {"stages": _fit_stages(member, X, info), "calibration": calibration}
    return fit, _project(held_out, chance, own, calibration), y, cut


def _fit_calibration(raw, y) -> dict:
    """Two straight lines joined at CALIBRATION_KNOT, as points for `np.interp`.

    Deliberately stiffer than an isotonic fit, which collapsed most good players
    onto a single value and left no gaps to compare transfers with.
    """
    import numpy as np

    design = np.column_stack([np.ones_like(raw), raw,
                              np.maximum(raw - CALIBRATION_KNOT, 0)])
    intercept, slope, change = np.linalg.lstsq(design, y, rcond=None)[0]
    slope = max(slope, MIN_CALIBRATION_SLOPE)
    high_slope = max(slope + change, MIN_CALIBRATION_SLOPE)
    at_knot = intercept + slope * CALIBRATION_KNOT
    return {"x": [0.0, CALIBRATION_KNOT, 15.0],
            "y": [float(max(intercept, 0.0)), float(at_knot),
                  float(at_knot + high_slope * (15.0 - CALIBRATION_KNOT))]}


def _calibrate(raw, calibration: dict):
    import numpy as np
    return np.interp(raw, calibration["x"], calibration["y"])


def _fit_ownership(calibrated, chance, own, y) -> list[float]:
    """Weights for (1, calibrated points, chance of 60+ x log ownership)."""
    import numpy as np

    design = np.column_stack([np.ones_like(calibrated), calibrated,
                              chance * np.log1p(own)])
    return [float(w) for w in np.linalg.lstsq(design, y, rcond=None)[0]]


def _project(raw, chance, own, calibration: dict):
    """Calibrated points with the ownership correction. `own` is in percent."""
    import numpy as np

    points = _calibrate(raw, calibration)
    level, slope, popularity = calibration["ownership"]
    return np.maximum(level + slope * points + popularity * chance * np.log1p(own), 0.0)


def _stage_path(model_path: Path, stage: str) -> Path:
    return Path(model_path).with_suffix(f".{stage}.json")


def _member_path(model_path: Path, member: str) -> Path:
    return Path(model_path).with_suffix(f".{member}.joblib")


def save_model(model: dict, columns: list[str], model_path: Path, **metrics) -> None:
    """Write the members, their calibrations and the column order they expect.

    The meta file goes last, so a run that dies halfway cannot pair new
    calibrations with old members.
    """
    import joblib

    model_path = Path(model_path)
    model_path.parent.mkdir(parents=True, exist_ok=True)
    for member, fit in model["members"].items():
        if member == "boosted":     # JSON survives xgboost upgrades
            for name, stage in fit["stages"].items():
                stage.save_model(str(_stage_path(model_path, name)))
        else:
            joblib.dump(fit["stages"], _member_path(model_path, member), compress=3)
    model_path.with_suffix(".meta.json").write_text(json.dumps(
        {"columns": columns,
         "calibration": {m: fit["calibration"] for m, fit in model["members"].items()},
         **metrics}, indent=2))


def load_model(model_path: Path) -> tuple[dict, list[str]]:
    import joblib
    from xgboost import XGBClassifier, XGBRegressor

    model_path = Path(model_path)
    meta = json.loads(model_path.with_suffix(".meta.json").read_text())
    if "boosted" not in meta.get("calibration", {}):
        raise ValueError(f"{model_path} predates the averaged model; run `fpl train`")
    members = {}
    for member, calibration in meta["calibration"].items():
        if member == "boosted":
            stages = {}
            for name in STAGES:
                stages[name] = XGBClassifier() if name == "start" else XGBRegressor()
                stages[name].load_model(str(_stage_path(model_path, name)))
        else:
            stages = joblib.load(_member_path(model_path, member))
        members[member] = {"stages": stages, "calibration": calibration}
    return {"members": members}, meta["columns"]


def train(cur_db, prev_db, cur_season: str, prev_season: str,
          model_path: Path = DEFAULT_MODEL) -> dict:
    """Fit the model and write it, alongside the column order it expects."""
    X, info = build_training_set(cur_db, prev_db, cur_season, prev_season)
    log.info("training rows %d, features %d", len(X), X.shape[1])
    model = fit_model(X, info)

    metrics = {
        "rows": len(X),
        "current_season_rows": int((info["season"] == "current").sum()),
        "features": X.shape[1],
        "holdout": model["holdout"],
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save_model(model, list(X.columns), model_path, **metrics)
    return metrics


def backtest(cur_db, prev_db, cur_season: str, prev_season: str,
             first_event: int, last_event: int) -> list[dict]:
    """Score each gameweek using only a model trained on what came before it.

    Flags are used as they stood at each deadline, as inputs and as the
    multiplier, so this scores what `predict` would have published.
    """
    X, info = build_training_set(cur_db, prev_db, cur_season, prev_season)
    current = (info["season"] == "current").to_numpy()
    results = []
    for event in range(first_event, last_event + 1):
        test = current & (info["event"] == event).to_numpy()
        if not test.any():
            continue
        train_mask = ~current | (current & (info["event"] < event).to_numpy())
        model = fit_model(X[train_mask], info[train_mask])
        scored = info[test].copy()
        _, points = project(model, X[test], scored["own"].to_numpy())
        # Empty when no scrape recorded that deadline: leave those unscaled.
        scored["projected"] = points * X[test]["player flag share"].fillna(1.0).to_numpy()
        # A double gameweek is one decision, so score the player's week.
        week = scored.groupby("element", as_index=False)[["projected", "points"]].sum()
        high = week[week["projected"] >= 4]
        results.append({
            "event": event,
            "players": len(week),
            "mae": float((week["projected"] - week["points"]).abs().mean()),
            "rank_corr": float(week["projected"].rank().corr(week["points"].rank())),
            "top20_points": float(week.nlargest(20, "projected")["points"].mean()),
            "high_players": len(high),
            "high_projected": float(high["projected"].mean()) if len(high) else None,
            "high_points": float(high["points"].mean()) if len(high) else None,
        })
    return results


def return_date(news: str | None, today: date) -> date | None:
    """The day FPL expects a player back, from its note ("Expected back 28 Dec")."""
    found = RETURN_NOTE.search(news or "")
    if not found:
        return None
    try:
        back = datetime.strptime(f"{found[1]} {found[2]} {today.year}", "%d %b %Y").date()
    except ValueError:              # 29 Feb read in the wrong year, or an unknown month
        return None
    # The note has no year. A date well in the past is next year's.
    if (today - back).days > STALE_RETURN_DAYS:
        back = back.replace(year=back.year + 1)
    elif (back - today).days > 365 - STALE_RETURN_DAYS:
        back = back.replace(year=back.year - 1)
    return back


def availability(status: str | None, chance: int | None, weeks_ahead: int,
                 start_chance: float = 1.0, news: str | None = None,
                 match_day: str | None = None, today: date | None = None) -> float:
    """Share of a player's projection to keep for one match, given his FPL flag.

    For the coming gameweek that is FPL's own percentage. FPL says nothing about
    later weeks, so those shares were measured: what flagged players scored
    against their projections, over 45 deadlines in 2025/26 and 2026/27. A
    player already out for weeks has a low `start_chance`, so his projection has
    been marked down once and keeps more of what is left.
    """
    if status in ("u", "n"):        # left the club, or not in the squad
        return 0.0
    if status not in ("i", "s", "d") or weeks_ahead < 0:
        return 1.0
    if weeks_ahead == 0:
        if chance is not None:
            return chance / 100.0
        return 0.5 if status == "d" else 0.0
    regular = start_chance >= REGULAR_START_CHANCE
    if status == "d":
        if weeks_ahead > 1 or not regular:
            return 1.0
        return DOUBT_NEXT_WEEK.get(chance, DOUBT_NEXT_WEEK[50])
    today = today or datetime.now(timezone.utc).date()
    back = return_date(news, today)
    # A date that has passed with the flag still up says nothing any more.
    if back and match_day and back >= today:
        days = (date.fromisoformat(match_day) - back).days
        if status == "s":
            return 1.0 if days >= 0 else 0.0
        if days < 0:
            return BEFORE_RETURN
        return JUST_BACK if regular and days < JUST_BACK_DAYS else 1.0
    keep = OUT_REGULAR if regular else OUT_FRINGE
    return keep[min(weeks_ahead, len(keep)) - 1]


def player_state(con, flags: dict | None) -> dict[int, dict]:
    """Each player's flag and market data: live if fetched, else from the last scrape."""
    columns = {r[1] for r in con.execute("PRAGMA table_info(players)")}
    chance = "chance_of_playing_next" if "chance_of_playing_next" in columns else "NULL"
    state = {}
    for p in con.execute(
            f"""SELECT id, status, {chance} AS chance_of_playing, ep_next,
                       selected_by_percent, now_cost FROM players"""):
        state[p["id"]] = dict(p) | {"news": None, "news_added": None, "net_transfers": None}
    for element, live in (flags or {}).items():
        state.setdefault(element, {}).update(live)
    return state


def live_state(bootstrap: dict) -> tuple[dict[int, dict], int | None]:
    """Reduce FPL's bootstrap to `player_state` values and the next gameweek."""
    def number(value):
        return float(value) if value not in (None, "") else None

    flags = {e["id"]: {
        "status": e.get("status"),
        "chance_of_playing": e.get("chance_of_playing_next_round"),
        "news": e.get("news") or None,
        "news_added": e.get("news_added"),
        "ep_next": number(e.get("ep_next")),
        "selected_by_percent": number(e.get("selected_by_percent")),
        "now_cost": e.get("now_cost"),
        "net_transfers": (e.get("transfers_in_event") or 0) - (e.get("transfers_out_event") or 0),
    } for e in bootstrap["elements"]}
    next_event = next((e["id"] for e in bootstrap["events"] if e.get("is_next")), None)
    return flags, next_event


def predict_event(cur_db, prev_db, cur_season: str, prev_season: str, event: int,
                  model_path: Path = DEFAULT_MODEL, write: bool = True,
                  flags: dict | None = None, next_event: int | None = None) -> list[dict]:
    """Predict every player with a fixture in `event`, optionally persisting."""
    import numpy as np
    import pandas as pd

    model_path = Path(model_path)
    model, cols = load_model(model_path)

    fs = _store(cur_db, prev_db, cur_season, prev_season)
    con = sqlite3.connect(str(cur_db))
    con.row_factory = sqlite3.Row
    short = {r["id"]: r["short_name"] for r in con.execute("SELECT id, short_name FROM teams")}
    if next_event is None:
        row = con.execute("SELECT id FROM gameweeks WHERE is_next = 1").fetchone()
        next_event = row[0] if row else None
    state = player_state(con, flags)

    # A list per club, because a double gameweek has two matches.
    slate: dict[int, list] = {}
    fixtures = con.execute("""SELECT team_h, team_a, kickoff_time FROM fixtures
                              WHERE event = ? ORDER BY kickoff_time""", (event,)).fetchall()
    for r in fixtures:
        day = r["kickoff_time"][:10] if r["kickoff_time"] else None
        slate.setdefault(r["team_h"], []).append((short[r["team_a"]], True, day))
        slate.setdefault(r["team_a"], []).append((short[r["team_h"]], False, day))
    if not slate:
        return []
    as_of = min((r["kickoff_time"][:10] for r in fixtures if r["kickoff_time"]), default=None)

    from .openfpl_features import UNFLAGGED
    weeks_ahead = event - next_event if next_event is not None else 0
    recorded = event in fs.flag_history.get(cur_season, {})

    def flag_input(element):
        """The flag the model is shown: FPL only flags the coming gameweek."""
        if weeks_ahead > 0:
            return UNFLAGGED
        if recorded and (weeks_ahead < 0 or flags is None):
            return None                 # as recorded before that deadline
        if weeks_ahead < 0:
            return UNFLAGGED
        return {k: state.get(element, {}).get(k)
                for k in ("status", "chance_of_playing", "news", "news_added")}

    rows, matches = [], []
    for p in con.execute("SELECT id, team_id FROM players"):
        for opp, home, day in slate.get(p["team_id"], ()):
            f = fs.features(p["id"], short[p["team_id"]], opp, home, 100.0, as_of=as_of,
                            event=event, flag=flag_input(p["id"]))
            if f:
                rows.append(f)
                matches.append((p["id"], opp, home, day))
    if not rows:
        return []

    X = pd.DataFrame(rows).reindex(columns=cols).astype(float)
    own = np.array([state.get(e, {}).get("selected_by_percent") or 0.0
                    for e, *_ in matches], dtype=float)
    chance, points = project(model, X, own)
    by_player: dict[int, list] = {}
    for (e, opp, home, day), c, v in zip(matches, chance, points):
        flag = state.get(e, {})
        keep = availability(flag.get("status"), flag.get("chance_of_playing"),
                            weeks_ahead, float(c), flag.get("news"), day)
        by_player.setdefault(e, []).append((opp, home, float(c), float(v), keep))

    out = []
    for e, played in by_player.items():
        unflagged = sum(v for *_, v, _ in played)
        flagged = sum(v * keep for *_, v, keep in played)
        out.append({"element": e, "opponent": "+".join(o for o, *_ in played),
                    "was_home": int(played[0][1]),      # the first match of a double
                    "predicted_points": flagged, "unflagged_points": unflagged,
                    # per match, so a double is not twice as likely to start
                    "start_chance": sum(p[2] for p in played) / len(played),
                    "availability": flagged / unflagged if unflagged
                    else sum(p[4] for p in played) / len(played)})
    if write:
        con.executescript(SCHEMA)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        name = model_path.stem
        con.executemany(
            """INSERT OR REPLACE INTO predictions
               (event, element, model, predicted_points, opponent, was_home, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            [(event, r["element"], name, r["predicted_points"],
              r["opponent"], r["was_home"], now) for r in out])
        con.executemany(
            """INSERT INTO prediction_log
               (taken_at, event, element, model, predicted_points, unflagged_points,
                start_chance, availability, status, chance_of_playing, news, ep_next,
                selected_by_percent, now_cost, net_transfers)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(now, event, r["element"], name, r["predicted_points"], r["unflagged_points"],
              r["start_chance"], r["availability"], *(
                  state.get(r["element"], {}).get(k) for k in
                  ("status", "chance_of_playing", "news", "ep_next",
                   "selected_by_percent", "now_cost", "net_transfers")))
             for r in out])
        con.commit()
    return sorted(out, key=lambda r: -r["predicted_points"])


def import_odds(cur_db, event: int, path: Path) -> tuple[int, list[str]]:
    """Log bookmaker prices from a CSV of market,subject,decimal_odds[,source].

    Returns the rows stored, and any subjects that matched no player or team.
    """
    con = sqlite3.connect(str(cur_db))
    con.executescript(SCHEMA)
    players = {}
    for element, name in con.execute("SELECT id, web_name FROM players"):
        players.setdefault(name.casefold(), []).append(element)
    teams = {r[0].casefold() for r in con.execute("SELECT short_name FROM teams")}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows, unmatched = [], []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            subject = r["subject"].strip()
            matches = players.get(subject.casefold(), [])
            element = matches[0] if len(matches) == 1 else None
            if element is None and subject.casefold() not in teams:
                unmatched.append(subject)
            rows.append((now, event, r["market"].strip(), subject, element,
                         float(r["decimal_odds"]), (r.get("source") or "").strip() or None))
    con.executemany("INSERT INTO bookmaker_odds VALUES (?,?,?,?,?,?,?)", rows)
    con.commit()
    return len(rows), unmatched


def captain_shortlist(cur_db, event: int, rows: list[dict], state: dict | None = None,
                      limit: int = 8) -> list[dict]:
    """Likely starters, ranked by anytime-scorer odds when logged, else ownership.

    In the backtest the model's top pick scored far less than the most-owned
    player, so its projection is shown here as context and does not set the order.
    """
    con = sqlite3.connect(str(cur_db))
    con.row_factory = sqlite3.Row
    info = player_state(con, state)
    odds = {}
    if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'bookmaker_odds'").fetchone():
        for r in con.execute(
                """SELECT element, decimal_odds FROM bookmaker_odds
                   WHERE event = ? AND market = 'anytime_scorer' AND element IS NOT NULL
                   ORDER BY taken_at""", (event,)):
            odds[r["element"]] = 1 / r["decimal_odds"]     # latest price wins
    goalkeepers = {r[0] for r in con.execute("SELECT id FROM players WHERE element_type = 1")}
    picks = [r | {"own": info.get(r["element"], {}).get("selected_by_percent") or 0.0,
                  "anytime": odds.get(r["element"])}
             for r in rows if r["start_chance"] * r["availability"] >= 0.6
             and r["element"] not in goalkeepers]
    return sorted(picks, key=lambda r: (-(r["anytime"] or 0), -r["own"]))[:limit]
