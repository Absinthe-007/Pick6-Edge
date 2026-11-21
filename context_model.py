"""
Context model for Pick6 Edge.

Pure functions (no network except league_context, which takes the scraper's `get`) that turn a player's game log plus
tonight's situation into a context-adjusted expected stat, a list of human-readable reasons, and an A-F matchup grade.

What it looks at (all from free ESPN feeds):
  - recency-weighted form (newest games count more) blended with the season average
  - home / road split for this stat, and history against tonight's opponent
  - opponent defense (points allowed per game vs league average, shrunk early in the season)
  - rest days, back-to-backs, games in the last 7 days
  - miles and time zones travelled since the last game, and how long the road trip has run
  - returning from a layoff (minutes / snap restrictions)
  - own injury report status
  - teammates who are out: NBA minutes pass-through, NFL target / carry share pass-through
  - NFL wind / rain / cold

Every adjustment constant is a conservative default and is UNTUNED: use the graded record by matchup grade (track.byGrade)
to decide whether to loosen or tighten them.
"""
import math
from datetime import datetime, timezone

# --------------------------------------------------------------------------------------
# Shin de-vig (two-way). Corrects the favourite/long-shot bias that the simple "divide by the sum" method ignores.
# --------------------------------------------------------------------------------------


def shin_two_way(po, pu):
    """Fair P(first outcome) from the two raw implied probabilities (both include the book's margin)."""
    s = po + pu
    if s <= 1.0 + 1e-9:
        return po / s

    def probs(z):
        return [(math.sqrt(z * z + 4 * (1 - z) * q * q / s) - z) / (2 * (1 - z)) for q in (po, pu)]

    lo, hi = 0.0, 0.4
    for _ in range(60):
        z = (lo + hi) / 2
        if sum(probs(z)) > 1:
            lo = z
        else:
            hi = z
    a, b = probs((lo + hi) / 2)
    return a / (a + b)


# --------------------------------------------------------------------------------------
# Venues (lat, lon) by team nickname - used for miles / time zones travelled
# --------------------------------------------------------------------------------------
NBA_ARENAS = {
    "hawks": (33.7573, -84.3963), "celtics": (42.3662, -71.0621), "nets": (40.6826, -73.9754), "hornets": (35.2251, -80.8392),
    "bulls": (41.8807, -87.6742), "cavaliers": (41.4965, -81.6882), "mavericks": (32.7905, -96.8103), "nuggets": (39.7487, -105.0077),
    "pistons": (42.3410, -83.0553), "warriors": (37.7680, -122.3877), "rockets": (29.7508, -95.3621), "pacers": (39.7640, -86.1555),
    "clippers": (34.0430, -118.2673), "lakers": (34.0430, -118.2673), "grizzlies": (35.1382, -90.0506), "heat": (25.7814, -80.1870),
    "bucks": (43.0451, -87.9170), "timberwolves": (44.9795, -93.2761), "pelicans": (29.9490, -90.0821), "knicks": (40.7505, -73.9934),
    "thunder": (35.4634, -97.5151), "magic": (28.5392, -81.3839), "76ers": (39.9012, -75.1720), "suns": (33.4457, -112.0712),
    "blazers": (45.5316, -122.6668), "kings": (38.5802, -121.4997), "spurs": (29.4270, -98.4375), "raptors": (43.6435, -79.3791),
    "jazz": (40.7683, -111.9011), "wizards": (38.8981, -77.0209),
}


def nick(name):
    """'Portland Trail Blazers' -> 'blazers', 'Los Angeles Lakers' -> 'lakers'."""
    w = (name or "").replace(".", "").lower().split()
    return w[-1] if w else ""


def miles(a, b):
    if not a or not b:
        return None
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 3959 * 2 * math.asin(math.sqrt(h))


