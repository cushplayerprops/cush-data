#!/usr/bin/env python3
"""
nba_archetype.py — NBA player archetype classifier for cushplayerprops.win.

Classifies every player into exactly one of 11 archetypes (+ Unknown/Low-Minute)
from shot/play-type SHARES only — never per-game volume. Volume is handled by
the existing projection models; this purely answers "what kind of player is he,"
to drive a defensive matchup score (not built here — separate piece of work).

Decision tree, evaluated top-to-bottom, FIRST MATCH WINS, per the agreed design:
  - Strict AND-gates with limited explicit OR sub-clauses inside each branch.
  - No weighted/points scoring, no margin tie-break except in the Big-finisher
    tier (the one place true overlap can occur among co-occurring modern bigs).
  - Classify on trailing shares only (this run's nba_stats.json, which already
    reflects completed games through last night).
  - Two-layer sample gate: outer (games/MPG), inner per-input denominators.
  - 3P% is stabilized via Bayesian shrinkage before being used.
  - Anti-flip: new label must win 3 consecutive postgame updates before the
    DISPLAYED archetype changes. Persisted across runs in archetype_state.json.

Run standalone to classify every player in nba_stats.json and print a summary:
    python3 nba_archetype.py

Import classify_all(stats) from build_nba.py to wire this into the live pipeline.
"""

import json
import os

# ---------------------------------------------------------------------------
# TUNABLE CONSTANTS — same values as the agreed-upon design; backtest before
# trusting them against this specific player pool. Two flagged as least-tested:
# CREATION_ACTION_THRESHOLD and the FGA/possession approximation is NOT used
# here (real csShot_fga/puShot_fga counts are available in this data, so no
# approximation needed — a straightforward improvement over the earlier draft).
# ---------------------------------------------------------------------------

CONFIG = {
    "MIN_GAMES": 10,
    "MIN_MPG": 10,

    "MIN_FGA_FOR_SHOT_MIX": 150,       # season-to-date FGA (fga * gp)
    "MIN_3PA_FOR_EFFICIENCY": 40,      # trailing-log 3PA
    "MIN_3PA_FOR_ZONE_SPLIT": 50,      # season-to-date 3PA for corner/above split
    "MIN_POSS_FOR_PLAYTYPE": 75,       # approx possessions (fga+0.44*fta+tov), season-to-date
    "MIN_FGM_FOR_ASSISTED": 75,        # season-to-date FGM (approx via fga*gp*season FG%; see note)

    "LEAGUE_PRIOR_3P": 0.36,
    "SHRINKAGE_PSEUDO_ATTEMPTS": 100,

    "EFFICIENCY_BANDS": [
        {"min_attempts": 150, "limited_ceiling": 0.34, "efficient_floor": 0.37},
        {"min_attempts": 75, "limited_ceiling": 0.325, "efficient_floor": 0.385},
        {"min_attempts": 40, "limited_ceiling": 0.31, "efficient_floor": 0.40},
    ],

    "CREATION_ACTION_THRESHOLD": 0.35,   # PnR-BH% + iso% + pull-up%(of FGA share)
    "BIG_LOW_CREATION_THRESHOLD": 0.15,

    "STAR_BIG_POSTUP_THRESHOLD": 0.20,
    "PAINT_RELIANT_RIM_THRESHOLD": 0.50,
    "PULLUP_THRESHOLD": 0.35,
    "ZONE_DOMINANCE_THRESHOLD": 0.50,

    "RIM_AND_GLASS_PUTBACK_THRESHOLD": 0.20,
    "RIM_AND_GLASS_3PT_CEILING": 0.10,
    "PNR_RIM_ROLL_THRESHOLD": 0.25,
    "PNR_RIM_3PT_CEILING": 0.15,
    "STRETCH_BIG_3PT_THRESHOLD": 0.30,

    "CUTTER_CUT_THRESHOLD": 0.20,
    "CUTTER_CORNER_OF_THREES_THRESHOLD": 0.40,
    "CUTTER_CUT_SECONDARY_THRESHOLD": 0.10,
    "SHOOTING_TIER_3PT_SHARE_FLOOR": 0.25,
    "HI_VOL_3_SHARE_THRESHOLD": 0.55,
    "CATCH_SHOOT_FALLBACK_THRESHOLD": 0.35,
    "LIMITED_SHOOTER_FALLBACK_SHARE": 0.15,

    "TRANSITION_MODIFIER_THRESHOLD": 0.18,

    "PERSISTENCE_REQUIRED_UPDATES": 3,

    # Big-eligibility: data only has G/F/C position buckets (no PF/SF split).
    # A "F" with real rebound involvement is treated as big-eligible; flagged
    # for refinement if a finer position split becomes available.
    "FORWARD_BIG_REB_PCT_THRESHOLD": 0.12,
}


