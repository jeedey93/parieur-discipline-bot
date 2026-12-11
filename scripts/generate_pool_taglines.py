#!/usr/bin/env python3
"""
Generate a short AI tagline (3-6 words) per pooler for a pool_rosters league
and store it back into the pool_rosters JSON blob (data.teams[].tagline).

The standings page Insights tab reads `tagline` off each team.

Usage:
  python scripts/generate_pool_taglines.py            # default league P27A
  python scripts/generate_pool_taglines.py --league P27A
  python scripts/generate_pool_taglines.py --force    # regenerate even if unchanged
"""

import os
import sys
import time
import json
import argparse
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

import google.genai as genai
from supabase import create_client

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    print("❌ Missing SUPABASE_URL or SUPABASE_SERVICE_KEY")
    sys.exit(1)
if not GOOGLE_API_KEY:
    print("⚠️  Missing GOOGLE_API_KEY — cannot generate taglines")
    sys.exit(1)


def normalize_pos(pos: str) -> str:
    if not pos:
        return "F"
    p = pos.upper().split(",")[0].strip()
    if p in ("D", "LD", "RD"):
        return "D"
    if p in ("G", "GK"):
        return "G"
    return "F"


def player_pts(p: dict) -> int:
    pos = normalize_pos(p.get("position"))
    if pos == "G":
        return (p.get("wins") or 0) * 2 + (p.get("ot_losses") or 0) + (p.get("shutouts") or 0) * 3 + (p.get("goals") or 0) * 3 + (p.get("assists") or 0)
    if pos == "D":
        return (p.get("goals") or 0) * 2 + (p.get("assists") or 0)
    return (p.get("points") or 0)


