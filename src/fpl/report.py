"""Report generator — Markdown and PDF.

Collects data from the SQL views into a plain dict, then renders it as
either Markdown (default) or a styled PDF via Jinja2 + WeasyPrint.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import shutil
import sqlite3
import statistics
import subprocess
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from textwrap import dedent
from zoneinfo import ZoneInfo

from .db import active_clause

POS_LABEL = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
GOAL_PTS = {1: 6, 2: 6, 3: 5, 4: 4}  # FPL points per goal by position

# Legal FPL formations as (DEF, MID, FWD); GK is always exactly 1.
FORMATIONS = [(3, 4, 3), (3, 5, 2), (4, 3, 3), (4, 4, 2), (4, 5, 1),
              (5, 2, 3), (5, 3, 2), (5, 4, 1)]

# "Rage transfer" window: within ~2h of the final whistle of the previous GW's
# last kickoff, plus 24h of stewing time.
RAGE_WINDOW = timedelta(hours=26)


def _best_xi_points(squad: list[tuple[int, int]]) -> int | None:
    """Best hindsight XI total from a squad of (element_type, points) tuples,
    respecting formation rules. None if no legal XI exists."""
    by_pos: dict[int, list[int]] = {1: [], 2: [], 3: [], 4: []}
    for t, p in squad:
        by_pos.setdefault(t if t in by_pos else 4, []).append(p)
    for v in by_pos.values():
        v.sort(reverse=True)
    best = None
    for d, m, f in FORMATIONS:
        if not by_pos[1] or len(by_pos[2]) < d or len(by_pos[3]) < m or len(by_pos[4]) < f:
            continue
        s = by_pos[1][0] + sum(by_pos[2][:d]) + sum(by_pos[3][:m]) + sum(by_pos[4][:f])
        if best is None or s > best:
            best = s
    return best

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"

SEASON_RE = re.compile(r"\d{2}-\d{2}")
GW_FILE_RE = re.compile(r"GW(\d+)\.html")


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a DB was first created, so views built on
    them don't fail on older databases (mirrors Store._migrate)."""
    existing = {r[1] for r in conn.execute("PRAGMA table_info(player_gameweeks)")}
    for col in ("clearances_blocks_interceptions", "recoveries",
                "tackles", "defensive_contribution"):
        if col not in existing:
            conn.execute(f"ALTER TABLE player_gameweeks ADD COLUMN {col} INTEGER")
    if "ep_next" not in {r[1] for r in conn.execute("PRAGMA table_info(players)")}:
        conn.execute("ALTER TABLE players ADD COLUMN ep_next REAL")


def current_season(today: date | None = None) -> str:
    """Current FPL season as a 'YY-YY' string (the season runs Aug–May)."""
    today = today or date.today()
    start = today.year if today.month >= 7 else today.year - 1
    return f"{start % 100:02d}-{(start + 1) % 100:02d}"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_report(db_path: Path, output: Path, league_id: int,
                    event: int | None = None, fmt: str = "md",
                    season: str | None = None, narrative: str = "auto",
                    refresh_narrative: bool = False,
                    prev_db: Path | None = None) -> Path:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Ensure post-release columns exist before views reference them (older DBs
    # created before DefCon was added won't have them until the next scrape).
    _ensure_columns(conn)

    # Rebuild views to pick up any schema changes
    views_sql = TEMPLATES_DIR.parent / "views.sql"
    if views_sql.exists():
        conn.executescript(views_sql.read_text())

    if event is None:
        row = conn.execute(
            f"""SELECT MAX(event) AS e FROM manager_gameweeks
               WHERE entry_id IN (SELECT entry_id FROM managers
                                  WHERE league_id = ?{active_clause(conn)})""",
            (league_id,),
        ).fetchone()
        event = row["e"]
        if event is None:
            raise RuntimeError(f"No gameweek data found for league {league_id}")

    log.info("Generating %s report for league %d, GW %d", fmt.upper(), league_id, event)

    season = season or current_season()
    data = _collect_data(conn, league_id, event, season=season, prev_db=prev_db)
    data["season"] = season
    conn.close()

    # Optionally let Claude write the top narrative (HTML only). "auto" prefers
    # the API when ANTHROPIC_API_KEY is set, then the local `claude` CLI login,
    # else the deterministic phrase banks. Called in every mode, because a
    # column already in the cache should be served whatever this machine can
    # generate today.
    if fmt == "html":
        mode = narrative
        if mode == "auto":
            if os.environ.get("ANTHROPIC_API_KEY"):
                mode = "llm"
            elif shutil.which("claude"):
                mode = "cli"
            else:
                mode = "phrases"
        written = write_narrative(data.get("narrative_facts") or {}, league_id,
                                  event, db_path, mode, refresh=refresh_narrative)
        if written is not None:
            data["narrative"] = written

    output.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "html":
        share = data.get("share")
        if share:
            picture = output.with_name(f"GW{event}-card.png")
            if _share_image(share, event, picture) or picture.exists():
                share["image"] = f"{SITE_URL}{season}/{picture.name}"
            share["url"] = f"{SITE_URL}{season}/GW{event}.html"
        _render_html(data, output)
    else:
        _render_markdown(data, output)

    log.info("Report → %s", output)
    return output


# ---------------------------------------------------------------------------
# GitHub Pages publishing
# ---------------------------------------------------------------------------

class ProvisionalGameweekError(RuntimeError):
    """Raised when something tries to publish a gameweek FPL has not settled."""


def check_gameweek_settled(db_path: Path, event: int, league_id: int | None = None,
                          force: bool = False) -> None:
    """Refuse to publish a gameweek that is still settling.

    Every fixture having a score is not the end of the week. FPL applies
    automatic substitutions in its own time afterwards, and until it has, a
    manager who started a player who did not appear is short their bench
    replacement's points — the API reports an empty ``automatic_subs`` and a
    total that is quietly too low.

    The flag to wait for is not obvious. ``data_checked`` marks FPL's final
    settlement, but the substitutions land before it, so gating on that alone
    blocks perfectly good pages for hours. Check the squads instead: an
    outstanding substitution is the thing that actually makes the table wrong.
    """
    if force:
        return
    from .autosubs import pending
    owed = pending(db_path, event, league_id)
    if not owed:
        return
    n = len(owed)
    raise ProvisionalGameweekError(
        f"GW{event} is still settling: {n} manager{'s' if n > 1 else ''} "
        f"{'have' if n > 1 else 'has'} an automatic substitution outstanding "
        f"(up to {max(owed.values())} points), so the table would be published "
        f"wrong. Re-run `fpl scrape` once FPL has applied them, or pass "
        f"--allow-provisional to publish anyway.")


def publish_reports(db_path: Path, league_id: int, docs_dir: Path,
                    season: str | None = None, event: int | None = None,
                    all_gws: bool = False, narrative: str = "auto",
                    refresh_narrative: bool = False,
                    prev_db: Path | None = None,
                    force_unsealed: bool = False,
                    allow_provisional: bool = False) -> Path:
    """Render HTML report(s) into ``docs/<season>/GW<N>.html``, then rebuild the
    manifest and the root ``index.html`` redirect that drive the GW/season
    dropdown on GitHub Pages."""
    season = season or current_season()
    season_dir = docs_dir / season
    from .seal import check_docs_writable
    check_docs_writable(season_dir, force=force_unsealed)
    season_dir.mkdir(parents=True, exist_ok=True)

    events = _available_events(db_path, league_id)
    if not events:
        raise RuntimeError(f"No gameweek data found for league {league_id}")

    if all_gws:
        # A backfill should not be held up by the week currently in flight;
        # drop it and say so, rather than refusing the whole archive.
        from .autosubs import pending
        targets = []
        for ev in events:
            if allow_provisional or not pending(db_path, ev, league_id):
                targets.append(ev)
            else:
                log.warning("GW%d still settling (substitutions outstanding) "
                            "— skipping", ev)
    elif event is not None:
        targets = [event]
    else:
        targets = [max(events)]

    for ev in targets:
        check_gameweek_settled(db_path, ev, league_id, force=allow_provisional)
        generate_report(db_path, season_dir / f"GW{ev}.html", league_id,
                        ev, fmt="html", season=season, narrative=narrative,
                        refresh_narrative=refresh_narrative, prev_db=prev_db)

    manifest = build_manifest(docs_dir)
    (docs_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")
    _write_index(docs_dir, manifest)

    log.info("Published %d report(s) to %s", len(targets), season_dir)
    return season_dir


def manager_key(player_name: str | None) -> str:
    """Identity that survives a season rollover.

    entry_id is NOT stable year to year, and team names get renamed constantly,
    so the human's own name is the only durable join key between an archived
    season and the current one.
    """
    return " ".join((player_name or "").split()).casefold()


def resolve_prev_league(conn: sqlite3.Connection, league_id: int) -> int | None:
    """Map the current league_id onto the archived season's own league_id.

    Mini-leagues are re-created each year under a new id, so last season's
    archive is keyed under a different number. Order of preference:

      1. the identity registry, if it knows this lineage (authoritative)
      2. the id itself, if the archive happens to contain it
      3. the archive's largest league — these files hold one league, but this
         is a guess, so it is the last resort
    """
    try:
        from .registry import DEFAULT_REGISTRY, open_registry, previous_league_id
        if Path(os.environ.get("FPL_REGISTRY", DEFAULT_REGISTRY)).exists():
            reg = open_registry(Path(os.environ.get("FPL_REGISTRY",
                                                    DEFAULT_REGISTRY)))
            try:
                prev = previous_league_id(reg, league_id)
            finally:
                reg.close()
            if prev:
                row = conn.execute(
                    "SELECT COUNT(*) FROM managers WHERE league_id = ?",
                    (prev,)).fetchone()
                if row and row[0]:
                    return prev
    except (sqlite3.Error, ImportError, OSError):
        pass

    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM managers WHERE league_id = ?",
            (league_id,)).fetchone()
        if row and row[0]:
            return league_id
        row = conn.execute(
            """SELECT league_id FROM managers
               GROUP BY league_id ORDER BY COUNT(*) DESC LIMIT 1""").fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def _prev_season_stats(prev_db_path: Path, league_id: int, event: int) -> dict | None:
    """Read the same-gameweek snapshot from an archived previous-season DB, for
    year-on-year comparisons. Returns None if the file/data isn't there, so the
    feature stays dormant until a prior season exists to point at.

    Returning managers are matched on manager name (see manager_key), so the
    per-manager deltas only cover managers present in both seasons.
    """
    try:
        if not prev_db_path or not Path(prev_db_path).exists():
            return None
        conn = sqlite3.connect(prev_db_path)
        conn.row_factory = sqlite3.Row
        prev_league = resolve_prev_league(conn, league_id)
        if prev_league is None:
            conn.close()
            return None
        rows = conn.execute(
            """SELECT m.entry_id, m.entry_name, m.player_name,
                      mg.points - COALESCE(mg.event_transfers_cost, 0) AS points, mg.total_points
               FROM manager_gameweeks mg
               JOIN managers m ON m.entry_id = mg.entry_id
               WHERE m.league_id = ? AND mg.event = ?
               ORDER BY mg.total_points DESC""",
            (prev_league, event)).fetchall()
        world = _world_total(conn, event)
        conn.close()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    # Prefer the registry: it translates last season's entry ids into this
    # season's, which survives both id churn and managers renaming themselves.
    # Name matching stays as the fallback when no registry exists.
    translate: dict[int, int] = {}
    try:
        from .registry import (DEFAULT_REGISTRY, open_registry,
                               prev_entry_translation)
        reg_path = Path(os.environ.get("FPL_REGISTRY", DEFAULT_REGISTRY))
        if reg_path.exists():
            reg = open_registry(reg_path)
            try:
                translate = prev_entry_translation(reg, league_id)
            finally:
                reg.close()
    except (sqlite3.Error, ImportError, OSError):
        translate = {}

    totals = {}
    for i, r in enumerate(rows, 1):
        rec = {"team": r["entry_name"], "total": r["total_points"], "rank": i}
        totals[manager_key(r["player_name"])] = rec
        mapped = translate.get(r["entry_id"])
        if mapped:
            totals[f"id:{mapped}"] = rec
    pts = [r["points"] or 0 for r in rows]
    return {
        "league_avg": round(sum(pts) / len(pts), 1) if pts else None,
        "leader": {"team": rows[0]["entry_name"], "total": rows[0]["total_points"]},
        "totals": totals,
        "world": world,
    }


def _world_total(conn: sqlite3.Connection, event: int) -> int | None:
    """FPL's average score for the whole game, added up to this gameweek. None if a week is missing."""
    rows = [r[0] for r in conn.execute(
        "SELECT average_entry_score FROM gameweeks WHERE id <= ?", (event,))]
    return sum(rows) if len(rows) == event and all(rows) else None


# A running joke, scoped to exactly one league and one season on purpose.
# Keyed by (league_id, season); delete the entry and the section disappears.
_BENCHMARK_SECTIONS = {
    (126735, "26-27"): {
        "title": "Am I doing better than Jay's girlfriend?",
        "subtitle": "Measured against her pace from last season, gameweek by gameweek",
        "benchmark_manager": "Jay Curtis",
        "benchmark_label": "Jay's girlfriend",
    },
}


def _benchmark_block(prev_db_path: Path | None, league_id: int, season: str,
                     event: int, leaderboard: list[dict]) -> dict | None:
    """Every manager measured against one nominated manager's pace from the
    archived season, at the same gameweek. Returns None unless this league and
    season have a joke configured and the archive can answer it."""
    cfg = _BENCHMARK_SECTIONS.get((league_id, season))
    if not cfg or not prev_db_path or not Path(prev_db_path).exists():
        return None
    try:
        conn = sqlite3.connect(prev_db_path)
        conn.row_factory = sqlite3.Row
        prev_league = resolve_prev_league(conn, league_id)
        row = conn.execute(
            """SELECT mg.total_points, m.entry_name
               FROM manager_gameweeks mg JOIN managers m ON m.entry_id = mg.entry_id
               WHERE m.league_id = ? AND m.player_name = ? AND mg.event = ?""",
            (prev_league, cfg["benchmark_manager"], event)).fetchone()
        final = conn.execute(
            """SELECT MAX(mg.total_points)
               FROM manager_gameweeks mg JOIN managers m ON m.entry_id = mg.entry_id
               WHERE m.league_id = ? AND m.player_name = ?""",
            (prev_league, cfg["benchmark_manager"])).fetchone()
        conn.close()
    except sqlite3.Error:
        return None
    if not row or row["total_points"] is None:
        return None

    target = row["total_points"]
    managers = []
    for r in leaderboard:
        total = r["total_points"] or 0
        managers.append({
            "entry_id": r["entry_id"], "team": r["entry_name"],
            "manager": r["player_name"], "total": total,
            "beats": total > target, "diff": total - target,
        })
    beating = sum(1 for m in managers if m["beats"])
    return {
        "title": cfg["title"], "subtitle": cfg["subtitle"],
        "label": cfg["benchmark_label"], "event": event, "target": target,
        "season_total": final[0] if final else None,
        "managers": managers, "beating": beating, "total_managers": len(managers),
    }


def _available_events(db_path: Path, league_id: int) -> list[int]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            """SELECT DISTINCT mg.event
               FROM manager_gameweeks mg
               JOIN managers m ON m.entry_id = mg.entry_id
               WHERE m.league_id = ?
               ORDER BY mg.event""",
            (league_id,),
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def build_manifest(docs_dir: Path) -> dict:
    """Scan ``docs/`` for ``<season>/GW<N>.html`` files and build the manifest
    the front-end fetches to populate the dropdowns."""
    seasons: dict[str, list[int]] = {}
    for child in sorted(docs_dir.iterdir()):
        if not child.is_dir() or not SEASON_RE.fullmatch(child.name):
            continue
        gws = sorted(
            int(m.group(1))
            for f in child.glob("GW*.html")
            if (m := GW_FILE_RE.fullmatch(f.name))
        )
        if gws:
            seasons[child.name] = gws

    latest = None
    if seasons:
        latest_season = max(seasons)
        latest = {"season": latest_season, "gw": max(seasons[latest_season])}
    return {"latest": latest, "seasons": seasons}


def _write_index(docs_dir: Path, manifest: dict) -> None:
    latest = manifest.get("latest")
    if not latest:
        return
    url = f"./{latest['season']}/GW{latest['gw']}.html"
    # The front address is the one people share, and WhatsApp doesn't follow the redirect,
    # so it carries the latest page's preview tags itself.
    page = docs_dir / latest["season"] / f"GW{latest['gw']}.html"
    head = page.read_text(encoding="utf-8").split("<style>")[0] if page.exists() else ""
    tags = "".join(f"\n          {t}" for t in re.findall(
        r'<meta (?:property="og:|name="(?:description|robots|twitter:))[^>]*>', head))
    (docs_dir / "index.html").write_text(dedent(f"""\
        <!doctype html>
        <html lang="en">
        <head>
          <meta charset="utf-8">
          <meta http-equiv="refresh" content="0; url={url}">
          <link rel="canonical" href="{url}">
          <title>The Dossier</title>{tags}
        </head>
        <body>Redirecting to <a href="{url}">the latest Dossier</a>&hellip;</body>
        </html>
    """), encoding="utf-8")


# ---------------------------------------------------------------------------
# Optional LLM-written narrative (Claude API)
# ---------------------------------------------------------------------------

_NARRATIVE_MODEL = "claude-opus-4-8"

_NARRATIVE_SYSTEM = (
    "You are the resident columnist for a Fantasy Premier League mini-league, "
    "writing the weekly editorial in an ongoing season-long column — sharp, "
    "witty, a little merciless, but always affectionate. You are not summarising "
    "a spreadsheet; you are telling the continuing story of a title race.\n\n"
    "Write exactly four flowing paragraphs, in this order:\n"
    "1. disgraces — ruthlessly but playfully mock the week's worst decisions: the "
    "wooden spoon, captaincy howlers, bench disasters, hits that backfired, "
    "players who never got off the bench. Name names.\n"
    "2. shockers — the week's standouts: the top score, a new league leader, the "
    "transfer of the week, chips that paid off, brave differentials.\n"
    "3. title_race — the state of the championship: who leads and by how much, who "
    "is charging or fading, the gaps that matter, and — especially in the run-in "
    "— what this week did to the race with N gameweeks left. This is where the "
    "season-long arc lives; build momentum, tension and stakes.\n"
    "4. nerd — dry, analytical observations: the league vs the wider FPL world, "
    "the template-XI benchmark, defensive-contribution points, and the xPts luck "
    "story.\n\n"
    "Before calling a manager's picks template or crowd-following, check "
    "`running_storylines.early_calls_in_squad`: a player they bought before the "
    "crowd did is to their credit, however popular he is now, and "
    "`trendsetters` names the league's best early movers.\n\n"
    "CONTINUITY IS THE WHOLE POINT. The JSON includes a `season` block (standings, "
    "the title-race margin, gameweeks remaining, form, and `running_storylines`) "
    "and, when available, `story_so_far` — last week's column. Use them:\n"
    "- Keep the thread going: refer back to what you said last week, pick up "
    "running jokes (e.g. a manager's serial captaincy howlers, a perennially "
    "lucky side, someone bottling a lead), and let them evolve rather than "
    "resetting each week.\n"
    "- Frame the week against the bigger picture: who leads and by how much, who's "
    "closing in or fading, and — especially in the run-in — what the result means "
    "for the title with N gameweeks left. Build momentum and stakes.\n"
    "- Vary your openings and don't simply relist the facts; weave them into a "
    "story with a point of view.\n\n"
    "Hard rules: use ONLY the facts in the JSON — never invent players, managers, "
    "clubs, numbers or events, and never imply a fact that isn't there; if "
    "something is absent, leave it out. Each paragraph should run 5-8 sentences — "
    "give it room to breathe, don't pad. Wrap key team/manager/player names and "
    "standout numbers in **double asterisks**. Plain prose only — no HTML, no "
    "markdown headings, no bullet lists. British spelling. Do not address the "
    "reader as 'you'."
)

_NARRATIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "disgraces": {"type": "string"},
        "shockers": {"type": "string"},
        "title_race": {"type": "string"},
        "nerd": {"type": "string"},
    },
    "required": ["disgraces", "shockers", "title_race", "nerd"],
    "additionalProperties": False,
}


def _narrative_html(text: str) -> str:
    """Escape model output, then promote **bold** markers to <strong> — so the
    rendered HTML can never contain arbitrary tags from the model or the data."""
    esc = str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)


def _parse_narrative_json(text: str) -> dict | None:
    """Pull the first JSON object out of model output (tolerates ``` fences or
    stray preamble) and return it, or None if there isn't a usable one."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except (TypeError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _shape_narrative(parsed: dict) -> list[dict] | None:
    out = [{"label": lbl, "color": col, "html": _narrative_html(parsed.get(key, ""))}
           for lbl, col, key in (
               ("The Disgraces", "var(--red)", "disgraces"),
               ("The Shockers", "var(--strong)", "shockers"),
               ("The Title Race", "#b8860b", "title_race"),
               ("The Nerd Corner", "var(--green)", "nerd"))
           if (parsed.get(key) or "").strip()]
    return out or None


def _narrative_plain_text(shaped: list[dict]) -> str:
    """Flatten a cached (shaped) narrative back to plain prose, for feeding last
    week's column to the model as continuity context."""
    parts = []
    for sec in shaped:
        body = re.sub(r"<[^>]+>", "", sec.get("html", "")).strip()
        if body:
            parts.append(f"{sec.get('label', '')}: {body}")
    return "\n".join(parts)


def _provider_api(facts: dict) -> dict | None:
    """Generate the narrative JSON via the Anthropic API (needs ANTHROPIC_API_KEY)."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        log.warning("anthropic package not installed — using phrase-bank narrative")
        return None
    try:
        client = anthropic.Anthropic(timeout=150)
        resp = client.messages.create(
            model=_NARRATIVE_MODEL,
            max_tokens=4500,
            thinking={"type": "adaptive"},
            system=_NARRATIVE_SYSTEM,
            output_config={"effort": "medium",
                           "format": {"type": "json_schema", "schema": _NARRATIVE_SCHEMA}},
            messages=[{"role": "user", "content":
                       "Gameweek facts (JSON):\n```json\n"
                       + json.dumps(facts, indent=2) + "\n```\n\nWrite the three paragraphs."}],
        )
    except Exception as e:   # auth, rate limit, network, bad request, …
        log.warning("API narrative failed (%s) — using phrase-bank narrative", e)
        return None
    return _parse_narrative_json(next((b.text for b in resp.content if b.type == "text"), ""))


def _provider_cli(facts: dict) -> dict | None:
    """Generate the narrative JSON via the local ``claude`` CLI, using whatever
    Claude Code login is configured — no API key required. Needs the binary on
    PATH and an active `claude` session."""
    claude = shutil.which("claude")
    if not claude:
        log.warning("claude CLI not found on PATH — using phrase-bank narrative")
        return None
    prompt = (
        _NARRATIVE_SYSTEM
        + "\n\nGameweek facts (JSON):\n```json\n" + json.dumps(facts, indent=2)
        + "\n```\n\nReturn ONLY a JSON object with string keys "
          '"disgraces", "shockers", "title_race" and "nerd" — no other text.')
    try:
        proc = subprocess.run(
            [claude, "-p", prompt, "--model", _NARRATIVE_MODEL,
             "--output-format", "json"],
            capture_output=True, text=True, timeout=180)
    except Exception as e:   # binary missing mid-run, timeout, etc.
        log.warning("claude CLI failed (%s) — using phrase-bank narrative", e)
        return None
    if proc.returncode != 0:
        log.warning("claude CLI exited %d — using phrase-bank narrative: %s",
                    proc.returncode, (proc.stderr or "").strip()[:200])
        return None
    # `--output-format json` wraps the reply: {"result": "<text>", ...}
    text = proc.stdout
    try:
        env = json.loads(proc.stdout)
        if isinstance(env, dict) and "result" in env:
            text = env["result"]
    except (TypeError, ValueError):
        pass
    return _parse_narrative_json(text)


_NARRATIVE_PROVIDERS = {"llm": _provider_api, "cli": _provider_cli}


def read_cached_narrative(db_path: Path, league_id: int,
                          event: int) -> list[dict] | None:
    """Previously written column for this gameweek, if any."""
    try:
        cache = sqlite3.connect(db_path)
    except sqlite3.Error:
        return None
    try:
        row = cache.execute(
            "SELECT content FROM narrative_cache WHERE league_id = ? AND event = ?",
            (league_id, event)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        cache.close()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return None


def write_narrative(facts: dict, league_id: int, event: int, db_path: Path,
                    mode: str, refresh: bool = False) -> list[dict] | None:
    """Narrative paragraphs written by Claude (via the ``mode`` provider) from the
    gameweek facts, or None to fall back to the deterministic phrase-bank version.
    Returns None when there's nothing worth writing about or the provider is
    unavailable/fails — so publishing never breaks. Cached per (league, GW) in
    the DB; pass refresh=True to regenerate."""
    # A cached column is worth serving even when this machine has no provider
    # configured. It was written by one; losing it on republish just because
    # ANTHROPIC_API_KEY is unset would silently downgrade the page to phrase
    # banks and nobody would notice until they read it.
    if not refresh:
        cached = read_cached_narrative(db_path, league_id, event)
        if cached:
            return cached

    provider = _NARRATIVE_PROVIDERS.get(mode)
    if provider is None or not facts or len(facts) <= 4:  # 4 = bare header fields
        return None

    cache = sqlite3.connect(db_path)
    try:
        cache.execute(
            "CREATE TABLE IF NOT EXISTS narrative_cache ("
            "league_id INTEGER NOT NULL, event INTEGER NOT NULL, model TEXT, "
            "content TEXT, created_at TEXT, PRIMARY KEY (league_id, event))")
        # Thread in last week's column for continuity (callbacks, running jokes,
        # momentum). Sequential generation means GW N-1 is already cached.
        ctx = dict(facts)
        prev = cache.execute(
            "SELECT content FROM narrative_cache WHERE league_id = ? AND event = ?",
            (league_id, event - 1)).fetchone()
        if prev:
            try:
                ctx["story_so_far"] = {"last_week": _narrative_plain_text(json.loads(prev[0]))}
            except (TypeError, ValueError):
                pass

        parsed = provider(ctx)
        if not parsed:
            return None
        out = _shape_narrative(parsed)
        if not out:
            return None

        cache.execute(
            "INSERT OR REPLACE INTO narrative_cache "
            "(league_id, event, model, content, created_at) VALUES (?,?,?,?,?)",
            (league_id, event, _NARRATIVE_MODEL, json.dumps(out),
             datetime.now(timezone.utc).isoformat()))
        cache.commit()
        log.info("%s narrative written for GW%d", mode.upper(), event)
        return out
    finally:
        cache.close()



# ---------------------------------------------------------------------------
# The Trendsetter: credit for buying players before the crowd did
# ---------------------------------------------------------------------------

TREND_EARLY_MAX = 15.0     # global ownership % (week before purchase) to count as early
TREND_TEMPLATE_MIN = 25.0  # ownership % the player must reach while still held
TREND_HERD_SHARE = 1 / 3   # above this share of the league owning him by then, it's a stampede


def _global_ownership(conn: sqlite3.Connection, event: int) -> dict[tuple[int, int], float]:
    """Global ownership % per (element, event), from FPL's ``selected`` counts.

    FPL doesn't publish the number of active teams per gameweek, so it is
    estimated as the sum of every player's ``selected`` divided by 15. Rows are
    per fixture, so a double gameweek is collapsed with MAX first."""
    rows = _rows(conn.execute("""
        SELECT element, event, MAX(selected) AS s FROM player_gameweeks
        WHERE event <= ? AND selected IS NOT NULL
        GROUP BY element, event""", (event,)))
    teams: dict[int, int] = defaultdict(int)
    for r in rows:
        teams[r["event"]] += r["s"] or 0
    return {(r["element"], r["event"]): 100.0 * (r["s"] or 0) * 15 / teams[r["event"]]
            for r in rows if teams[r["event"]]}


def _trendsetters(conn: sqlite3.Connection, event: int,
                  owned: dict[int, dict[int, set[int]]],
                  freehits: dict[int, set[int]]) -> dict[int, list[dict]]:
    """Every early call per manager: a player bought while under
    TREND_EARLY_MAX% owned who reached TREND_TEMPLATE_MIN% while still in the
    squad. Free Hit weeks are skipped, since that squad reverts afterwards.

    Each call records whether the manager was first in the league to own the
    player and how many others bought him the same week, so a league-wide
    stampede (16 managers buying the same player) can be told apart from a
    lone hunch. A buy doesn't count once more than TREND_HERD_SHARE of the
    league owns the player by that week: 4% globally means little when the
    whole mini-league piles in together."""
    own = _global_ownership(conn, event)
    acquired: dict[int, list[tuple[int, int, list[int]]]] = defaultdict(list)
    first_owned: dict[int, int] = {}
    first_by_mgr: dict[int, dict[int, int]] = defaultdict(dict)
    buys_by_week: dict[tuple[int, int], int] = defaultdict(int)
    for eid, by_ev in owned.items():
        fh = freehits.get(eid, set())
        evs = [e for e in sorted(by_ev) if e not in fh]
        prev: set[int] = set()
        for i, ev in enumerate(evs):
            squad = by_ev[ev]
            for el in squad - prev:
                held = []
                for later in evs[i:]:
                    if el not in by_ev[later]:
                        break
                    held.append(later)
                acquired[eid].append((el, ev, held))
                buys_by_week[(el, ev)] += 1
            prev = squad
        for ev, squad in by_ev.items():
            for el in squad:
                first_owned[el] = min(first_owned.get(el, ev), ev)
                first_by_mgr[el][eid] = min(first_by_mgr[el].get(eid, ev), ev)
    herd_cap = len(owned) * TREND_HERD_SHARE
    calls: dict[int, list[dict]] = {}
    for eid, buys in acquired.items():
        out = []
        for el, ev, held in buys:
            then = own.get((el, max(ev - 1, 1)))
            if then is None or then >= TREND_EARLY_MAX:
                continue
            peak = max((own.get((el, e), 0.0) for e in held), default=0.0)
            if peak < TREND_TEMPLATE_MIN:
                continue
            league_then = sum(1 for f in first_by_mgr[el].values() if f <= ev)
            if league_then > herd_cap:
                continue
            out.append({"element": el, "bought_gw": ev,
                        "ownership_then": round(then, 1),
                        "ownership_peak": round(peak, 1),
                        "still_owned": event in held,
                        "first_in_league": first_owned.get(el) == ev
                        and buys_by_week[(el, ev)] == 1,
                        "bought_same_week": buys_by_week[(el, ev)] - 1,
                        "league_owners_then": league_then})
        # Best call first: fewest league co-owners, then lowest global ownership.
        out.sort(key=lambda c: (c["league_owners_then"], c["ownership_then"]))
        calls[eid] = out
    return calls

# ---------------------------------------------------------------------------
# Data collection
# ---------------------------------------------------------------------------

FACEOFF_LAG = 3          # a "follow" = buying a player 1..3 GWs after the rival did
FACEOFF_COPY_RATE = 0.2  # a copier is assumed to take 1 in 5 of their buys from the rival
FACEOFF_PRIOR = 0.1      # before the evidence, 1 pair in 10 is assumed to be copying


def _poisson_pmf(k: int, lam: float) -> float:
    lam = max(lam, 1e-9)
    return math.exp(k * math.log(lam) - lam - math.lgamma(k + 1))


def _real_buys(conn: sqlite3.Connection, entries: list[int],
               event: int) -> dict[int, list[tuple[int, int, int]]]:
    """(gameweek, player in, player out) for each manager's transfers that lasted to the deadline.

    The transfer log also keeps every player tried and dropped while building a Wildcard
    or Free Hit team. Those never played for anyone, so they are left out, and a chain
    A>B, B>C becomes A>C. A player sold and bought back before the deadline isn't a buy."""
    ph = ",".join("?" * len(entries))
    squads: dict[tuple[int, int], set[int]] = defaultdict(set)
    for r in conn.execute(f"SELECT entry_id, event, element FROM manager_picks "
                          f"WHERE event <= ? AND entry_id IN ({ph})", (event, *entries)):
        squads[r["entry_id"], r["event"]].add(r["element"])
    freehit = {(r["entry_id"], r["event"]) for r in conn.execute(
        f"SELECT entry_id, event FROM manager_chips WHERE chip = 'freehit' AND entry_id IN ({ph})", entries)}
    log: dict[tuple[int, int], list] = defaultdict(list)
    for r in conn.execute(f"""
            SELECT entry_id, event, element_in, element_out FROM manager_transfers
            WHERE event <= ? AND entry_id IN ({ph}) ORDER BY event, time""", (event, *entries)):
        log[r["entry_id"], r["event"]].append((r["element_in"], r["element_out"]))
    buys: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    for (e, ev), moves in log.items():
        now = squads.get((e, ev))
        # a Free Hit squad reverts, so the team before it is the one that was changed
        before = squads.get((e, ev - 2 if (e, ev - 1) in freehit else ev - 1), set())
        came_for = dict(moves)
        seen: set[int] = set()
        week: list[list[int]] = []
        for el_in, _ in moves:
            if el_in in seen or el_in in before or (now is not None and el_in not in now):
                continue
            seen.add(el_in)
            out, steps = came_for[el_in], 0
            while before and out not in before and out in came_for and steps < 50:
                out, steps = came_for[out], steps + 1
            week.append([el_in, out])
        # The log keeps one copy of a repeated swap, which can break a chain: any player
        # who really left but wasn't matched takes the place of one who didn't.
        if now is not None and before:
            left = [el for el in before - now if el not in {o for _, o in week}]
            matched: set[int] = set()
            for w in week:
                if left and (w[1] in now or w[1] not in before or w[1] in matched):
                    w[1] = left.pop()
                matched.add(w[1])
        buys[e].extend((ev, el_in, out) for el_in, out in week)
    return buys