# ---------------------------------------------------------------------------
# FEATURE EXTRACTION — maps nba_stats.json's real schema to classifier inputs
# ---------------------------------------------------------------------------

def _log_sum(log, key):
    total, n = 0.0, 0
    for g in (log or []):
        v = g.get(key)
        if v is not None:
            total += v
            n += 1
    return total, n


def build_features(p):
    """Build the classifier's input feature dict from one player's raw record."""
    log = p.get("log") or []
    games = p.get("gp") or 0
    mpg = p.get("min") or 0
    fga_pg = p.get("fga") or 0
    fg3a_pg = p.get("fg3a") or 0

    season_fga = fga_pg * games
    season_fg3a = fg3a_pg * games

    # Trailing makes/attempts for 3P% stabilization come from the per-game log
    # (exact box-score values), not the season per-game average.
    log_3pm, log_3pm_n = _log_sum(log, "fg3m")
    log_3pa, log_3pa_n = _log_sum(log, "fg3a")

    synFreq = p.get("synFreq") or {}

    z_ra = p.get("z_ra") or 0
    z_paint = p.get("z_paint") or 0
    z_mid = p.get("z_mid") or 0
    z_corner3 = p.get("z_corner3") or 0
    z_above3 = p.get("z_above3") or 0
    z_total = z_ra + z_paint + z_mid + z_corner3 + z_above3

    rim_share = (z_ra + z_paint) / z_total if z_total > 0 else None
    mid_share = (z_mid / z_total) if z_total > 0 else None
    three_share = ((z_corner3 + z_above3) / z_total) if z_total > 0 else None
    corner3_of_threes = (z_corner3 / (z_corner3 + z_above3)) if (z_corner3 + z_above3) > 0 else None

    cs_fga = p.get("csShot_fga") or 0
    pu_fga = p.get("puShot_fga") or 0
    catch_shoot_pct_of_fga = (cs_fga / fga_pg) if fga_pg > 0 else None
    pull_up_pct_of_fga = (pu_fga / fga_pg) if fga_pg > 0 else None

    # Approx individual possessions used (standard usage-formula numerator),
    # for the play-type sample denominator only — not used as a classification input.
    fta_pg = p.get("fta") or 0
    tov_pg = p.get("tov") or 0
    approx_poss_pg = fga_pg + 0.44 * fta_pg + tov_pg
    season_poss = approx_poss_pg * games

    pos = (p.get("pos") or "").upper()
    reb_pct = p.get("rebPct") or 0
    is_big = pos == "C" or (pos == "F" and reb_pct >= CONFIG["FORWARD_BIG_REB_PCT_THRESHOLD"])

    # Always computable (defaults to 0 for missing inputs) — per Josh's call,
    # we classify off whatever current-season data exists, however thin, and
    # let the anti-flip persistence (not sample gates) absorb the early noise.
    creation_share = (synFreq.get("PRBallHandler") or 0) + (synFreq.get("Isolation") or 0) + (pull_up_pct_of_fga or 0)

    return {
        "name": p.get("name"),
        "games": games,
        "mpg": mpg,
        "season_fga": season_fga,
        "season_fg3a": season_fg3a,
        "season_poss": season_poss,
        "log_3pm": log_3pm,
        "log_3pa": log_3pa,
        "rim_share": rim_share,
        "mid_share": mid_share,
        "three_share": three_share,
        "corner3_of_threes": corner3_of_threes,
        "catch_shoot_pct_of_fga": catch_shoot_pct_of_fga,
        "pull_up_pct_of_fga": pull_up_pct_of_fga,
        "pnr_ballhandler_share": synFreq.get("PRBallHandler"),
        "isolation_share": synFreq.get("Isolation"),
        "postup_share": synFreq.get("Postup"),
        "pnr_roll_share": synFreq.get("PRRollman"),
        "putback_share": synFreq.get("OffRebound"),
        "cut_share": synFreq.get("Cut"),
        "transition_share": synFreq.get("Transition"),
        "assisted_pct": p.get("astFgPct"),
        "is_big": is_big,
        "pos": pos,
        "has_playtype": bool(synFreq),
        "creation_share": creation_share,
    }


