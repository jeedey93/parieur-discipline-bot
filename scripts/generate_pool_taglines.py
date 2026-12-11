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


def gemini_tagline(team_name: str, best_player: str, weak_pos: str, total_pts: int, rank: int) -> str:
    client = genai.Client(api_key=GOOGLE_API_KEY)
    prompt = f"""You are a witty hockey pool analyst. Write a SHORT punchy one-liner (about 8 to 14 words) that captures this fantasy pool team's identity — like a headline or scouting quip.

Rules:
- One line, roughly 8 to 14 words. A phrase or snappy sentence, not a paragraph.
- Base it on the actual stats below — their strength, weakness, rank, or best player.
- Playful and fun, never mean. No emojis, no hashtags, no surrounding quotes.
- Sentence case is fine. You may end with a period.
- Be original — avoid clichés like "doing the heavy lifting" or "goalies taking a nap". Vary the angle: lean on rank, a specific player, cap value, or momentum.

Examples of the vibe:
  "All offense up front, but the crease is a giant question mark"
  "Riding elite goaltending straight to the top of the standings"
  "One superstar carrying a roster that otherwise forgot to show up"
  "Quietly climbing the ranks while nobody was paying attention"

Team: {team_name}
Current rank: #{rank}
Total pool points: {total_pts}
Best player: {best_player}
Weakest position group: {weak_pos}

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
    args = ap.parse_args()

    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

    # Load the roster blob for this league
    res = supabase.table("pool_rosters").select("data").eq("league_code", args.league).execute()
    if not res.data:
        print(f"❌ No pool_rosters row for league {args.league}")
        return
    data = res.data[0]["data"]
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
        "puckpedia_slug,player_name,position,goals,assists,points,wins,ot_losses,shutouts,games_played"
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

    changed = False
    for t in teams:
        # Best player (highest pool pts across dressed roster)
        best_name, best_val = "—", -1
        pos_totals = {"F": 0, "D": 0, "G": 0}
        for pos in ("F", "D", "G"):
            for s in (t.get("roster") or {}).get(pos, []):
                if s not in pmap:
                    continue
                pts = player_pts(pmap[s])
                pos_totals[pos] += pts
                if pts > best_val:
                    best_val = pts
                    best_name = pmap[s].get("player_name") or s.split("/")[-1]
        weak_pos = min(pos_totals, key=pos_totals.get)
        weak_label = {"F": "Forwards", "D": "Defence", "G": "Goalies"}[weak_pos]
        total = team_total(t)
        rank = ranks.get(t["id"], len(teams))

        print(f"  ✍️  {t['name']} (#{rank}, {total} pts)...", end=" ", flush=True)
        tag = gemini_tagline(t["name"], best_name, weak_label, total, rank)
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

    # Write the updated blob back
    supabase.table("pool_rosters").update({"data": data}).eq("league_code", args.league).execute()
    print(f"✅ Saved taglines for {args.league}")


if __name__ == "__main__":
    main()
