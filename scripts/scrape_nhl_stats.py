#!/usr/bin/env python3
"""Fetch 2025-2026 regular season stats from the NHL API and upsert into nhl_players.

Matches players by normalised full name (first + last, lowercase, no accents).
Run after scrape_nhl_players.py so rows already exist.

Also populates:
  injury_status  — from ESPN injuries API (Injured Reserve / Active)
  last5_game_pts — last 5 games pool points (oldest→newest) from game-log endpoint
"""

import re
import sys
import time
import unicodedata
import argparse
import requests
import json
from datetime import datetime, timezone
from dotenv import load_dotenv
import os

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
if not SUPABASE_URL or not SUPABASE_KEY:
    print("❌  Missing SUPABASE_URL or SUPABASE_SERVICE_KEY in .env")
    sys.exit(1)

from supabase import create_client
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

SEASON   = "20262027"
GAMETYPE = 2          # regular season

NHL_TEAM_ABBR = {
    "anaheim-ducks":        "ANA",
    "boston-bruins":        "BOS",
    "buffalo-sabres":       "BUF",
    "calgary-flames":       "CGY",
    "carolina-hurricanes":  "CAR",
    "chicago-blackhawks":   "CHI",
    "colorado-avalanche":   "COL",
    "columbus-blue-jackets":"CBJ",
    "dallas-stars":         "DAL",
    "detroit-red-wings":    "DET",
    "edmonton-oilers":      "EDM",
    "florida-panthers":     "FLA",
    "los-angeles-kings":    "LAK",
    "minnesota-wild":       "MIN",
    "montreal-canadiens":   "MTL",
    "nashville-predators":  "NSH",
    "new-jersey-devils":    "NJD",
    "new-york-islanders":   "NYI",
    "new-york-rangers":     "NYR",
    "ottawa-senators":      "OTT",
    "philadelphia-flyers":  "PHI",
    "pittsburgh-penguins":  "PIT",
    "san-jose-sharks":      "SJS",
    "seattle-kraken":       "SEA",
    "st-louis-blues":       "STL",
    "tampa-bay-lightning":  "TBL",
    "toronto-maple-leafs":  "TOR",
    "utah-hockey-club":     "UTA",
    "vancouver-canucks":    "VAN",
    "vegas-golden-knights": "VGK",
    "washington-capitals":  "WSH",
    "winnipeg-jets":        "WPG",
}

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0"})


def normalize(name: str) -> str:
    """Lowercase, strip accents, collapse spaces."""
    nfkd = unicodedata.normalize("NFKD", name)
    ascii_str = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", ascii_str).strip().lower()


def fetch_team_stats(abbr: str) -> tuple[list[dict], list[dict]]:
    """Return (skaters, goalies) from the NHL API for one team."""
    url = f"https://api-web.nhle.com/v1/club-stats/{abbr}/{SEASON}/{GAMETYPE}"
    try:
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
        return data.get("skaters", []), data.get("goalies", [])
    except Exception as e:
        print(f"    ⚠️  {abbr}: {e}")
        return [], []