# ---------------------------------------------------------------------------
# STABILIZATION
# ---------------------------------------------------------------------------

def stabilize_3p(made, attempts, prior=None):
    prior = CONFIG["LEAGUE_PRIOR_3P"] if prior is None else prior
    k = CONFIG["SHRINKAGE_PSEUDO_ATTEMPTS"]
    return (made + k * prior) / (attempts + k)


def get_efficiency_band(attempts):
    for band in CONFIG["EFFICIENCY_BANDS"]:
        if attempts >= band["min_attempts"]:
            return band
    return None


def largest_zone_label(rim, mid, three):
    vals = {"Rim": rim or 0, "Mid": mid or 0, "Three": three or 0}
    return max(vals, key=vals.get)


# ---------------------------------------------------------------------------
# MAIN TREE
# ---------------------------------------------------------------------------

def classify_player(f):
    """f = output of build_features(). Returns dict: archetype, modifiers, notes."""
    notes = []
    modifiers = []

    if f["games"] < CONFIG["MIN_GAMES"] or f["mpg"] < CONFIG["MIN_MPG"]:
        return {"archetype": "Unknown/Low-Minute", "modifiers": [], "notes": ["Failed outer sample gate (not a rotation player yet)."]}

    # Per Josh: no sample-size gating below the rotation-player floor above.
    # Classify off whatever current-season data exists, however thin — the
    # anti-flip persistence (3 consecutive confirmations) is what absorbs
    # early-season noise, not a fallback/review path. These confidence flags
    # are kept in `notes` for logging only; they never block a branch.
    confidence = {
        "shot_mix": f["season_fga"] >= CONFIG["MIN_FGA_FOR_SHOT_MIX"],
        "efficiency": f["log_3pa"] >= CONFIG["MIN_3PA_FOR_EFFICIENCY"],
        "zone_split": f["season_fg3a"] >= CONFIG["MIN_3PA_FOR_ZONE_SPLIT"],
        "playtype": f["has_playtype"] and f["season_poss"] >= CONFIG["MIN_POSS_FOR_PLAYTYPE"],
    }
    thin = [k for k, ok in confidence.items() if not ok]
    if thin:
        notes.append(f"Thin sample on: {', '.join(thin)} — classified anyway per low-sample policy.")

    def finalize(archetype):
        if (f["transition_share"] or 0) >= CONFIG["TRANSITION_MODIFIER_THRESHOLD"]:
            modifiers.append("Transition")
        return {"archetype": archetype, "modifiers": modifiers, "notes": notes}

    creation_share = f["creation_share"]
    rim = f["rim_share"] or 0
    mid = f["mid_share"] or 0
    three = f["three_share"] or 0

    # --- Step 1: Star-creator gate ---
    if creation_share >= CONFIG["CREATION_ACTION_THRESHOLD"]:
        if f["is_big"] and (f["postup_share"] or 0) >= CONFIG["STAR_BIG_POSTUP_THRESHOLD"]:
            return finalize("Star Big")
        if rim >= CONFIG["PAINT_RELIANT_RIM_THRESHOLD"]:
            return finalize("Paint-Reliant")
        if (f["pull_up_pct_of_fga"] or 0) >= CONFIG["PULLUP_THRESHOLD"]:
            return finalize("Pull-Up")
        if max(rim, mid, three) < CONFIG["ZONE_DOMINANCE_THRESHOLD"]:
            return finalize("3-Level Star")
        # One zone dominates but didn't hit the specific Paint-Reliant/Pull-Up
        # cutoffs above (e.g. a mid-range-heavy creator) — route by that zone.
        return finalize({"Rim": "Paint-Reliant", "Mid": "Pull-Up", "Three": "Pull-Up"}[largest_zone_label(rim, mid, three)])

    # --- Step 2: Big-finisher gate ---
    # Any big not already claimed by the Star tier above belongs here — a
    # moderate (not low, not high) creation-action-share big, e.g. a
    # passing/scoring center, still isn't a perimeter shooter.
    if f["is_big"]:
        candidates = []
        putback = f["putback_share"] or 0
        pnr_roll = f["pnr_roll_share"] or 0
        if putback >= CONFIG["RIM_AND_GLASS_PUTBACK_THRESHOLD"] and three <= CONFIG["RIM_AND_GLASS_3PT_CEILING"]:
            candidates.append(("Rim & Glass", putback - CONFIG["RIM_AND_GLASS_PUTBACK_THRESHOLD"]))
        if pnr_roll >= CONFIG["PNR_RIM_ROLL_THRESHOLD"] and three <= CONFIG["PNR_RIM_3PT_CEILING"]:
            candidates.append(("PnR Rim", pnr_roll - CONFIG["PNR_RIM_ROLL_THRESHOLD"]))
        if three >= CONFIG["STRETCH_BIG_3PT_THRESHOLD"]:
            candidates.append(("Stretch/Touch Big", three - CONFIG["STRETCH_BIG_3PT_THRESHOLD"]))
        if candidates:
            candidates.sort(key=lambda c: c[1], reverse=True)
            return finalize(candidates[0][0])
        # No finisher archetype cleared its threshold — pick by largest raw
        # share, post-ups included (a moderate post-scoring big, e.g. not
        # quite high-usage enough for Star Big, still isn't a "stretch" big
        # just because his 3pt-share happens to be the largest small number).
        postup = f["postup_share"] or 0
        best = max((("Rim & Glass", putback), ("PnR Rim", pnr_roll), ("Stretch/Touch Big", three), ("Star Big", postup)), key=lambda x: x[1])
        return finalize(best[0])

    # --- Step 3: Perimeter off-ball ---
    cut = f["cut_share"] or 0
    corner_of_threes = f["corner3_of_threes"] or 0
    if cut >= CONFIG["CUTTER_CUT_THRESHOLD"] or (
        corner_of_threes >= CONFIG["CUTTER_CORNER_OF_THREES_THRESHOLD"] and cut >= CONFIG["CUTTER_CUT_SECONDARY_THRESHOLD"]
    ):
        return finalize("Cutter/Corner")

    if three >= CONFIG["SHOOTING_TIER_3PT_SHARE_FLOOR"]:
        stab = stabilize_3p(f["log_3pm"], f["log_3pa"])  # 0 attempts -> regresses fully to league prior
        band = get_efficiency_band(f["log_3pa"]) or CONFIG["EFFICIENCY_BANDS"][-1]
        if stab >= band["efficient_floor"]:
            return finalize("Efficient Spot-Up")
        if stab <= band["limited_ceiling"]:
            return finalize("Limited Shooter")
        if three >= CONFIG["HI_VOL_3_SHARE_THRESHOLD"]:
            return finalize("Hi-Vol 3")
        # Neutral efficiency band, didn't clear Hi-Vol-3 volume either —
        # catch-and-shoot share breaks the tie toward Efficient Spot-Up's role.
        return finalize("Efficient Spot-Up" if (f["catch_shoot_pct_of_fga"] or 0) >= CONFIG["CATCH_SHOOT_FALLBACK_THRESHOLD"] else "Limited Shooter")

    if (f["catch_shoot_pct_of_fga"] or 0) >= CONFIG["CATCH_SHOOT_FALLBACK_THRESHOLD"]:
        return finalize("Efficient Spot-Up")
    if three >= CONFIG["LIMITED_SHOOTER_FALLBACK_SHARE"]:
        return finalize("Limited Shooter")

    # Genuine gap: a rotation player with essentially no 3pt/catch-shoot/cut
    # signal and not a big — rare, but still gets a real label by nearest fit
    # rather than Unknown (a rotation player, by definition, isn't low-minute).
    return finalize("Cutter/Corner" if cut >= three else "Limited Shooter")