# --------------------------------------------------------------------------------------
# Stat families and how strongly each one reacts to the opponent's defense
# --------------------------------------------------------------------------------------
DEF_SENS = {
    "NBA": {"points": 0.9, "threes": 0.6, "assists": 0.6, "rebounds": 0.2, "pra": 0.6, "pts_reb": 0.6, "pts_ast": 0.7, "reb_ast": 0.4,
            "steals": 0.1, "blocks": 0.1, "stl_blk": 0.1, "turnovers": 0.1},
    "NFL": {"pass_yds": 0.8, "pass_tds": 1.0, "pass_att": 0.3, "pass_cmp": 0.5, "rush_yds": 0.6, "rush_att": 0.2, "rec_yds": 0.7,
            "receptions": 0.4, "rush_rec_yds": 0.65, "pass_rush_yds": 0.75, "long_rec": 0.5, "long_rush": 0.5, "long_pass": 0.5,
            "anytime_td": 1.0, "ints": -0.5, "tackles": 0.0, "sacks": 0.3, "fg_made": 0.3, "kick_pts": 0.3},
}
LOW_COUNT = {"anytime_td", "first_td", "td_1h", "td_1q", "pass_tds", "ints", "sacks", "steals", "blocks", "stl_blk", "fg_made"}  # too few events for splits
NFL_REC = {"receptions", "rec_yds", "long_rec"}
NFL_RUSH = {"rush_yds", "rush_att", "long_rush"}
NFL_PASS = {"pass_yds", "pass_tds", "pass_att", "pass_cmp", "long_pass", "pass_rush_yds"}
NFL_WIND = {"pass_yds", "pass_att", "pass_cmp", "rec_yds", "receptions", "long_rec", "long_pass", "pass_tds", "fg_made", "kick_pts"}
TEAM_TARGETS, TEAM_CARRIES = 34.0, 26.0  # typical NFL team volume per game
NBA_ELASTICITY, NBA_MIN_CAP = 0.7, 40.0  # only 70% of a teammate's vacated minutes reach the others (same default as DK-Research-Bot)
SHARE_PASS_THROUGH, FACTOR_CAP = 0.7, 1.35


def clip(x, lo, hi):
    return max(lo, min(hi, x))


def _ewm(vals, half=4.0, n=15):
    """Recency-weighted mean of a NEWEST-first list."""
    xs = vals[:n]
    if not xs:
        return None
    w = [0.5 ** (i / half) for i in range(len(xs))]
    return sum(a * b for a, b in zip(xs, w)) / sum(w)


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _vals(games, key):
    return [g["s"][key] for g in games if isinstance(g.get("s", {}).get(key), (int, float))]