def fetch_player_season_stats(player_id: int) -> dict | None:
    """Fetch current-season stats for a player via their landing page seasonTotals.

    Used as a fallback for players absent from club-stats (e.g. currently on IR).
    Returns a partial stats dict keyed the same as build_stats_map entries, or None.
    Only returns data for the current SEASON to avoid accidentally using prior-year stats.
    """
    url = f"https://api-web.nhle.com/v1/player/{player_id}/landing"
    try:
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        d = r.json()
    except Exception:
        return None

    # Find this season's regular-season totals — sum ALL rows for this season
    # since traded players have one row per team (e.g. Nashville + Seattle).
    # Never fall back to featuredStats as it may return last year's data.
    season_int = int(SEASON)
    season_rows = [
        st for st in d.get("seasonTotals", [])
        if st.get("season") == season_int and st.get("gameTypeId") == GAMETYPE and st.get("leagueAbbrev") == "NHL"
    ]
    if season_rows:
        pos_raw = (d.get("position") or "C").upper()
        pos = "D" if pos_raw in ("D", "LD", "RD") else ("G" if pos_raw == "G" else "F")
        first = d.get("firstName", {}).get("default", "")
        last  = d.get("lastName",  {}).get("default", "")
        # Sum across all team stints this season
        gp      = sum(st.get("gamesPlayed", 0) or 0 for st in season_rows)
        goals   = sum(st.get("goals", 0) or 0 for st in season_rows)
        assists = sum(st.get("assists", 0) or 0 for st in season_rows)
        points  = sum(st.get("points", 0) or 0 for st in season_rows)
        wins    = sum(st.get("wins", 0) or 0 for st in season_rows) or None
        otl     = sum((st.get("otLosses") or st.get("overtimeLosses") or 0) for st in season_rows) or None
        so      = sum(st.get("shutouts", 0) or 0 for st in season_rows) or None
        # For rate stats (save_pct, gaa) use the most recent team's row
        last_row = season_rows[-1]
        save_pct = last_row.get("savePctg") or last_row.get("savePercentage")
        gaa      = last_row.get("goalsAgainstAvg")
        return {
            "nhl_player_id": player_id,
            "games_played":  gp,
            "goals":         goals,
            "assists":       assists,
            "points":        points,
            "wins":          wins,
            "ot_losses":     otl,
            "shutouts":      so,
            "save_pct":      save_pct,
            "gaa":           gaa,
            "_position":     pos,
            "_first":        first,
            "_last":         last,
        }

    # Player has genuinely 0 GP this season — return zeroed stats so DB stays accurate
    pos_raw = (d.get("position") or "C").upper()
    pos = "D" if pos_raw in ("D", "LD", "RD") else ("G" if pos_raw == "G" else "F")
    first = d.get("firstName", {}).get("default", "")
    last  = d.get("lastName",  {}).get("default", "")
    return {
        "nhl_player_id": player_id,
        "games_played": 0, "goals": 0, "assists": 0, "points": 0,
        "wins": None, "ot_losses": None, "shutouts": None, "save_pct": None, "gaa": None,
        "_position": pos, "_first": first, "_last": last,
    }


def fetch_espn_injury_map() -> dict[str, str]:
    """Return {normalized_player_name: injury_string} for all NHL injured players via ESPN.

    injury_string format: "Out · Hand · Returns 2026-11-18" (or just "Out" if no details).
    """
    url = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries"
    try:
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"    ⚠️  ESPN injuries API: {e}")
        return {}
    result = {}
    for team in data.get("injuries", []):
        for inj in team.get("injuries", []):
            athlete = inj.get("athlete", {})
            name = athlete.get("displayName", "")
            status = inj.get("status", "Active") or "Active"
            if not name:
                continue
            details = inj.get("details", {})
            injury_type = details.get("type", "")
            return_date = details.get("returnDate", "")
            parts = [status]
            if injury_type and injury_type not in ("Not Specified", ""):
                parts.append(injury_type)
            if return_date:
                parts.append(f"Returns {return_date}")
            result[normalize(name)] = " · ".join(parts)
    return result


def fetch_roster_injury_map(abbr: str, espn_map: dict[str, str] | None = None) -> dict[int, str]:
    """Return {playerId: injuryStatus} for a team, using ESPN injury data when available."""
    url = f"https://api-web.nhle.com/v1/roster/{abbr}/{SEASON}"
    try:
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"    ⚠️  roster {abbr}: {e}")
        return {}
    result = {}
    for group in ("forwards", "defensemen", "goalies"):
        for p in data.get(group, []):
            pid = p.get("id")
            if not pid:
                continue
            if espn_map:
                first = p.get("firstName", {}).get("default", "")
                last = p.get("lastName", {}).get("default", "")
                key = normalize(f"{first} {last}")
                status = espn_map.get(key, "Active")
            else:
                status = "Active"
            result[pid] = status
    return result