def _face_off(conn: sqlite3.Connection, event: int,
              names: dict[int, tuple[str, str]]) -> dict:
    """Data for the Face-Off section: every squad, every transfer, and a copy index
    for every ordered pair of managers.

    Copy index for "A copies B": count A's buys of a player B bought 1..FACEOFF_LAG
    GWs earlier (observed), against how many such buys chance would give (expected).
    Chance is the share of the REST of TML who bought that player in the same window,
    shrunk toward the whole game's buying, scaled by how often B transfers. So a move
    the whole league made together (the GW4 wildcard rush) is worth almost nothing,
    and a pick only B had made a week earlier is worth a lot. Free Hit buys are
    skipped and Wildcard buys count half. Observed vs expected goes through Poisson
    likelihoods for "independent" and "copying" (1 in 5 of A's buys taken from B)
    with a 1-in-10 prior, giving a score used only to pick the pairs to show. It is not
    published as a chance of copying: with buys shuffled at random inside each week, the
    top pair still scores 55 to 99 (GW16, 26/27), so the page gives the counts instead."""
    entries = list(names)
    if len(entries) < 2:
        return {}
    ph = ",".join("?" * len(entries))
    squads: dict[int, dict[int, list[int]]] = defaultdict(dict)
    caps: dict[int, dict[int, int]] = defaultdict(dict)
    used: set[int] = set()
    for r in _rows(conn.execute(f"""
            SELECT entry_id, event, element, position, is_captain FROM manager_picks
            WHERE event <= ? AND entry_id IN ({ph}) ORDER BY position""", (event, *entries))):
        squads[r["entry_id"]].setdefault(r["event"], []).append(r["element"])
        if r["is_captain"]:
            caps[r["entry_id"]][r["event"]] = r["element"]
        used.add(r["element"])
    buys = _real_buys(conn, entries, event)
    used.update(el for moves in buys.values() for _, el_in, el_out in moves for el in (el_in, el_out))

    # Global buying: transfers_in per player per GW, and the estimated number of teams.
    tin: dict[tuple[int, int], float] = defaultdict(float)
    sel: dict[int, float] = defaultdict(float)
    for r in _rows(conn.execute("""
            SELECT element, event, MAX(transfers_in) ti, MAX(selected) s FROM player_gameweeks
            WHERE event <= ? GROUP BY element, event""", (event,))):
        tin[(r["element"], r["event"])] = r["ti"] or 0
        sel[r["event"]] += r["s"] or 0
    teams = {ev: s / 15 for ev, s in sel.items() if s}

    chip_week = {(r["entry_id"], r["event"]): r["chip"] for r in _rows(conn.execute(
        f"SELECT entry_id, event, chip FROM manager_chips WHERE entry_id IN ({ph})", entries))}
    # A Free Hit squad reverts, so its buys aren't moves. Wildcard buys come as a batch
    # and lean on the same templates, so each counts half.
    weight = {}
    for e in entries:
        for ev, el_in, _ in buys[e]:
            c = chip_week.get((e, ev))
            weight[(e, ev, el_in)] = 0.0 if c == "freehit" else 0.5 if c == "wildcard" else 1.0
    first_buy: dict[int, dict[int, list[int]]] = {e: defaultdict(list) for e in entries}
    for e in entries:
        for ev, el_in, _ in buys[e]:
            if weight[(e, ev, el_in)] > 0:
                first_buy[e][el_in].append(ev)
    span = max(1, event - 1)
    tml_rate = statistics.mean(len(buys[e]) / span for e in entries) or 1.0

    def bought_in_window(e: int, el: int, ev: int) -> bool:
        return any(1 <= ev - x <= FACEOFF_LAG for x in first_buy[e].get(el, []))

    def p_global(el: int, ev: int) -> float:
        return sum(tin.get((el, ev - d), 0) / teams[ev - d]
                   for d in range(1, FACEOFF_LAG + 1) if teams.get(ev - d))

    pairs: dict[str, dict] = {}
    for a in entries:
        others = [e for e in entries if e != a]
        for b in others:
            rest = [e for e in others if e != b]
            rate_b = (len(buys[b]) / span) / tml_rate
            follows, expected, obs, n, same = [], 0.0, 0.0, 0.0, 0
            for ev, el, _ in buys[a]:
                w = weight[(a, ev, el)]
                if not w:
                    continue
                # Chance B bought it in the window anyway: the share of the rest of TML
                # who did, shrunk toward the whole game's rate, scaled by B's activity.
                k = sum(bought_in_window(e, el, ev) for e in rest)
                base = (k + 3 * p_global(el, ev)) / (len(rest) + 3)
                expected += w * min(0.95, base * rate_b)
                n += w
                if bought_in_window(b, el, ev):
                    obs += w
                    lag = min(ev - x for x in first_buy[b][el] if 1 <= ev - x <= FACEOFF_LAG)
                    follows.append({"gw": ev, "el": el, "lag": lag, "wc": w < 1})
                if ev in first_buy[b].get(el, []):
                    same += 1
            l0 = _poisson_pmf(obs, expected)
            l1 = _poisson_pmf(obs, expected + FACEOFF_COPY_RATE * n)
            post = FACEOFF_PRIOR * l1 / (FACEOFF_PRIOR * l1 + (1 - FACEOFF_PRIOR) * l0) if n else 0.0
            pairs[f"{a}-{b}"] = {"obs": round(obs, 1), "exp": round(expected, 1),
                                 "buys": sum(weight[(a, ev, el)] > 0 for ev, el, _ in buys[a]),
                                 "same": same, "score": post, "follows": follows}

    overlap: dict[str, list] = {}
    for i, a in enumerate(entries):
        for b in entries[i + 1:]:
            overlap[f"{a}-{b}"] = [
                [g, len(set(squads[a][g]) & set(squads[b][g]))]
                for g in sorted(set(squads[a]) & set(squads[b]))]

    top = []
    for i, a in enumerate(entries):
        for b in entries[i + 1:]:
            ab, ba = pairs[f"{a}-{b}"], pairs[f"{b}-{a}"]
            lead = (a, b, ab) if ab["score"] >= ba["score"] else (b, a, ba)
            top.append({"a": lead[0], "b": lead[1], "copier": names[lead[0]][1], "copied": names[lead[1]][1],
                        "score": lead[2]["score"], "n": len(lead[2]["follows"]), "buys": lead[2]["buys"],
                        "obs": lead[2]["obs"], "exp": lead[2]["exp"]})
    top.sort(key=lambda r: (-r["score"], -(r["obs"] - r["exp"])))
    for r in (*top, *pairs.values()):
        del r["score"]

    players = {r["id"]: [r["web_name"], r["element_type"], r["short_name"]]
               for r in _rows(conn.execute("""
                   SELECT p.id, p.web_name, p.element_type, t.short_name
                   FROM players p JOIN teams t ON t.id = p.team_id"""))
               if r["id"] in used}
    return {
        "managers": [{"id": e, "team": names[e][0], "name": names[e][1]} for e in entries],
        "squads": {e: squads[e] for e in entries},
        "caps": {e: caps[e] for e in entries},
        "buys": {e: buys[e] for e in entries},
        "pairs": pairs, "overlap": overlap, "players": players,
        "top": top[:5], "lag": FACEOFF_LAG, "event": event,
    }


FIELD_SHOWN = 6  # players listed on each side of You v The Field