# ---------------------------------------------------------------------------
# ANTI-FLIP PERSISTENCE
# ---------------------------------------------------------------------------

def apply_anti_flip(player_id, new_label, store):
    rec = store.get(str(player_id))
    if rec is None:
        store[str(player_id)] = {"displayed": new_label, "pendingLabel": new_label, "pendingCount": 1}
        return new_label
    if new_label == rec["displayed"]:
        rec["pendingLabel"] = new_label
        rec["pendingCount"] = 0
        return rec["displayed"]
    if new_label == rec["pendingLabel"]:
        rec["pendingCount"] += 1
    else:
        rec["pendingLabel"] = new_label
        rec["pendingCount"] = 1
    if rec["pendingCount"] >= CONFIG["PERSISTENCE_REQUIRED_UPDATES"]:
        rec["displayed"] = new_label
        rec["pendingCount"] = 0
    return rec["displayed"]


def classify_all(players, prior_state=None):
    """
    Classify every player in an nba_stats.json-style `players` dict.
    `prior_state` is the anti-flip persistence store from the previous run's
    output (nba_stats.json's own "archetypeState" key) — pass {} on a first run.
    Returns (results, new_state): results is {pid: {archetype, modifiers, notes,
    raw_archetype}}; new_state is the updated persistence store to write back
    onto this run's output under the same "archetypeState" key.
    """
    store = dict(prior_state) if prior_state else {}

    results = {}
    for pid, p in players.items():
        feats = build_features(p)
        raw = classify_player(feats)
        displayed = apply_anti_flip(pid, raw["archetype"], store)
        results[pid] = {**raw, "raw_archetype": raw["archetype"], "archetype": displayed, "name": feats["name"]}

    return results, store


# ---------------------------------------------------------------------------
# STANDALONE TEST — run against the real nba_stats.json in this repo
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    stats = json.load(open("nba_stats.json"))
    prior_state = stats.get("archetypeState") or {}
    results, new_state = classify_all(stats.get("players", {}), prior_state)

    from collections import Counter
    counts = Counter(r["archetype"] for r in results.values())
    print(f"Classified {len(results)} players.\n")
    print("Archetype distribution:")
    for arch, n in counts.most_common():
        print(f"  {arch:45s} {n:4d}")

    review_flagged = [r for r in results.values() if "review" in r["archetype"]]
    print(f"\nFlagged for manual review: {len(review_flagged)}")
    for r in review_flagged[:15]:
        print(f"  {r['name']:25s} -> {r['archetype']}")

    print("\nSample of 20 classified players:")
    sample = [r for r in results.values() if r["archetype"] != "Unknown/Low-Minute"][:20]
    for r in sample:
        mods = ("+" + ",".join(r["modifiers"])) if r["modifiers"] else ""
        print(f"  {r['name']:25s} -> {r['archetype']}{mods}")