def fetch_last5_game_pts(player_id: int, position: str, scoring: dict) -> list[int]:
    """Return list of pool-points for the last ≤5 games (oldest→newest)."""
    url = f"https://api-web.nhle.com/v1/player/{player_id}/game-log/{SEASON}/2"
    try:
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        games = r.json().get("gameLog", [])
    except Exception:
        return []

    pos = position.upper() if position else "F"
    is_goalie = "G" in pos
    is_defence = pos == "D"
    pts_list = []
    for g in games[:5]:  # game-log is newest-first; take top 5 then reverse for oldest→newest
        if is_goalie:
            w = 1 if g.get("decision", "").upper() == "W" else 0
            so = g.get("shutouts", 0) or 0
            pts_list.append(w * scoring["g_wins"] + so * scoring["g_shutouts"])
        elif is_defence:
            goals   = g.get("goals", 0) or 0
            assists = g.get("assists", 0) or 0
            pts_list.append(goals * scoring["d_goals"] + assists * scoring["d_assists"])
        else:
            pts_list.append((g.get("points", 0) or 0) * scoring["f_points"])
    return pts_list[::-1]  # reverse to oldest→newest


def build_stats_map(skaters: list[dict], goalies: list[dict]) -> dict[str, dict]:
    """Key: normalised full name → stats dict."""
    result = {}
    for s in skaters:
        first = s['firstName']['default']
        last  = s['lastName']['default']
        name = normalize(f"{first} {last}")
        pos_raw = (s.get("positionCode") or "C").upper()
        pos = "D" if pos_raw in ("D", "LD", "RD") else "F"
        result[name] = {
            "nhl_player_id": s.get("playerId"),
            "games_played": s.get("gamesPlayed"),
            "goals":        s.get("goals"),
            "assists":      s.get("assists"),
            "points":       s.get("points"),
            "wins":         None,
            "ot_losses":    None,
            "shutouts":     None,
            "save_pct":     None,
            "gaa":          None,
            "_position":    pos,
            "_first":       first,
            "_last":        last,
        }
    for g in goalies:
        first = g['firstName']['default']
        last  = g['lastName']['default']
        name = normalize(f"{first} {last}")
        result[name] = {
            "nhl_player_id": g.get("playerId"),
            "games_played": g.get("gamesPlayed"),
            "goals":        g.get("goals"),
            "assists":      g.get("assists"),
            "points":       g.get("points"),
            "wins":         g.get("wins"),
            "ot_losses":    g.get("overtimeLosses"),
            "shutouts":     g.get("shutouts"),
            "save_pct":     g.get("savePercentage") if g.get("savePercentage") is not None else g.get("savePctg"),
            "gaa":          g.get("goalsAgainstAverage"),
            "_position":    "G",
            "_first":       first,
            "_last":        last,
        }
    return result


def upsert_stats(rows: list[dict]) -> None:
    for row in rows:
        slug = row.pop("puckpedia_slug")
        result = supabase.table("nhl_players").update(row).eq("puckpedia_slug", slug).execute()
        if hasattr(result, "error") and result.error:
            print(f"  ❌  {slug}: {result.error}")
    print(f"  ✅  Updated {len(rows)} rows")


def slug_from_name(first: str, last: str) -> str:
    """Generate a puckpedia-style slug: /player/firstname-lastname"""
    combined = f"{first}-{last}".lower()
    combined = unicodedata.normalize("NFKD", combined)
    combined = "".join(c for c in combined if not unicodedata.combining(c))
    combined = re.sub(r"[^a-z0-9\-]", "", combined)
    combined = re.sub(r"-+", "-", combined).strip("-")
    return f"/player/{combined}"


def insert_missing_players(players: list[dict]) -> None:
    if not players:
        return
    # upsert with ignoreDuplicates as a safety net against any remaining collisions
    result = supabase.table("nhl_players").upsert(players, on_conflict="puckpedia_slug", ignore_duplicates=True).execute()
    if hasattr(result, "error") and result.error:
        print(f"  ❌  Insert failed: {result.error}")
    else:
        print(f"  ➕  Inserted {len(players)} new players")