def _livefpl_eo(conn: sqlite3.Connection, event: int) -> dict[int, float]:
    """Top 10k effective ownership for one gameweek, or {} if nobody saved it.

    LiveFPL only shows the current week, so it has to be saved while the week is on
    (my-team skill, rootfor.py): livefpl/<db name>_gw<N>.json next to the database."""
    db_file = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    if not db_file:
        return {}
    f = Path(db_file).parent / "livefpl" / f"{Path(db_file).stem}_gw{event}.json"
    if not f.exists():
        log.warning("No top 10k ownership saved for GW%d; You v The Field will show TML only", event)
        return {}
    try:
        return {int(k): float(v) for k, v in json.loads(f.read_text())["eo"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        log.warning("Unreadable LiveFPL file %s; leaving the top 10k out", f)
        return {}


def _you_v_field(conn: sqlite3.Connection, event: int,
                 names: dict[int, tuple[str, str]]) -> dict:
    """Which players won or lost each manager points against the average of the others.

    For each player: the points he gave you (captaincy included) minus what he gave the
    rest of TML on average. Add the same difference in hits and the rows sum exactly to
    your score minus theirs, so nothing is hidden in a remainder. A player you never
    owned shows up as a loss when the others had him."""
    entries = list(names)
    if len(entries) < 2:
        return {}
    ph = ",".join("?" * len(entries))
    got: dict[int, dict[int, dict[int, float]]] = defaultdict(lambda: defaultdict(dict))
    for r in _rows(conn.execute(f"""
            SELECT entry_id, event, element, effective_points AS pts FROM v_pick_points
            WHERE event <= ? AND entry_id IN ({ph})""", (event, *entries))):
        got[r["event"]][r["entry_id"]][r["element"]] = r["pts"]
    if not got.get(event):
        return {}
    hits = {(r["entry_id"], r["event"]): r["event_transfers_cost"] or 0 for r in _rows(conn.execute(
        f"""SELECT entry_id, event, event_transfers_cost FROM manager_gameweeks
            WHERE event <= ? AND entry_id IN ({ph})""", (event, *entries)))}
    players = {r["id"]: (r["web_name"], r["short_name"]) for r in _rows(conn.execute(
        "SELECT p.id, p.web_name, t.short_name FROM players p JOIN teams t ON t.id = p.team_id"))}

    def versus(entry: int, events: list[int]) -> dict:
        mine: dict[int, float] = defaultdict(float)
        avg: dict[int, float] = defaultdict(float)
        hit_gap = 0.0
        for ev in events:
            week = got[ev]
            rest = [e for e in week if e != entry]
            if entry not in week or not rest:
                continue
            for el, pts in week[entry].items():
                mine[el] += pts
            for e in rest:
                for el, pts in week[e].items():
                    avg[el] += pts / len(rest)
            hit_gap += (statistics.mean(hits.get((e, ev), 0) for e in rest)
                        - hits.get((entry, ev), 0))
        return _field_rows(mine, avg, hit_gap, players)

    pev = {r["element"]: r["pts"] for r in _rows(conn.execute(
        "SELECT element, event_points AS pts FROM v_player_event_points WHERE event = ?", (event,)))}
    top10k = _livefpl_eo(conn, event)
    managers = []
    for e in entries:
        if e not in got[event]:
            continue
        m = {"id": e, "team": names[e][0], "name": names[e][1],
             "week": versus(e, [event]), "season": versus(e, sorted(got))}
        if top10k:
            # LiveFPL has no hits for the top 10k, so this one is before hits on both sides.
            m["top10k"] = _field_rows(got[event][e], {el: eo * pev.get(el, 0) for el, eo in top10k.items()},
                                      0.0, players)
        managers.append(m)
    managers.sort(key=lambda m: -m["week"]["total"])

    def extreme(scope: str, side: str) -> dict | None:
        rows = [(m, m[scope][side][0]) for m in managers if m[scope][side]]
        if not rows:
            return None
        m, r = max(rows, key=lambda x: abs(x[1]["d"]))
        tied = sum(abs(x["d"]) == abs(r["d"]) for _, x in rows)
        who = m["name"] if tied == 1 else f"{tied} managers"
        return {"manager": who, "id": m["id"], "scope": scope, **r}

    return {"managers": managers, "event": event, "top10k": bool(top10k),
            "pills": [p for p in (
                {"label": f"GW{event} hero", "x": extreme("week", "up")},
                {"label": f"GW{event} nemesis", "x": extreme("week", "down")},
                {"label": "Season hero", "x": extreme("season", "up")},
                {"label": "Season nemesis", "x": extreme("season", "down")}) if p["x"]]}


# Title odds: how far a manager's score swings from the league average in a week, and how
# many gameweeks of results it takes to believe a lead half-way. Fitted on both 25/26 and
# 26/27: they gave the best forecasts of who finishes ahead of whom.
TITLE_ODDS_SD = 11.0
TITLE_ODDS_SHRINK = 20
TITLE_ODDS_FROM_GW = 6
# How much of a manager's captaincy edge (points a week closer to their best starter than
# the league manages) is expected to carry on. It improved the forecasts in both seasons.
# Tested and left out: squad projections (too small to matter), points above replacement
# (worse than total points) and chips left (helped in one season, hurt in the other).
TITLE_ODDS_CAPTAIN = 0.25
# Points a week for a past record ten times better than the league's (say a typical finish of
# 100k against 1m). The strongest of the factors tested, in both seasons. A record counts in
# full only over many seasons: it is shrunk as if everyone had three average ones on top.
TITLE_ODDS_RECORD = 3.0
TITLE_ODDS_RECORD_SHRINK = 3


def _past_records(conn: sqlite3.Connection, entries: list[int]) -> dict[int, float]:
    """How each manager's past seasons compare with the league's, in powers of ten of overall
    rank (+1 = ten times better), shrunk towards 0 when there are few of them. Only seasons
    before this one count; managers with no history are left out."""
    start = conn.execute("SELECT MIN(deadline_time) AS d FROM gameweeks").fetchone()["d"]
    if not start or not entries:
        return {}
    ranks: dict[int, list[float]] = defaultdict(list)
    for r in _rows(conn.execute(f"""
            SELECT entry_id, season_name, rank FROM manager_past_seasons
            WHERE rank > 0 AND entry_id IN ({",".join("?" * len(entries))})""", entries)):
        if r["season_name"][:4] < start[:4]:
            ranks[r["entry_id"]].append(-math.log10(r["rank"]))
    if not ranks:
        return {}
    typical = {e: statistics.mean(v) for e, v in ranks.items()}
    avg = statistics.mean(typical.values())
    return {e: (typical[e] - avg) * len(v) / (len(v) + TITLE_ODDS_RECORD_SHRINK)
            for e, v in ranks.items()}


def _title_odds(totals: dict[int, int], played: int, remaining: int,
                captain_loss: dict[int, float] | None = None,
                record: dict[int, float] | None = None,
                leader: int | None = None, places: bool = False) -> dict[int, dict]:
    """Each manager's chance of winning the league, of a top-three finish, and of finishing
    above today's leader ("pass"; None for the leader).

    A final total is today's total, plus the manager's usual margin over the league
    (shrunk, because much of a margin is luck), plus part of their captaincy edge
    (captain_loss = points a week lost to their best starter) and past seasons (record, see
    _past_records), plus weekly noise. Those are independent
    normals, so the chances come from an integral rather than a simulation: the same
    table always gives the same odds, and level managers get equal ones.

    With ``places``, each manager also gets the chance of every finishing place, and "z", a
    likely final total in units that give the chance of any one of them beating another."""
    if len(totals) < 2 or played < 1:
        return {}
    ids = list(totals)
    if remaining <= 0:
        order = sorted(totals.values(), reverse=True)
        level = sum(t == order[0] for t in order)
        third = order[min(2, len(order) - 1)]
        return {e: {"win": (1 / level if totals[e] == order[0] else 0.0),
                    "top3": float(totals[e] >= third), "pass": None} for e in ids}
    avg = statistics.mean(totals.values())
    grow = remaining / (played + TITLE_ODDS_SHRINK)
    loss = {e: (captain_loss or {}).get(e) for e in ids}
    known = [v for v in loss.values() if v is not None]
    avg_loss = statistics.mean(known) if known else 0.0
    mu = {e: (totals[e] - avg) * (1 + grow)
          + (0.0 if loss[e] is None else TITLE_ODDS_CAPTAIN * (avg_loss - loss[e]) * remaining)
          + TITLE_ODDS_RECORD * (record or {}).get(e, 0.0) * remaining
          for e in ids}
    sd = TITLE_ODDS_SD * math.sqrt(remaining + remaining ** 2 / (played + TITLE_ODDS_SHRINK))
    first = leader if leader in mu else max(ids, key=lambda e: totals[e])
    out = {e: {"win": 0.0, "top3": 0.0,
               # two independent normals, so the gap between them has sd * sqrt(2)
               "pass": None if e == first else 0.5 * math.erfc((mu[first] - mu[e]) / sd / 2)}
           for e in ids}
    if places:
        for e in ids:
            out[e]["places"], out[e]["z"] = [0.0] * len(ids), mu[e] / sd / 2
    lo, hi, steps = min(mu.values()) - 5 * sd, max(mu.values()) + 5 * sd, 400
    dx = (hi - lo) / steps
    for k in range(steps + 1):
        x = lo + k * dx
        above = {e: 0.5 * math.erfc((x - mu[e]) / sd / math.sqrt(2)) for e in ids}
        for e in ids:
            dens = math.exp(-0.5 * ((x - mu[e]) / sd) ** 2) / (sd * math.sqrt(2 * math.pi)) * dx
            if dens < 1e-12:
                continue
            n0, n1, n2 = 1.0, 0.0, 0.0      # chance that 0, 1 or 2 others finish above x
            for f in ids:
                if f != e:
                    a = above[f]
                    n0, n1, n2 = n0 * (1 - a), n1 * (1 - a) + n0 * a, n2 * (1 - a) + n1 * a
            out[e]["win"] += dens * n0
            out[e]["top3"] += dens * (n0 + n1 + n2)
            if places and k % 2 == 0:       # half the steps are plenty here
                spread = [1.0]              # chance that 0, 1, 2 ... others finish above x
                for f in ids:
                    if f != e:
                        a = above[f]
                        spread = [x0 * (1 - a) + x1 * a
                                  for x0, x1 in zip(spread + [0.0], [0.0] + spread)]
                for i, v in enumerate(spread):
                    out[e]["places"][i] += 2 * dens * v
    return out


# Where the pages live. Link previews need absolute addresses.
SITE_URL = os.environ.get("DOSSIER_URL", "https://orbisfelis.github.io/fpl-dossier/")
# Each chip can be played once by this gameweek and once more after it.
CHIP_HALF = 19
CHIP_ORDER = ["wildcard", "freehit", "3xc", "bboost"]


def _race(series: dict[int, list], leaderboard: list[dict], event: int) -> dict:
    """Points behind the leader after every gameweek, in table order."""
    totals = {eid: {r["event"]: r["total_points"] or 0 for r in rows}
              for eid, rows in series.items()}
    weeks = list(range(1, event + 1))
    best = {w: max((t[w] for t in totals.values() if w in t), default=0) for w in weeks}
    return {"weeks": weeks, "managers": [
        {"id": r["entry_id"], "name": r["entry_name"], "manager": r["player_name"],
         "gaps": [totals[r["entry_id"]][w] - best[w] if w in totals[r["entry_id"]] else None
                  for w in weeks]}
        for r in leaderboard if r["entry_id"] in totals]}


def _multiverse(leaderboard: list[dict], tables: dict[str, list[dict]]) -> dict:
    """League position under each alternative table, next to the real one. ``tables`` are
    the finished, sorted tables, so a position here always matches the table it came from."""
    pos = {key: {r["entry_id"]: i for i, r in enumerate(rows, 1)}
           for key, rows in tables.items()}
    rows = []
    for r in leaderboard:
        cells = []
        for key in tables:
            there = pos[key].get(r["entry_id"])
            move = r["pos"] - there if there else 0
            cells.append({"pos": there, "move": move,
                          "shade": round(0.10 + 0.45 * min(abs(move), 15) / 15, 2) if move else 0})
        rows.append({"entry_name": r["entry_name"], "player_name": r["player_name"],
                     "pos": r["pos"], "cells": cells})
    return {"rows": rows}


def _chips_left(conn, leaderboard: list[dict], event: int, last: int) -> dict | None:
    """Chips from the current half of the season that each manager has yet to play."""
    first, end = (1, CHIP_HALF) if event < CHIP_HALF else (CHIP_HALF + 1, last)
    if event >= end:
        return None
    used: dict[int, dict[str, int]] = defaultdict(dict)
    for r in _rows(conn.execute(
            "SELECT entry_id, chip, event FROM manager_chips WHERE event BETWEEN ? AND ?",
            (first, event))):
        used[r["entry_id"]][r["chip"]] = r["event"]
    weeks = end - event
    due = conn.execute("SELECT deadline_time AS d FROM gameweeks WHERE id = ?", (end,)).fetchone()
    due = (datetime.fromisoformat(due["d"].replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/London"))
           if due and due["d"] else None)
    rows = [{"entry_name": r["entry_name"], "player_name": r["player_name"],
             "used": [used[r["entry_id"]].get(c) for c in CHIP_ORDER],
             "left": sum(c not in used[r["entry_id"]] for c in CHIP_ORDER)}
            for r in leaderboard]
    rows.sort(key=lambda r: -r["left"])     # stable, so level managers stay in table order
    return {"rows": rows, "total": sum(r["left"] for r in rows), "weeks": weeks,
            "due": f"{due:%A} {due.day} {due:%B}, {due:%H:%M}" if due else None,
            "from": max(event + 1, first), "to": end, "clear": sum(not r["left"] for r in rows),
            "by_chip": [sum(r["used"][i] is None for r in rows) for i in range(4)],
            # One chip a week: this many or more left means one every week from now on.
            "flat_out": [r["entry_name"] for r in rows if r["left"] >= weeks],
            "lead": weeks <= 5}


# The Chop: a side cup. The lowest gameweek score after hits goes out every week.
CHOP_SEASON, CHOP_FROM = "26-27", 17


def _chop(series: dict[int, list], leaderboard: list[dict], event: int, last: int,
          start: int = CHOP_FROM) -> dict | None:
    """Who is still standing. Worked out from the scores every time, so there is no state to
    lose. Level on points, whoever is lower in the main table that week goes."""
    if event < start:
        return None
    rows = {(eid, r["event"]): r for eid, rs in series.items() for r in rs}
    names = {r["entry_id"]: r for r in leaderboard}
    alive, fallen, week = set(names), [], []
    for ev in range(start, min(event, last) + 1):
        if len(alive) < 2:
            break
        order = sorted((e for e in alive if (e, ev) in rows), key=lambda e: (
            _net(rows[e, ev]), rows[e, ev]["total_points"] or 0, -(rows[e, ev]["overall_rank"] or 0)))
        if len(order) < 2:
            break
        out, scores = order[0], [_net(rows[e, ev]) for e in order]
        week = [{"entry_name": names[e]["entry_name"], "player_name": names[e]["player_name"],
                 "score": sc, "out": e == out, "spare": sc - scores[0]}
                for e, sc in zip(order, scores)]
        fallen.append({"event": ev, "entry_name": names[out]["entry_name"],
                       "player_name": names[out]["player_name"], "score": scores[0],
                       "short": scores[1] - scores[0]})
        alive.discard(out)
    return {"week": week, "fallen": fallen[::-1], "standing": len(alive), "from": start,
            "to": start + len(names) - 2, "chops_left": len(alive) - 1,
            "winner": names[next(iter(alive))]["entry_name"] if len(alive) == 1 else None}


def _net(r: dict) -> int:
    return (r["points"] or 0) - (r["event_transfers_cost"] or 0)


def _rank_of(values: dict[int, float], high: bool = True) -> dict[int, int]:
    """1 = best, and equal values share a place."""
    return {e: 1 + sum((w > v) if high else (w < v) for w in values.values())
            for e, v in values.items()}


def _live_points(conn, league_id: int, event: int) -> dict[int, list[dict]]:
    """Every counting pick with its kick-off time, by gameweek. The saved line-ups already
    have automatic substitutes and final bonus in them, so this is points by when the match
    kicked off, not a replay of what the app showed at the time."""
    out: dict[int, list[dict]] = defaultdict(list)
    for r in _rows(conn.execute(f"""
        SELECT mp.entry_id, mp.event, p.web_name, pg.kickoff_time AS ko,
               pg.total_points * mp.multiplier AS pts
        FROM manager_picks mp
        JOIN player_gameweeks pg ON pg.element = mp.element AND pg.event = mp.event
        JOIN players p ON p.id = mp.element
        WHERE mp.multiplier > 0 AND mp.event <= ? AND mp.entry_id IN
              (SELECT entry_id FROM managers WHERE league_id = ?{active_clause(conn)})
    """, (event, league_id))):
        out[r["event"]].append(r)
    return out


def _weekend(conn, league_id: int, series: dict[int, list], leaderboard: list[dict],
             event: int) -> dict | None:
    """The table after each kick-off slot this week, and time spent top all season."""
    live = _live_points(conn, league_id, event)
    slots_of: dict[int, list[str]] = defaultdict(list)
    for r in _rows(conn.execute("""SELECT DISTINCT event, kickoff_time AS ko FROM player_gameweeks
                                   WHERE event <= ? AND kickoff_time IS NOT NULL
                                   ORDER BY event, ko""", (event,))):
        slots_of[r["event"]].append(r["ko"])
    ids = [r["entry_id"] for r in leaderboard]
    names = {r["entry_id"]: r["entry_name"] for r in leaderboard}
    by_ev = {(e, r["event"]): r for e in ids for r in series.get(e, [])}
    top_slots: dict[int, int] = defaultdict(int)
    total_slots, steps, gains = 0, [], []
    for ev in range(1, event + 1):
        run = {e: (by_ev[e, ev]["total_points"] or 0) - _net(by_ev[e, ev])
               - (by_ev[e, ev]["event_transfers_cost"] or 0) for e in ids if (e, ev) in by_ev}
        got: dict[str, dict] = defaultdict(lambda: defaultdict(int))
        for r in live.get(ev, []):
            got[r["ko"]][r["entry_id"], r["web_name"]] += r["pts"] or 0
        if ev == event:
            steps, gains = [dict(run)], [{}]
        for ko in slots_of[ev]:
            for (e, _), pts in got[ko].items():
                if e in run:
                    run[e] += pts
            best = max(run.values(), default=0)
            total_slots += 1
            for e, v in run.items():
                top_slots[e] += v == best
            if ev == event:
                steps.append(dict(run)); gains.append(got[ko])
    laps = sorted(({"entry_name": names[e], "slots": n} for e, n in top_slots.items() if n),
                  key=lambda r: -r["slots"])
    if len(steps) < 3:
        return {"slots": None, "laps": laps, "total_slots": total_slots}

    london = ZoneInfo("Europe/London")
    when = [datetime.fromisoformat(k.replace("Z", "+00:00")).astimezone(london)
            for k in slots_of[event]]
    labels = ["Start"] + [f"{w:%a}\n{w:%H:%M}" for w in when]
    places = [_rank_of(st) for st in steps]
    first = [max(st, key=lambda e: (st[e], -ids.index(e))) for st in steps]
    for i in range(1, len(steps)):      # level at the top: whoever led keeps it
        if steps[i][first[i - 1]] == steps[i][first[i]]:
            first[i] = first[i - 1]
    story = []
    for i in range(1, len(steps)):
        new, old = first[i], first[i - 1]
        if new != old:
            swing = defaultdict(int)
            for (e, player), pts in gains[i].items():
                swing[player] += pts if e == new else (-pts if e == old else 0)
            player, by = max(swing.items(), key=lambda kv: kv[1], default=("", 0))
            text = f"{names[new]} go top, past {names[old]}." + (
                f" {player} made {by} points of the difference." if by > 0 else "")
        else:
            e = max(ids, key=lambda e: (places[i - 1].get(e, 0) - places[i].get(e, 0), steps[i].get(e, 0)))
            up = places[i - 1].get(e, 0) - places[i].get(e, 0)
            if up < 2:
                continue
            text = f"{names[e]} climb from {_ordinal(places[i - 1][e])} to {_ordinal(places[i][e])}."
        story.append({"when": f"{when[i - 1]:%a %H:%M}", "text": text, "lead": new != old})
    return {"slots": labels, "laps": laps, "total_slots": total_slots, "story": story,
            "changes": sum(a != b for a, b in zip(first, first[1:])),
            "managers": [{"id": e, "name": names[e], "manager": r["player_name"],
                          "gaps": [st[e] - max(st.values()) for st in steps],
                          "places": [pl[e] for pl in places]}
                         for r in leaderboard if (e := r["entry_id"]) in steps[0]]}


def _form_book(series: dict[int, list], leaderboard: list[dict], event: int) -> dict:
    """One square per gameweek: score after hits against that week's league average."""
    ids = [r["entry_id"] for r in leaderboard]
    by_ev = {(e, r["event"]): _net(r) for e in ids for r in series.get(e, [])}
    weeks = list(range(1, event + 1))
    col = {w: [by_ev[e, w] for e in ids if (e, w) in by_ev] for w in weeks}
    rows = []
    for r in leaderboard:
        cells = []
        for w in weeks:
            v = by_ev.get((r["entry_id"], w))
            if v is None:
                cells.append(None)
                continue
            diff = v - statistics.mean(col[w])
            cells.append({"w": w, "pts": v, "diff": round(diff),
                          "shade": round(0.08 + 0.72 * min(abs(diff), 30) / 30, 2), "up": diff >= 0,
                          "mark": "best" if v == max(col[w]) else ("worst" if v == min(col[w]) else "")})
        rows.append({"entry_name": r["entry_name"], "cells": cells,
                     "best": sum(1 for c in cells if c and c["mark"] == "best"),
                     "worst": sum(1 for c in cells if c and c["mark"] == "worst")})
    return {"weeks": weeks, "rows": rows}


def _stand(columns: list[tuple], leaderboard: list[dict]) -> list[dict]:
    """Every manager's value and place for each statistic. ``columns`` holds
    (label, how a boast puts it, {entry_id: value}, True if high is good / False if low is good / None if neither)."""
    out = []
    for label, boast, values, high in columns:
        values = {r["entry_id"]: values[r["entry_id"]] for r in leaderboard
                  if values.get(r["entry_id"]) is not None}
        if len(values) < 3 or len(set(values.values())) < 2:
            continue
        out.append({"label": label, "boast": boast, "high": high, "values": values,
                    "mid": statistics.median(values.values()),
                    "rank": _rank_of(values, high is not False)})
    return out


def _run(flags: list[bool]) -> int:
    """How many in a row, counting back from the latest."""
    n = 0
    for f in reversed(flags):
        if not f:
            break
        n += 1
    return n


# A haul is 10 or more points by one player in a gameweek.
HAUL = 10


def _who_had(conn, league_id: int, event: int, leaderboard: list[dict]) -> dict:
    """Who cashed in on each haul. "Played" means the points counted, so a substitute who
    came on or a Bench Boost bench is in; "sold" is a transfer out in the last four
    gameweeks, Wildcards and Free Hits aside."""
    names = {r["entry_id"]: r for r in leaderboard}
    hauls = _rows(conn.execute("""
        SELECT v.event, v.element, v.event_points AS pts, p.web_name, t.short_name AS team
        FROM v_player_event_points v JOIN players p ON p.id = v.element
        JOIN teams t ON t.id = p.team_id
        WHERE v.event <= ? AND v.event_points >= ? ORDER BY v.event_points DESC, p.web_name""",
        (event, HAUL)))
    picks: dict[tuple, dict[int, int]] = defaultdict(dict)
    for r in _rows(conn.execute("""
            SELECT mp.entry_id, mp.event, mp.element, mp.multiplier FROM manager_picks mp
            JOIN managers m ON m.entry_id = mp.entry_id
            WHERE m.league_id = ? AND mp.event <= ?""", (league_id, event))):
        if r["entry_id"] in names:
            picks[r["event"], r["element"]][r["entry_id"]] = r["multiplier"]
    sold: dict[tuple, set[int]] = defaultdict(set)
    for r in _rows(conn.execute("SELECT entry_id, event, element_out FROM v_real_transfers")):
        for ev in range(r["event"], r["event"] + 4):
            sold[ev, r["element_out"]].add(r["entry_id"])
    season = {e: {"entry_name": r["entry_name"], "captain": 0, "played": 0, "bench": 0, "sold": 0}
              for e, r in names.items()}
    week, owned = [], 0
    for h in hauls:
        had = picks.get((h["event"], h["element"]), {})
        cap = [e for e, m in had.items() if m > 1]
        played = [e for e, m in had.items() if m == 1]
        bench = [e for e, m in had.items() if m == 0]
        owned += bool(had)
        for key, who in (("captain", cap), ("played", played), ("bench", bench)):
            for e in who:
                season[e][key] += 1
        for e in sold[h["event"], h["element"]]:
            if e in season and e not in had:
                season[e]["sold"] += 1
        if h["event"] == event and len(week) < 10:
            person = lambda es: _and([names[e]["player_name"] for e in es])
            note = ("nobody had him" if not had else
                    f"on the bench for {person(bench)}" if len(had) == len(bench) <= 3 else
                    f"only {person(cap + played)}" if len(cap + played) <= 3 else "")
            week.append({**h, "captain": len(cap), "played": len(played), "bench": len(bench),
                         "without": len(names) - len(had), "note": note})
    rows = sorted(season.values(), key=lambda r: -(r["captain"] + r["played"]))
    return {"week": week, "season": rows, "total": owned, "of": len(names),
            "scale": max((r["captain"] + r["played"] + r["bench"] + r["sold"] for r in rows), default=0) or 1}


def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1] if words else ""


def _still_going(conn, series: dict[int, list], leaderboard: list[dict], event: int, blanks) -> dict | None:
    """Runs that are alive, longest for its kind first, with one line a manager and at most two
    of each kind."""
    if event < 4:
        return None
    names = {r["entry_id"]: r["entry_name"] for r in leaderboard}
    rows = {(e, r["event"]): r for e in names for r in series.get(e, [])}
    weeks = range(1, event + 1)
    avg = {w: statistics.mean(v) for w in weeks if (v := [_net(rows[e, w]) for e in names if (e, w) in rows])}
    place = {w: _rank_of({e: rows[e, w]["total_points"] or 0 for e in names if (e, w) in rows}) for w in weeks}
    armband: dict[int, dict[int, str]] = defaultdict(dict)
    for r in _rows(conn.execute("""SELECT mp.entry_id, mp.event, p.web_name FROM manager_picks mp
            JOIN players p ON p.id = mp.element WHERE mp.is_captain = 1 AND mp.event <= ?""", (event,))):
        armband[r["entry_id"]][r["event"]] = r["web_name"]
    rebuilt = {(r["entry_id"], r["event"]) for r in _rows(conn.execute(
        "SELECT entry_id, event FROM manager_chips WHERE chip IN ('wildcard', 'freehit')"))}

    def flags(e: int) -> list[tuple[str, int, list]]:
        mine = [rows[e, w] for w in weeks if (e, w) in rows]
        ranks = [x["overall_rank"] for x in mine]
        return [
            ("captained {}", 4, [armband[e].get(x["event"]) for x in mine]),
            ("beat the league average", 3, [_net(x) > avg[x["event"]] for x in mine]),
            ("green arrows", 3, [False] + [bool(a and b and b < a) for a, b in zip(ranks, ranks[1:])]),
            ("in the top three", 3, [place[x["event"]][e] <= 3 for x in mine]),
            ("10 or more left on the bench", 3, [(x["points_on_bench"] or 0) >= 10 for x in mine]),
            ("captain blanked", 3, list(blanks.get(e, []))),
            ("red arrows", 3, [False] + [bool(a and b and b > a) for a, b in zip(ranks, ranks[1:])]),
            ("made a transfer", 5, [bool(x["event_transfers"]) or (e, x["event"]) in rebuilt for x in mine]),
        ]

    def run(seq: list) -> int:
        return _run([bool(x) and x == seq[-1] for x in seq])

    alive, over = [], []
    for e in names:
        for kind, (text, least, seq) in enumerate(flags(e)):
            if len(seq) < 2:
                continue
            n, was = run(seq), run(seq[:-1])
            row = {"entry_name": names[e], "kind": kind, "bad": kind in (4, 5, 6)}
            if n >= least:
                alive.append({**row, "text": text.format(seq[-1]), "weeks": n, "x": n / least})
            elif was >= least and n <= was:
                over.append({**row, "text": text.format(seq[-2]), "weeks": was, "x": was / least})
    alive.sort(key=lambda r: -r["x"])       # stable, so level runs stay in table order
    over.sort(key=lambda r: -r["x"])
    out, used, kinds = [], set(), defaultdict(int)
    for most in (1, 2):                     # the longest of every kind, then the runners-up
        for r in alive:
            if r["entry_name"] not in used and kinds[r["kind"]] < most and len(out) < 10:
                out.append(r)
                used.add(r["entry_name"])
                kinds[r["kind"]] += 1
    out.sort(key=lambda r: -r["weeks"])
    return {"rows": out, "over": over[:3]} if out else None


def _drop_zone(odds: dict[int, float], leaderboard: list[dict]) -> dict | None:
    """Chance of finishing in the bottom three, for everyone at 1% or more."""
    rows = [{"entry_name": r["entry_name"], "total": r["total_points"], "pct": 100 * odds[r["entry_id"]]}
            for r in reversed(leaderboard) if odds.get(r["entry_id"], 0) >= 0.01]
    rows.sort(key=lambda r: -r["pct"])
    return {"rows": rows, "live": sum(5 <= r["pct"] <= 95 for r in rows)} if rows else None


FINISH_CHANCE, ALIVE = 0.8, 0.05


def _likely_places(chances: list[float]) -> tuple[int, int]:
    """The narrowest run of places holding at least 80% of the chance."""
    n = len(chances)
    for width in range(1, n + 1):
        lo = max(range(n - width + 1), key=lambda i: sum(chances[i:i + width]))
        if sum(chances[lo:lo + width]) >= FINISH_CHANCE * sum(chances):
            break
    return lo + 1, lo + width


def _finish(odds: dict[int, dict], drop: dict[int, float], leaderboard: list[dict]) -> dict | None:
    """Everyone's likely final places, and who still has a real chance in each race."""
    rows, n = [], len(leaderboard)
    for r in leaderboard:
        o = odds.get(r["entry_id"])
        if not o or "places" not in o:
            continue
        lo, hi = _likely_places(o["places"])
        rows.append({"entry_name": r["entry_name"], "player_name": r["player_name"], "now": r["pos"],
                     "lo": lo, "hi": hi, "left": round(100 * (lo - 1) / n, 2),
                     "width": round(100 * (hi - lo + 1) / n, 2), "dot": round(100 * (r["pos"] - .5) / n, 2),
                     "title": o["win"] >= ALIVE, "top3": o["top3"] >= ALIVE,
                     "drop": drop.get(r["entry_id"], 0) >= ALIVE})
    if not rows:
        return None
    return {"rows": rows, "n": n, "title": sum(r["title"] for r in rows),
            "top3": sum(r["top3"] for r in rows), "drop": sum(r["drop"] for r in rows),
            "none": [r["entry_name"] for r in rows if not (r["title"] or r["top3"] or r["drop"])]}


def _split(conn, league_id: int, event: int, leaderboard: list[dict]) -> dict | None:
    """Which players and matches made the gaps between our scores this week.

    A player's share is how far his points for each of us move with our scores (covariance
    over variance), so the shares, with hits, add up to 1. Someone everybody had gets nearly
    nothing however many he scores."""
    ids = [r["entry_id"] for r in leaderboard]
    score = {r["entry_id"]: r["points"] or 0 for r in leaderboard}
    n = len(ids)
    if n < 6:
        return None
    avg = statistics.mean(score.values())
    var = sum((v - avg) ** 2 for v in score.values())
    if not var:
        return None
    by_player: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    by_match: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    armband: dict[int, set[int]] = defaultdict(set)
    played: dict[int, set[int]] = defaultdict(set)
    raw: dict[int, int] = {}
    for r in conn.execute("""
            SELECT mp.entry_id, mp.element, mp.multiplier, pg.fixture, pg.total_points AS pts
            FROM manager_picks mp
            LEFT JOIN player_gameweeks pg ON pg.element = mp.element AND pg.event = mp.event
            WHERE mp.event = ? AND mp.multiplier > 0""", (event,)):
        if r["entry_id"] not in score:
            continue
        pts = (r["pts"] or 0) * r["multiplier"]
        by_player[r["element"]][r["entry_id"]] += pts
        by_match[r["fixture"]][r["entry_id"]] += pts
        played[r["element"]].add(r["entry_id"])
        if r["multiplier"] > 1:
            armband[r["element"]].add(r["entry_id"])
    for r in conn.execute("SELECT element, event_points FROM v_player_event_points WHERE event = ?", (event,)):
        raw[r["element"]] = r["event_points"] or 0

    def share(got: dict[int, int]) -> float:
        return sum(p * (score[e] - avg) for e, p in got.items()) / var

    names = {r["id"]: r["web_name"] for r in conn.execute("SELECT id, web_name FROM players")}
    ranked = sorted(((share(got), el) for el, got in by_player.items()), reverse=True)
    mean = lambda group: round(statistics.mean(score[e] for e in group))
    rows = []
    for sh, el in ranked[:5]:
        if sh < 0.05:
            break
        own, cap = played[el], armband[el]
        # when nearly all of us had him, the armband is what made the difference
        use, verb = (cap, "captained") if n - len(own) < 4 and 0 < len(cap) < n else (own, "played")
        rest = [e for e in ids if e not in use]
        rows.append({"name": names.get(el, "?"), "pts": raw.get(el, 0), "share": round(100 * sh),
                     "width": round(100 * sh / ranked[0][0], 1), "verb": verb, "n": len(use),
                     "with": mean(use), "others": len(rest), "without": mean(rest) if rest else None})
    matches = {r["id"]: f"{r['h']} v {r['a']}" for r in conn.execute("""
        SELECT f.id, h.short_name AS h, a.short_name AS a FROM fixtures f
        JOIN teams h ON h.id = f.team_h JOIN teams a ON a.id = f.team_a WHERE f.event = ?""", (event,))}
    games = sorted(((share(got), fx) for fx, got in by_match.items() if fx in matches), reverse=True)[:3]
    shared = max(((raw.get(el, 0), sh, el) for sh, el in ranked
                  if raw.get(el, 0) >= 10 and len(played[el]) >= 0.8 * n and sh < 0.15), default=None)
    return {"rows": rows, "games": [{"name": matches[fx], "share": round(100 * sh)} for sh, fx in games if sh >= .05],
            "shared": {"name": names[shared[2]], "pts": shared[0], "n": len(played[shared[2]]),
                       "share": round(100 * shared[1])} if shared else None} if rows else None


def _safe_line(conn, prev_db: Path | None, league_id: int, series: dict[int, list], event: int,
               alive: int) -> dict | None:
    """How far below the world average a score could fall and still survive The Chop.

    Every past gameweek here counts once. With only some of us left, the others still in are
    treated as a random draw from the whole league, which has an exact answer (no simulation)."""
    if alive < 2:
        return None

    def world(c) -> dict[int, int]:
        return {r[0]: r[1] for r in c.execute("SELECT id, average_entry_score FROM gameweeks") if r[1]}

    now = world(conn)
    weeks: dict[tuple[str, int], list[int]] = defaultdict(list)
    for rs in series.values():
        for r in rs:
            if r["event"] in now:
                weeks["now", r["event"]].append(_net(r) - now[r["event"]])
    seasons = 1
    if prev_db and Path(prev_db).exists():
        try:
            old = sqlite3.connect(prev_db)
            old.row_factory = sqlite3.Row
            then, old_league = world(old), resolve_prev_league(old, league_id)
            for r in old.execute("""
                    SELECT mg.event, mg.points, mg.event_transfers_cost FROM manager_gameweeks mg
                    JOIN managers m ON m.entry_id = mg.entry_id WHERE m.league_id = ?""", (old_league,)):
                if r["event"] in then:
                    weeks["then", r["event"]].append(_net(r) - then[r["event"]])
            seasons = 2 if any(k[0] == "then" for k in weeks) else 1
            old.close()
        except sqlite3.Error:
            pass
    if len(weeks) < 10:
        return None

    def safe(level: int) -> float:
        out = []
        for scores in weeks.values():
            draw = min(alive - 1, len(scores))
            out.append(1 - math.comb(sum(v >= level for v in scores), draw) / math.comb(len(scores), draw))
        return statistics.mean(out)

    line = next((v for v in range(-60, 61) if safe(v) >= 0.9), None)
    if line is None:
        return None
    lowest = [min(v) for v in weeks.values()]
    bins: dict[int, int] = defaultdict(int)
    for v in lowest:
        bins[5 * math.floor(v / 5)] += 1
    this = min(weeks["now", event]) if ("now", event) in weeks else None
    say = lambda v: "the world average" if v == 0 else f"{abs(v)} {'above' if v > 0 else 'below'} it"
    first = 5 * math.ceil(line / 5) + 5
    return {"weeks": len(weeks), "seasons": seasons, "line": line, "alive": alive, "next": event + 1,
            "line_text": "level with the world average" if line == 0 else
                         f"{abs(line)} {'above' if line > 0 else 'below'} the world average",
            "ladder": [{"text": say(v), "pct": round(100 * safe(v))} for v in range(first, first - 25, -5)],
            "never": max(lowest) < 0,
            "bins": [{"from": b, "to": b + 4, "n": bins.get(b, 0),
                      "this": this is not None and b <= this < b + 5} for b in range(min(bins), max(bins) + 5, 5)]}


def _fixing(conn, league_id: int, event: int) -> dict | None:
    """What a transfer gained over four gameweeks, before hits, by whether the player sold
    had played 60 minutes in the gameweek before. League-wide only: how much of each a
    manager does hardly repeats from one half of a season to the next."""
    pts, mins = {}, {}
    for r in _rows(conn.execute("SELECT element, event, event_points, minutes FROM v_player_event_points")):
        pts[r["element"], r["event"]] = r["event_points"] or 0
        mins[r["element"], r["event"]] = r["minutes"] or 0
    got: tuple[list, list] = ([], [])
    now = [0, 0]
    for r in _rows(conn.execute(f"""
            SELECT vt.event, vt.element_in AS i, vt.element_out AS o FROM v_real_transfers vt
            JOIN managers m ON m.entry_id = vt.entry_id
            WHERE m.league_id = ? AND vt.event BETWEEN 2 AND ?{active_clause(conn)}""", (league_id, event))):
        fiddle = mins.get((r["o"], r["event"] - 1), 0) >= 60
        now[fiddle] += r["event"] == event
        if r["event"] + 3 <= event:
            got[fiddle].append(sum(pts.get((r["i"], w), 0) - pts.get((r["o"], w), 0)
                                   for w in range(r["event"], r["event"] + 4)))
    if min(len(g) for g in got) < 20:
        return None
    side = [{"n": len(g), "gain": round(statistics.mean(g), 1),
             "lost": round(100 * sum(v < 0 for v in g) / len(g))} for g in got]
    return {"fix": side[0], "fiddle": side[1], "now": now, "last": None}


def _watch(conn, leaderboard: list[dict], event: int) -> dict | None:
    """Next gameweek's matches that split the top five, and the doubts most of us own. Built
    from the last public line-ups, so moves made since stay private."""
    top = leaderboard[:5]
    if len(leaderboard) < 6:
        return None
    # A Free Hit team is gone by next week, so look at the one before it.
    freehit = {r["entry_id"] for r in _rows(conn.execute(
        "SELECT entry_id FROM manager_chips WHERE chip = 'freehit' AND event = ?", (event,)))}
    who = {r["entry_id"]: r["player_name"] for r in leaderboard}
    owners: dict[int, list[int]] = defaultdict(list)
    for e in who:
        for r in _rows(conn.execute("SELECT element FROM manager_picks WHERE entry_id = ? AND event = ?",
                                    (e, event - 1 if e in freehit else event))):
            owners[r["element"]].append(e)
    club = {r["id"]: r["short_name"] for r in _rows(conn.execute("SELECT id, short_name FROM teams"))}
    squad = _rows(conn.execute("""SELECT id, web_name, team_id, status, chance_of_playing_next AS chance,
                                  COALESCE(ep_next, 0) AS ep FROM players"""))
    london, order = ZoneInfo("Europe/London"), [r["entry_id"] for r in top]
    games = []
    for f in _rows(conn.execute("""SELECT kickoff_time AS ko, team_h, team_a FROM fixtures
                                   WHERE event = ? AND kickoff_time IS NOT NULL ORDER BY ko, id""", (event + 1,))):
        split = []
        for p in squad:
            has = [e for e in order if e in owners.get(p["id"], [])]
            if p["team_id"] in (f["team_h"], f["team_a"]) and 0 < len(has) < len(top) and p["ep"] >= 2:
                few = len(has) * 2 <= len(top)
                split.append({"name": p["web_name"], "x": p["ep"] * min(len(has), len(top) - len(has)),
                              "text": _and([who[e] for e in has]) if few else
                              "all but " + _and([who[e] for e in order if e not in has])})
        split.sort(key=lambda s: -s["x"])
        if split:
            t = datetime.fromisoformat(f["ko"].replace("Z", "+00:00")).astimezone(london)
            games.append({"when": f"{t:%a} {t:%H:%M}", "game": f"{club[f['team_h']]} v {club[f['team_a']]}",
                          "players": split[:3], "x": sum(s["x"] for s in split[:3])})
    keep = sorted(games, key=lambda g: -g["x"])[:6]
    doubts = [{"name": p["web_name"], "team": club[p["team_id"]], "owners": len(owners[p["id"]]),
               "text": "suspended" if p["status"] == "s" else
                       "out" if not p["chance"] else f"{p['chance']}% likely to play"}
              for p in squad if p["status"] in ("d", "i", "s") and len(owners.get(p["id"], [])) >= 3]
    doubts.sort(key=lambda p: -p["owners"])
    return {"games": [g for g in games if g in keep], "doubts": doubts[:6],
            "top": [{"name": r["player_name"], "gap": (top[0]["total_points"] or 0) - (r["total_points"] or 0)}
                    for r in top]} if games else None


def _heat(values: dict[int, dict[str, float]], cols: list[str], leaderboard: list[dict]) -> list[dict]:
    """Rows of differences from the league average, shaded by how far off they are."""
    avg = {c: statistics.mean(values[r["entry_id"]].get(c, 0) for r in leaderboard) for c in cols}
    diff = {r["entry_id"]: {c: values[r["entry_id"]].get(c, 0) - avg[c] for c in cols} for r in leaderboard}
    top = max((abs(v) for d in diff.values() for v in d.values()), default=0) or 1
    return [{"entry_name": r["entry_name"],
             "cells": [{"c": c, "pts": values[r["entry_id"]].get(c, 0), "diff": round(diff[r["entry_id"]][c]),
                        "up": diff[r["entry_id"]][c] >= 0,
                        "shade": round(0.06 + 0.74 * abs(diff[r["entry_id"]][c]) / top, 2)} for c in cols]}
            for r in leaderboard]


def _shape(conn, league_id: int, event: int, leaderboard: list[dict]) -> dict:
    """Points by position and by club, for players whose points counted, without the captain's
    double. The club is the one he played for that day, so a January move doesn't rewrite it."""
    by_pos: dict[int, dict] = defaultdict(lambda: defaultdict(int))
    by_club: dict[int, dict] = defaultdict(lambda: defaultdict(int))
    total: dict[str, int] = defaultdict(int)
    ids = {r["entry_id"] for r in leaderboard}
    for r in _rows(conn.execute("""
            SELECT mp.entry_id, p.element_type AS pos, t.short_name AS club, SUM(pg.total_points) AS pts
            FROM manager_picks mp JOIN managers m ON m.entry_id = mp.entry_id
            JOIN player_gameweeks pg ON pg.element = mp.element AND pg.event = mp.event
            JOIN players p ON p.id = mp.element JOIN fixtures f ON f.id = pg.fixture
            JOIN teams t ON t.id = CASE WHEN pg.was_home THEN f.team_h ELSE f.team_a END
            WHERE m.league_id = ? AND mp.event <= ? AND mp.multiplier > 0
            GROUP BY mp.entry_id, pos, club""", (league_id, event))):
        if r["entry_id"] in ids:
            by_pos[r["entry_id"]][{1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}.get(r["pos"], "?")] += r["pts"]
            by_club[r["entry_id"]][r["club"]] += r["pts"]
            total[r["club"]] += r["pts"]
    clubs = sorted(total, key=lambda c: -total[c])[:10]
    pos = ["GK", "DEF", "MID", "FWD"]
    return {"pos": pos, "by_pos": _heat(by_pos, pos, leaderboard),
            "clubs": clubs, "by_club": _heat(by_club, clubs, leaderboard)}


def _squads(conn, league_id: int, event: int) -> dict[int, dict[int, set[int]]]:
    """Every manager's fifteen by gameweek, Free Hit weeks left out: that team is only borrowed."""
    out: dict[int, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    for r in _rows(conn.execute("""
            SELECT mp.entry_id, mp.event, mp.element FROM manager_picks mp
            JOIN managers m ON m.entry_id = mp.entry_id
            WHERE m.league_id = ? AND mp.event <= ? AND NOT EXISTS (
                SELECT 1 FROM manager_chips c WHERE c.entry_id = mp.entry_id
                AND c.event = mp.event AND c.chip = 'freehit')""", (league_id, event))):
        out[r["entry_id"]][r["event"]].add(r["element"])
    return out


def _originals(squads, leaderboard: list[dict], names: dict[int, str]) -> list[dict]:
    """Who is left from each GW1 squad: never sold, sold and bought back, or gone."""
    rows = []
    for r in leaderboard:
        weeks = squads.get(r["entry_id"], {})
        if 1 not in weeks:
            continue
        now = weeks[max(weeks)]
        kept = [e for e in weeks[1] if all(e in s for s in weeks.values())]
        back = [e for e in weeks[1] if e in now and e not in kept]
        rows.append({"entry_name": r["entry_name"], "kept": len(kept), "back": len(back),
                     "gone": len(weeks[1]) - len(kept) - len(back),
                     "names": ", ".join(sorted(names[e] for e in kept)),
                     "again": ", ".join(sorted(names[e] for e in back))})
    return sorted(rows, key=lambda r: (-r["kept"], -r["back"]))


def _rare(conn, league_id: int, event: int, leaderboard: list[dict]) -> list[dict]:
    """How many of each eleven at most three of us had, and what those players scored."""
    ids = {r["entry_id"]: r["entry_name"] for r in leaderboard}
    owned: dict[tuple, int] = defaultdict(int)
    played = []
    for r in _rows(conn.execute("""
            SELECT v.entry_id, v.event, v.element, v.multiplier, v.raw_points AS pts FROM v_pick_points v
            JOIN managers m ON m.entry_id = v.entry_id WHERE m.league_id = ? AND v.event <= ?""",
            (league_id, event))):
        if r["entry_id"] in ids:
            owned[r["event"], r["element"]] += 1
            if r["multiplier"]:
                played.append(r)
    got: dict[int, list[int]] = defaultdict(list)
    weeks: dict[int, set] = defaultdict(set)
    for r in played:
        weeks[r["entry_id"]].add(r["event"])
        if owned[r["event"], r["element"]] <= 3:
            got[r["entry_id"]].append(r["pts"])
    rows = [{"entry_name": ids[e], "per_week": len(got[e]) / len(weeks[e]),
             "avg": statistics.mean(got[e]) if got[e] else None} for e in ids if weeks[e]]
    return sorted(rows, key=lambda r: -r["per_week"])


def _title_calls(conn, league_id: int, event: int, leaderboard: list[dict], inputs, remaining) -> list[dict]:
    """Captain calls against the crowd that moved the title chance most: the odds as they
    stood that week, against the odds had the manager gone with the popular captain. Only
    managers who had him in the squad count, because the others had no such choice."""
    names = {r["entry_id"]: r["entry_name"] for r in leaderboard}
    picks: dict[int, dict[int, dict[int, dict]]] = defaultdict(lambda: defaultdict(dict))
    for r in _rows(conn.execute("""
            SELECT v.*, p.web_name FROM v_pick_points v JOIN players p ON p.id = v.element
            JOIN managers m ON m.entry_id = v.entry_id
            WHERE m.league_id = ? AND v.event BETWEEN ? AND ?""", (league_id, TITLE_ODDS_FROM_GW, event))):
        if r["entry_id"] in names:
            picks[r["event"]][r["entry_id"]][r["element"]] = r
    out = []
    for ev, teams in picks.items():
        worn: dict[int, int] = defaultdict(int)
        for t in teams.values():
            for r in t.values():
                worn[r["element"]] += r["is_captain"]
        crowd = max(worn, key=lambda e: worn[e])
        totals, losses, record = inputs(ev)
        real = None
        for e, t in teams.items():
            cap = next((r for r in t.values() if r["is_captain"]), None)
            if not cap or cap["element"] == crowd or crowd not in t or cap["multiplier"] < 2:
                continue
            swing = (cap["raw_points"] - t[crowd]["raw_points"]) * (cap["multiplier"] - 1)
            if not swing or e not in totals:
                continue
            real = real or _title_odds(totals, ev, remaining(ev), losses, record)
            other = _title_odds({**totals, e: totals[e] - swing}, ev, remaining(ev), losses, record)
            was, now = 100 * other[e]["win"], 100 * real[e]["win"]
            out.append({"event": ev, "entry_name": names[e], "captain": cap["web_name"],
                        "crowd": t[crowd]["web_name"], "swing": swing, "was": was, "now": now, "d": now - was})
    out.sort(key=lambda r: -abs(r["d"]))
    return [r for i, r in enumerate(out) if (i < 6 or r["event"] == event) and abs(r["d"]) >= 0.5]


HABITS = [("pop", "Goes with the popular captain", "% of weeks"), ("sw", "Changes captain", "% of weeks"),
          ("late", "Transfers in the last 3 hours", "%"), ("moves", "Transfers", "a week"),
          ("hits", "Hits", "in 10 weeks"), ("rare", "Rare picks in the eleven", "a week"),
          ("back", "Four or five at the back", "% of weeks"), ("bank", "Money left in the bank", "£m"),
          ("early", "", ""), ("common", "", "")]     # the last two are used in the test only


def _habits(conn, league_id: int, event: int) -> dict[int, dict[str, float]]:
    """Ten habits a manager: choices, not results."""
    ids = {r["entry_id"] for r in _rows(conn.execute(
        f"SELECT entry_id FROM managers WHERE league_id = ?{active_clause(conn)}", (league_id,)))}
    pos = {r["id"]: r["element_type"] for r in _rows(conn.execute("SELECT id, element_type FROM players"))}
    eleven, cap = defaultdict(set), {}
    owned: dict[tuple, int] = defaultdict(int)
    for r in _rows(conn.execute("SELECT * FROM manager_picks WHERE event <= ?", (event,))):
        if r["entry_id"] in ids:
            owned[r["event"], r["element"]] += 1
            if r["multiplier"]:
                eleven[r["entry_id"], r["event"]].add(r["element"])
            if r["is_captain"]:
                cap[r["entry_id"], r["event"]] = r["element"]
    crowd = {ev: statistics.mode(c for (_, w), c in cap.items() if w == ev) for ev in {w for _, w in cap}}
    parse = lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))
    ends = {r["id"]: parse(r["deadline_time"]) for r in _rows(conn.execute(
        "SELECT id, deadline_time FROM gameweeks WHERE deadline_time IS NOT NULL"))}
    before: dict[int, list[float]] = defaultdict(list)
    for r in _rows(conn.execute("SELECT entry_id, event, time FROM v_real_transfers WHERE event <= ?", (event,))):
        if r["time"] and r["event"] in ends:
            before[r["entry_id"]].append((ends[r["event"]] - parse(r["time"])).total_seconds() / 3600)
    money: dict[int, list[dict]] = defaultdict(list)
    for r in _rows(conn.execute("SELECT * FROM manager_gameweeks WHERE event <= ?", (event,))):
        money[r["entry_id"]].append(r)
    out = {}
    for e in ids:
        weeks = sorted(w for x, w in cap if x == e)
        if len(weeks) < 8 or len(before[e]) < 4:
            continue
        n, t = len(weeks), before[e]
        common = lambda w: statistics.mean(owned[w, x] / len(ids) for x in eleven[e, w])
        out[e] = {
            "pop": 100 * sum(cap[e, w] == crowd[w] for w in weeks) / n,
            "sw": 100 * sum(cap[e, a] != cap[e, b] for a, b in zip(weeks, weeks[1:])) / (n - 1),
            "late": 100 * sum(h <= 3 for h in t) / len(t), "early": statistics.median(t),
            "moves": sum(r["event_transfers"] or 0 for r in money[e]) / n,
            "hits": 10 * sum(r["event_transfers_cost"] or 0 for r in money[e]) / 4 / n,
            "rare": statistics.mean(sum(owned[w, x] <= 3 for x in eleven[e, w]) for w in weeks),
            "common": statistics.mean(common(w) for w in weeks if eleven[e, w]),
            "back": 100 * sum(sum(pos[x] == 2 for x in eleven[e, w]) >= 4 for w in weeks) / n,
            "bank": statistics.mean((r["bank"] or 0) / 10 for r in money[e])}
    return out


def _line_up(conn, prev_db: Path | None, league_id: int, event: int, leaderboard: list[dict]) -> dict | None:
    """This season's habits beside last season's, and how many managers last season's habits
    alone would pick out."""
    if event < 8 or not prev_db or not Path(prev_db).exists():
        return None
    try:
        from .registry import DEFAULT_REGISTRY, open_registry, prev_entry_translation
        reg = open_registry(Path(os.environ.get("FPL_REGISTRY", DEFAULT_REGISTRY)))
        same = prev_entry_translation(reg, league_id)
        reg.close()
        old = sqlite3.connect(prev_db)
        old.row_factory = sqlite3.Row
        old_league = resolve_prev_league(old, league_id)
        was = _habits(old, old_league, 38) if old_league else {}
        old.close()
    except (sqlite3.Error, ImportError, OSError):
        return None
    now = _habits(conn, league_id, event)
    was = {same[e]: v for e, v in was.items() if same.get(e) in now}
    if len(was) < 8:
        return None

    def places(table: dict) -> dict:
        col = {k: [table[e][k] for e in was] for k, *_ in HABITS}
        return {e: [(sum(x < table[e][k] for x in col[k]) + sum(x == table[e][k] for x in col[k]) / 2)
                    / len(was) for k, *_ in HABITS] for e in was}
    a, b = places(was), places({e: now[e] for e in was})
    spotted = sum(min(was, key=lambda f: math.dist(a[e], b[f])) == e for e in was)
    show = [(k, label, unit) for k, label, unit in HABITS if label]
    ends = {k: (min(v[k] for t in (was, now) for v in t.values()), max(v[k] for t in (was, now) for v in t.values()))
            for k, *_ in show}

    def dots(v: dict | None) -> list | None:
        return v and [[round(100 * (v[k] - ends[k][0]) / ((ends[k][1] - ends[k][0]) or 1)),
                       f"{v[k]:.0f}" if "%" in unit else f"{v[k]:.1f}"] for k, _, unit in show]
    return {"spotted": spotted, "of": len(was), "habits": [[label, unit] for _, label, unit in show],
            "managers": [{"id": r["entry_id"], "team": r["entry_name"], "name": r["player_name"],
                          "now": dots(now[r["entry_id"]]), "was": dots(was.get(r["entry_id"]))}
                         for r in leaderboard if r["entry_id"] in now]}


def _honours(conn, leaderboard: list[dict]) -> dict | None:
    """Who would have won each past season if today's members had always played together."""
    start = conn.execute("SELECT MIN(deadline_time) AS d FROM gameweeks").fetchone()["d"] or ""
    names = {r["entry_id"]: r["player_name"] for r in leaderboard}
    seasons: dict[str, list[dict]] = defaultdict(list)
    for r in _rows(conn.execute("SELECT * FROM manager_past_seasons WHERE total_points > 0")):
        if r["entry_id"] in names and r["season_name"][:4] < start[:4]:
            seasons[r["season_name"]].append(r)
    rows, titles = [], defaultdict(int)
    for s in sorted(seasons, reverse=True):
        order = sorted(seasons[s], key=lambda r: (-r["total_points"], r["rank"] or math.inf))
        if len(order) < 5:
            continue
        first, second = order[:2]
        titles[names[first["entry_id"]]] += 1
        rows.append({"season": s, "winner": names[first["entry_id"]], "points": first["total_points"],
                     "rank": first["rank"], "of": len(order), "second": names[second["entry_id"]],
                     "by": first["total_points"] - second["total_points"]})
    return {"rows": rows, "titles": sorted(titles.items(), key=lambda t: -t[1])} if rows else None


def _wrap(conn, squads, series, leaderboard, event: int, last: int, names: dict[int, str],
          kept: dict[str, dict], before: dict[str, dict], blanks) -> dict | None:
    """Half-term and end-of-season cards, one set a manager. Facts only."""
    if event not in (CHIP_HALF, last):
        return None
    points: dict[int, dict[int, dict[int, dict]]] = defaultdict(lambda: defaultdict(dict))
    for r in _rows(conn.execute("SELECT * FROM v_pick_points WHERE event <= ? AND multiplier > 0", (event,))):
        points[r["entry_id"]][r["event"]][r["element"]] = r
    ids = [r["entry_id"] for r in leaderboard]
    place = {w: _rank_of({e: _net(r) for e in ids for r in series.get(e, []) if r["event"] == w})
             for w in range(1, event + 1)}
    s_ = lambda k: "" if k == 1 else "s"
    # Nearly everyone's answer is the same man, so he is left out of the guessing.
    used: dict[int, int] = defaultdict(int)
    for e in ids:
        for week in points[e].values():
            for el in week:
                used[el] += 1
    star = max(used, key=lambda x: used[x]) if used else None
    out = {}
    for row in leaderboard:
        e, mine, cards = row["entry_id"], series.get(row["entry_id"], []), []
        if not mine:
            continue
        starts: dict[int, list[int]] = defaultdict(list)
        for week in points[e].values():
            for el, r in week.items():
                if el != star:
                    starts[el].append(r["effective_points"])
        if starts:
            el = max(starts, key=lambda x: (len(starts[x]), sum(starts[x])))
            cards.append([f"{names[star]} aside, who did you play most?", names[el],
                          f"{len(starts[el])} of {len(mine)} gameweeks, {sum(starts[el])} points for you", True])
        best = max(mine, key=_net)
        cards.append(["Your best week", f"GW{best['event']}: {_net(best)}",
                      f"{_ordinal(place[best['event']][e])} of {len(place[best['event']])} that week", False])
        caps = [(r["effective_points"], w, r["element"]) for w, week in points[e].items()
                for r in week.values() if r["multiplier"] > 1]
        if caps:
            pts, w, el = max(caps)
            n = sum(blanks.get(e, []))
            cards.append(["Your best armband", f"{names[el]}, {pts}", f"GW{w}. Captain blanks so far: {n}", False])
        weeks, joined = sorted(squads.get(e, {})), {}
        for a, b in zip(weeks, weeks[1:]):
            for el in squads[e][b] - squads[e][a]:
                stay = 0
                for w in range(b, event + 1):
                    if w in squads[e] and el not in squads[e][w]:
                        break
                    if w in squads[e]:
                        stay += points[e][w].get(el, {"effective_points": 0})["effective_points"]
                joined[el, b] = stay
        if joined:
            (el, w), pts = max(joined.items(), key=lambda kv: kv[1])
            cards.append(["Your best signing", names[el], f"{pts} points for you since GW{w}"
                          if el in squads[e][weeks[-1]] else f"{pts} points for you from GW{w}", False])
        k = kept.get(row["entry_name"])
        if k and (k["value"] or 0) > 0:
            cards.append(["The one that got away", k["pick"], f"{k['value']} points since you sold him in GW{k['sold_gw']}", False])
        b = before.get(row["entry_name"])
        if b:
            d = b["delta"] if b["fair"] is None else b["fair"]
            cards.append(["You v you last season", f"{d:+d} point{s_(abs(d))}",
                          ("" if b["fair"] is None else "Allowing for higher scores all round. ") +
                          f"{_ordinal(b['this_rank'])} now, {_ordinal(b['last_rank'])} at this stage last season", False])
        out[e] = cards
    return {"title": "The Halfway Wrap" if event != last else "The Season Wrap", "cards": out}


def _me_cards(series, leaderboard, stand, chips_left, by_name: dict[str, dict], blanks) -> dict:
    """Five lines for each manager: good news first, then the rival, then the tease. All of it
    is public FPL data. ``by_name`` maps a table's name to {entry_name: row}."""
    n, cards = len(leaderboard), {}
    weekly = {w: _rank_of({e: _net(r) for e, rs in series.items() for r in rs if r["event"] == w})
              for w in {r["event"] for rs in series.values() for r in rs}}
    avg = {w: statistics.mean(_net(r) for rs in series.values() for r in rs if r["event"] == w)
           for w in weekly}
    chip_names = ["Wildcard", "Free Hit", "Triple Captain", "Bench Boost"]
    left = {r["entry_name"]: [c for c, u in zip(chip_names, r["used"]) if u is None]
            for r in (chips_left or {}).get("rows", [])}
    s_ = lambda k: "" if k == 1 else "s"
    for i, r in enumerate(leaderboard):
        eid, team, rows = r["entry_id"], r["entry_name"], series[r["entry_id"]]
        if not rows:
            continue
        lines, net = [], [_net(x) for x in rows]
        place = weekly[rows[-1]["event"]][eid]
        # good news
        best = min((x for x in stand[1:] if x["high"] is not None and eid in x["rank"]),
                   key=lambda x: x["rank"][eid], default=None)
        if best:
            lines.append(["Best at", f"{best['boast']}, {_ordinal(best['rank'][eid])} of {n}"])
        ranks = [x["overall_rank"] for x in rows]
        green = _run([bool(a and b and b < a) for a, b in zip(ranks, ranks[1:])])
        above = _run([v > avg[x["event"]] for v, x in zip(net, rows)])
        did = by_name["donothing"].get(team, {}).get("diff")
        if place == 1:
            lines.append(["Going well", "top score of the week"])
        elif len(net) > 3 and net[-1] == max(net) and net.count(net[-1]) == 1:
            lines.append(["Going well", f"{net[-1]} is your best score of the season"])
        elif green >= 3:
            lines.append(["Going well", f"{green} green arrows in a row"])
        elif above >= 3:
            lines.append(["Going well", f"above the league average {above} weeks running"])
        elif did and did > 0:
            lines.append(["Going well", f"{did} points better than leaving your GW1 team alone"])
        # rival
        if i:
            up = leaderboard[i - 1]
            gap = (up["total_points"] or 0) - (r["total_points"] or 0)
            lines.append(["In your sights", f"{up['entry_name']}, " + (f"{gap} point{s_(gap)} ahead" if gap else "level with you")])
        elif n > 1:
            dn = leaderboard[1]
            gap = (r["total_points"] or 0) - (dn["total_points"] or 0)
            lines.append(["On your heels", f"{dn['entry_name']}, " + (f"{gap} point{s_(gap)} behind" if gap else "level with you")])
        # tease: decisions only, strongest first
        bench = [x["points_on_bench"] or 0 for x in rows]
        b, bl = _run([v >= 10 for v in bench]), _run(blanks.get(eid, []))
        kept, hits = by_name["kept"].get(team), r["season_hits"] or 0
        waste = by_name["perfect"].get(team, {}).get("waste") or 0
        if b >= 3:
            tease = f"10 or more on the bench {b} weeks running, {sum(bench[-b:])} points in all"
        elif bl >= 2:
            tease = f"{bl} captain blanks in a row"
        elif did is not None and did < 0:
            tease = f"your GW1 team, left alone, would have {-did} more points"
        elif kept and (kept["value"] or 0) >= 50:
            tease = f"{kept['pick']} has scored {kept['value']} since you let him go in GW{kept['sold_gw']}"
        elif hits >= 12:
            tease = f"{hits} points spent on hits"
        else:
            tease = f"{waste} points lost to line-ups, captains and hits"
        lines.append(["Best not mentioned", tease])
        if left.get(team):
            lines.append(["Still to play", ", ".join(left[team])])
        third = n / 3
        cards[eid] = {
            "team": team, "manager": r["player_name"], "pos": _ordinal(r["pos"]),
            "total": r["total_points"], "gap": (leaderboard[0]["total_points"] or 0) - (r["total_points"] or 0),
            "week": net[-1], "week_place": _ordinal(place), "lines": lines,
            "strip": "".join("🥇" if (k := weekly[x["event"]][eid]) == 1 else
                             "🥄" if k == max(weekly[x["event"]].values()) else
                             "🟩" if k <= round(third) else "🟨" if k <= round(2 * third) else "🟥"
                             for x in rows)}
    return {"cards": cards}


_SMALL = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]