def gemini_tagline(team_name: str, best_player: str, strong_pos: str, weak_pos: str,
                   total_pts: int, rank: int, pts_per_m: float, breakdown: str) -> str:
    client = genai.Client(api_key=GOOGLE_API_KEY)
    prompt = f"""You are a witty hockey pool analyst. Write a SHORT punchy one-liner (about 8 to 14 words) that captures this fantasy pool team's identity — like a headline or scouting quip.

Rules:
- One line, roughly 8 to 14 words. A phrase or snappy sentence, not a paragraph.
- Base it ONLY on the actual stats below — their strength, weakness, rank, best player, or cap value.
- Playful and fun, never mean. No emojis, no hashtags, no surrounding quotes.
- Sentence case is fine. You may end with a period.
- Be original — avoid clichés like "doing the heavy lifting" or "goalies taking a nap". Vary the angle.

IMPORTANT — how to read the stats fairly:
- Each team dresses 12 forwards, 6 defence, but only 2 GOALIES. Never call goalies weak just because their TOTAL points are lower — that is expected with only 2 players. Judge every position group by its pts/GP "above/below pool avg" note, NOT by raw totals.
- A group marked "above pool avg" is a STRENGTH even if its total points are small (common for goalies/defence). A group "below pool avg" is the real weakness.
- Pool scoring: Forwards 1pt/point. Defence 2pts/goal + 1pt/assist. Goalies 2pts/win + 3pts/shutout + 1pt/OT loss (+ pts for goalie goals/assists).
- "pts per $M" is cap value — higher means they spend their money well; low means overpaying.

Examples of the vibe:
  "Elite goaltending for pennies on the dollar, climbing fast"
  "Top-heavy forwards but the blue line is quietly carrying them"
  "Paying superstar money for third-pairing production"
  "Balanced everywhere and squeezing real value out of the cap"

Team: {team_name}
Current rank: #{rank} of the pool
Total pool points: {total_pts}
Cap value: {pts_per_m:.1f} pts per $M spent
Best per-game producer: {best_player}
Strongest group (vs pool avg): {strong_pos}
Weakest group (vs pool avg): {weak_pos}
Per-position breakdown:
{breakdown}

One-liner:"""

    models = [
        "models/gemini-2.5-flash",
        "models/gemini-2.5-flash-lite",
        "models/gemini-3.8-flash",
    ]
    for model in models:
        for attempt in range(3):
            try:
                chat = client.chats.create(model=model)
                response = chat.send_message(prompt)
                text = response.candidates[0].content.parts[0].text.strip()
                text = text.strip('"').strip("'").strip()
                # Guard: keep it to a one-liner, not a paragraph
                if len(text.split()) > 20:
                    text = " ".join(text.split()[:20])
                return text
            except genai.errors.ServerError as e:
                if ("503" in str(e) or "UNAVAILABLE" in str(e)) and attempt < 2:
                    time.sleep(15)
                else:
                    break
            except genai.errors.ClientError as e:
                if "RESOURCE_EXHAUSTED" in str(e) or "quota" in str(e):
                    break
                raise
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--league", default="P27A")
    ap.add_argument("--force", action="store_true", help="regenerate all taglines")
    ap.add_argument("--weekly", action="store_true",
                    help="only regenerate if 7+ days since last run (for daily cron)")
    args = ap.parse_args()

    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

    # Load the roster blob for this league
    res = supabase.table("pool_rosters").select("data").eq("league_code", args.league).execute()
    if not res.data:
        print(f"❌ No pool_rosters row for league {args.league}")
        return
    data = res.data[0]["data"]

    # Weekly gate: skip if taglines were generated less than 7 days ago
    if args.weekly and not args.force:
        last = data.get("taglines_generated_at")
        if last:
            try:
                last_dt = datetime.fromisoformat(last)
                age_days = (datetime.now(timezone.utc) - last_dt).days
                if age_days < 7:
                    print(f"⏭  Taglines are {age_days}d old (<7) — skipping weekly run.")
                    return
            except ValueError:
                pass  # malformed timestamp → regenerate

    teams = data.get("teams", [])
    if not teams:
        print("No teams found.")
        return

    # Gather all rostered slugs → fetch player stats
    all_slugs = {
        s for t in teams for pos in ("F", "D", "G", "B")
        for s in (t.get("roster") or {}).get(pos, []) if s
    }
    players = supabase.table("nhl_players").select(
        "puckpedia_slug,player_name,position,cap_hit,goals,assists,points,wins,ot_losses,shutouts,games_played"
    ).in_("puckpedia_slug", list(all_slugs)).execute()
    pmap = {p["puckpedia_slug"]: p for p in players.data}

    # Score each team for ranking
    def team_total(t):
        tot = 0
        for pos in ("F", "D", "G"):
            for s in (t.get("roster") or {}).get(pos, []):
                if s in pmap:
                    tot += player_pts(pmap[s])
        return tot

    scored = sorted(teams, key=lambda t: -team_total(t))
    ranks = {t["id"]: i + 1 for i, t in enumerate(scored)}

    # ── Per-team, per-position analysis (fair across position groups) ──────────
    # A team has only 2 goalies but 12 forwards, so raw group totals aren't
    # comparable. We judge each position group by its AVERAGE pts-per-game
    # (per player), and we track cap value (pts per $M) so the tagline can
    # reason about money well/poorly spent.
    def analyze_team(t):
        groups = {}  # pos -> { pts, gp, cap, count, ppg, value, best }
        for pos in ("F", "D", "G"):
            pts = gp = cap = count = 0
            best_name, best_ppg, best_pts = None, -1, -1
            for s in (t.get("roster") or {}).get(pos, []):
                p = pmap.get(s)
                if not p:
                    continue
                pp = player_pts(p)
                g = p.get("games_played") or 0
                pts += pp
                gp += g
                cap += (p.get("cap_hit") or 0)
                count += 1
                player_ppg = pp / g if g > 0 else 0
                # "best" = highest per-game producer in the group (min 3 GP)
                if g >= 3 and player_ppg > best_ppg:
                    best_ppg, best_pts = player_ppg, pp
                    best_name = p.get("player_name") or s.split("/")[-1]
            ppg = pts / gp if gp > 0 else 0          # group pts per game
            capM = cap / 1e6
            value = pts / capM if capM > 0 else 0     # pts per $M spent on the group
            groups[pos] = {
                "pts": pts, "gp": gp, "capM": capM, "count": count,
                "ppg": ppg, "value": value,
                "best": best_name, "best_ppg": best_ppg, "best_pts": best_pts,
            }
        return groups

    team_analysis = {t["id"]: analyze_team(t) for t in teams}

    # Pool-wide average PPG per position → lets us call a group strong/weak RELATIVE to the league
    pool_ppg = {}
    for pos in ("F", "D", "G"):
        vals = [a[pos]["ppg"] for a in team_analysis.values() if a[pos]["count"] and a[pos]["gp"] > 0]
        pool_ppg[pos] = sum(vals) / len(vals) if vals else 0

    changed = False
    for t in teams:
        a = team_analysis[t["id"]]
        total = team_total(t)
        rank = ranks.get(t["id"], len(teams))
        capM_total = sum(a[pos]["capM"] for pos in ("F", "D", "G"))
        pts_per_m = total / capM_total if capM_total > 0 else 0

        # Best overall player = highest per-game producer across the team (min 3 GP)
        best_name, best_ppg = "—", -1
        for pos in ("F", "D", "G"):
            if a[pos]["best"] and a[pos]["best_ppg"] > best_ppg:
                best_ppg = a[pos]["best_ppg"]
                best_name = a[pos]["best"]

        # Strength / weakness judged by PPG vs the pool average for that position
        def rel(pos):
            avg = pool_ppg[pos] or 1e-9
            return a[pos]["ppg"] / avg  # >1 = above pool avg, <1 = below
        strong_pos = max(("F", "D", "G"), key=rel)
        weak_pos   = min(("F", "D", "G"), key=rel)
        lbl = {"F": "Forwards", "D": "Defence", "G": "Goalies"}

        # Build a readable per-position breakdown for the prompt
        def line(pos):
            d = a[pos]
            pos_ppg = f"{d['ppg']:.2f}" if d["gp"] else "n/a"
            vs = rel(pos)
            vs_txt = "above" if vs > 1.08 else "below" if vs < 0.92 else "around"
            return (f"  {lbl[pos]}: {d['count']} players, {d['pts']} pts, "
                    f"{pos_ppg} pts/GP ({vs_txt} pool avg), ${d['capM']:.1f}M spent"
                    + (f", led by {d['best']}" if d["best"] else ""))
        breakdown = "\n".join(line(pos) for pos in ("F", "D", "G"))

        print(f"  ✍️  {t['name']} (#{rank}, {total} pts)...", end=" ", flush=True)
        tag = gemini_tagline(
            t["name"], best_name, lbl[strong_pos], lbl[weak_pos],
            total, rank, pts_per_m, breakdown,
        )
        if tag:
            if t.get("tagline") != tag or args.force:
                t["tagline"] = tag
                changed = True
            print(f"→ “{tag}”")
        else:
            print("skipped (no response)")

    if not changed:
        print("No tagline changes.")
        return

    # Stamp when we generated so the weekly gate can skip until next week
    data["taglines_generated_at"] = datetime.now(timezone.utc).isoformat()

    # Write the updated blob back
    supabase.table("pool_rosters").update({"data": data}).eq("league_code", args.league).execute()
    print(f"✅ Saved taglines for {args.league}")


if __name__ == "__main__":
    main()