def main():
    parser = argparse.ArgumentParser(description="Fetch NHL season stats → Supabase")
    parser.add_argument("--team", help="Single team slug (e.g. boston-bruins)")
    parser.add_argument("--no-extras", action="store_true", help="Skip injury/sparkline fetching (faster)")
    args = parser.parse_args()

    teams = [args.team] if args.team else list(NHL_TEAM_ABBR.keys())

    # Default scoring multipliers (matches pool defaults)
    scoring = {"f_points": 1, "d_goals": 2, "d_assists": 1, "g_wins": 2, "g_shutouts": 3, "g_otl": 1}

    print(f"📊  NHL Stats Scraper — {SEASON} regular season → Supabase")
    print("─" * 50)

    espn_injury_map = {} if args.no_extras else fetch_espn_injury_map()
    if espn_injury_map:
        print(f"  🩹  ESPN injuries loaded: {len(espn_injury_map)} players")

    # Load all existing players once — updated in-place after each insert batch
    all_db_players = supabase.table("nhl_players").select("puckpedia_slug,nhl_player_id,team").execute().data
    existing_slug_set = {r["puckpedia_slug"] for r in all_db_players}
    # nhl_player_id → primary puckpedia_slug (last-seen wins) for traded-player detection
    player_id_to_slug = {r["nhl_player_id"]: r["puckpedia_slug"] for r in all_db_players if r.get("nhl_player_id")}
    # nhl_player_id → ALL slugs (to keep duplicate rows in sync when NHL renames a player URL)
    from collections import defaultdict
    player_id_to_all_slugs: dict[str, list[str]] = defaultdict(list)
    for r in all_db_players:
        if r.get("nhl_player_id"):
            player_id_to_all_slugs[r["nhl_player_id"]].append(r["puckpedia_slug"])

    total_matched = 0
    total_missed  = 0

    for slug in teams:
        abbr = NHL_TEAM_ABBR.get(slug)
        if not abbr:
            print(f"  ⚠️  Unknown slug: {slug}")
            continue

        print(f"  🏒  {slug} ({abbr})")
        skaters, goalies = fetch_team_stats(abbr)
        stats_map = build_stats_map(skaters, goalies)

        # Injury status map: {playerId → status}
        injury_map = {} if args.no_extras else fetch_roster_injury_map(abbr, espn_injury_map)

        # Fetch existing DB rows for this team
        db_rows = supabase.table("nhl_players").select(
            "puckpedia_slug,player_name,nhl_player_id"
        ).eq("team", slug).execute().data

        # Build a set of normalised names already in DB
        db_name_set = set()
        for row in db_rows:
            raw_name = row["player_name"] or ""
            if "," in raw_name:
                last, first = raw_name.split(",", 1)
                full = f"{first.strip()} {last.strip()}"
            else:
                full = raw_name
            db_name_set.add(normalize(full))

        updates = []
        inserts = []
        now = datetime.now(timezone.utc).isoformat()

        for row in db_rows:
            raw_name = row["player_name"] or ""
            # PuckPedia names may be "Last, First" — normalise either way
            if "," in raw_name:
                last, first = raw_name.split(",", 1)
                full = f"{first.strip()} {last.strip()}"
            else:
                full = raw_name
            key = normalize(full)
            stats = stats_map.get(key)
            if not stats:
                # Try last-name-only fallback for common mismatches
                last_key = normalize(full.split()[-1]) if full else ""
                stats = next((v for k, v in stats_map.items() if k.endswith(last_key) and last_key), None)

            if not stats:
                # Fallback: player absent from club-stats (likely on IR with 0 GP this season).
                # Fetch via individual player endpoint — but only use current-season data.
                player_id_fb = row.get("nhl_player_id")
                if player_id_fb:
                    stats = fetch_player_season_stats(int(player_id_fb))
                    if stats:
                        print(f"      🔍  Fallback stats for {full!r}: {stats.get('games_played')} GP")
                        time.sleep(0.05)

            if stats:
                player_id = stats.get("nhl_player_id")
                position  = stats.get("_position", "F")

                # Injury status
                injury_status = injury_map.get(player_id, "Active") if player_id and not args.no_extras else "Active"

                # Last-5-game sparkline
                if player_id and not args.no_extras:
                    last5 = fetch_last5_game_pts(player_id, position, scoring)
                    time.sleep(0.05)   # be gentle per-player
                else:
                    last5 = None

                # Strip internal fields before upsert
                clean_stats = {k: v for k, v in stats.items() if not k.startswith("_")}

                # Check if this player has multiple DB rows for the same player_id
                # (happens when a traded player was name-matched to a duplicate row).
                # Use combined season totals and sync ALL slugs for this player_id.
                pid_str = str(player_id) if player_id is not None else None
                all_slugs_for_player = player_id_to_all_slugs.get(pid_str, []) if pid_str else []
                if len(all_slugs_for_player) > 1:
                    combined = fetch_player_season_stats(int(player_id)) if player_id else None
                    if combined:
                        combined_stats = {k: v for k, v in combined.items() if not k.startswith("_")}
                        print(f"      🔀  Multi-slug player: {full!r} slugs={all_slugs_for_player} (combined: {combined_stats.get('games_played')} GP, {combined_stats.get('points')} pts)")
                        time.sleep(0.05)
                    else:
                        combined_stats = clean_stats
                    for s in all_slugs_for_player:
                        updates.append({
                            "puckpedia_slug":  s,
                            "team":            slug,
                            "updated_at":      now,
                            "injury_status":   injury_status,
                            "last5_game_pts":  json.dumps(last5) if last5 is not None else None,
                            **combined_stats,
                        })
                    total_matched += 1
                    continue

                updates.append({
                    "puckpedia_slug":  row["puckpedia_slug"],
                    "updated_at":      now,
                    "injury_status":   injury_status,
                    "last5_game_pts":  json.dumps(last5) if last5 is not None else None,
                    **clean_stats,
                })
                total_matched += 1
            else:
                print(f"      ⚠️  No stats match: {full!r}")
                total_missed += 1

        # Insert players from NHL API not yet in DB (or update traded players)
        for norm_name, stats in stats_map.items():
            if norm_name in db_name_set:
                continue  # already handled above
            first = stats.get("_first", "")
            last  = stats.get("_last", "")
            full_name = f"{first} {last}".strip()
            player_id = stats.get("nhl_player_id")
            position  = stats.get("_position", "F")
            injury_status = injury_map.get(player_id, "Active") if player_id and not args.no_extras else "Active"
            if player_id and not args.no_extras:
                last5 = fetch_last5_game_pts(player_id, position, scoring)
                time.sleep(0.05)
            else:
                last5 = None
            clean_stats = {k: v for k, v in stats.items() if not k.startswith("_")}

            # Traded player: already in DB under a different team — just update.
            # Use player landing page to get combined season totals across all teams.
            # Also sync any duplicate rows (e.g. old slug kept when NHL renamed the player URL).
            if player_id and player_id in player_id_to_slug:
                existing_slug = player_id_to_slug[player_id]
                # Fetch combined season totals (all teams) from player landing page
                combined = fetch_player_season_stats(int(player_id)) if player_id else None
                if combined:
                    combined_stats = {k: v for k, v in combined.items() if not k.startswith("_")}
                    print(f"      🔀  Traded: {full_name!r} → {slug} (combined: {combined_stats.get('games_played')} GP, {combined_stats.get('points')} pts)")
                    time.sleep(0.05)
                else:
                    combined_stats = clean_stats
                    print(f"      🔀  Traded: {full_name!r} → {slug}")
                updates.append({
                    "puckpedia_slug": existing_slug,
                    "team":           slug,
                    "updated_at":     now,
                    "injury_status":  injury_status,
                    "last5_game_pts": json.dumps(last5) if last5 is not None else None,
                    **combined_stats,
                })
                # Sync any additional duplicate slug rows for the same player
                for dup_slug in player_id_to_all_slugs.get(player_id, []):
                    if dup_slug != existing_slug:
                        updates.append({
                            "puckpedia_slug": dup_slug,
                            "team":           slug,
                            "updated_at":     now,
                            "injury_status":  injury_status,
                            "last5_game_pts": json.dumps(last5) if last5 is not None else None,
                            **combined_stats,
                        })
                        print(f"      🔁  Synced duplicate slug: {dup_slug!r}")
                total_matched += 1
                continue

            # Genuinely new player — insert
            candidate_slug = slug_from_name(first, last)
            final_slug = candidate_slug
            if final_slug in existing_slug_set:
                final_slug = f"{candidate_slug}-{player_id}" if player_id else f"{candidate_slug}-x"
            existing_slug_set.add(final_slug)
            if player_id:
                player_id_to_slug[player_id] = final_slug

            inserts.append({
                "puckpedia_slug": final_slug,
                "player_name":    full_name,
                "position":       position,
                "team":           slug,
                "updated_at":     now,
                "injury_status":  injury_status,
                "last5_game_pts": json.dumps(last5) if last5 is not None else None,
                **clean_stats,
            })
            print(f"      ➕  New player: {full_name!r} → {final_slug}")
            total_matched += 1

        if updates:
            upsert_stats(updates)
        if inserts:
            insert_missing_players(inserts)
            # Keep slug set and player_id map current so subsequent teams don't collide
            existing_slug_set.update(r["puckpedia_slug"] for r in inserts)
            player_id_to_slug.update({r["nhl_player_id"]: r["puckpedia_slug"] for r in inserts if r.get("nhl_player_id")})
        if not updates and not inserts:
            print("      (no updates)")

        time.sleep(0.3)

    print("\n" + "─" * 50)
    print(f"🎉  Done! {total_matched} matched, {total_missed} unmatched.")

    save_standings_snapshots()