def _share_text(leaderboard: list[dict], race: dict, event: int, last: int,
                gw_avg, fpl_avg) -> dict | None:
    """Headline for the WhatsApp preview. No names: a preview travels further than the page."""
    if len(leaderboard) < 2:
        return None
    word = lambda n: _SMALL[n] if n < len(_SMALL) else str(n)
    pts = lambda n: f"{word(n)} point{'' if n == 1 else 's'}"
    lead = (leaderboard[0]["total_points"] or 0) - (leaderboard[1]["total_points"] or 0)
    before = None
    if event > 1:
        was = sorted((m["gaps"][-2] for m in race["managers"] if m["gaps"][-2] is not None),
                     reverse=True)
        before = -was[1] if len(was) > 1 else None
    if event >= last:
        headline = f"Season over: won by {pts(lead)}" if lead else "Season over: level at the top"
    elif lead == 0:
        headline = "Level at the top"
    elif (leaderboard[0]["movement"] or 0) > 0:
        headline = f"New leader, {pts(lead)} clear"
    elif before is None or before == lead:
        headline = f"{pts(lead).capitalize()} in it at the top"
    else:
        headline = f"The lead {'grows' if lead > before else 'is cut'} to {pts(lead)}"
    week = [r["points"] or 0 for r in leaderboard]
    return {"headline": headline, "best": max(week), "worst": min(week),
            "avg": round(gw_avg, 1) if gw_avg is not None else None, "world": fpl_avg,
            "description": f"{headline}. Best score {max(week)}, worst {min(week)}"
                           + (f", league average {gw_avg:.1f}." if gw_avg is not None else ".")}


def _share_image(share: dict, event: int, output: Path) -> bool:
    """Draw the preview picture with the installed Firefox. False if it can't be drawn, in
    which case the page simply goes out without one."""
    firefox = shutil.which("firefox") or "/Applications/Firefox.app/Contents/MacOS/firefox"
    if not Path(firefox).exists():
        log.warning("Firefox not found, so no link-preview picture")
        return False
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    with tempfile.TemporaryDirectory() as tmp:
        card, shot = Path(tmp) / "card.html", Path(tmp) / "card.png"
        card.write_text(env.get_template("share_card.html").render(share=share, event=event),
                        encoding="utf-8")
        (Path(tmp) / "profile").mkdir()
        try:
            subprocess.run([firefox, "--headless", "--no-remote", "--profile", f"{tmp}/profile",
                            "--window-size=1200,630", "--screenshot", str(shot), card.as_uri()],
                           capture_output=True, timeout=60, check=True)
            shutil.copy(shot, output)
        except (subprocess.SubprocessError, OSError) as e:
            log.warning("Link-preview picture not drawn: %s", e)
            return False
    return True


def _field_rows(mine: dict[int, float], avg: dict[int, float], hit_gap: float,
                players: dict[int, tuple[str, str]]) -> dict:
    rows = []
    for el in set(mine) | set(avg):
        me, them = mine.get(el, 0), avg.get(el, 0)
        name, team = players.get(el, (f"#{el}", ""))
        rows.append({"name": name, "team": team, "me": round(me), "avg": round(them, 1), "d": round(me - them, 1)})
    rows.sort(key=lambda r: (-r["d"], r["name"]))
    total = sum(mine.values()) - sum(avg.values()) + hit_gap
    return {"total": round(total, 1), "hits": round(hit_gap, 1),
            "up": [r for r in rows[:FIELD_SHOWN] if r["d"] >= 0.5],
            "down": [r for r in rows[::-1][:FIELD_SHOWN] if r["d"] <= -0.5]}