# --------------------------------------------------------------------------------------
# League-wide context (one call per sport per run)
# --------------------------------------------------------------------------------------
def _walk_entries(node, out):
    if isinstance(node, dict):
        if "entries" in node and isinstance(node["entries"], list):
            for e in node["entries"]:
                if isinstance(e, dict) and "team" in e:
                    out.append(e)
        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk_entries(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_entries(v, out)


def league_context(get, espn_base, path, season, norm_name, log=lambda *a: None):
    """{'def': {nick: {pa, pf, gp}}, 'lg_pa', 'inj': {nick: [{id,name,pos,status}]}} - every piece fail-soft."""
    out = {"def": {}, "lg_pa": None, "lg_pf": None, "inj": {}, "status": {}}
    try:
        base_v2 = espn_base.replace("/apis/site/v2", "/apis/v2")
        st = get(f"{base_v2}/{path}/standings", params={"season": season}) or {}
        ents = []
        _walk_entries(st, ents)
        for e in ents:
            s = {x.get("name"): x.get("value") for x in e.get("stats", []) if isinstance(x, dict)}
            gp = (s.get("wins") or 0) + (s.get("losses") or 0) + (s.get("ties") or 0)
            if not gp:
                continue
            pa = s.get("avgPointsAgainst") or (s.get("pointsAgainst") or 0) / gp
            pf = s.get("avgPointsFor") or (s.get("pointsFor") or 0) / gp
            if pa and pf:
                out["def"][nick(e["team"].get("displayName", ""))] = {"pa": pa, "pf": pf, "gp": gp}
        if out["def"]:
            out["lg_pa"] = _mean([v["pa"] for v in out["def"].values()])
            out["lg_pf"] = _mean([v["pf"] for v in out["def"].values()])
    except Exception as e:  # noqa: BLE001
        log(f"[ctx] standings failed: {e}")
    try:
        inj = get(f"{espn_base}/{path}/injuries") or {}
        for t in inj.get("injuries", []):
            rows = []
            for i in t.get("injuries", []):
                a = i.get("athlete") or {}
                rows.append({"id": str(a.get("id") or ""), "name": a.get("displayName", ""),
                             "pos": ((a.get("position") or {}).get("abbreviation") or ""), "status": i.get("status", "")})
                if a.get("displayName"):
                    out["status"][norm_name(a["displayName"])] = i.get("status", "")
            out["inj"][nick(t.get("displayName", ""))] = rows
    except Exception as e:  # noqa: BLE001
        log(f"[ctx] injuries failed: {e}")
    log(f"[ctx] {path}: defense for {len(out['def'])} teams, injury report for {len(out['inj'])} teams")
    return out


# --------------------------------------------------------------------------------------
# The player-level model
# --------------------------------------------------------------------------------------
def adjust(sport, key, games, tonight, lc, avgs_of, vs_games=None, wx=None):
    """
    games   : player's log, NEWEST first ({date, at, opp, oppName, season, s:{stat:val}})
    tonight : {team, opp, home(bool), start(datetime), venues(dict)}   (team / opp are full team names)
    lc      : league_context() result
    avgs_of : callable(athlete_id) -> {stat: season average} for teammates who are out
    Returns None when there is no usable history, else
      {mu, base, f:{name:factor}, notes:[...], out:bool, status, n}
    """
    vals_all = _vals(games, key)
    if len(vals_all) < 3:
        return None
    cur_season = games[0].get("season")
    cur = [g for g in games if g.get("season") == cur_season]
    cur_vals = _vals(cur, key)
    ewm = _ewm(vals_all)
    season = _mean(cur_vals) if len(cur_vals) >= 6 else _mean(vals_all[:25])
    base = 0.6 * ewm + 0.4 * season
    f, notes = {}, []
    team, opp, home = tonight["team"], tonight["opp"], tonight["home"]
    venues = tonight["venues"]
    start = tonight["start"]

    # --- home / road split -------------------------------------------------------------------------------
    recent = games[:30]
    h = _vals([g for g in recent if g.get("at") != "@"], key)
    a = _vals([g for g in recent if g.get("at") == "@"], key)
    overall = _mean(_vals(recent, key))
    side = h if home else a
    if key not in LOW_COUNT and overall and len(side) >= 4 and len(h) >= 4 and len(a) >= 4:
        w = len(side) / (len(side) + 10)
        f["homeRoad"] = clip(1 + (_mean(side) / overall - 1) * w, 0.9, 1.1)
        notes.append(f"{'Home' if home else 'Road'} average {_mean(side):.1f} vs {overall:.1f} overall ({len(side)} games)")

    # --- history against tonight's opponent --------------------------------------------------------------
    vv = _vals(vs_games or [], key)
    if key not in LOW_COUNT and overall and len(vv) >= 2:
        w = 0.5 * len(vv) / (len(vv) + 8)
        f["vsOpp"] = clip(1 + (_mean(vv) / overall - 1) * w, 0.92, 1.08)
        notes.append(f"vs {opp.split()[-1] if opp else 'opp'}: {_mean(vv):.1f} avg in {len(vv)} games")

    # --- opponent defense --------------------------------------------------------------------------------
    d = (lc.get("def") or {}).get(nick(opp))
    lg = lc.get("lg_pa")
    sens = DEF_SENS.get(sport, {}).get(key, 0.3)
    f["_defRatio"] = 1.0
    if d and lg:
        r = 1 + (d["pa"] / lg - 1) * d["gp"] / (d["gp"] + 8)
        f["_defRatio"] = r
        f["defense"] = clip(1 + sens * (r - 1), 0.85, 1.15)
        notes.append(f"{opp.split()[-1]} allow {d['pa']:.1f} per game (league {lg:.1f}) - {'soft' if r > 1.03 else 'tough' if r < 0.97 else 'average'} defense")

    # --- rest and workload -------------------------------------------------------------------------------
    try:
        last = datetime.fromisoformat(games[0]["date"]).replace(tzinfo=timezone.utc)
        days = (start.date() - last.date()).days
    except Exception:  # noqa: BLE001
        days = None
    if days is not None:
        if sport == "NBA":
            fr = 0.975 if days == 1 else 1.005 if days >= 4 else 1.0
            l7 = sum(1 for g in games[:6] if g.get("date") and 0 < (start.date() - datetime.fromisoformat(g["date"]).date()).days <= 7)
            if l7 >= 4:
                fr *= 0.985
            if days == 1:
                notes.append("Back-to-back")
            elif days >= 4:
                notes.append(f"{days - 1} days of rest")
        else:
            fr = 0.97 if days <= 5 else 1.01 if days >= 13 else 1.0
            if days <= 5:
                notes.append(f"Short week ({days} days since last game)")
            elif days >= 13:
                notes.append("Coming off a bye")
        if fr != 1.0:
            f["rest"] = fr

    # --- travel: miles / time zones from the last game's venue to tonight's, and road-trip length -----------
    here = venues.get(nick(team if home else opp))
    prev_venue = venues.get(nick(games[0].get("oppName")) if games[0].get("at") == "@" else nick(team))
    mi = miles(prev_venue, here)
    road = 0
    for g in games:
        if g.get("at") == "@":
            road += 1
        else:
            break
    ft = 1.0
    if mi is not None and days is not None:
        tz = (here[1] - prev_venue[1]) / 15.0
        if mi >= 1200 and days <= 2:
            ft *= 0.98
            notes.append(f"Travelled ~{mi:,.0f} miles since last game")
        if abs(tz) >= 2 and days <= 2:
            ft *= 0.99
            notes.append(f"{abs(tz):.0f}-hour time-zone change")
    if road >= 3 and not home:
        ft *= 0.985
        notes.append(f"{road} road games in a row")
    if ft != 1.0:
        f["travel"] = ft

    # --- return from a layoff ----------------------------------------------------------------------------
    gap_limit = 12 if sport == "NBA" else 16
    try:
        if len(games) >= 2 and games[0].get("season") == games[1].get("season"):
            gap = (datetime.fromisoformat(games[0]["date"]) - datetime.fromisoformat(games[1]["date"])).days
            if gap > gap_limit:
                f["returning"] = 0.96
                notes.append(f"Just back from a {gap}-day gap - possible minutes / snap limit")
    except Exception:  # noqa: BLE001
        pass

    # --- own injury status -------------------------------------------------------------------------------
    status = (lc.get("status") or {}).get(tonight.get("name_key", ""), "")
    is_out = status.lower() in ("out", "injured reserve", "suspension")
    if status.lower() == "doubtful":
        is_out = True
    elif status.lower() in ("questionable", "day-to-day"):
        f["injury"] = 0.98
        notes.append(f"Listed {status.lower()}")
    elif status:
        notes.append(f"Listed {status.lower()}")

    # --- teammates who are out: minutes / target / carry pass-through ------------------------------------
    mates = [m for m in (lc.get("inj") or {}).get(nick(team), []) if m["status"].lower() in ("out", "doubtful", "injured reserve")
             and m["name"] != tonight.get("player")]
    if mates:
        mm = [(m, avgs_of(m["id"]) or {}) for m in mates[:8] if m["id"]]
        if sport == "NBA":
            my_min = _mean(_vals(games[:10], "min")) or 0
            out_min = sum(av.get("min", 0) for m, av in mm if av.get("min", 0) >= 12)
            if my_min >= 8 and out_min > 0:
                uplift = NBA_ELASTICITY * out_min * my_min / max(240 - out_min, 100)
                uplift = min(uplift, max(NBA_MIN_CAP - my_min, 0))
                if uplift >= 0.5:
                    f["teammatesOut"] = 1 + uplift / my_min
                    names = ", ".join(m["name"] for m, av in mm if av.get("min", 0) >= 12)
                    notes.append(f"{names} out: about +{uplift:.1f} minutes for him")
        else:
            qb_out = any(m["pos"] == "QB" and av.get("pass_att", 0) >= 15 for m, av in mm)
            tg = _mean(_vals(games[:8], "targets")) or 0
            ca = _mean(_vals(games[:8], "rush_att")) or 0
            vt = min(sum(av.get("targets", 0) for m, av in mm) / TEAM_TARGETS, 0.5)
            vc = min(sum(av.get("rush_att", 0) for m, av in mm if m["pos"] != "QB") / TEAM_CARRIES, 0.5)
            ft_, fc_ = 1.0, 1.0
            if tg >= 2 and vt > 0.02:
                share = tg / TEAM_TARGETS
                ft_ = min((share + SHARE_PASS_THROUGH * vt * share / (1 - vt)) / share, FACTOR_CAP)
            if ca >= 4 and vc > 0.02:
                share = ca / TEAM_CARRIES
                fc_ = min((share + SHARE_PASS_THROUGH * vc * share / (1 - vc)) / share, FACTOR_CAP)
            fo = 1.0
            if key in NFL_REC:
                fo = ft_
            elif key in NFL_RUSH:
                fo = fc_
            elif key == "rush_rec_yds":
                fo = math.sqrt(ft_ * fc_)
            elif key == "anytime_td":
                fo = max(ft_, fc_) ** 0.5
            if qb_out and (key in NFL_REC or key == "anytime_td"):
                fo *= 0.95
                notes.append("Starting QB out - backup throwing to him")
            if abs(fo - 1) >= 0.01:
                f["teammatesOut"] = fo
                names = ", ".join(m["name"] for m, av in mm if av.get("targets", 0) + av.get("rush_att", 0) >= 3)
                if names:
                    notes.append(f"{names} out - more volume for him")

    # --- weather (NFL, open stadiums) --------------------------------------------------------------------
    if wx and wx.get("roof") != "dome" and wx.get("wind") is not None and key in NFL_WIND:
        fw = 1.0
        if wx["wind"] >= 20:
            fw = 0.92
        elif wx["wind"] >= 15:
            fw = 0.96
        if (wx.get("rain") or 0) >= 50:
            fw *= 0.98
        if (wx.get("temp") if wx.get("temp") is not None else 70) <= 25:
            fw *= 0.98
        if fw != 1.0:
            f["weather"] = fw
            notes.append(f"Wind {wx['wind']} mph, rain {wx.get('rain', 0)}%, {wx.get('temp')}°F")

    prod = 1.0
    for k, v in f.items():
        if not k.startswith("_"):
            prod *= v
    prod = clip(prod, 0.75, 1.3)
    sample = vals_all[:15]
    sd = None
    if len(sample) >= 4:
        m = _mean(sample)
        sd = math.sqrt(sum((x - m) ** 2 for x in sample) / (len(sample) - 1))
    return {"mu": base * prod, "base": base, "sd": sd, "f": {k: round(v, 3) for k, v in f.items()}, "notes": notes, "out": is_out,
            "status": status, "n": len(vals_all), "factor": round(prod, 3)}


# --------------------------------------------------------------------------------------
# Matchup grade
# --------------------------------------------------------------------------------------
def letter(score, cuts):
    for lt, c in zip("ABCD", cuts):
        if score >= c:
            return lt
    return "F"


def grade(side, p_ctx_over, f, p_mkt_over=None, longshot=False):
    """
    side: 'MORE' | 'LESS'.  Returns (overall letter, defense-only letter, score).
    Overall mixes how strongly the context model backs the pick (60%) with how the opposing defense helps it (40%).
    Normal props are judged against a coin flip; long shots (anytime TD...) can never reach 50%, so they are judged on
    whether the context says the chance is higher than the market's.
    """
    sgn = 1 if side == "MORE" else -1
    if longshot and p_mkt_over is not None:
        pc, pm = (p_ctx_over, p_mkt_over) if side == "MORE" else (1 - p_ctx_over, 1 - p_mkt_over)
        x = clip((pc - pm) / max(0.03, 0.5 * pm), -1, 1) * 0.6
    else:
        x = (p_ctx_over - 0.5) * 2 * sgn
    dr = f.get("_defRatio", 1.0)
    d = clip((dr - 1) / 0.12, -1, 1) * sgn
    score = 0.6 * x + 0.4 * d
    return letter(score, (0.30, 0.15, 0.0, -0.15)), letter(d, (0.6, 0.25, -0.15, -0.5)), round(score, 3)