def save_standings_snapshots():
    """Compute today's standings for every league and upsert a snapshot row."""
    print("\n📸  Saving standings snapshots…")
    today = datetime.now(timezone.utc).date().isoformat()

    # 1. Load all player stats into a slug → player dict
    players_rows = supabase.table("nhl_players").select(
        "puckpedia_slug,position,points,goals,assists,wins,shutouts,ot_losses,games_played"
    ).execute().data
    player_map = {r["puckpedia_slug"]: r for r in players_rows if r.get("puckpedia_slug")}

    # 2. Load all leagues
    leagues = supabase.table("pool_leagues").select("code").execute().data

    for league in leagues:
        code = league["code"]
        try:
            # 3. Load roster data
            roster_rows = supabase.table("pool_rosters").select("data").eq("league_code", code).execute().data
            if not roster_rows or not roster_rows[0].get("data"):
                continue
            roster_data = roster_rows[0]["data"]
            teams = roster_data.get("teams", [])
            if not teams:
                continue

            # 4. Load scoring settings (defaults match the JS defaults)
            settings_rows = supabase.table("pool_settings").select(
                "f_points,d_goals,d_assists,g_wins,g_shutouts,g_otl,g_goals,g_assists"
            ).eq("league_code", code).execute().data
            sc = settings_rows[0] if settings_rows else {}
            scoring = {
                "f_points":   sc.get("f_points",   1),
                "d_goals":    sc.get("d_goals",    2),
                "d_assists":  sc.get("d_assists",  1),
                "g_wins":     sc.get("g_wins",     2),
                "g_shutouts": sc.get("g_shutouts", 3),
                "g_otl":      sc.get("g_otl",      1),
                "g_goals":    sc.get("g_goals",    1),
                "g_assists":  sc.get("g_assists",  1),
            }

            # 5. Load trades for frozen_points
            trades_rows = supabase.table("player_trades").select(
                "team_id,player_to_slug,points_accumulated_at_trade,date_traded"
            ).eq("league_code", code).execute().data
            # Map: slug → frozen pts (only traded-away players)
            frozen_by_slug_team = {}
            for tr in trades_rows:
                if tr.get("date_traded") and tr.get("player_to_slug"):
                    key = (tr["team_id"], tr["player_to_slug"])
                    frozen_by_slug_team[key] = tr.get("points_accumulated_at_trade") or 0

            # 5b. Load bench swaps — benched-out players' pts are frozen at swap time
            swaps_rows = supabase.table("pool_bench_swaps").select(
                "team_id,player_out_position,player_out_pts_at_swap"
            ).eq("league_code", code).execute().data
            # Sum frozen pts per team (by position, matching JS teamSubScores logic)
            bench_pts_by_team = {}
            for sw in swaps_rows:
                tid = sw.get("team_id")
                pts = sw.get("player_out_pts_at_swap")
                if tid is None or pts is None:
                    continue
                bench_pts_by_team[tid] = bench_pts_by_team.get(tid, 0) + pts

            # 6. Score each team
            def normalize_pos(pos):
                if not pos:
                    return "F"
                p = pos.upper().split(",")[0].strip()
                if p in ("C", "LW", "RW", "F", "W"):
                    return "F"
                if p in ("D", "LD", "RD"):
                    return "D"
                if p in ("G", "GK"):
                    return "G"
                return "F"

            def score_player(slug, team_id, acquisitions):
                p = player_map.get(slug)
                if not p:
                    return 0, "F"
                pos = normalize_pos(p.get("position", "F"))
                acq = acquisitions.get(slug)
                snap = acq.get("stats_snapshot", {}) if acq else {}
                frozen = frozen_by_slug_team.get((team_id, slug), 0)
                if pos == "G":
                    wins = max(0, (p.get("wins") or 0) - (snap.get("wins") or 0))
                    so   = max(0, (p.get("shutouts") or 0) - (snap.get("shutouts") or 0))
                    otl  = max(0, (p.get("ot_losses") or 0) - (snap.get("ot_losses") or 0))
                    g    = max(0, (p.get("goals") or 0) - (snap.get("goals") or 0))
                    a    = max(0, (p.get("assists") or 0) - (snap.get("assists") or 0))
                    delta = (wins * scoring["g_wins"] + so * scoring["g_shutouts"] +
                             otl * scoring["g_otl"] + g * scoring["g_goals"] + a * scoring["g_assists"])
                elif pos == "D":
                    g = max(0, (p.get("goals") or 0) - (snap.get("goals") or 0))
                    a = max(0, (p.get("assists") or 0) - (snap.get("assists") or 0))
                    delta = g * scoring["d_goals"] + a * scoring["d_assists"]
                else:
                    delta = max(0, (p.get("points") or 0) - (snap.get("points") or 0)) * scoring["f_points"]
                return frozen + delta, pos

            team_scores = []
            player_pts = {}  # slug → pool pts (across all teams)
            for team in teams:
                team_id = team.get("id", "")
                acq = team.get("acquisitions", {}) or {}
                roster = team.get("roster", {})
                f_pts = d_pts = g_pts = 0
                for slug in (roster.get("F") or []):
                    if slug:
                        pts, _ = score_player(slug, team_id, acq)
                        f_pts += pts
                        if pts > 0: player_pts[slug] = round(pts)
                for slug in (roster.get("D") or []):
                    if slug:
                        pts, _ = score_player(slug, team_id, acq)
                        d_pts += pts
                        if pts > 0: player_pts[slug] = round(pts)
                for slug in (roster.get("G") or []):
                    if slug:
                        pts, _ = score_player(slug, team_id, acq)
                        g_pts += pts
                        if pts > 0: player_pts[slug] = round(pts)
                total = f_pts + d_pts + g_pts + bench_pts_by_team.get(team_id, 0)
                team_scores.append({
                    "team_id": team_id,
                    "name": team.get("name", "?"),
                    "pts": round(total),
                    "f": round(f_pts),
                    "d": round(d_pts),
                    "g": round(g_pts),
                })

            # 7. Assign ranks (1 = most pts)
            team_scores.sort(key=lambda x: x["pts"], reverse=True)
            for i, t in enumerate(team_scores):
                t["rank"] = i + 1

            # 8. Upsert snapshot
            supabase.table("pool_standings_snapshots").upsert({
                "league_code": code,
                "snapshot_date": today,
                "standings": team_scores,
                "player_pts": player_pts,
            }, on_conflict="league_code,snapshot_date").execute()

            print(f"  ✅  {code}: {len(team_scores)} teams snapshotted")

        except Exception as e:
            print(f"  ⚠️  {code}: snapshot failed — {e}")


if __name__ == "__main__":
    try:
        main()
        print("\n✅ Script completed successfully")
        sys.exit(0)
    except KeyboardInterrupt:
        print("\n⚠️  Script interrupted by user")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ FATAL ERROR: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        sys.exit(2)