def _collect_data(conn: sqlite3.Connection, league_id: int, event: int,
                  season: str | None = None,
                  prev_db: Path | None = None) -> dict:
    """Gather every piece of data the report needs into a plain dict."""

    # --- Header ---
    # Ensure leagues table exists (may be missing in older DBs)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS leagues (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
    )
    league_row = conn.execute(
        "SELECT name FROM leagues WHERE id = ?", (league_id,)
    ).fetchone()
    league_name = league_row["name"] if league_row else f"League {league_id}"

    mgr_count = conn.execute(
        f"SELECT COUNT(*) AS c FROM managers "
        f"WHERE league_id = ?{active_clause(conn)}", (league_id,)
    ).fetchone()["c"]
    gw_avg = conn.execute(
        "SELECT AVG(mg.points - COALESCE(mg.event_transfers_cost, 0)) AS a FROM manager_gameweeks mg "
        "JOIN managers m ON m.entry_id = mg.entry_id "
        "WHERE m.league_id = ? AND mg.event = ?",
        (league_id, event),
    ).fetchone()["a"]
    fpl_avg_row = conn.execute(
        "SELECT average_entry_score FROM gameweeks WHERE id = ?", (event,)
    ).fetchone()
    fpl_avg = fpl_avg_row["average_entry_score"] if fpl_avg_row else None

    # --- Hall of Fame ---
    top_overall = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, mg.total_points
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event = ?
        ORDER BY mg.total_points DESC LIMIT 3
    """, (league_id, event)))

    motw = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, (mg.points - COALESCE(mg.event_transfers_cost, 0)) AS points
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event = ?
        ORDER BY 3 DESC LIMIT 3
    """, (league_id, event)))

    wheeler = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, tp.gross_pnl, mg.event_transfers_cost
        FROM v_transfer_pnl tp
        JOIN managers m ON m.entry_id = tp.entry_id
        JOIN manager_gameweeks mg
          ON mg.entry_id = tp.entry_id AND mg.event = tp.event
        WHERE m.league_id = ? AND tp.event = ?
        ORDER BY (tp.gross_pnl - COALESCE(mg.event_transfers_cost, 0)) DESC
        LIMIT 3
    """, (league_id, event)))

    most_valuable = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, mg.value
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event = ?
        ORDER BY mg.value DESC LIMIT 3
    """, (league_id, event)))

    # --- Hall of Shame ---
    bottom_overall = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, mg.total_points
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event = ?
        ORDER BY mg.total_points ASC LIMIT 3
    """, (league_id, event)))

    rogue = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, tp.gross_pnl, mg.event_transfers_cost
        FROM v_transfer_pnl tp
        JOIN managers m ON m.entry_id = tp.entry_id
        JOIN manager_gameweeks mg
          ON mg.entry_id = tp.entry_id AND mg.event = tp.event
        WHERE m.league_id = ? AND tp.event = ?
        ORDER BY (tp.gross_pnl - COALESCE(mg.event_transfers_cost, 0)) ASC
        LIMIT 3
    """, (league_id, event)))

    least_valuable = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, mg.value
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event = ?
        ORDER BY mg.value ASC LIMIT 3
    """, (league_id, event)))

    # --- Form: last 5 GWs (On a Hot Streak / Must be on Holiday) ---
    form_start = max(1, event - 4)
    num_form_gws = event - form_start + 1

    hot_streak = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               SUM(mg.points - COALESCE(mg.event_transfers_cost, 0)) AS form_points
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event BETWEEN ? AND ?
        GROUP BY m.entry_id
        ORDER BY form_points DESC LIMIT 3
    """, (league_id, form_start, event)))

    cold_streak = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               SUM(mg.points - COALESCE(mg.event_transfers_cost, 0)) AS form_points
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event BETWEEN ? AND ?
        GROUP BY m.entry_id
        ORDER BY form_points ASC LIMIT 3
    """, (league_id, form_start, event)))

    # --- Season captain points (Teacher's Pet / Lost the Dressing Room) ---
    teachers_pet = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               SUM(cp.captain_effective_points) AS total_captain_pts
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY cp.entry_id
        ORDER BY total_captain_pts DESC LIMIT 3
    """, (league_id, event)))

    lost_dressing_room = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               SUM(cp.captain_effective_points) AS total_captain_pts
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY cp.entry_id
        ORDER BY total_captain_pts ASC LIMIT 3
    """, (league_id, event)))

    # --- Balls of Steel (most differential captain picks) ---
    balls_of_steel = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               AVG(COALESCE(own.captains * 100.0 / NULLIF(own.owners, 0), 0)) AS avg_captain_popularity
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        LEFT JOIN v_ownership_event own ON own.event = cp.event AND own.element = cp.captain_element
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY m.entry_id
        ORDER BY avg_captain_popularity ASC
        LIMIT 3
    """, (league_id, event)))

    # --- Balls of Cotton Wool (most template captain picks) ---
    balls_of_cotton = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               AVG(COALESCE(own.captains * 100.0 / NULLIF(own.owners, 0), 0)) AS avg_captain_popularity
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        LEFT JOIN v_ownership_event own ON own.event = cp.event AND own.element = cp.captain_element
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY m.entry_id
        ORDER BY avg_captain_popularity DESC
        LIMIT 3
    """, (league_id, event)))

    # --- Enriched leaderboard ---
    leaderboard_raw = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               (mg.points - COALESCE(mg.event_transfers_cost, 0)) AS points, mg.points AS gross,
               mg.total_points, mg.overall_rank,
               mg.event_transfers, mg.event_transfers_cost,
               mg.points_on_bench, mg.value
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event = ?
        ORDER BY mg.total_points DESC
    """, (league_id, event)))

    # Previous GW standings for rank movement
    prev_league_pos = {}
    prev_overall_rank = {}
    if event > 1:
        prev_rows = _rows(conn.execute("""
            SELECT m.entry_id, mg.total_points, mg.overall_rank
            FROM manager_gameweeks mg
            JOIN managers m ON m.entry_id = mg.entry_id
            WHERE m.league_id = ? AND mg.event = ?
            ORDER BY mg.total_points DESC
        """, (league_id, event - 1)))
        for i, r in enumerate(prev_rows, 1):
            prev_league_pos[r["entry_id"]] = i
            prev_overall_rank[r["entry_id"]] = r["overall_rank"]

    # Form per manager (last 5 GWs)
    form_map = {}
    form_rows = _rows(conn.execute("""
        SELECT m.entry_id, SUM(mg.points - COALESCE(mg.event_transfers_cost, 0)) AS form_points
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event BETWEEN ? AND ?
        GROUP BY m.entry_id
    """, (league_id, form_start, event)))
    for r in form_rows:
        form_map[r["entry_id"]] = r["form_points"]

    # Captain name per manager this GW (accounts for VC activation)
    captain_map = {}
    captain_rows = _rows(conn.execute("""
        SELECT cp.entry_id, cp.captain_name,
               cp.captain_raw_points, cp.captain_effective_points,
               cp.vc_activated
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event = ?
    """, (league_id, event)))

    for r in captain_rows:
        vc = bool(r["vc_activated"])
        name = r["captain_name"]
        if vc:
            name = f"{name} (VC)"
        captain_map[r["entry_id"]] = {
            "name": name,
            "points": r["captain_effective_points"],
            "raw": r["captain_raw_points"],
        }

    # Transfer P&L per manager this GW
    transfer_pnl_map = {}
    tpnl_rows = _rows(conn.execute(f"""
        SELECT tp.entry_id, tp.gross_pnl, mg.event_transfers_cost
        FROM v_transfer_pnl tp
        JOIN manager_gameweeks mg
          ON mg.entry_id = tp.entry_id AND mg.event = tp.event
        WHERE tp.event = ?
          AND tp.entry_id IN (SELECT entry_id FROM managers
                              WHERE league_id = ?{active_clause(conn)})
    """, (event, league_id)))
    for r in tpnl_rows:
        gross = r["gross_pnl"] or 0
        hits = r["event_transfers_cost"] or 0
        transfer_pnl_map[r["entry_id"]] = gross - hits

    # Season total hits per manager
    season_hits_map = {}
    season_hits_rows = _rows(conn.execute("""
        SELECT mg.entry_id, SUM(mg.event_transfers_cost) AS season_hits
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event <= ?
        GROUP BY mg.entry_id
    """, (league_id, event)))
    for r in season_hits_rows:
        season_hits_map[r["entry_id"]] = r["season_hits"] or 0

    # Season captain total per manager
    season_captain_map = {}
    season_cap_rows = _rows(conn.execute("""
        SELECT cp.entry_id, SUM(cp.captain_effective_points) AS season_captain_pts
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY cp.entry_id
    """, (league_id, event)))
    for r in season_cap_rows:
        season_captain_map[r["entry_id"]] = r["season_captain_pts"] or 0

    # GW points ranked within league
    gw_points_sorted = sorted(leaderboard_raw, key=lambda r: r["points"], reverse=True)
    gw_rank_map = {}
    for i, r in enumerate(gw_points_sorted, 1):
        gw_rank_map[r["entry_id"]] = i

    # Build enriched leaderboard
    leaderboard = []
    for i, r in enumerate(leaderboard_raw, 1):
        eid = r["entry_id"]
        prev_pos = prev_league_pos.get(eid)
        movement = (prev_pos - i) if prev_pos is not None else None
        cur_or = r["overall_rank"]
        prev_or = prev_overall_rank.get(eid)
        or_change = (prev_or - cur_or) if (prev_or and cur_or) else None
        cap = captain_map.get(eid, {"name": "-", "points": 0})
        leaderboard.append({
            **r,
            "pos": i,
            "prev_pos": prev_pos,
            "movement": movement,
            "or_change": or_change,
            "form": form_map.get(eid, 0),
            "gw_rank": gw_rank_map.get(eid),
            "captain_name": cap["name"],
            "captain_points": cap["points"],
            "transfer_net": transfer_pnl_map.get(eid, 0),
            "season_hits": season_hits_map.get(eid, 0),
            "season_captain_pts": season_captain_map.get(eid, 0),
        })

    # --- GW Review ---
    top_scorers = _rows(conn.execute("""
        SELECT p.web_name, t.short_name AS team, pep.event_points
        FROM v_player_event_points pep
        JOIN players p ON p.id = pep.element
        JOIN teams t ON t.id = p.team_id
        WHERE pep.event = ?
        ORDER BY pep.event_points DESC LIMIT 6
    """, (event,)))

    most_captained = _rows(conn.execute("""
        SELECT p.web_name, COUNT(*) AS picks
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        JOIN players p ON p.id = mp.element
        WHERE m.league_id = ? AND mp.event = ? AND mp.is_captain = 1
        GROUP BY p.web_name
        ORDER BY picks DESC LIMIT 5
    """, (league_id, event)))

    # GW by numbers
    biggest_riser = max(leaderboard, key=lambda r: r["movement"] or 0)
    biggest_faller = min(leaderboard, key=lambda r: r["movement"] or 0)

    most_bought_row = conn.execute("""
        SELECT p.web_name, COUNT(DISTINCT mt.entry_id) AS cnt
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        JOIN players p ON p.id = mt.element_in
        WHERE m.league_id = ? AND mt.event = ?
        GROUP BY mt.element_in ORDER BY cnt DESC LIMIT 1
    """, (league_id, event)).fetchone()

    most_sold_row = conn.execute("""
        SELECT p.web_name, COUNT(DISTINCT mt.entry_id) AS cnt
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        JOIN players p ON p.id = mt.element_out
        WHERE m.league_id = ? AND mt.event = ?
        GROUP BY mt.element_out ORDER BY cnt DESC LIMIT 1
    """, (league_id, event)).fetchone()

    # Best/worst individual transfer this GW
    best_transfer = None
    worst_transfer = None
    gw_transfers = _rows(conn.execute("""
        SELECT m.entry_name, pin.web_name AS bought, pout.web_name AS sold,
               COALESCE(pin_pts.event_points, 0) - COALESCE(pout_pts.event_points, 0) AS net
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        JOIN players pin ON pin.id = mt.element_in
        JOIN players pout ON pout.id = mt.element_out
        LEFT JOIN v_player_event_points pin_pts
            ON pin_pts.element = mt.element_in AND pin_pts.event = mt.event
        LEFT JOIN v_player_event_points pout_pts
            ON pout_pts.element = mt.element_out AND pout_pts.event = mt.event
        WHERE m.league_id = ? AND mt.event = ?
        ORDER BY net DESC
    """, (league_id, event)))
    if gw_transfers:
        best_transfer = gw_transfers[0]
        worst_transfer = gw_transfers[-1]

    # Chips used this GW
    chips_this_gw = _rows(conn.execute("""
        SELECT m.entry_name, mc.chip
        FROM manager_chips mc
        JOIN managers m ON m.entry_id = mc.entry_id
        WHERE m.league_id = ? AND mc.event = ?
    """, (league_id, event)))

    # New league leader check
    new_leader = None
    if len(leaderboard) >= 2:
        leader = leaderboard[0]
        if leader.get("prev_pos") and leader["prev_pos"] > 1:
            new_leader = {
                "entry_name": leader["entry_name"],
                "from_pos": leader["prev_pos"],
            }

    gw_stats = {
        "motw_team": motw[0]["entry_name"] if motw else "-",
        "motw_name": motw[0]["player_name"] if motw else "-",
        "motw_points": motw[0]["points"] if motw else 0,
        "biggest_riser": biggest_riser if (biggest_riser["movement"] or 0) > 0 else None,
        "biggest_faller": biggest_faller if (biggest_faller["movement"] or 0) < 0 else None,
        "most_bought": dict(most_bought_row) if most_bought_row else None,
        "most_sold": dict(most_sold_row) if most_sold_row else None,
        "best_transfer": best_transfer,
        "worst_transfer": worst_transfer,
        "chips_this_gw": chips_this_gw,
        "new_leader": new_leader,
    }

    # --- Transfer Roundup ---
    transfers = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name,
               GROUP_CONCAT(pin.web_name || ' (' || COALESCE(pin_pts.event_points, 0) || ')', ', ') AS bought,
               GROUP_CONCAT(pout.web_name || ' (' || COALESCE(pout_pts.event_points, 0) || ')', ', ') AS sold,
               SUM(COALESCE(pin_pts.event_points, 0) - COALESCE(pout_pts.event_points, 0)) AS gross,
               mg.event_transfers_cost AS hits
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        JOIN players pin ON pin.id = mt.element_in
        JOIN players pout ON pout.id = mt.element_out
        LEFT JOIN v_player_event_points pin_pts
          ON pin_pts.element = mt.element_in AND pin_pts.event = mt.event
        LEFT JOIN v_player_event_points pout_pts
          ON pout_pts.element = mt.element_out AND pout_pts.event = mt.event
        LEFT JOIN manager_gameweeks mg
          ON mg.entry_id = mt.entry_id AND mg.event = mt.event
        WHERE m.league_id = ? AND mt.event = ?
        GROUP BY m.entry_id
        ORDER BY (SUM(COALESCE(pin_pts.event_points, 0) - COALESCE(pout_pts.event_points, 0))
                  - COALESCE(mg.event_transfers_cost, 0)) DESC
    """, (league_id, event)))

    # --- Captain's Corner ---
    captains = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, cp.captain_name,
               cp.captain_raw_points, cp.captain_effective_points,
               cp.vc_activated
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event = ?
        ORDER BY cp.captain_effective_points DESC
    """, (league_id, event)))

    captain_avg = (
        sum(r["captain_effective_points"] for r in captains) / len(captains)
        if captains else 0
    )

    # Season-long most captained players
    total_captain_picks = conn.execute("""
        SELECT COUNT(*) AS c FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
    """, (league_id, event)).fetchone()["c"] or 1

    season_captains = _rows(conn.execute("""
        SELECT p.web_name, COUNT(*) AS times_captained,
               ROUND(100.0 * COUNT(*) / ?, 1) AS pct,
               ROUND(AVG(cp.captain_raw_points), 1) AS avg_pts
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        JOIN players p ON p.id = cp.captain_element
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY cp.captain_element
        ORDER BY times_captained DESC LIMIT 10
    """, (total_captain_picks, league_id, event)))

    # All managers' season captain totals (for bar chart)
    all_captain_totals = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               SUM(cp.captain_effective_points) AS total_captain_pts
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY cp.entry_id
        ORDER BY total_captain_pts DESC
    """, (league_id, event)))

    # --- GW Score Breakdown ---
    # Which chips were used this GW
    chip_gw_map: dict[int, str] = {}
    chip_gw_rows = _rows(conn.execute("""
        SELECT mc.entry_id, mc.chip
        FROM manager_chips mc
        JOIN managers m ON m.entry_id = mc.entry_id
        WHERE m.league_id = ? AND mc.event = ?
    """, (league_id, event)))
    for r in chip_gw_rows:
        chip_gw_map[r["entry_id"]] = r["chip"]

    # The parts must add up to the score, so transfers show as the points this week's
    # signings scored, not the gain on the players sold. FPL's points are before hits.
    bought = {(e, el_in) for e, moves in _real_buys(
        conn, [r["entry_id"] for r in leaderboard], event).items() for ev, el_in, _ in moves if ev == event}
    signings: dict[int, int] = defaultdict(int)
    for r in conn.execute("""
            SELECT mp.entry_id, mp.element, COALESCE(pev.event_points, 0) AS pts
            FROM manager_picks mp
            JOIN managers m ON m.entry_id = mp.entry_id
            LEFT JOIN v_player_event_points pev ON pev.element = mp.element AND pev.event = mp.event
            WHERE m.league_id = ? AND mp.event = ? AND mp.multiplier > 0
        """, (league_id, event)):
        if (r["entry_id"], r["element"]) in bought:
            signings[r["entry_id"]] += r["pts"]
    gw_breakdown = []
    for r in leaderboard:
        eid = r["entry_id"]
        hits = r["event_transfers_cost"] or 0
        gross = r["gross"] or 0
        cap = captain_map.get(eid, {"name": "-", "points": 0, "raw": 0})
        cap_bonus = (cap["points"] or 0) - (cap["raw"] or 0)
        gw_breakdown.append({
            "entry_name": r["entry_name"],
            "player_name": r["player_name"],
            "gross": gross,
            "base": gross - cap_bonus - signings[eid],
            "captain_bonus": cap_bonus,
            "signings": signings[eid],
            "hits": hits,
            "chip": chip_gw_map.get(eid, ""),
            "net": gross - hits,
        })
    gw_breakdown.sort(key=lambda r: r["net"], reverse=True)

    # --- Chip Usage (Phase 6) ---
    chip_rows = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name, mc.chip, mc.event
        FROM manager_chips mc
        JOIN managers m ON m.entry_id = mc.entry_id
        WHERE m.league_id = ? AND mc.event <= ?
        ORDER BY m.entry_name, mc.event
    """, (league_id, event)))

    # Enhanced chip table: include points scored that GW
    chip_types = ["wildcard", "freehit", "bboost", "3xc"]
    chip_labels = {"wildcard": "Wildcard", "freehit": "Free Hit",
                   "bboost": "Bench Boost", "3xc": "Triple Captain"}

    # --- Wildcard Maestro (computed first — needed for WC chip values) ---
    # Build per-manager set of Free Hit GWs so we can skip them
    fh_gws: dict[int, set[int]] = defaultdict(set)
    for r in chip_rows:
        if r["chip"] == "freehit":
            fh_gws[r["entry_id"]].add(r["event"])

    # Helpers for chip valuation. The "value" of a reshape chip (Wildcard, Free
    # Hit) is the points gained by the new team vs. the counterfactual of keeping
    # the old team — both scored captain-aware so the comparison is symmetric:
    #   • old (frozen) team carries its pre-chip captain/VC for every week,
    #   • new team's captain is counted as a double only (so a Triple Captain or
    #     Bench Boost played in the window doesn't get credited to the reshape).
    def _team_cap_vc(entry_id: int, ev: int):
        rows = conn.execute(
            "SELECT element, is_captain, is_vice_captain FROM manager_picks "
            "WHERE entry_id = ? AND event = ? AND (is_captain = 1 OR is_vice_captain = 1)",
            (entry_id, ev)).fetchall()
        cap = next((r[0] for r in rows if r[1]), None)
        vc = next((r[0] for r in rows if r[2]), None)
        return cap, vc

    def _player_week(element, ev: int):
        if element is None:
            return None
        return conn.execute(
            "SELECT event_points, minutes FROM v_player_event_points "
            "WHERE element = ? AND event = ?", (element, ev)).fetchone()

    def _frozen_team_week(elements: list[int], cap_el, vc_el, ev: int) -> int:
        """Points a fixed XI scores in event `ev`, doubling the held captain
        (or the vice-captain if the captain didn't play that week)."""
        if not elements:
            return 0
        ph = ",".join("?" * len(elements))
        xi = conn.execute(
            f"SELECT COALESCE(SUM(event_points), 0) AS p FROM v_player_event_points "
            f"WHERE element IN ({ph}) AND event = ?", elements + [ev]).fetchone()["p"]
        cr = _player_week(cap_el, ev)
        if cr and (cr["minutes"] or 0) > 0:
            return xi + (cr["event_points"] or 0)
        vr = _player_week(vc_el, ev)
        if vr and (vr["minutes"] or 0) > 0:
            return xi + (vr["event_points"] or 0)
        return xi

    def _actual_team_week(entry_id: int, ev: int) -> int:
        """Points the manager's actual XI scored in event `ev`, captain doubled
        (TC counted as a double, bench excluded — isolates the squad)."""
        xi = conn.execute(
            "SELECT COALESCE(SUM(pev.event_points), 0) AS p FROM manager_picks mp "
            "JOIN v_player_event_points pev "
            "  ON pev.element = mp.element AND pev.event = mp.event "
            "WHERE mp.entry_id = ? AND mp.event = ? AND mp.multiplier > 0 AND mp.position <= 11",
            (entry_id, ev)).fetchone()["p"]
        cr = conn.execute(
            "SELECT captain_raw_points FROM v_captain_points "
            "WHERE entry_id = ? AND event = ?", (entry_id, ev)).fetchone()
        return xi + ((cr["captain_raw_points"] or 0) if cr else 0)

    wc_weeks = {(r["entry_id"], r["event"]) for r in chip_rows if r["chip"] == "wildcard"}
    everyone = [r["entry_id"] for r in leaderboard]

    def _rebuild_gain(eid: int, start: int, end: int) -> list[dict] | None:
        """What the teams a manager really fielded scored each week, against the eleven they
        had just before ``start`` left untouched."""
        pre_gw = start - 1
        while pre_gw >= 1 and pre_gw in fh_gws.get(eid, set()):
            pre_gw -= 1             # a Free Hit is a temporary team
        old = [r[0] for r in conn.execute("""
            SELECT element FROM manager_picks
            WHERE entry_id = ? AND event = ? AND multiplier > 0 AND position <= 11
        """, (eid, pre_gw))] if pre_gw >= 1 else []
        if not old:
            return None
        cap, vc = _team_cap_vc(eid, pre_gw)
        weeks = []
        for gw in range(start, end + 1):
            if gw in fh_gws.get(eid, set()):
                continue  # Free Hit week fields a one-off team, not the WC squad
            o, new = _frozen_team_week(old, cap, vc, gw), _actual_team_week(eid, gw)
            weeks.append({"gw": gw, "old_pts": o, "new_pts": new, "diff": new - o})
        return weeks or None

    # An old eleven rots by itself: with nobody replaced, anyone's transfers and line-up
    # changes beat it. So a Wildcard is judged by what it gained over the managers who didn't
    # play one in the same weeks.
    others_gain: dict[tuple[int, int], float | None] = {}

    def _others(start: int, end: int) -> float | None:
        if (start, end) not in others_gain:
            gains = [sum(w["diff"] for w in weeks) for e in everyone
                     if not any((e, gw) in wc_weeks or gw in fh_gws.get(e, set())
                                for gw in range(start, end + 1))
                     and (weeks := _rebuild_gain(e, start, end))]
            others_gain[start, end] = statistics.mean(gains) if len(gains) >= 3 else None
        return others_gain[start, end]

    wc_maestro = []
    for wc in (r for r in chip_rows if r["chip"] == "wildcard"):
        eid, wc_gw = wc["entry_id"], wc["event"]
        end = min(wc_gw + 4, event)
        weeks = _rebuild_gain(eid, wc_gw, end)
        if not weeks:
            continue
        gain = sum(w["diff"] for w in weeks)
        others = _others(wc_gw, end)
        # a skipped Free Hit week makes the window shorter, so the yardstick shrinks with it
        others = None if others is None else others * len(weeks) / (end - wc_gw + 1)
        wc_maestro.append({
            "entry_id": eid,
            "entry_name": wc["entry_name"],
            "player_name": wc["player_name"],
            "wc_gw": wc_gw,
            "num_gws": len(weeks),
            "old_total": sum(w["old_pts"] for w in weeks),
            "new_total": sum(w["new_pts"] for w in weeks),
            "gain": gain,
            "others": None if others is None else round(others),
            "extra": gain if others is None else gain - round(others),
            "avg_gain_per_gw": round(gain / len(weeks), 1),
            "details": weeks,
        })
    wc_maestro.sort(key=lambda r: r["extra"], reverse=True)

    # WC gain lookup for chip value computation
    wc_gain_lookup: dict[tuple[int, int], int] = {}
    for wm in wc_maestro:
        wc_gain_lookup[(wm["entry_id"], wm["wc_gw"])] = wm["extra"]

    # --- Compute actual chip values ---
    # WC: 5-GW gain over the old team, less what the others gained (from wc_maestro)
    # BB: bench player points that GW
    # FH: GW points minus what previous week's team would have scored
    # TC: extra captain multiplier (1× raw captain pts, i.e. 3× − 2× = 1×)
    chip_usage_count: dict[tuple[int, str], int] = {}
    chip_detail = []
    for r in chip_rows:
        key = (r["entry_id"], r["chip"])
        chip_usage_count[key] = chip_usage_count.get(key, 0) + 1
        usage_num = chip_usage_count[key]

        eid = r["entry_id"]
        gw = r["event"]
        chip_type = r["chip"]

        if chip_type == "wildcard":
            value = wc_gain_lookup.get((eid, gw), 0)

        elif chip_type == "bboost":
            bb_row = conn.execute("""
                SELECT COALESCE(SUM(pev.event_points), 0) AS bench_pts
                FROM manager_picks mp
                LEFT JOIN v_player_event_points pev
                    ON pev.element = mp.element AND pev.event = mp.event
                WHERE mp.entry_id = ? AND mp.event = ? AND mp.position > 11
            """, (eid, gw)).fetchone()
            value = bb_row["bench_pts"] if bb_row else 0

        elif chip_type == "freehit":
            # Same reshape comparison as the wildcard, over the single FH week:
            # the one-off FH team vs. holding the previous team (captain/VC kept).
            pre_gw = gw - 1
            while pre_gw >= 1 and pre_gw in fh_gws.get(eid, set()):
                pre_gw -= 1
            old_pts = 0
            if pre_gw >= 1:
                fh_cap, fh_vc = _team_cap_vc(eid, pre_gw)
                old_elements = [row[0] for row in conn.execute("""
                    SELECT element FROM manager_picks
                    WHERE entry_id = ? AND event = ? AND multiplier > 0
                """, (eid, pre_gw)).fetchall()]
                old_pts = _frozen_team_week(old_elements, fh_cap, fh_vc, gw)
            value = _actual_team_week(eid, gw) - old_pts

        elif chip_type == "3xc":
            cap_row = conn.execute("""
                SELECT COALESCE(pev.event_points, 0) AS raw_pts
                FROM manager_picks mp
                LEFT JOIN v_player_event_points pev
                    ON pev.element = mp.element AND pev.event = mp.event
                WHERE mp.entry_id = ? AND mp.event = ? AND mp.is_captain = 1
            """, (eid, gw)).fetchone()
            value = cap_row["raw_pts"] if cap_row else 0

        else:
            value = 0

        chip_detail.append({
            "entry_id": eid,
            "entry_name": r["entry_name"],
            "player_name": r["player_name"],
            "chip": chip_type,
            "chip_label": chip_labels.get(chip_type, chip_type),
            "event": gw,
            "points": value,
            "usage_num": usage_num,
        })

    # Single unified table: one row per manager, columns = chip GW + value
    chip_summary = []
    chips_by_manager: dict[int, dict] = {}
    for r in chip_detail:
        eid = r["entry_id"]
        if eid not in chips_by_manager:
            chips_by_manager[eid] = {
                "entry_name": r["entry_name"], "player_name": r["player_name"],
                "chips": {},
            }
        label = r["chip"]
        if r["usage_num"] > 1:
            label = f"{r['chip']}_{r['usage_num']}"
        chips_by_manager[eid]["chips"][label] = {"event": r["event"], "points": r["points"]}

    for eid, info in chips_by_manager.items():
        row = {"entry_name": info["entry_name"], "player_name": info["player_name"]}
        total = 0
        for ct in chip_types:
            c = info["chips"].get(ct, {})
            row[f"{ct}_gw"] = f"GW{c['event']}" if c else ""
            row[f"{ct}_pts"] = c.get("points", "")
            if c:
                total += c["points"]
            c2 = info["chips"].get(f"{ct}_2", {})
            row[f"{ct}_2_gw"] = f"GW{c2['event']}" if c2 else ""
            row[f"{ct}_2_pts"] = c2.get("points", "")
            if c2:
                total += c2["points"]
        row["total"] = total
        chip_summary.append(row)
    chip_summary.sort(key=lambda r: r["total"], reverse=True)

    # Sort chip_detail by points desc for the pre-rendered ranking table
    chip_detail.sort(key=lambda r: r["points"], reverse=True)

    # Top 5 highest-scoring chip activations up to current GW
    chips_up_to_gw = [r for r in chip_detail if r["event"] <= event]
    chip_top5 = sorted(chips_up_to_gw, key=lambda r: r["points"], reverse=True)[:5]

    # --- Season Progression per Manager (for filterable table) ---
    season_table = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               mg.event, (mg.points - COALESCE(mg.event_transfers_cost, 0)) AS points,
               mg.total_points, mg.overall_rank
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event <= ?
        ORDER BY mg.event, mg.total_points DESC
    """, (league_id, event)))

    # Compute TML rank per GW
    gw_groups: dict[int, list] = defaultdict(list)
    for r in season_table:
        gw_groups[r["event"]].append(r)
    for gw_num, rows in gw_groups.items():
        rows.sort(key=lambda r: r["total_points"], reverse=True)
        for i, r in enumerate(rows, 1):
            r["tml_rank"] = i

    # Pre-compute first manager's progression for no-JS rendering
    first_entry_id = leaderboard[0]["entry_id"] if leaderboard else None
    season_table_first = [
        r for r in season_table if r["entry_id"] == first_entry_id
    ] if first_entry_id else []
    season_table_first.sort(key=lambda r: r["event"])

    # --- Transfer Ticker (Phase 7) ---
    transfer_ticker = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name,
               pin.web_name AS bought, pout.web_name AS sold,
               COALESCE(pin_pts.event_points, 0) AS bought_pts,
               COALESCE(pout_pts.event_points, 0) AS sold_pts,
               COALESCE(pin_pts.event_points, 0) - COALESCE(pout_pts.event_points, 0) AS net
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        JOIN players pin ON pin.id = mt.element_in
        JOIN players pout ON pout.id = mt.element_out
        LEFT JOIN v_player_event_points pin_pts
          ON pin_pts.element = mt.element_in AND pin_pts.event = mt.event
        LEFT JOIN v_player_event_points pout_pts
          ON pout_pts.element = mt.element_out AND pout_pts.event = mt.event
        WHERE m.league_id = ? AND mt.event = ?
        ORDER BY net DESC
    """, (league_id, event)))

    # --- Manager of the Month (Phase 8) ---
    motm_raw = _rows(conn.execute("""
        SELECT m.entry_id, m.entry_name, m.player_name,
               strftime('%Y-%m', g.deadline_time) AS month,
               SUM(mg.points - mg.event_transfers_cost) AS month_points,
               COUNT(*) AS month_gws
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        JOIN gameweeks g ON g.id = mg.event
        WHERE m.league_id = ? AND mg.event <= ?
        GROUP BY m.entry_id, strftime('%Y-%m', g.deadline_time)
    """, (league_id, event)))

    # Pivot to find monthly winners
    month_data: dict[str, list] = defaultdict(list)
    for r in motm_raw:
        month_data[r["month"]].append(r)

    month_labels = {
        "01": "January", "02": "February", "03": "March", "04": "April",
        "05": "May", "06": "June", "07": "July", "08": "August",
        "09": "September", "10": "October", "11": "November", "12": "December",
    }
    monthly_winners = []
    for month_key in sorted(month_data.keys()):
        entries = sorted(month_data[month_key], key=lambda r: r["month_points"], reverse=True)
        winner = entries[0]
        mm = month_key.split("-")[1]
        runners_up = []
        for r in entries[1:3]:
            runners_up.append({
                "entry_name": r["entry_name"],
                "points": r["month_points"],
            })
        gws = winner["month_gws"] or 1
        monthly_winners.append({
            "month": month_key,
            "month_label": month_labels.get(mm, mm),
            "entry_name": winner["entry_name"],
            "player_name": winner["player_name"],
            "points": winner["month_points"],
            "pts_per_gw": round(winner["month_points"] / gws, 1),
            "runners_up": runners_up,
        })

    # --- Scout Report (Phase 9) ---
    scout_gw = _rows(conn.execute("""
        SELECT pev.element, p.web_name, t.short_name AS team, p.element_type,
               pev.event_points, pev.xg, pev.xa, pev.xgi, pev.xgc,
               pev.minutes, pev.goals, pev.assists, pev.bonus,
               pev.saves, pev.penalties_saved, pev.penalties_missed,
               pev.own_goals, pev.yellow_cards, pev.red_cards, pev.def_con
        FROM v_player_event_points pev
        JOIN players p ON p.id = pev.element
        JOIN teams t ON t.id = p.team_id
        WHERE pev.event = ? AND pev.minutes > 0
        ORDER BY pev.event_points DESC
    """, (event,)))

    # Compute xPts and find over/under-performers
    for row in scout_gw:
        row["xpts"] = round(_compute_xpts(
            row["element_type"], row["minutes"],
            row["xg"] or 0, row["xa"] or 0, row["xgc"] or 0,
            row["saves"] or 0, row["penalties_saved"] or 0,
            row["penalties_missed"] or 0, row["own_goals"] or 0,
            row["yellow_cards"] or 0, row["red_cards"] or 0,
            row["bonus"] or 0, row["def_con"] or 0,
        ), 1)
        row["diff"] = round(row["event_points"] - row["xpts"], 1)

    ours = {r["element"]: r["n"] for r in conn.execute("""
        SELECT mp.element, COUNT(*) AS n FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        WHERE m.league_id = ? AND mp.event = ? AND mp.multiplier > 0
        GROUP BY mp.element""", (league_id, event))}
    scout_gw = [{**row, "ours": ours[row["element"]]} for row in scout_gw if row["element"] in ours]
    scout_over = sorted(scout_gw, key=lambda r: r["diff"], reverse=True)[:5]
    scout_under = sorted(scout_gw, key=lambda r: r["diff"])[:5]

    # Season xGI leaders
    scout_season = _rows(conn.execute("""
        SELECT p.web_name, t.short_name AS team, p.element_type,
               SUM(pev.xg) AS season_xg, SUM(pev.xa) AS season_xa,
               SUM(pev.xgi) AS season_xgi, SUM(pev.event_points) AS season_pts,
               COALESCE(own.owners, 0) AS league_owners
        FROM v_player_event_points pev
        JOIN players p ON p.id = pev.element
        JOIN teams t ON t.id = p.team_id
        LEFT JOIN v_ownership_event own ON own.element = p.id AND own.event = ?
        WHERE pev.minutes > 0 AND pev.event <= ?
        GROUP BY pev.element
        ORDER BY season_xgi DESC LIMIT 20
    """, (event, event)))

    # --- Who Should Be Top (Phase 10) ---
    xpts_raw = _rows(conn.execute(f"""
        SELECT mp.entry_id, mp.event, mp.element, mp.multiplier,
               p.element_type,
               COALESCE(pev.event_points, 0) AS actual_pts,
               COALESCE(pev.xg, 0) AS xg,
               COALESCE(pev.xa, 0) AS xa,
               COALESCE(pev.xgc, 0) AS xgc,
               COALESCE(pev.minutes, 0) AS minutes,
               COALESCE(pev.saves, 0) AS saves,
               COALESCE(pev.penalties_saved, 0) AS penalties_saved,
               COALESCE(pev.penalties_missed, 0) AS penalties_missed,
               COALESCE(pev.own_goals, 0) AS own_goals,
               COALESCE(pev.yellow_cards, 0) AS yellow_cards,
               COALESCE(pev.red_cards, 0) AS red_cards,
               COALESCE(pev.bonus, 0) AS bonus,
               COALESCE(pev.def_con, 0) AS def_con
        FROM manager_picks mp
        JOIN players p ON p.id = mp.element
        LEFT JOIN v_player_event_points pev
            ON pev.element = mp.element AND pev.event = mp.event
        WHERE mp.entry_id IN (SELECT entry_id FROM managers
                              WHERE league_id = ?{active_clause(conn)})
          AND mp.multiplier > 0
          AND mp.event <= ?
    """, (league_id, event)))

    # Aggregate xPts per manager
    xpts_by_manager: dict[int, dict] = {}
    manager_names = {r["entry_id"]: (r["entry_name"], r["player_name"])
                     for r in leaderboard_raw}
    for r in xpts_raw:
        eid = r["entry_id"]
        if eid not in xpts_by_manager:
            names = manager_names.get(eid, ("", ""))
            xpts_by_manager[eid] = {
                "entry_id": eid, "entry_name": names[0],
                "player_name": names[1],
                "total_xpts": 0.0, "total_actual": 0.0,
            }
        player_xpts = _compute_xpts(
            r["element_type"], r["minutes"],
            r["xg"], r["xa"], r["xgc"],
            r["saves"], r["penalties_saved"], r["penalties_missed"],
            r["own_goals"], r["yellow_cards"], r["red_cards"],
            r["bonus"], r["def_con"],
        )
        # Apply captain/TC multiplier
        xpts_by_manager[eid]["total_xpts"] += player_xpts * r["multiplier"]
        xpts_by_manager[eid]["total_actual"] += r["actual_pts"] * r["multiplier"]

    xpts_leaderboard = sorted(xpts_by_manager.values(),
                               key=lambda r: r["total_xpts"], reverse=True)
    for i, r in enumerate(xpts_leaderboard, 1):
        r["xpts_rank"] = i
        r["total_xpts"] = round(r["total_xpts"], 1)
        r["total_actual"] = round(r["total_actual"])
        r["diff"] = round(r["total_actual"] - r["total_xpts"], 1)

    # Luckiest and unluckiest. Nearly everyone beats this formula, so luck is the distance
    # from the league's average, not from zero.
    usual = statistics.mean(r["diff"] for r in xpts_leaderboard) if xpts_leaderboard else 0.0
    for r in xpts_leaderboard:
        r["luck"] = round(r["diff"] - usual, 1)
    xpts_by_luck = sorted(xpts_leaderboard, key=lambda r: r["diff"], reverse=True)
    luckiest = xpts_by_luck[:3] if xpts_by_luck else []
    unluckiest = xpts_by_luck[:-4:-1]

    # Last 5 GW points per manager (for sparklines)
    sparkline_rows = _rows(conn.execute("""
        SELECT mg.entry_id, mg.event, (mg.points - COALESCE(mg.event_transfers_cost, 0)) AS points
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event BETWEEN ? AND ?
        ORDER BY mg.event
    """, (league_id, form_start, event)))
    sparkline_map: dict[int, list] = defaultdict(list)
    for r in sparkline_rows:
        sparkline_map[r["entry_id"]].append(r["points"])

    # Add sparklines to leaderboard
    for r in leaderboard:
        r["sparkline"] = sparkline_map.get(r["entry_id"], [])

    # =====================================================================
    # EXTENDED STATS — Hall of Records, analytical tables, DefCon, H2H
    # =====================================================================
    manager_names = {r["entry_id"]: (r["entry_name"], r["player_name"])
                     for r in leaderboard_raw}

    def _name(eid):
        return manager_names.get(eid, ("", ""))

    # --- One pass over the full GW series drives several sections ---
    mg_rows = _rows(conn.execute("""
        SELECT mg.entry_id, mg.event, mg.points, mg.total_points,
               mg.overall_rank, mg.points_on_bench, mg.bank,
               mg.event_transfers, mg.event_transfers_cost
        FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id
        WHERE m.league_id = ? AND mg.event <= ?
        ORDER BY mg.entry_id, mg.event
    """, (league_id, event)))
    series: dict[int, list[dict]] = defaultdict(list)
    for r in mg_rows:
        series[r["entry_id"]].append(r)

    gw_points_by_event: dict[int, list[int]] = defaultdict(list)
    for r in mg_rows:
        gw_points_by_event[r["event"]].append(_net(r))
    league_gw_avg = {ev: sum(v) / len(v) for ev, v in gw_points_by_event.items() if v}

    # Season gross transfer P&L per manager (for "did the hits pay?"). Wildcard and Free Hit
    # weeks are rebuilds, so they stay out, as they do in the transfer count beside it.
    season_pnl: dict[int, int] = {}
    for r in _rows(conn.execute("""
        SELECT tp.entry_id, SUM(tp.gross_pnl) AS gross
        FROM v_transfer_pnl tp
        JOIN managers m ON m.entry_id = tp.entry_id
        WHERE m.league_id = ? AND tp.event <= ?
          AND NOT EXISTS (SELECT 1 FROM manager_chips mc
                          WHERE mc.entry_id = tp.entry_id AND mc.event = tp.event
                            AND mc.chip IN ('wildcard', 'freehit'))
        GROUP BY tp.entry_id
    """, (league_id, event))):
        season_pnl[r["entry_id"]] = r["gross"] or 0

    # --- Consistency table + reliability/volatility/best/worst awards ---
    consistency = []
    for eid, rows in series.items():
        pts = [_net(r) for r in rows]
        if not pts:
            continue
        n = _name(eid)
        above = sum(1 for r in rows
                    if _net(r) > league_gw_avg.get(r["event"], 0))
        consistency.append({
            "entry_id": eid, "entry_name": n[0], "player_name": n[1],
            "gws": len(pts), "avg": round(sum(pts) / len(pts), 1),
            "best": max(pts), "worst": min(pts),
            "std": round(statistics.pstdev(pts), 1) if len(pts) > 1 else 0.0,
            "above_avg": above, "total_points": rows[-1]["total_points"],
        })
    consistency.sort(key=lambda r: r["total_points"] or 0, reverse=True)

    qualified = [c for c in consistency if c["gws"] >= 5] or consistency

    def _top(rows, key, reverse):
        out = []
        for c in sorted(rows, key=lambda r: r[key], reverse=reverse)[:3]:
            out.append({"entry_name": c["entry_name"],
                        "player_name": c["player_name"], "value": c[key]})
        return out

    mr_reliable = _top(qualified, "std", False)
    rollercoaster = _top(qualified, "std", True)
    magnum_opus = _top(consistency, "best", True)
    the_stinker = _top(consistency, "worst", False)

    # --- Bench (season) ---
    bench_season = []
    for eid, rows in series.items():
        n = _name(eid)
        worst = max(rows, key=lambda r: r["points_on_bench"] or 0)
        bench_season.append({
            "entry_name": n[0], "player_name": n[1],
            "value": sum(r["points_on_bench"] or 0 for r in rows),
            "worst_gw": worst["event"], "worst_pts": worst["points_on_bench"] or 0,
        })
    bench_season.sort(key=lambda r: r["value"], reverse=True)
    bench_disaster = bench_season[:3]

    # --- Hits (season) ---
    hits_season = []
    for eid, rows in series.items():
        n = _name(eid)
        cost = sum(r["event_transfers_cost"] or 0 for r in rows)
        hits_season.append({
            "entry_name": n[0], "player_name": n[1], "value": cost,
            "hits": cost // 4, "net": season_pnl.get(eid, 0) - cost,
        })
    hits_season.sort(key=lambda r: r["value"], reverse=True)
    hit_merchant = hits_season[:3]

    # --- Scrooge (cash left in the bank, latest GW) ---
    scrooge = sorted(
        ({"entry_name": _name(eid)[0], "player_name": _name(eid)[1],
          "value": rows[-1]["bank"] or 0} for eid, rows in series.items()),
        key=lambda r: r["value"], reverse=True)[:3]

    # --- Transfer counts (Tinkerman / Set & Forget) ---
    # v_real_transfers, so this matches the number on a manager's own team page.
    tx_count = {r["entry_id"]: r["cnt"] for r in _rows(conn.execute("""
        SELECT mt.entry_id, COUNT(*) AS cnt
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        WHERE m.league_id = ? AND mt.event <= ?
        GROUP BY mt.entry_id
    """, (league_id, event)))}
    rebuilds = {r["entry_id"]: r["n"] for r in _rows(conn.execute("""
        SELECT mc.entry_id, COUNT(*) AS n
        FROM manager_chips mc
        JOIN managers m ON m.entry_id = mc.entry_id
        WHERE m.league_id = ? AND mc.event <= ?
          AND mc.chip IN ('wildcard', 'freehit')
        GROUP BY mc.entry_id
    """, (league_id, event)))}
    tinker = [{"entry_name": _name(eid)[0], "player_name": _name(eid)[1],
               "value": tx_count.get(eid, 0), "rebuilds": rebuilds.get(eid, 0)}
              for eid in series]
    tinkerman = sorted(tinker, key=lambda r: r["value"], reverse=True)[:3]
    # A rebuild week costs nothing and counts nothing, so a manager who
    # wildcarded his whole squad shows 0 here and would walk the award for
    # leaving his team alone. Break the tie on rebuilds: among managers FPL
    # says made the same number of transfers, the one who never tore the
    # squad up is the one who actually set and forgot.
    set_and_forget = sorted(tinker, key=lambda r: (r["value"], r["rebuilds"]))[:3]

    # --- Rank trajectory table (green vs red arrows) ---
    rank_traj = []
    for eid, rows in series.items():
        ors = [(r["event"], r["overall_rank"]) for r in rows if r["overall_rank"]]
        if not ors:
            continue
        n = _name(eid)
        greens = sum(1 for (_, a), (_, b) in zip(ors, ors[1:]) if b < a)
        reds = sum(1 for (_, a), (_, b) in zip(ors, ors[1:]) if b > a)
        rank_traj.append({
            "entry_name": n[0], "player_name": n[1],
            "start_or": ors[0][1], "cur_or": ors[-1][1],
            "net": ors[0][1] - ors[-1][1], "greens": greens, "reds": reds,
            "best_or": min(o for _, o in ors), "worst_or": max(o for _, o in ors),
        })
    rank_traj.sort(key=lambda r: r["cur_or"])

    # --- Head-to-Head (every manager vs every other on weekly points) ---
    pts_by_eid_ev: dict[int, dict[int, int]] = defaultdict(dict)
    for r in mg_rows:
        pts_by_eid_ev[r["entry_id"]][r["event"]] = _net(r)
    eids = list(series.keys())
    h2h_records: dict[int, dict[int, tuple]] = {}
    for a in eids:
        rec = {}
        for b in eids:
            if a == b:
                continue
            w = d = lo = 0
            for ev, pa in pts_by_eid_ev[a].items():
                pb = pts_by_eid_ev[b].get(ev)
                if pb is None:
                    continue
                if pa > pb:
                    w += 1
                elif pa == pb:
                    d += 1
                else:
                    lo += 1
            rec[b] = (w, d, lo)
        h2h_records[a] = rec

    h2h_summary = []
    for a in eids:
        n = _name(a)
        tw = sum(v[0] for v in h2h_records[a].values())
        td = sum(v[1] for v in h2h_records[a].values())
        tl = sum(v[2] for v in h2h_records[a].values())
        nem = max(h2h_records[a].items(), key=lambda kv: kv[1][2], default=(None, (0, 0, 0)))
        bun = max(h2h_records[a].items(), key=lambda kv: kv[1][0], default=(None, (0, 0, 0)))
        h2h_summary.append({
            "entry_id": a, "entry_name": n[0], "player_name": n[1],
            "w": tw, "d": td, "l": tl,
            "win_pct": round(100 * tw / (tw + td + tl), 1) if (tw + td + tl) else 0,
            "nemesis": _name(nem[0])[0] if nem[0] else "-", "nemesis_l": nem[1][2],
            "bunny": _name(bun[0])[0] if bun[0] else "-", "bunny_w": bun[1][0],
        })
    h2h_summary.sort(key=lambda r: (r["w"], r["win_pct"]), reverse=True)

    h2h_order = [r["entry_id"] for r in h2h_summary]
    h2h_labels = [_name(a)[0] for a in h2h_order]
    h2h_matrix = []
    for a in h2h_order:
        cells = []
        for b in h2h_order:
            if a == b:
                cells.append(None)
            else:
                w, d, lo = h2h_records[a][b]
                cells.append({"w": w, "d": d, "l": lo,
                              "cls": "pos" if w > lo else ("neg" if lo > w else "muted")})
        h2h_matrix.append({"entry_name": _name(a)[0], "cells": cells})

    # --- Alternative table: standings if hits were refunded ---
    real_pos = {r["entry_id"]: r["pos"] for r in leaderboard}
    nohits = []
    for eid, rows in series.items():
        n = _name(eid)
        cost = sum(r["event_transfers_cost"] or 0 for r in rows)
        nohits.append({
            "entry_name": n[0], "player_name": n[1],
            "real_total": rows[-1]["total_points"], "hits_cost": cost,
            "nohits_total": (rows[-1]["total_points"] or 0) + cost,
            "real_pos": real_pos.get(eid),
        })
    nohits.sort(key=lambda r: r["nohits_total"], reverse=True)
    for i, r in enumerate(nohits, 1):
        r["nohits_pos"] = i
        r["pos_change"] = (r["real_pos"] - i) if r["real_pos"] else None

    # --- Alternative table: captaincy-only standings ---
    captaincy_standings = []
    for r in _rows(conn.execute("""
        SELECT cp.entry_id,
               SUM(cp.captain_effective_points) AS total,
               AVG(cp.captain_effective_points) AS avg,
               SUM(CASE WHEN cp.captain_raw_points >= 10 THEN 1 ELSE 0 END) AS hauls,
               SUM(CASE WHEN cp.captain_raw_points <= 3 THEN 1 ELSE 0 END) AS blanks,
               COUNT(*) AS picks
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY cp.entry_id
    """, (league_id, event))):
        n = _name(r["entry_id"])
        captaincy_standings.append({
            "entry_id": r["entry_id"], "entry_name": n[0], "player_name": n[1],
            "total": r["total"] or 0, "avg": round(r["avg"] or 0, 1),
            "hauls": r["hauls"] or 0, "blanks": r["blanks"] or 0,
            "picks": r["picks"] or 0,
        })
    captaincy_standings.sort(key=lambda r: r["total"], reverse=True)

    # --- Best & worst single captain pick of the season ---
    cap_extremes = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, cp.captain_name, cp.event,
               cp.captain_effective_points AS pts
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
        ORDER BY cp.captain_effective_points DESC
    """, (league_id, event)))
    captain_marvel = cap_extremes[:3]
    captain_calamity = list(reversed(cap_extremes[-3:])) if cap_extremes else []

    # --- Squad DNA: template-ness of each manager's current XI ---
    own_pct = {r["element"]: (r["owners"] / (mgr_count or 1)) for r in _rows(conn.execute(
        "SELECT element, owners FROM v_ownership_event WHERE event = ?", (event,)))}
    xi_by_mgr: dict[int, list[int]] = defaultdict(list)
    for r in _rows(conn.execute("""
        SELECT mp.entry_id, mp.element
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        WHERE m.league_id = ? AND mp.event = ? AND mp.multiplier > 0
    """, (league_id, event))):
        xi_by_mgr[r["entry_id"]].append(r["element"])
    squad_style = []
    for eid, els in xi_by_mgr.items():
        if not els:
            continue
        n = _name(eid)
        squad_style.append({
            "entry_name": n[0], "player_name": n[1],
            "template": round(sum(own_pct.get(e, 0) for e in els) / len(els) * 100, 1),
            "diffs": sum(1 for e in els if own_pct.get(e, 0) <= 0.10),
            "uniques": sum(1 for e in els if round(own_pct.get(e, 0) * (mgr_count or 1)) <= 1),
        })
    squad_style.sort(key=lambda r: r["template"], reverse=True)
    mr_template = [{"entry_name": r["entry_name"], "player_name": r["player_name"],
                    "value": r["template"]} for r in squad_style[:3]]
    the_hipster = [{"entry_name": r["entry_name"], "player_name": r["player_name"],
                    "value": r["template"]}
                   for r in sorted(squad_style, key=lambda r: r["template"])[:3]]

    # --- Lone Wolf: best haul by a player only one manager started ---
    lone_wolf = _rows(conn.execute("""
        SELECT m.entry_name, m.player_name, p.web_name AS pick, mp.event,
               pev.event_points AS pts
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        JOIN players p ON p.id = mp.element
        JOIN v_player_event_points pev
          ON pev.element = mp.element AND pev.event = mp.event
        JOIN v_ownership_event own
          ON own.event = mp.event AND own.element = mp.element
        WHERE m.league_id = ? AND mp.event <= ? AND mp.multiplier > 0
          AND own.starters = 1
        ORDER BY pev.event_points DESC LIMIT 3
    """, (league_id, event)))

    # --- Ride or Die: longest unbroken run holding a single player ---
    elt_names = {r["id"]: r["web_name"]
                 for r in _rows(conn.execute("SELECT id, web_name FROM players"))}
    # A Free Hit swaps the whole squad for one gameweek and reverts it after, so
    # manager_picks holds the temporary side and a player kept throughout simply
    # vanishes for that event. Nothing was sold, so the run should survive it.
    freehits: dict[int, set[int]] = {}
    for r in _rows(conn.execute("""
        SELECT mc.entry_id, mc.event
        FROM manager_chips mc
        JOIN managers m ON m.entry_id = mc.entry_id
        WHERE m.league_id = ? AND mc.chip = 'freehit' AND mc.event <= ?
    """, (league_id, event))):
        freehits.setdefault(r["entry_id"], set()).add(r["event"])
    hold_rows = _rows(conn.execute("""
        SELECT mp.entry_id, mp.element, mp.event
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        WHERE m.league_id = ? AND mp.event <= ?
        ORDER BY mp.entry_id, mp.element, mp.event
    """, (league_id, event)))
    ride: dict[int, tuple] = {}
    for (eid, element), grp in groupby(hold_rows, key=lambda r: (r["entry_id"], r["element"])):
        evs = [g["event"] for g in grp]
        fh = freehits.get(eid, frozenset())
        longest = cur = 1
        for a, b in zip(evs, evs[1:]):
            if b == a + 1:
                cur += 1
            elif all(g in fh for g in range(a + 1, b)):
                # Every week of the gap was a Free Hit: the player was held the
                # whole time, so those weeks count towards the run too.
                cur += b - a
            else:
                cur = 1
            longest = max(longest, cur)
        if longest > ride.get(eid, (0, None))[0]:
            ride[eid] = (longest, element)
    ride_or_die = sorted(
        ({"entry_name": _name(eid)[0], "player_name": _name(eid)[1],
          "pick": elt_names.get(el, "?"), "value": run}
         for eid, (run, el) in ride.items()),
        key=lambda r: r["value"], reverse=True)[:3]

    # --- Defensive Contributions: player leaders (league-owned) ---
    league_owned_sql = """
        SELECT DISTINCT element FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id WHERE m.league_id = ?"""
    defcon_player: dict[int, dict] = {}
    for r in _rows(conn.execute(f"""
        SELECT pev.element, p.web_name, t.short_name AS team, p.element_type,
               pev.def_con
        FROM v_player_event_points pev
        JOIN players p ON p.id = pev.element
        JOIN teams t ON t.id = p.team_id
        WHERE pev.event <= ? AND pev.def_con IS NOT NULL
          AND pev.element IN ({league_owned_sql})
    """, (event, league_id))):
        dp = defcon_points(r["element_type"], r["def_con"])
        e = r["element"]
        d = defcon_player.setdefault(e, {
            "web_name": r["web_name"], "team": r["team"],
            "pos": POS_LABEL.get(r["element_type"], "?"),
            "def_con_pts": 0, "weeks": 0, "actions": 0})
        d["def_con_pts"] += dp
        d["actions"] += r["def_con"] or 0
        if dp:
            d["weeks"] += 1
    defcon_leaders = sorted(defcon_player.values(),
                            key=lambda r: r["def_con_pts"], reverse=True)[:10]

    # --- Park the Bus: DefCon points accrued by each manager's starting XI ---
    defcon_mgr: dict[int, int] = defaultdict(int)
    for r in _rows(conn.execute("""
        SELECT mp.entry_id, p.element_type, pev.def_con
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        JOIN players p ON p.id = mp.element
        JOIN v_player_event_points pev
          ON pev.element = mp.element AND pev.event = mp.event
        WHERE m.league_id = ? AND mp.event <= ? AND mp.multiplier > 0
    """, (league_id, event))):
        defcon_mgr[r["entry_id"]] += defcon_points(r["element_type"], r["def_con"])
    park_bus_table = sorted(
        ({"entry_name": _name(eid)[0], "player_name": _name(eid)[1], "value": v}
         for eid, v in defcon_mgr.items()),
        key=lambda r: r["value"], reverse=True)
    park_the_bus = park_bus_table[:3]
    has_defcon = any(r["value"] for r in park_bus_table) or bool(defcon_leaders)

    # Average over every week so far: weeks when nobody owned him have no row but count as 0.
    # --- Around the league: darling, the one that got away, filthiest ---
    league_darling = _rows(conn.execute("""
        SELECT p.web_name, t.short_name AS team,
               ROUND(SUM(own.owners) * 100.0 / ? / ?, 0) AS avg_pct
        FROM v_ownership_event own
        JOIN players p ON p.id = own.element
        JOIN teams t ON t.id = p.team_id
        WHERE own.event <= ?
        GROUP BY own.element
        ORDER BY SUM(own.owners) DESC LIMIT 5
    """, (mgr_count or 1, event, event)))

    got_away = _rows(conn.execute(f"""
        SELECT p.web_name, t.short_name AS team, p.element_type,
               SUM(pev.event_points) AS pts
        FROM v_player_event_points pev
        JOIN players p ON p.id = pev.element
        JOIN teams t ON t.id = p.team_id
        WHERE pev.event <= ? AND pev.element NOT IN ({league_owned_sql})
        GROUP BY pev.element
        ORDER BY pts DESC LIMIT 5
    """, (event, league_id)))
    for r in got_away:
        r["pos"] = POS_LABEL.get(r["element_type"], "?")

    filthiest = _rows(conn.execute(f"""
        SELECT p.web_name, t.short_name AS team,
               SUM(pev.yellow_cards) AS yc, SUM(pev.red_cards) AS rc
        FROM v_player_event_points pev
        JOIN players p ON p.id = pev.element
        JOIN teams t ON t.id = p.team_id
        WHERE pev.event <= ? AND pev.element IN ({league_owned_sql})
        GROUP BY pev.element
        HAVING (SUM(pev.yellow_cards) + SUM(pev.red_cards)) > 0
        ORDER BY (SUM(pev.yellow_cards) + SUM(pev.red_cards) * 2) DESC LIMIT 5
    """, (event, league_id)))

    bandwagon_row = conn.execute("""
        SELECT p.web_name, t.short_name AS team, mt.event, COUNT(DISTINCT mt.entry_id) AS cnt
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        JOIN players p ON p.id = mt.element_in
        JOIN teams t ON t.id = p.team_id
        WHERE m.league_id = ? AND mt.event <= ?
        GROUP BY mt.event, mt.element_in
        ORDER BY cnt DESC LIMIT 1
    """, (league_id, event)).fetchone()
    bandwagon = dict(bandwagon_row) if bandwagon_row else None

    # --- Transfer Lab table (activity, hits, net, deadline-day habit) ---
    tx_behav = {r["entry_id"]: r for r in _rows(conn.execute("""
        SELECT mt.entry_id, COUNT(*) AS transfers,
               SUM(CASE WHEN mt.time IS NOT NULL AND g.deadline_time IS NOT NULL
                        AND (julianday(g.deadline_time) - julianday(mt.time)) * 24 <= 3
                        THEN 1 ELSE 0 END) AS last_minute
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        JOIN gameweeks g ON g.id = mt.event
        WHERE m.league_id = ? AND mt.event <= ?
        GROUP BY mt.entry_id
    """, (league_id, event)))}
    transfer_lab = []
    for eid, rows in series.items():
        n = _name(eid)
        tb = tx_behav.get(eid, {})
        t = (tb.get("transfers") if tb else 0) or 0
        lm = (tb.get("last_minute") if tb else 0) or 0
        cost = sum(r["event_transfers_cost"] or 0 for r in rows)
        transfer_lab.append({
            "entry_id": eid,
            "entry_name": n[0], "player_name": n[1], "transfers": t,
            "hits": cost // 4, "hit_pts": cost, "net": season_pnl.get(eid, 0) - cost,
            "last_minute_pct": round(100 * lm / t) if t else 0,
        })
    transfer_lab.sort(key=lambda r: r["transfers"], reverse=True)

    # =====================================================================
    # FORWARD-LOOKING + COUNTERFACTUAL + RIVALRY STATS
    # =====================================================================

    # --- Crystal Ball: projected points for the upcoming GW (FPL ep_next) ---
    max_event = conn.execute("""
        SELECT MAX(mg.event) AS e FROM manager_gameweeks mg
        JOIN managers m ON m.entry_id = mg.entry_id WHERE m.league_id = ?
    """, (league_id,)).fetchone()["e"]
    next_gw = conn.execute(
        "SELECT id FROM gameweeks WHERE id = ? AND finished = 0", (event + 1,)).fetchone()
    has_ep = conn.execute(
        "SELECT 1 FROM players WHERE ep_next IS NOT NULL AND ep_next > 0 LIMIT 1").fetchone()
    show_crystal = bool(next_gw) and event == max_event and bool(has_ep)
    crystal_ball = []
    if show_crystal:
        # Chips aren't replayed: the eleven and a normal captain only, and a manager on a
        # Free Hit goes back to the team from the week before.
        proj: dict[int, float] = defaultdict(float)
        armband: dict[int, str] = {}
        for r in _rows(conn.execute("""
            SELECT mp.entry_id, p.web_name, MIN(mp.multiplier, 2) AS times,
                   COALESCE(p.ep_next, 0) AS ep
            FROM manager_picks mp
            JOIN managers m ON m.entry_id = mp.entry_id
            JOIN players p ON p.id = mp.element
            LEFT JOIN manager_chips fh
              ON fh.entry_id = mp.entry_id AND fh.event = ? AND fh.chip = 'freehit'
            WHERE m.league_id = ? AND mp.multiplier > 0 AND mp.position <= 11
              AND mp.event = CASE WHEN fh.event IS NULL THEN ? ELSE ? END
        """, (event, league_id, event, event - 1))):
            proj[r["entry_id"]] += r["ep"] * r["times"]
            if r["times"] == 2:
                armband[r["entry_id"]] = r["web_name"]
        for eid, pts in proj.items():
            n = _name(eid)
            crystal_ball.append({
                "entry_name": n[0], "player_name": n[1],
                "proj": round(pts, 1), "captain_name": armband.get(eid, "-"),
            })
        crystal_ball.sort(key=lambda r: r["proj"], reverse=True)

    # --- Attacking Returns: player leaders (league-owned) ---
    attack_player: dict[int, dict] = {}
    for r in _rows(conn.execute(f"""
        SELECT pev.element, p.web_name, t.short_name AS team, p.element_type,
               SUM(pev.goals) AS goals, SUM(pev.assists) AS assists
        FROM v_player_event_points pev
        JOIN players p ON p.id = pev.element
        JOIN teams t ON t.id = p.team_id
        WHERE pev.event <= ? AND pev.element IN ({league_owned_sql})
        GROUP BY pev.element
    """, (event, league_id))):
        g, a = r["goals"] or 0, r["assists"] or 0
        ap = g * GOAL_PTS.get(r["element_type"], 4) + a * 3
        if ap > 0:
            attack_player[r["element"]] = {
                "web_name": r["web_name"], "team": r["team"],
                "pos": POS_LABEL.get(r["element_type"], "?"),
                "goals": g, "assists": a, "attack_pts": ap}
    attack_leaders = sorted(attack_player.values(),
                            key=lambda r: r["attack_pts"], reverse=True)[:10]

    # --- The Entertainers: attacking points across each manager's XI ---
    attack_mgr: dict[int, int] = defaultdict(int)
    for r in _rows(conn.execute("""
        SELECT mp.entry_id, p.element_type, pev.goals, pev.assists
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        JOIN players p ON p.id = mp.element
        JOIN v_player_event_points pev
          ON pev.element = mp.element AND pev.event = mp.event
        WHERE m.league_id = ? AND mp.event <= ? AND mp.multiplier > 0
    """, (league_id, event))):
        attack_mgr[r["entry_id"]] += ((r["goals"] or 0) * GOAL_PTS.get(r["element_type"], 4)
                                      + (r["assists"] or 0) * 3)
    entertainers = sorted(
        ({"entry_name": _name(e)[0], "player_name": _name(e)[1], "value": v}
         for e, v in attack_mgr.items()), key=lambda r: r["value"], reverse=True)

    # --- Emperor's New Clothes: popular players with the worst returns ---
    half_season = max(1, event // 2)
    emperors = _rows(conn.execute("""
        SELECT p.web_name, t.short_name AS team, p.element_type,
               ROUND(SUM(own.owners) * 100.0 / ? / ?, 0) AS avg_pct,
               COALESCE(SUM(pev.event_points), 0) AS pts,
               COALESCE(SUM(pev.minutes), 0) AS minutes
        FROM v_ownership_event own
        JOIN players p ON p.id = own.element
        JOIN teams t ON t.id = p.team_id
        LEFT JOIN v_player_event_points pev
          ON pev.element = own.element AND pev.event = own.event
        WHERE own.event <= ?
        GROUP BY own.element
        HAVING SUM(own.owners) * 1.0 / ? >= ? AND COUNT(*) >= ?
        ORDER BY pts ASC LIMIT 5
    """, (mgr_count or 1, event, event, event, max(2, 0.2 * (mgr_count or 1)), half_season)))
    for r in emperors:
        r["pos"] = POS_LABEL.get(r["element_type"], "?")

    # --- Sliding Doors: last GW's XI scored on this GW vs what they did ---
    # Only the XI (positions 1-11) and the captain at x2: a Bench Boost or
    # Triple Captain last week gave bench players / the captain a multiplier,
    # but standing pat doesn't replay the chip.
    sliding_doors = []
    if event > 1:
        # ... and neither side gets the points a chip added this week. Hits do come off.
        actual_this = {r["entry_id"]: _actual_team_week(r["entry_id"], event)
                       - (r["event_transfers_cost"] or 0) for r in leaderboard_raw}
        for r in _rows(conn.execute("""
            SELECT mp.entry_id,
                   SUM(COALESCE(pev.event_points, 0) * MIN(mp.multiplier, 2)) AS standpat
            FROM manager_picks mp
            JOIN managers m ON m.entry_id = mp.entry_id
            LEFT JOIN v_player_event_points pev
              ON pev.element = mp.element AND pev.event = ?
            LEFT JOIN manager_chips fh
              ON fh.entry_id = mp.entry_id AND fh.event = ? AND fh.chip = 'freehit'
            WHERE m.league_id = ? AND mp.multiplier > 0 AND mp.position <= 11
              AND mp.event = CASE WHEN fh.event IS NULL THEN ? ELSE ? END
            GROUP BY mp.entry_id
        """, (event, event - 1, league_id, event - 1, event - 2))):
            eid = r["entry_id"]
            n = _name(eid)
            sp = r["standpat"] or 0
            actual = actual_this.get(eid, 0)
            sliding_doors.append({"entry_name": n[0], "player_name": n[1],
                                  "standpat": sp, "actual": actual,
                                  "diff": actual - sp})
        sliding_doors.sort(key=lambda r: r["diff"], reverse=True)

    # --- What If You'd Done Nothing: GW1 XI held all season ---
    # A chip played in GW1 isn't replayed: the eleven and a normal captain only.
    actual_total = {eid: (rows[-1]["total_points"] or 0) for eid, rows in series.items()}
    donothing = []
    for r in _rows(conn.execute("""
        SELECT mp.entry_id,
               SUM(COALESCE(pev.event_points, 0) * MIN(mp.multiplier, 2)) AS pts
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        LEFT JOIN v_player_event_points pev
          ON pev.element = mp.element AND pev.event <= ?
        WHERE m.league_id = ? AND mp.event = 1 AND mp.multiplier > 0 AND mp.position <= 11
        GROUP BY mp.entry_id
    """, (event, league_id))):
        eid = r["entry_id"]
        n = _name(eid)
        dn = r["pts"] or 0
        donothing.append({"entry_id": eid, "entry_name": n[0], "player_name": n[1], "donothing": dn,
                          "actual": actual_total.get(eid, 0),
                          "diff": actual_total.get(eid, 0) - dn})
    donothing.sort(key=lambda r: r["donothing"], reverse=True)
    for i, r in enumerate(donothing, 1):
        r["dn_pos"] = i

    # --- Should've Kept Him: the let-go player who scored most afterwards ---
    # Driven off end-of-GW squads (manager_picks), not the transfer log, so
    # wildcard/free-hit churn doesn't double-count provisional moves. For each
    # player a manager owned, take the last GW they held him; if that's before
    # the current GW, tally the points he scored in the spell after.
    kept_best: dict[int, dict] = {}
    for r in _rows(conn.execute("""
        SELECT lo.entry_id, lo.element, lo.last_owned,
               SUM(COALESCE(pev.event_points, 0)) AS pts_after
        FROM (
            SELECT mp.entry_id, mp.element, MAX(mp.event) AS last_owned
            FROM manager_picks mp
            JOIN managers m ON m.entry_id = mp.entry_id
            WHERE m.league_id = ? AND mp.event <= ?
            GROUP BY mp.entry_id, mp.element
        ) lo
        JOIN v_player_event_points pev
          ON pev.element = lo.element AND pev.event > lo.last_owned AND pev.event <= ?
        WHERE lo.last_owned < ?
        GROUP BY lo.entry_id, lo.element
    """, (league_id, event, event, event))):
        eid = r["entry_id"]
        pa = r["pts_after"] or 0
        if pa > kept_best.get(eid, {"value": -1})["value"]:
            kept_best[eid] = {"element": r["element"], "value": pa,
                              "sold_gw": r["last_owned"]}
    should_kept = sorted(
        ({"entry_name": _name(eid)[0], "player_name": _name(eid)[1],
          "pick": elt_names.get(info["element"], "?"), "sold_gw": info["sold_gw"],
          "value": info["value"]} for eid, info in kept_best.items()),
        key=lambda r: r["value"], reverse=True)

    # --- Captain Regret: points missed vs always captaining your best player ---
    maxraw = {(r["entry_id"], r["event"]): (r["max_raw"] or 0) for r in _rows(conn.execute("""
        SELECT mp.entry_id, mp.event, MAX(COALESCE(pev.event_points, 0)) AS max_raw
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        LEFT JOIN v_player_event_points pev
          ON pev.element = mp.element AND pev.event = mp.event
        WHERE m.league_id = ? AND mp.event <= ? AND mp.multiplier > 0
        GROUP BY mp.entry_id, mp.event
    """, (league_id, event)))}
    regret_acc: dict[int, dict] = defaultdict(lambda: {"regret": 0, "perfect": 0, "actual": 0})
    captain_loss: dict[int, dict[int, float]] = defaultdict(dict)
    for r in _rows(conn.execute("""
        SELECT cp.entry_id, cp.event, cp.captain_raw_points AS craw
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
    """, (league_id, event))):
        mr = maxraw.get((r["entry_id"], r["event"]), 0)
        cr = r["craw"] or 0
        d = regret_acc[r["entry_id"]]
        d["regret"] += max(0, mr - cr)
        captain_loss[r["entry_id"]][r["event"]] = max(0, mr - cr)
        d["perfect"] += mr
        d["actual"] += cr
    captain_regret = sorted(
        ({"entry_name": _name(eid)[0], "player_name": _name(eid)[1],
          "regret": d["regret"], "perfect": d["perfect"], "actual": d["actual"]}
         for eid, d in regret_acc.items()), key=lambda r: r["regret"], reverse=True)
    # --- Title odds (shown in the leaderboard), and how they moved this week ---
    season_gws = conn.execute("SELECT MAX(id) AS m FROM gameweeks").fetchone()["m"] or event
    show_title_odds = TITLE_ODDS_FROM_GW <= event < season_gws
    drop: dict[int, float] = {}
    title_calls: list[dict] = []
    finish, now = None, {}
    if show_title_odds:
        record = _past_records(conn, [r["entry_id"] for r in leaderboard])

        def odds_inputs(ev: int) -> tuple:
            totals = {r["entry_id"]: r["total_points"] or 0 for r in _rows(conn.execute("""
                SELECT mg.entry_id, mg.total_points FROM manager_gameweeks mg
                JOIN managers m ON m.entry_id = mg.entry_id
                WHERE m.league_id = ? AND mg.event = ?
            """, (league_id, ev)))}
            losses = {eid: statistics.mean(weeks) for eid, by_ev in captain_loss.items()
                      if (weeks := [v for w, v in by_ev.items() if w <= ev])}
            return totals, losses, record

        def odds_after(ev: int) -> dict[int, dict]:
            totals, losses, record = odds_inputs(ev)
            # The table's own first place, so a tie at the top follows FPL's tie-break.
            first = leaderboard[0]["entry_id"] if ev == event and leaderboard else None
            if ev == event:     # the same sum upside down gives the bottom three
                down = _title_odds({e: -t for e, t in totals.items()}, ev, season_gws - ev,
                                   {e: -v for e, v in losses.items()}, {e: -v for e, v in record.items()})
                drop.update({e: o["top3"] for e, o in down.items()})
            return _title_odds(totals, ev, season_gws - ev, losses, record, first, places=ev == event)

        now, before = odds_after(event), odds_after(event - 1)
        finish = _finish(now, drop, leaderboard)
        title_calls = _title_calls(conn, league_id, event, leaderboard, odds_inputs,
                                   lambda ev: season_gws - ev)
        for r in leaderboard:
            o, b = now.get(r["entry_id"]), before.get(r["entry_id"])
            r["odds_win"] = o["win"] * 100 if o else None
            r["odds_top3"] = o["top3"] * 100 if o else None
            r["odds_pass"] = o["pass"] * 100 if o and o["pass"] is not None else None
            # Difference of the rounded figures, so it agrees with last week's page.
            r["odds_change"] = round(o["win"] * 100) - round(b["win"] * 100) if o and b else None

    captain_hindsight = [{"entry_name": r["entry_name"], "player_name": r["player_name"],
                          "value": r["regret"]} for r in captain_regret[:3]]

    # --- Doppelgangers: most similar squads (avg XI overlap over the season) ---
    xi_sets: dict[int, dict[int, set]] = defaultdict(dict)
    for r in _rows(conn.execute("""
        SELECT mp.entry_id, mp.event, mp.element
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        WHERE m.league_id = ? AND mp.event <= ? AND mp.multiplier > 0
          AND mp.position <= 11
    """, (league_id, event))):
        xi_sets[r["entry_id"]].setdefault(r["event"], set()).add(r["element"])
    doppel = []
    dop_ids = list(xi_sets.keys())
    for i in range(len(dop_ids)):
        for j in range(i + 1, len(dop_ids)):
            a, b = dop_ids[i], dop_ids[j]
            common = set(xi_sets[a]) & set(xi_sets[b])
            if not common:
                continue
            overlap = sum(len(xi_sets[a][ev] & xi_sets[b][ev]) for ev in common)
            doppel.append({"a": _name(a)[0], "b": _name(b)[0],
                           "overlap": round(overlap / (len(common) * 11) * 100, 1)})
    doppelgangers = sorted(doppel, key=lambda r: r["overlap"], reverse=True)[:5]
    face_off = _face_off(conn, event, manager_names)
    if face_off and now:    # chance that the first of each pair finishes the season above the other
        face_off["above"] = {f"{a}-{b}": round(50 * math.erfc(now[b]["z"] - now[a]["z"]))
                             for a in now for b in now if a < b}
    you_v_field = _you_v_field(conn, event, manager_names)

    # --- Head-to-Head Bullies: most lopsided rivalries ---
    bullies = []
    seen_pairs = set()
    for a in eids:
        for b, (w, _d, lo) in h2h_records[a].items():
            if (b, a) in seen_pairs:
                continue
            seen_pairs.add((a, b))
            if w > lo:
                bullies.append({"bully": _name(a)[0], "victim": _name(b)[0],
                                "w": w, "l": lo, "margin": w - lo})
            elif lo > w:
                bullies.append({"bully": _name(b)[0], "victim": _name(a)[0],
                                "w": lo, "l": w, "margin": lo - w})
    h2h_bullies = sorted(bullies, key=lambda r: r["margin"], reverse=True)[:5]

    # =====================================================================
    # DISRESPECT PACK 2 + ANALYTICS — Perfect You, Jinx, FOMO, Ghost XI,
    # Title Race, Rage Transfers, Decision Attribution, PAR, Squad Churn
    # =====================================================================

    ptypes = {r["id"]: r["element_type"]
              for r in _rows(conn.execute("SELECT id, element_type FROM players"))}
    pstat: dict[tuple[int, int], tuple[int, int]] = {}
    for r in _rows(conn.execute(
            "SELECT element, event, event_points, minutes "
            "FROM v_player_event_points WHERE event <= ?", (event,))):
        pstat[(r["element"], r["event"])] = (r["event_points"] or 0, r["minutes"] or 0)

    all_picks = _rows(conn.execute("""
        SELECT mp.entry_id, mp.event, mp.element, mp.multiplier, mp.position
        FROM manager_picks mp
        JOIN managers m ON m.entry_id = mp.entry_id
        WHERE m.league_id = ? AND mp.event <= ?
    """, (league_id, event)))
    squad15: dict[int, dict[int, list]] = defaultdict(dict)
    for r in all_picks:
        squad15[r["entry_id"]].setdefault(r["event"], []).append(
            (r["element"], r["multiplier"], r["position"]))

    bb_weeks = {(r["entry_id"], r["event"]) for r in chip_rows if r["chip"] == "bboost"}

    # --- The Perfect You + Ghost XI (one pass over every squad-week) ---
    sel_err_total: dict[int, int] = defaultdict(int)
    ghost_counts: dict[int, int] = defaultdict(int)
    squad_raw: dict[int, int] = defaultdict(int)       # season XI raw pts (incl BB bench)
    weekly_score: dict[int, dict[int, int]] = defaultdict(dict)  # XI-only raw, for PAR
    for eid, by_ev in squad15.items():
        for ev, picks in by_ev.items():
            xi_raw = 0
            bench_bb_pts = 0
            squad_tp = []
            for el, mult, pos in picks:
                pts, minutes = pstat.get((el, ev), (0, 0))
                squad_tp.append((ptypes.get(el, 4), pts))
                if mult > 0:
                    xi_raw += pts
                    if minutes == 0:
                        ghost_counts[eid] += 1
                    if pos > 11:
                        bench_bb_pts += pts   # only possible on a BB week
            squad_raw[eid] += xi_raw
            weekly_score[eid][ev] = xi_raw - bench_bb_pts
            if (eid, ev) in bb_weeks:
                continue   # all 15 counted: no selection error possible
            best = _best_xi_points(squad_tp)
            if best is not None:
                sel_err_total[eid] += max(0, best - xi_raw)

    perfect_you = []
    for eid, rows in series.items():
        n = _name(eid)
        actual = rows[-1]["total_points"] or 0
        hits = sum(r["event_transfers_cost"] or 0 for r in rows)
        cap = regret_acc[eid]["regret"] if eid in regret_acc else 0
        sel = sel_err_total.get(eid, 0)
        waste = sel + cap + hits
        perfect_you.append({
            "entry_id": eid, "entry_name": n[0], "player_name": n[1],
            "actual": actual, "sel": sel, "cap": cap, "hits": hits,
            "perfect": actual + waste, "waste": waste,
            "real_pos": real_pos.get(eid),
        })
    perfect_you.sort(key=lambda r: r["perfect"], reverse=True)
    for i, r in enumerate(perfect_you, 1):
        r["pos_change"] = (r["real_pos"] - i) if r["real_pos"] else None

    ghost_xi_top = sorted(
        ({"entry_name": _name(e)[0], "player_name": _name(e)[1], "value": v}
         for e, v in ghost_counts.items()),
        key=lambda r: r["value"], reverse=True)[:3]

    # --- The Jinx + Buy High Sell Low (squad-delta based, FH weeks skipped) ---
    owned = {eid: {ev: {el for el, _m, _p in picks} for ev, picks in by_ev.items()}
             for eid, by_ev in squad15.items()}

    # --- The Trendsetter + First to the Party ---
    trend_calls = _trendsetters(conn, event, owned, freehits)

    def _trend_rows(pred):
        rows = []
        for eid, cs in trend_calls.items():
            hits = [c for c in cs if pred(c)]
            if hits:
                n = _name(eid)
                rows.append({"entry_name": n[0], "player_name": n[1], "value": len(hits),
                             "gain": sum(c["ownership_peak"] - c["ownership_then"] for c in hits)})
        rows.sort(key=lambda r: (r["value"], r["gain"]), reverse=True)
        return rows[:3]

    trendsetter_top = _trend_rows(lambda c: True)
    first_mover_top = _trend_rows(lambda c: c["first_in_league"])

    jinx_rows = []
    fomo_rows = []
    for eid, by_ev in owned.items():
        fh = fh_gws.get(eid, set())
        n = _name(eid)

        jinx_total = 0
        worst = None
        buys = 0
        bought_form = 0.0
        delivered = 0.0
        for ev in sorted(by_ev):
            nxt = ev + 1
            if nxt in by_ev and ev not in fh and nxt not in fh:
                for el in by_ev[ev] - by_ev[nxt]:
                    pts = pstat.get((el, nxt), (0, 0))[0]
                    jinx_total += pts
                    if worst is None or pts > worst[2]:
                        worst = (el, nxt, pts)
            prev = ev - 1
            if prev in by_ev and ev not in fh and prev not in fh:
                for el in by_ev[ev] - by_ev[prev]:
                    pre_evs = range(max(1, ev - 3), ev)
                    post_evs = range(ev, min(event, ev + 2) + 1)
                    pre_avg = sum(pstat.get((el, g), (0, 0))[0] for g in pre_evs) / len(pre_evs)
                    post_avg = sum(pstat.get((el, g), (0, 0))[0] for g in post_evs) / len(post_evs)
                    buys += 1
                    bought_form += pre_avg
                    delivered += post_avg

        if worst:
            jinx_rows.append({
                "entry_name": n[0], "player_name": n[1], "value": jinx_total,
                "worst_pick": elt_names.get(worst[0], "?"),
                "worst_gw": worst[1], "worst_pts": worst[2],
            })
        if buys:
            fomo_rows.append({
                "entry_name": n[0], "player_name": n[1], "buys": buys,
                "bought_form": round(bought_form / buys, 1),
                "delivered": round(delivered / buys, 1),
                "value": round(bought_form - delivered, 1),
            })
    jinx_rows.sort(key=lambda r: r["value"], reverse=True)
    jinx_top = jinx_rows[:3]
    fomo_rows.sort(key=lambda r: r["value"], reverse=True)
    fomo_top = fomo_rows[:3]

    # --- Title Race / The Bottle Job (league-rank history) ---
    rank_hist: dict[int, list] = defaultdict(list)
    for r in season_table:
        rank_hist[r["entry_id"]].append((r["event"], r["tml_rank"]))
    title_race = []
    for eid, hist in rank_hist.items():
        hist.sort()
        ranks = [t for _ev, t in hist]
        n = _name(eid)
        final = real_pos.get(eid) or ranks[-1]
        title_race.append({
            "entry_name": n[0], "player_name": n[1],
            "weeks_first": sum(1 for t in ranks if t == 1),
            "weeks_top3": sum(1 for t in ranks if t <= 3),
            "peak": min(ranks), "final": final, "fall": final - min(ranks),
        })
    title_race.sort(key=lambda r: (-r["weeks_first"], -r["weeks_top3"], r["final"]))
    # A real bottle job led the league and didn't win; failing that, the
    # biggest fall from a top-3 peak.
    bottlers = [r for r in title_race if r["peak"] <= 3 and r["fall"] > 0]
    bottle_job = max(bottlers, key=lambda r: (r["weeks_first"], r["fall"])) if bottlers else None

    # --- Rage Transfers + Squad Churn (added to the Transfer Lab table) ---
    last_kick: dict[int, datetime] = {}
    for r in _rows(conn.execute(
            "SELECT event, MAX(kickoff_time) AS k FROM fixtures "
            "WHERE event IS NOT NULL AND kickoff_time IS NOT NULL GROUP BY event")):
        try:
            last_kick[r["event"]] = datetime.fromisoformat(r["k"].replace("Z", "+00:00"))
        except (TypeError, ValueError):
            pass

    rage_counts: dict[int, list[int]] = defaultdict(lambda: [0, 0])   # [rage, total]
    for r in _rows(conn.execute("""
        SELECT mt.entry_id, mt.event, mt.time
        FROM v_real_transfers mt
        JOIN managers m ON m.entry_id = mt.entry_id
        WHERE m.league_id = ? AND mt.event <= ?
    """, (league_id, event))):
        rc = rage_counts[r["entry_id"]]
        rc[1] += 1
        prev_end = last_kick.get(r["event"] - 1)
        if prev_end is None or not r["time"]:
            continue
        try:
            t = datetime.fromisoformat(r["time"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if t <= prev_end + RAGE_WINDOW:
            rc[0] += 1

    players_used = {eid: len(set().union(*by_ev.values()))
                    for eid, by_ev in owned.items() if by_ev}
    for r in transfer_lab:
        rage, tot = rage_counts.get(r["entry_id"], [0, 0])
        r["rage_pct"] = round(100 * rage / tot) if tot else 0
        r["players_used"] = players_used.get(r["entry_id"], 0)

    churn_corr = None
    pairs = [(players_used[eid], real_pos[eid]) for eid in players_used if eid in real_pos]
    if len(pairs) >= 3:
        try:
            churn_corr = round(statistics.correlation(
                [float(p[0]) for p in pairs], [float(p[1]) for p in pairs]), 2)
        except statistics.StatisticsError:
            churn_corr = None

    # --- Decision Attribution: total = XI raw + captaincy extra − hits ---
    cap_extra = {r["entry_id"]: r["extra"] or 0 for r in _rows(conn.execute("""
        SELECT cp.entry_id,
               SUM(cp.captain_effective_points - cp.captain_raw_points) AS extra
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
        GROUP BY cp.entry_id
    """, (league_id, event)))}

    attribution = []
    for eid, rows in series.items():
        n = _name(eid)
        hits = sum(r["event_transfers_cost"] or 0 for r in rows)
        attribution.append({
            "entry_name": n[0], "player_name": n[1],
            "squad": squad_raw.get(eid, 0), "captaincy": cap_extra.get(eid, 0),
            "hits": hits, "total": rows[-1]["total_points"] or 0,
        })
    nmgr = len(attribution) or 1
    base_squad = sum(r["squad"] for r in attribution) / nmgr
    base_cap = sum(r["captaincy"] for r in attribution) / nmgr
    base_hits = sum(r["hits"] for r in attribution) / nmgr
    attribution_base = {"squad": round(base_squad), "cap": round(base_cap),
                        "hits": round(base_hits),
                        "total": round(base_squad + base_cap - base_hits)}
    for r in attribution:
        r["squad_d"] = round(r["squad"] - base_squad)
        r["cap_d"] = round(r["captaincy"] - base_cap)
        r["hits_d"] = round(base_hits - r["hits"])   # fewer hits than average = positive
        r["recon"] = r["squad"] + r["captaincy"] - r["hits"]
    attribution.sort(key=lambda r: r["total"], reverse=True)

    # --- PAR: Points Above Replacement vs the league's template XI ---
    own_by_ev: dict[int, list] = defaultdict(list)
    for r in _rows(conn.execute(
            "SELECT event, element, starters, captains "
            "FROM v_ownership_event WHERE event <= ?", (event,))):
        own_by_ev[r["event"]].append(r)

    cap_raw_ev = {(r["entry_id"], r["event"]): r["captain_raw_points"] or 0
                  for r in _rows(conn.execute("""
        SELECT cp.entry_id, cp.event, cp.captain_raw_points
        FROM v_captain_points cp
        JOIN managers m ON m.entry_id = cp.entry_id
        WHERE m.league_id = ? AND cp.event <= ?
    """, (league_id, event)))}

    template_total = 0
    template_by_ev: dict[int, int] = {}
    for ev, own_rows in own_by_ev.items():
        cands: dict[int, list] = {1: [], 2: [], 3: [], 4: []}
        for r in own_rows:
            t = ptypes.get(r["element"])
            if t in cands:
                cands[t].append((r["starters"] or 0, r["element"]))
        for v in cands.values():
            v.sort(reverse=True)
        best_own = None
        best_sel = None
        for d, m_, f in FORMATIONS:
            if not cands[1] or len(cands[2]) < d or len(cands[3]) < m_ or len(cands[4]) < f:
                continue
            own_sum = (cands[1][0][0] + sum(s for s, _e in cands[2][:d])
                       + sum(s for s, _e in cands[3][:m_])
                       + sum(s for s, _e in cands[4][:f]))
            if best_own is None or own_sum > best_own:
                best_own = own_sum
                best_sel = ([cands[1][0][1]] + [e for _s, e in cands[2][:d]]
                            + [e for _s, e in cands[3][:m_]]
                            + [e for _s, e in cands[4][:f]])
        if not best_sel:
            continue
        tpl = sum(pstat.get((el, ev), (0, 0))[0] for el in best_sel)
        most_cap = max(own_rows, key=lambda r: (r["captains"] or 0, r["starters"] or 0))
        tpl += pstat.get((most_cap["element"], ev), (0, 0))[0]
        template_by_ev[ev] = tpl
        template_total += tpl

    par_table = []
    for eid in series:
        n = _name(eid)
        mine = sum(weekly_score.get(eid, {}).get(ev, 0) + cap_raw_ev.get((eid, ev), 0)
                   for ev in template_by_ev)
        par_table.append({"entry_name": n[0], "player_name": n[1],
                          "score": mine, "par": mine - template_total})
    par_table.sort(key=lambda r: r["par"], reverse=True)

    # =====================================================================
    # THE WEEK IN WORDS — deterministic editorial narrative.
    # Seeded per (league, GW) so the same report always renders the same
    # prose, but each gameweek draws different phrasings from the banks.
    # =====================================================================
    rng = random.Random(league_id * 100 + event)

    def _esc(s) -> str:
        return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    def _b(s) -> str:
        return f"<strong>{_esc(s)}</strong>"

    disgraces: list[str] = []
    shockers: list[str] = []
    nerd: list[str] = []

    # --- Disgraces ---
    if len(gw_points_sorted) >= 2:
        worst_w = gw_points_sorted[-1]
        gap = round((gw_avg or 0) - (worst_w["points"] or 0))
        pts_s = f"{worst_w['points']} points"
        disgraces.append(rng.choice([
            f"The wooden spoon goes to {_b(worst_w['entry_name'])} ({_esc(worst_w['player_name'])}), whose {_b(pts_s)} landed {gap} below the league average. Frame it.",
            f"Somebody had to finish last, and {_b(worst_w['entry_name'])} volunteered enthusiastically: {_b(pts_s)}, a full {gap} under par.",
            f"{_b(worst_w['entry_name'])} propped up the entire gameweek with {_b(pts_s)} — {gap} short of average and somehow legal.",
        ]))

    if len(captains) >= 2:
        wc_w, bc_w = captains[-1], captains[0]
        if (wc_w["captain_effective_points"] or 0) <= 6:
            disgraces.append(rng.choice([
                f"{_b(wc_w['entry_name'])} handed the armband to {_esc(wc_w['captain_name'])} for a princely {_b(wc_w['captain_effective_points'])} points, while {_esc(bc_w['entry_name'])} was banking {bc_w['captain_effective_points']} from {_esc(bc_w['captain_name'])}.",
                f"Captaincy masterclass from {_b(wc_w['entry_name'])}: {_esc(wc_w['captain_name'])} returned {_b(wc_w['captain_effective_points'])}. For reference, {_esc(bc_w['entry_name'])}'s {_esc(bc_w['captain_name'])} managed {bc_w['captain_effective_points']}.",
            ]))

    bench_w = max(leaderboard, key=lambda r: r["points_on_bench"] or 0, default=None)
    if bench_w and (bench_w["points_on_bench"] or 0) >= 10:
        disgraces.append(rng.choice([
            f"{_b(bench_w['entry_name'])} left {_b(bench_w['points_on_bench'])} points warming the bench — selection by coin toss, presumably.",
            f"Meanwhile {_b(bench_w['entry_name'])}'s bench outdid itself: {_b(bench_w['points_on_bench'])} points watching from the sidelines.",
        ]))

    burned = [r for r in leaderboard
              if (r["event_transfers_cost"] or 0) > 0 and (r["transfer_net"] or 0) < 0]
    if burned:
        hit_w = min(burned, key=lambda r: r["transfer_net"])
        disgraces.append(rng.choice([
            f"{_b(hit_w['entry_name'])} paid {hit_w['event_transfers_cost']} points in hits for the privilege of losing {_b(abs(hit_w['transfer_net']))} more — premium-rate self-sabotage.",
            f"Special mention to {_b(hit_w['entry_name'])}, who took a -{hit_w['event_transfers_cost']} hit and still came out {_b(abs(hit_w['transfer_net']))} points worse off on transfers.",
        ]))

    if sliding_doors:
        sd_w = sliding_doors[-1]
        if sd_w["diff"] <= -5:
            disgraces.append(
                f"And the Sliding Doors award: had {_b(sd_w['entry_name'])} simply gone on holiday this week, last week's team would have scored {sd_w['standpat']} — instead the meddling produced {sd_w['actual']}. That's {_b(abs(sd_w['diff']))} points of pure activity tax.")

    ghosts_week: dict[int, int] = {}
    for g_eid, g_by_ev in squad15.items():
        g = sum(1 for el, m_, _p in (g_by_ev.get(event) or [])
                if m_ > 0 and pstat.get((el, event), (0, 0))[1] == 0)
        if g:
            ghosts_week[g_eid] = g
    if ghosts_week:
        g_eid, g_n = max(ghosts_week.items(), key=lambda kv: kv[1])
        if g_n >= 2:
            disgraces.append(
                f"{_b(_name(g_eid)[0])} fielded {_b(g_n)} players who recorded zero minutes. Bold strategy: you can't blank if you never play.")

    # --- Shockers ---
    if gw_points_sorted:
        top_w = gw_points_sorted[0]
        margin = (top_w["points"] or 0) - ((gw_points_sorted[1]["points"] or 0)
                                           if len(gw_points_sorted) > 1 else 0)
        if margin >= 5:
            shockers.append(rng.choice([
                f"{_b(top_w['entry_name'])} ({_esc(top_w['player_name'])}) ran away with the week: {_b(top_w['points'])} points, {margin} clear of the field.",
                f"No contest at the top — {_b(top_w['entry_name'])} posted {_b(top_w['points'])}, daylight second ({margin} back).",
            ]))
        else:
            shockers.append(
                f"{_b(top_w['entry_name'])} took Manager of the Week with {_b(top_w['points'])} points.")

    if gw_stats.get("new_leader"):
        nl = gw_stats["new_leader"]
        shockers.append(
            f"There's a new name on the perch: {_b(nl['entry_name'])} seizes top spot, up from {_ordinal(nl['from_pos'])}.")

    riser = gw_stats.get("biggest_riser")
    if riser and (riser.get("movement") or 0) >= 3:
        shockers.append(
            f"{_b(riser['entry_name'])} rocketed {_b(riser['movement'])} places up the table.")

    bt = gw_stats.get("best_transfer")
    if bt and (bt.get("net") or 0) >= 8:
        shockers.append(rng.choice([
            f"Transfer of the week: {_b(bt['entry_name'])} swapped {_esc(bt['sold'])} for {_esc(bt['bought'])} and pocketed {_b('+' + str(bt['net']))}.",
            f"{_b(bt['entry_name'])} saw the future, buying {_esc(bt['bought'])} for {_esc(bt['sold'])} — a {_b('+' + str(bt['net']))} stroke of genius.",
        ]))

    week_chips = [c for c in chip_detail if c["event"] == event]
    for c in sorted(week_chips, key=lambda r: r["points"], reverse=True)[:2]:
        if c["points"] >= 8:
            shockers.append(
                f"{_b(c['entry_name'])} cashed the {c['chip_label']} for {_b(c['points'])} points.")
        elif c["points"] <= 2:
            shockers.append(
                f"{_b(c['entry_name'])} burned the {c['chip_label']} for a grand total of {_b(c['points'])}. Worth the wait.")

    week_starters = {r["element"]: (r["starters"] or 0) for r in own_by_ev.get(event, [])}
    solo_best = None
    for s_eid, s_by_ev in squad15.items():
        for el, m_, _p in (s_by_ev.get(event) or []):
            if m_ > 0 and week_starters.get(el) == 1:
                p = pstat.get((el, event), (0, 0))[0]
                if solo_best is None or p > solo_best[2]:
                    solo_best = (s_eid, el, p)
    if solo_best and solo_best[2] >= 10:
        shockers.append(
            f"Differential of the week: {_b(_name(solo_best[0])[0])} was the only manager starting {_esc(elt_names.get(solo_best[1], '?'))}, who duly hauled {_b(solo_best[2])}.")

    # --- Nerd corner ---
    if fpl_avg is not None and gw_avg is not None:
        diff = gw_avg - fpl_avg
        if diff >= 2:
            nerd.append(
                f"Collectively respectable: the league averaged {_b('%.1f' % gw_avg)}, {('%+.0f' % diff)} against the global FPL average of {fpl_avg}.")
        elif diff <= -2:
            nerd.append(
                f"The league averaged {_b('%.1f' % gw_avg)} this week — {('%.0f' % abs(diff))} points {_b('below')} the global FPL average. Eleven million casuals would like a word.")
        else:
            nerd.append(
                f"The league averaged {_b('%.1f' % gw_avg)}, dead level with the rest of the world ({fpl_avg}).")

    tpl_week = template_by_ev.get(event)
    if tpl_week:
        beat = sum(1 for t_eid in series
                   if weekly_score.get(t_eid, {}).get(event, 0)
                   + cap_raw_ev.get((t_eid, event), 0) > tpl_week)
        if beat == 0:
            nerd.append(
                f"The league's template XI would have scored {_b(tpl_week)} this week. Number of managers who beat it: {_b('zero')}. Original thinking remains overrated.")
        else:
            nerd.append(
                f"The template XI benchmark scored {_b(tpl_week)} this week; only {_b(beat)} of {mgr_count} managers beat the autopilot.")

    dc_week_el = {r["element"]: r["def_con"] or 0 for r in _rows(conn.execute(
        "SELECT element, def_con FROM v_player_event_points WHERE event = ?", (event,)))}
    dc_week_mgr: dict[int, int] = defaultdict(int)
    for d_eid, d_by_ev in squad15.items():
        for el, m_, _p in (d_by_ev.get(event) or []):
            if m_ > 0:
                dc_week_mgr[d_eid] += defcon_points(ptypes.get(el, 4), dc_week_el.get(el, 0))
    if dc_week_mgr:
        d_eid, d_v = max(dc_week_mgr.items(), key=lambda kv: kv[1])
        if d_v >= 6:
            nerd.append(
                f"Park-the-bus report: {_b(_name(d_eid)[0])}'s XI ground out {_b(d_v)} DefCon points, the week's high. Beautiful? No. Points? Yes.")

    if event >= 5 and luckiest:
        lk = luckiest[0]
        if (lk.get("diff") or 0) > 0:
            nerd.append(
                f"The xPts model maintains that {_b(lk['entry_name'])} is the league's luckiest manager, {_b('%.0f' % lk['luck'])} points luckier than the average of us. Regression is patient.")

    narrative = [p for p in (
        {"label": "The Disgraces", "color": "var(--red)", "html": " ".join(disgraces)},
        {"label": "The Shockers", "color": "var(--strong)", "html": " ".join(shockers)},
        {"label": "The Nerd Corner", "color": "var(--green)", "html": " ".join(nerd)},
    ) if p["html"]]

    # --- Structured facts for the optional LLM-written narrative ---
    # Same signals as the deterministic prose above, as machine-readable JSON.
    facts: dict = {
        "gameweek": event, "managers": mgr_count,
        "league_average": round(gw_avg, 1) if gw_avg is not None else None,
        "fpl_average": fpl_avg,
    }
    if gw_points_sorted:
        worst = gw_points_sorted[-1]
        facts["wooden_spoon"] = {
            "team": worst["entry_name"], "manager": worst["player_name"],
            "points": worst["points"],
            "below_average": round((gw_avg or 0) - (worst["points"] or 0))}
        top = gw_points_sorted[0]
        facts["manager_of_the_week"] = {
            "team": top["entry_name"], "manager": top["player_name"],
            "points": top["points"],
            "margin_over_second": (top["points"] or 0)
            - ((gw_points_sorted[1]["points"] or 0) if len(gw_points_sorted) > 1 else 0)}
    if captains:
        bc, wcp = captains[0], captains[-1]
        facts["best_captain"] = {
            "team": bc["entry_name"], "manager": bc["player_name"],
            "captain": bc["captain_name"], "points": bc["captain_effective_points"]}
        if (wcp["captain_effective_points"] or 0) <= 6:
            facts["worst_captain"] = {
                "team": wcp["entry_name"], "manager": wcp["player_name"],
                "captain": wcp["captain_name"], "points": wcp["captain_effective_points"]}
    if bench_w and (bench_w["points_on_bench"] or 0) >= 8:
        facts["bench_disaster"] = {
            "team": bench_w["entry_name"], "manager": bench_w["player_name"],
            "bench_points": bench_w["points_on_bench"]}
    if burned:
        hw = min(burned, key=lambda r: r["transfer_net"])
        facts["worst_hit"] = {
            "team": hw["entry_name"], "manager": hw["player_name"],
            "hit_cost": hw["event_transfers_cost"], "net_transfer_points": hw["transfer_net"]}
    if sliding_doors and sliding_doors[-1]["diff"] <= -5:
        sd = sliding_doors[-1]
        facts["sliding_doors"] = {
            "team": sd["entry_name"], "manager": sd["player_name"],
            "stand_pat_points": sd["standpat"], "actual_points": sd["actual"],
            "points_lost": abs(sd["diff"])}
    if ghosts_week:
        ge, gn = max(ghosts_week.items(), key=lambda kv: kv[1])
        if gn >= 2:
            facts["ghost_xi"] = {"team": _name(ge)[0], "manager": _name(ge)[1],
                                 "zero_minute_starters": gn}
    if gw_stats.get("new_leader"):
        nl = gw_stats["new_leader"]
        facts["new_leader"] = {"team": nl["entry_name"], "from_position": nl["from_pos"]}
    rs = gw_stats.get("biggest_riser")
    if rs and (rs.get("movement") or 0) >= 3:
        facts["biggest_riser"] = {"team": rs["entry_name"], "places_climbed": rs["movement"]}
    bt2 = gw_stats.get("best_transfer")
    if bt2 and (bt2.get("net") or 0) >= 8:
        facts["transfer_of_the_week"] = {
            "team": bt2["entry_name"], "bought": bt2["bought"],
            "sold": bt2["sold"], "net_points": bt2["net"]}
    if week_chips:
        facts["chips_played"] = [
            {"team": c["entry_name"], "manager": c["player_name"],
             "chip": c["chip_label"], "points": c["points"]} for c in week_chips]
    if solo_best and solo_best[2] >= 10:
        facts["differential_of_the_week"] = {
            "team": _name(solo_best[0])[0],
            "player": elt_names.get(solo_best[1], "?"), "points": solo_best[2]}
    if tpl_week:
        beat_n = sum(1 for te in series
                     if weekly_score.get(te, {}).get(event, 0)
                     + cap_raw_ev.get((te, event), 0) > tpl_week)
        facts["template_benchmark"] = {
            "points": tpl_week, "managers_who_beat_it": beat_n, "total_managers": mgr_count}
    if dc_week_mgr:
        de, dv = max(dc_week_mgr.items(), key=lambda kv: kv[1])
        if dv >= 6:
            facts["defcon_high"] = {"team": _name(de)[0], "manager": _name(de)[1],
                                    "defcon_points": dv}
    if event >= 5 and luckiest and (luckiest[0].get("luck") or 0) > 0:
        facts["luckiest_manager"] = {
            "team": luckiest[0]["entry_name"], "xpts_overperformance": luckiest[0]["diff"],
            "above_league_average_luck": luckiest[0]["luck"]}

    # --- Season state: standings, title race, momentum, running storylines ---
    # The context that lets a narrator keep a thread going week to week.
    total_gws = (conn.execute("SELECT MAX(id) AS m FROM gameweeks").fetchone()["m"]
                 or event)
    tr_weeks = {r["entry_name"]: r["weeks_first"] for r in title_race}
    ghost_tally: dict[int, int] = defaultdict(int)
    for g2_eid, g2_by_ev in squad15.items():
        for ev2, picks in g2_by_ev.items():
            for el, m_, _p in picks:
                if m_ > 0 and pstat.get((el, ev2), (0, 0))[1] == 0:
                    ghost_tally[g2_eid] += 1
    if leaderboard:
        leader = leaderboard[0]
        lead_total = leader["total_points"] or 0
        second_total = (leaderboard[1]["total_points"] or 0) if len(leaderboard) > 1 else lead_total
        form_sorted = sorted(leaderboard, key=lambda r: r["form"] or 0, reverse=True)
        howlers = sorted(captaincy_standings, key=lambda r: r["blanks"], reverse=True)
        ghosts_ranked = sorted(ghost_tally.items(), key=lambda kv: kv[1], reverse=True)
        most_top = max(title_race, key=lambda r: r["weeks_first"]) if title_race else None
        facts["season"] = {
            "gameweeks_played": event,
            "gameweeks_remaining": max(0, total_gws - event),
            "standings_top": [
                {"pos": r["pos"], "team": r["entry_name"], "manager": r["player_name"],
                 "total": r["total_points"], "gap_to_first": lead_total - (r["total_points"] or 0)}
                for r in leaderboard[:6]],
            "bottom": [
                {"pos": r["pos"], "team": r["entry_name"], "total": r["total_points"]}
                for r in leaderboard[-2:]],
            "leader": {"team": leader["entry_name"], "manager": leader["player_name"],
                       "lead_over_second": lead_total - second_total,
                       "weeks_on_top": tr_weeks.get(leader["entry_name"], 0)},
            "title_odds": [
                {"team": r["entry_name"], "manager": r["player_name"],
                 "win_pct": round(r["odds_win"]), "top3_pct": round(r["odds_top3"]),
                 "win_pct_change": r["odds_change"],
                 "finishes_above_leader_pct": (None if r["odds_pass"] is None
                                               else round(r["odds_pass"]))}
                for r in sorted(leaderboard, key=lambda r: -(r["odds_win"] or 0))[:6]
            ] if show_title_odds else None,
            "title_race_chasers": [
                {"team": r["entry_name"], "gap": lead_total - (r["total_points"] or 0)}
                for r in leaderboard[1:6] if (lead_total - (r["total_points"] or 0)) <= 25],
            "form_hottest": [{"team": r["entry_name"], "last5": r["form"]}
                             for r in form_sorted[:2]],
            "form_coldest": [{"team": r["entry_name"], "last5": r["form"]}
                             for r in form_sorted[-2:]],
            "running_storylines": {
                "luckiest_all_season": ({"team": luckiest[0]["entry_name"],
                                         "xpts_over": round(luckiest[0]["diff"])}
                                        if luckiest else None),
                "captaincy_howlers": [{"team": r["entry_name"], "blank_weeks": r["blanks"]}
                                      for r in howlers[:2] if r["blanks"] >= 2],
                "ghost_offenders": [{"team": _name(eid)[0], "ghost_starts": n}
                                    for eid, n in ghosts_ranked[:2] if n >= 3],
                "trendsetters": [
                    {"team": _name(eid)[0], "manager": _name(eid)[1],
                     "early_calls": len(cs),
                     "first_in_league": sum(1 for c in cs if c["first_in_league"]),
                     "best_call": {"player": elt_names.get(cs[0]["element"]),
                                   "bought_gw": cs[0]["bought_gw"],
                                   "ownership_then_pct": cs[0]["ownership_then"],
                                   "ownership_peak_pct": cs[0]["ownership_peak"]}}
                    for eid, cs in sorted(
                        trend_calls.items(), reverse=True,
                        key=lambda kv: (len(kv[1]), sum(c["ownership_peak"] - c["ownership_then"]
                                                        for c in kv[1])))[:3]
                    if cs],
                # Players in each current squad that the manager bought before
                # they were popular: credit, not template, whatever they are now.
                "early_calls_in_squad": {
                    _name(eid)[0]: [
                        f"{elt_names.get(c['element'])} (GW{c['bought_gw']}, "
                        f"{c['ownership_then']:.0f}% then, {c['ownership_peak']:.0f}% peak"
                        + (", first in league" if c["first_in_league"] else "")
                        + (f", {c['bought_same_week']} others bought same week"
                           if c["bought_same_week"] else "") + ")"
                        for c in cs if c["still_owned"]]
                    for eid, cs in trend_calls.items()
                    if any(c["still_owned"] for c in cs)},
                "most_weeks_on_top": ({"team": most_top["entry_name"],
                                       "weeks": most_top["weeks_first"]}
                                      if most_top and most_top["weeks_first"] else None),
            },
        }

    # --- Same-week-last-season comparison (dormant until a prev DB is given) ---
    last_season = None
    prev = _prev_season_stats(prev_db, league_id, event) if prev_db else None
    if prev:
        # Some seasons simply score more, so a fair comparison takes that off everyone.
        world = _world_total(conn, event)
        rise = world - prev["world"] if world and prev["world"] else None
        rows = []
        for r in leaderboard:
            pe = (prev["totals"].get(f"id:{r['entry_id']}")
                  or prev["totals"].get(manager_key(r["player_name"])))
            if pe:
                rows.append({
                    "team": r["entry_name"], "manager": r["player_name"],
                    "this_total": r["total_points"], "last_total": pe["total"],
                    "delta": (r["total_points"] or 0) - (pe["total"] or 0),
                    "fair": None if rise is None else (r["total_points"] or 0) - (pe["total"] or 0) - rise,
                    "this_rank": r["pos"], "last_rank": pe["rank"]})
        last_season = {
            "league_avg_now": round(gw_avg, 1) if gw_avg is not None else None,
            "league_avg_last": prev["league_avg"],
            "leader_last": prev["leader"],
            "managers": rows,
            "rise": rise,
            "ahead": sum((r["fair"] or 0) > 0 for r in rows),
        }
        if "season" in facts:
            facts["season"]["last_year"] = {
                "league_avg_last": prev["league_avg"],
                "leader_last": prev["leader"],
                "world_average_rise": rise,     # "fair" has this taken off; quote that one
                "biggest_improvers": sorted(rows, key=lambda r: r["delta"], reverse=True)[:3],
                "biggest_decliners": sorted(rows, key=lambda r: r["delta"])[:3],
            }

    race = _race(series, leaderboard, event)
    race_ids = [r["entry_id"] for r in leaderboard]
    weekend = _weekend(conn, league_id, series, leaderboard, event)
    ids_by_team = {r["entry_name"]: r["entry_id"] for r in leaderboard}

    def column(rows, field):
        return {r.get("entry_id") or ids_by_team.get(r["entry_name"]): r[field] for r in rows}

    stand = _stand([
        ("Total points", "points", column(leaderboard, "total_points"), True),
        ("Captain points", "captain points", column(leaderboard, "season_captain_pts"), True),
        ("Expected points", "expected points", column(xpts_leaderboard, "total_xpts"), True),
        ("Transfers, net of hits", "transfers", column(transfer_lab, "net"), True),
        ("Beating your GW1 team", "improving on your GW1 team", column(donothing, "diff"), True),
        ("Defensive contribution", "defensive points", column(park_bus_table, "value"), True),
        ("Points left on the table", "not wasting points", column(perfect_you, "waste"), False),
        ("Steady weekly scores", "steady scoring", column(consistency, "std"), False),
        ("Last-minute transfers, %", "", column(transfer_lab, "last_minute_pct"), None),
    ], leaderboard) if event >= 4 else []
    blanks: dict[int, list[bool]] = defaultdict(list)
    for r in _rows(conn.execute("""
            SELECT cp.entry_id, cp.captain_raw_points AS pts FROM v_captain_points cp
            JOIN managers m ON m.entry_id = cp.entry_id
            WHERE m.league_id = ? AND cp.event <= ? ORDER BY cp.event""", (league_id, event))):
        blanks[r["entry_id"]].append((r["pts"] or 0) <= 3)
    multiverse = _multiverse(leaderboard, {
        "xpts": xpts_leaderboard, "captain": captaincy_standings,
        "nothing": donothing, "perfect": perfect_you})
    chips_left = _chips_left(conn, leaderboard, event, season_gws)

    active = {e: series[e] for e in race_ids if series.get(e)}
    squads = _squads(conn, league_id, event)
    web_names = {r["id"]: r["web_name"] for r in _rows(conn.execute("SELECT id, web_name FROM players"))}
    kept_by_team = {r["entry_name"]: r for r in should_kept}
    fixing = _fixing(conn, league_id, event)
    if fixing and prev_db and Path(prev_db).exists():
        try:
            old = sqlite3.connect(prev_db)
            old.row_factory = sqlite3.Row
            old_league = resolve_prev_league(old, league_id)
            fixing["last"] = _fixing(old, old_league, 38) if old_league else None
            old.close()
        except sqlite3.Error:
            pass
    me = _me_cards(active, leaderboard, stand, chips_left, {
        "donothing": {r["entry_name"]: r for r in donothing},
        "perfect": {r["entry_name"]: r for r in perfect_you},
        "kept": kept_by_team}, blanks)

    chop = _chop(active, leaderboard, event, season_gws) if season == CHOP_SEASON else None
    if chop and event < season_gws:
        chop["safe"] = _safe_line(conn, prev_db, league_id, active, event, chop["standing"])

    return {
        "me": me,
        "who_had": _who_had(conn, league_id, event, leaderboard),
        "still_going": _still_going(conn, active, leaderboard, event, blanks),
        "drop_zone": _drop_zone(drop, leaderboard),
        "fixing": fixing,
        "title_calls": title_calls,
        "shape": _shape(conn, league_id, event, leaderboard),
        "originals": _originals(squads, leaderboard, web_names) if event >= 2 else [],
        "rare": _rare(conn, league_id, event, leaderboard),
        "line_up": _line_up(conn, prev_db, league_id, event, leaderboard),
        "honours": _honours(conn, leaderboard),
        "wrap": _wrap(conn, squads, active, leaderboard, event, season_gws, web_names, kept_by_team,
                      {r["team"]: r for r in (last_season or {}).get("managers", [])}, blanks),
        "watch": _watch(conn, leaderboard, event) if show_crystal else None,
        "stand": stand,
        "weekend": weekend,
        "form_book": _form_book(active, leaderboard, event),
        "chop": chop,
        "finish": finish,
        "split": _split(conn, league_id, event, leaderboard),
        "race": race,
        "multiverse": multiverse,
        "chips_left": chips_left,
        "share": _share_text(leaderboard, race, event, season_gws, gw_avg, fpl_avg),
        "last_season": last_season,
        "benchmark": _benchmark_block(prev_db, league_id, season or "",
                                      event, leaderboard),
        "event": event,
        "league_id": league_id,
        "league_name": league_name,
        "mgr_count": mgr_count,
        "gw_avg": gw_avg,
        "fpl_avg": fpl_avg,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "num_form_gws": num_form_gws,
        # Hall of Fame
        "top_overall": top_overall,
        "motw": motw,
        "wheeler": wheeler,
        "most_valuable": most_valuable,
        "hot_streak": hot_streak,
        "teachers_pet": teachers_pet,
        "balls_of_steel": balls_of_steel,
        # Hall of Shame
        "bottom_overall": bottom_overall,
        "rogue": rogue,
        "least_valuable": least_valuable,
        "cold_streak": cold_streak,
        "lost_dressing_room": lost_dressing_room,
        "balls_of_cotton": balls_of_cotton,
        # Leaderboard
        "leaderboard": leaderboard,
        "show_title_odds": show_title_odds,
        # GW Review
        "top_scorers": top_scorers,
        "most_captained": most_captained,
        "total_mgrs": mgr_count or 1,
        "gw_stats": gw_stats,
        # Transfers
        "transfers": transfers,
        "transfer_ticker": transfer_ticker,
        # Captains
        "captains": captains,
        "captain_avg": captain_avg,
        "season_captains": season_captains,
        "all_captain_totals": all_captain_totals,
        # GW Breakdown
        "gw_breakdown": gw_breakdown,
        # Chip Usage
        "chip_summary": chip_summary,
        "chip_types": chip_types,
        "chip_labels": chip_labels,
        "chip_detail": chip_detail,
        "chip_top5": chip_top5,
        # Wildcard Maestro
        "wc_maestro": wc_maestro,
        # Manager of the Month
        "monthly_winners": monthly_winners,
        # Scout Report
        "scout_over": scout_over,
        "scout_under": scout_under,
        "scout_season": scout_season,
        # xPts
        "xpts_leaderboard": xpts_leaderboard,
        "luckiest": luckiest,
        "unluckiest": unluckiest,
        # Season table (per-manager per-GW with TML rank)
        "season_table": season_table,
        "season_table_first": season_table_first,
        # --- Extended stats ---
        # Hall of Records (awards)
        "mr_reliable": mr_reliable,
        "rollercoaster": rollercoaster,
        "magnum_opus": magnum_opus,
        "the_stinker": the_stinker,
        "bench_disaster": bench_disaster,
        "hit_merchant": hit_merchant,
        "scrooge": scrooge,
        "tinkerman": tinkerman,
        "set_and_forget": set_and_forget,
        "mr_template": mr_template,
        "the_hipster": the_hipster,
        "trendsetter_top": trendsetter_top,
        "first_mover_top": first_mover_top,
        "lone_wolf": lone_wolf,
        "ride_or_die": ride_or_die,
        "captain_marvel": captain_marvel,
        "captain_calamity": captain_calamity,
        "park_the_bus": park_the_bus,
        # By the Numbers (tables)
        "consistency": consistency,
        "rank_traj": rank_traj,
        "transfer_lab": transfer_lab,
        "squad_style": squad_style,
        # Defensive Contributions
        "defcon_leaders": defcon_leaders,
        "park_bus_table": park_bus_table,
        "has_defcon": has_defcon,
        # Alternative tables
        "captaincy_standings": captaincy_standings,
        "nohits": nohits,
        # Head-to-Head
        "h2h_summary": h2h_summary,
        "h2h_matrix": h2h_matrix,
        "h2h_labels": h2h_labels,
        # Around the league
        "league_darling": league_darling,
        "got_away": got_away,
        "filthiest": filthiest,
        "bandwagon": bandwagon,
        "emperors": emperors,
        # Forward-looking / counterfactual / rivalry
        "show_crystal": show_crystal,
        "crystal_ball": crystal_ball,
        "next_event": event + 1,
        "attack_leaders": attack_leaders,
        "entertainers": entertainers,
        "sliding_doors": sliding_doors,
        "donothing": donothing,
        "should_kept": should_kept,
        "captain_regret": captain_regret,
        "captain_hindsight": captain_hindsight,
        "doppelgangers": doppelgangers,
        "face_off": face_off,
        "you_v_field": you_v_field,
        "h2h_bullies": h2h_bullies,
        # Disrespect pack 2 + analytics
        "perfect_you": perfect_you,
        "ghost_xi_top": ghost_xi_top,
        "jinx_rows": jinx_rows,
        "jinx_top": jinx_top,
        "fomo_rows": fomo_rows,
        "fomo_top": fomo_top,
        "title_race": title_race,
        "bottle_job": bottle_job,
        "attribution": attribution,
        "attribution_base": attribution_base,
        "par_table": par_table,
        "template_total": template_total,
        "churn_corr": churn_corr,
        # Narrative
        "narrative": narrative,
        "narrative_facts": facts,
    }


# ---------------------------------------------------------------------------
# xPts computation
# ---------------------------------------------------------------------------

def defcon_points(element_type: int, def_con: int | None) -> int:
    """Defensive-contribution points (2025/26 rules).

    ``def_con`` is the API's count of qualifying actions — CBIT for defenders,
    CBIRT for midfielders/forwards. Defenders earn 2 pts at 10+, mid/fwd at 12+.
    Goalkeepers are not eligible. Capped at 2 per match.
    """
    if not def_con:
        return 0
    if element_type == 2:
        return 2 if def_con >= 10 else 0
    if element_type in (3, 4):
        return 2 if def_con >= 12 else 0
    return 0


def _compute_xpts(element_type: int, minutes: int, xg: float, xa: float,
                  xgc: float, saves: int = 0, penalties_saved: int = 0,
                  penalties_missed: int = 0, own_goals: int = 0,
                  yellow_cards: int = 0, red_cards: int = 0,
                  bonus: int = 0, def_con: int = 0) -> float:
    """Hybrid xPts: expected for goals/assists/CS, actual for everything else
    (including defensive-contribution points, which are volume-driven and
    largely repeatable, so we count what actually happened)."""
    if not minutes:
        return 0.0
    pts = 2.0 if minutes >= 60 else 1.0
    goal_pts = {1: 10, 2: 6, 3: 5, 4: 4}.get(element_type, 4)
    pts += xg * goal_pts
    pts += xa * 3
    cs_prob = math.exp(-xgc) if xgc and xgc > 0 else 1.0
    cs_pts = {1: 4, 2: 4, 3: 1, 4: 0}.get(element_type, 0)
    if minutes >= 60:
        pts += cs_prob * cs_pts
    if element_type <= 2 and minutes >= 60:
        pts -= xgc / 2
    pts += (saves // 3)
    pts += penalties_saved * 5
    pts -= penalties_missed * 2
    pts -= own_goals * 2
    pts -= yellow_cards
    pts -= red_cards * 3
    pts += bonus
    pts += defcon_points(element_type, def_con)
    return pts


# ---------------------------------------------------------------------------
# Markdown renderer (original behaviour)
# ---------------------------------------------------------------------------

def _render_markdown(data: dict, output: Path) -> None:
    sections = [
        _md_header(data),
        _md_hall_of_fame(data),
        _md_hall_of_shame(data),
        _md_leaderboard(data),
        _md_gameweek_review(data),
        _md_transfer_roundup(data),
        _md_captains_corner(data),
        "---\n*Generated by fpl-scraper. Data: fantasy.premierleague.com*",
    ]
    output.write_text("\n\n".join(s for s in sections if s))


def _md_header(d: dict) -> str:
    diff_str = ""
    if d["fpl_avg"] is not None and d["gw_avg"] is not None:
        diff = d["gw_avg"] - d["fpl_avg"]
        diff_str = f" ({diff:+.0f} vs FPL average {d['fpl_avg']})"
    return dedent(f"""
        # The Dossier — Gameweek {d['event']}

        **Managers:** {d['mgr_count']}
        **League average this week:** {d['gw_avg']:.1f}{diff_str}
        **Generated:** {d['generated']}
    """).strip()


def _md_hall_of_fame(d: dict) -> str:
    parts = ["## 🏆 Hall of Fame"]
    if d["top_overall"]:
        parts.append("**Top of the Pile** — highest overall points")
        parts.append(_md_podium(d["top_overall"], "total_points"))
    if d["motw"]:
        parts.append("**Manager of the Week**")
        parts.append(_md_podium(d["motw"], "points"))
    if d["wheeler"]:
        parts.append("**Wheeler Dealer** — best transfer P&L this GW (net of hits)")
        parts.append(_md_podium_net(d["wheeler"]))
    if d["most_valuable"]:
        parts.append("**Sheikh Mansour** — most valuable squad")
        parts.append(_md_podium(d["most_valuable"], "value",
                                value_format="£{:.1f}m", scale=0.1))
    return "\n\n".join(parts)


def _md_hall_of_shame(d: dict) -> str:
    parts = ["## 📉 Hall of Shame"]
    if d["bottom_overall"]:
        parts.append("**Bottom Feeders** — fewest overall points")
        parts.append(_md_podium(d["bottom_overall"], "total_points"))
    if d["rogue"]:
        parts.append("**Rogue Trader** — worst transfer P&L this GW")
        parts.append(_md_podium_net(d["rogue"]))
    return "\n\n".join(parts)


def _md_leaderboard(d: dict) -> str:
    lines = ["## 📊 Leaderboard", "",
             "| # | Team | Manager | GW | Total | OR | TM | Hits | Bench | Value |",
             "|---|------|---------|----|----:|----:|---:|----:|------:|------:|"]
    for r in d["leaderboard"]:
        lines.append(
            f"| {r['pos']} | {r['entry_name']} | {r['player_name']} | "
            f"{r['points']} | {r['total_points']} | "
            f"{_fmt_rank(r['overall_rank'])} | "
            f"{r['event_transfers']} | {r['event_transfers_cost']} | "
            f"{r['points_on_bench']} | £{(r['value'] or 0) / 10:.1f}m |"
        )
    return "\n".join(lines)


def _md_gameweek_review(d: dict) -> str:
    parts = [f"## 🎯 GW{d['event']} Review"]
    if d["top_scorers"]:
        parts.append("**Top FPL scorers**")
        parts.append("\n".join(
            f"- **{r['web_name']}** ({r['team']}) — {r['event_points']} pts"
            for r in d["top_scorers"]
        ))
    if d["most_captained"]:
        parts.append("**Most captained in league**")
        total = d["total_mgrs"]
        parts.append("\n".join(
            f"- {r['web_name']} — {r['picks']} ({100 * r['picks'] / total:.0f}%)"
            for r in d["most_captained"]
        ))
    return "\n\n".join(parts)


def _md_transfer_roundup(d: dict) -> str:
    if not d["transfers"]:
        return "## 🔄 Transfer Roundup\n\nNo transfers this gameweek."
    lines = ["## 🔄 Transfer Roundup", "",
             "| Manager | In | Out | Gross | Hits | Net |",
             "|---------|----|----|------:|-----:|----:|"]
    for r in d["transfers"]:
        gross = r["gross"] or 0
        hits = r["hits"] or 0
        net = gross - hits
        lines.append(
            f"| {r['player_name']} | {r['bought']} | {r['sold']} | "
            f"{gross:+d} | {-hits} | {net:+d} |"
        )
    return "\n".join(lines)


def _md_captains_corner(d: dict) -> str:
    if not d["captains"]:
        return ""
    lines = ["## ©️ Captain's Corner", "",
             f"League average captain return: **{d['captain_avg']:.1f}** pts", "",
             "| Manager | Captain | Raw | Effective |",
             "|---------|---------|----:|----------:|"]
    for r in d["captains"]:
        lines.append(
            f"| {r['player_name']} | {r['captain_name']} | "
            f"{r['captain_raw_points']} | {r['captain_effective_points']} |"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML renderer (Jinja2)
# ---------------------------------------------------------------------------

def _render_html(data: dict, output: Path) -> None:
    from jinja2 import Environment, FileSystemLoader

    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    env.filters["fmt_rank"] = _fmt_rank
    env.filters["fmt_value"] = lambda v: f"£{(v or 0) / 10:.1f}m"
    env.filters["sign"] = lambda v: f"{v:+d}" if v is not None else "-"
    env.filters["signf"] = lambda v: f"{v:+.0f}" if v is not None else "-"
    env.filters["commas"] = lambda v: f"{v:,}" if v is not None else "-"
    env.filters["net_pnl"] = lambda r: (r["gross_pnl"] or 0) - (r["event_transfers_cost"] or 0)
    env.filters["ordinal"] = _ordinal
    template = env.get_template("dossier.html")

    html_str = template.render(**data)
    output.write_text(html_str, encoding="utf-8")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _ordinal(n: int) -> str:
    """1 → '1st', 2 → '2nd', etc."""
    if not isinstance(n, int):
        return str(n)
    s = str(n)
    if 11 <= (n % 100) <= 13:
        return s + "th"
    return s + {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _rows(cursor) -> list[dict]:
    """Convert sqlite3.Row results to plain dicts."""
    return [dict(r) for r in cursor.fetchall()]


def _md_podium(rows, value_field, value_format="{}", scale=1.0) -> str:
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, r in enumerate(rows[:3]):
        val = r[value_field]
        if scale != 1.0 and val is not None:
            val = val * scale
        display = value_format.format(val) if val is not None else "-"
        lines.append(
            f"{medals[i]} **{r['entry_name']}** ({r['player_name']}) — {display}"
        )
    return "\n".join(lines)


def _md_podium_net(rows) -> str:
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, r in enumerate(rows[:3]):
        gross = r["gross_pnl"] or 0
        hits = r["event_transfers_cost"] or 0
        net = gross - hits
        lines.append(
            f"{medals[i]} **{r['entry_name']}** ({r['player_name']}) — "
            f"{net:+d} (gross {gross:+d}, hits {-hits})"
        )
    return "\n".join(lines)


def _fmt_rank(rank) -> str:
    if rank is None:
        return "-"
    if rank >= 1_000_000:
        return f"{rank / 1_000_000:.1f}m"
    if rank >= 1_000:
        return f"{rank / 1_000:.0f}k"
    return str(rank)
