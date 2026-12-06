#!/usr/bin/env python3
"""
Pick6 Edge scraper
==================
Pulls every DraftKings Pick6 line for NFL, College Football and NBA, enriches each
prop with the player's recent game log / season average / matchup notes, pulls
player-prop and game odds from sportsbooks, and computes the probability of the
prop going MORE or LESS plus the best place to play it.

Output: data/props.json  (read by index.html)

Sources (all public, no login):
  * DraftKings Pick6        pick6.draftkings.com       (lines, alt ladders, last-5 stats, news, matchup)
  * BetRivers (Kambi feed)  eu-offering-api.kambicdn   (player props + game lines)
  * Bovada                  bovada.lv                  (player props + game lines)
  * The Odds API (optional) api.the-odds-api.com       (DraftKings / FanDuel / BetMGM / Caesars ... props)
      -> set env ODDS_API_KEY (GitHub secret) to switch it on.

Every source is fail-soft: if one is blocked or down, the rest still run.
"""
import json
import math
import os
import re
import sys
import time
import unicodedata
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

import context_model as cm

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
      "Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9"}
P6 = "https://pick6.draftkings.com"
KAMBI = "https://eu-offering-api.kambicdn.com/offering/v2018/rsiusnj"
BOVADA = "https://www.bovada.lv/services/sports/event/coupon/events/A/description"
ODDS_API = "https://api.the-odds-api.com/v4"

SPORTS = {
    "NFL": {"kambi": "american_football/nfl", "bovada": "football/nfl", "oddsapi": "americanfootball_nfl"},
    "CFB": {"kambi": "american_football/ncaaf", "bovada": "football/college-football", "oddsapi": "americanfootball_ncaaf"},
    "NBA": {"kambi": "basketball/nba", "bovada": "basketball/nba", "oddsapi": "basketball_nba"},
}

NEXT_START = {}  # sport -> next start times Pick6 lists (shown when a sport has no lines yet)
SESSION = requests.Session()
SESSION.headers.update(UA)
LOG = []
SB_META = {}  # (player, statKey) -> game info for props that DraftKings' sportsbook lists (sportsbook mode)
_SEEN_BAD = set()


def log(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    LOG.append(msg)


def get(url, params=None, as_text=False, tries=3):
    for i in range(tries):
        try:
            r = SESSION.get(url, params=params, timeout=30)
            if r.status_code == 200:
                return r.text if as_text else r.json()
            if url not in _SEEN_BAD:  # say why a source returned nothing (once per URL)
                _SEEN_BAD.add(url)
                log(f"[http] {r.status_code} {url.split('?')[0][-70:]} {r.text[:120]!r}")
            if r.status_code in (403, 404, 400, 401, 426):
                return None
        except Exception as e:
            if url not in _SEEN_BAD:
                _SEEN_BAD.add(url)
                log(f"[http] error {url.split('?')[0][-70:]} {type(e).__name__}: {str(e)[:100]}")
        time.sleep(1.5 * (i + 1))
    return None


# --------------------------------------------------------------------------------------
# turbo-stream decoder (React Router v7 data format used by pick6.draftkings.com)
# --------------------------------------------------------------------------------------
_SPECIAL = {-1: None, -2: None, -3: None, -4: 0.0, -5: None, -6: None, -7: None}


def turbo_decode(text):
    lines = [l for l in text.split("\n") if l.strip()]
    values = json.loads(lines[0])
    cache = {}

    def hyd(idx):
        if isinstance(idx, int) and idx < 0:
            return _SPECIAL.get(idx)
        if idx in cache:
            return cache[idx]
        v = values[idx]
        if isinstance(v, list):
            if len(v) >= 2 and isinstance(v[0], str) and len(v[0]) == 1:
                cache[idx] = v[1]
                return v[1]
            out = []
            cache[idx] = out
            out.extend(hyd(i) for i in v)
            return out
        if isinstance(v, dict):
            out = {}
            cache[idx] = out
            for k, vi in v.items():
                key = values[int(k[1:])] if k.startswith("_") else k
                out[key] = hyd(vi)
            return out
        cache[idx] = v
        return v

    return hyd(0)


# --------------------------------------------------------------------------------------
# Name + stat normalisation
# --------------------------------------------------------------------------------------
def norm_name(n):
    if not n:
        return ""
    n = unicodedata.normalize("NFKD", n).encode("ascii", "ignore").decode()
    n = re.sub(r"\s*\([^)]*\)", "", n)
    n = re.sub(r"\s+-\s+(1h|1q|2h|game)$", "", n, flags=re.I)
    if "," in n:  # "Fant, Noah" -> "Noah Fant"
        last, first = n.split(",", 1)
        n = f"{first} {last}"
    n = n.lower().replace(".", "").replace("'", "").replace("-", " ")
    n = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b", "", n)
    return re.sub(r"\s+", " ", n).strip()


PARTIAL = re.compile(r"(1st|2nd|3rd|4th|first|second|third|fourth)\s*(half|quarter|qtr|inning|5)|\b1h\b|\b2h\b|\b1q\b|\b2q\b|\b3q\b|\b4q\b|quarter|half|first 5|1st 5|f5|first inning|most |game high|\d+\+", re.I)


def special_key(label):
    """TD-scorer style markets (checked before the partial-period filter)."""
    s = label.lower()
    if "first touchdown scorer" in s or "1st touchdown scorer" in s or s.startswith("1st td"):
        return None if (" - " in s and "overtime" not in s) else "first_td"
    if ("1h" in s or "first half" in s) and ("td scorer" in s or "touchdown" in s) and "2+" not in s and "3+" not in s:
        return "td_1h"
    if ("1q" in s or "quarter 1" in s or "1st quarter" in s) and ("td scorer" in s or "touchdown" in s) and "2+" not in s:
        return "td_1q"
    return None


def full_key(label, sport):
    if sport in ("NFL", "CFB"):
        k = special_key(label)
        if k:
            return k
        if "home td" in label.lower() or "away td" in label.lower():
            return None
    return None if PARTIAL.search(label) else stat_key(label, sport)


def stat_key(label, sport):
    """Map any book / Pick6 stat label to a canonical key. Returns None if unsupported."""
    s = label.lower()
    s = s.replace("&", "+").replace(" and ", " + ")
    if sport in ("NFL", "CFB"):
        if "first" in s and "touchdown" in s or "1st" in s and ("td" in s or "touchdown" in s):
            return None
        if ("pass" in s and "rush" in s and "yard" in s):
            return "pass_rush_yds"
        if ("rush" in s and "rec" in s and "yard" in s):
            return "rush_rec_yds"
        if ("rush" in s and "rec" in s and ("td" in s or "touchdown" in s)) or "anytime touchdown" in s or s.strip() in ("touchdown scorer", "player to score a touchdown"):
            return "anytime_td"
        if "longest" in s and "recep" in s:
            return "long_rec"
        if "longest" in s and "rush" in s:
            return "long_rush"
        if "longest" in s and ("pass" in s or "completion" in s):
            return "long_pass"
        if "passing" in s and "yard" in s:
            return "pass_yds"
        if ("passing" in s or "pass" in s) and ("td" in s or "touchdown" in s):
            return "pass_tds"
        if "pass" in s and "attempt" in s:
            return "pass_att"
        if "complet" in s:
            return "pass_cmp"
        if "intercept" in s:
            return "ints"
        if "rush" in s and "yard" in s:
            return "rush_yds"
        if "rush" in s and "attempt" in s:
            return "rush_att"
        if "receiving" in s and "yard" in s or s.startswith("rec yards"):
            return "rec_yds"
        if "reception" in s:
            return "receptions"
        if "field goal" in s:
            return "fg_made"
        if "kicking point" in s:
            return "kick_pts"
        if "tackle" in s:
            return "tackles"
        if "sack" in s:
            return "sacks"
        return None
    # NBA
    if "first" in s or "1st" in s or "double" in s or "fantasy" in s:
        return None
    if re.search(r"3[- ]?p(oint|t)|three|made 3|threes", s):
        return "threes"
    pts = "point" in s or re.search(r"\bpts\b", s)
    reb = "rebound" in s or re.search(r"\brebs?\b", s)
    ast = "assist" in s or re.search(r"\basts?\b", s)
    stl = "steal" in s or re.search(r"\bstls?\b", s)
    blk = "block" in s or re.search(r"\bblks?\b", s)
    if pts and reb and ast:
        return "pra"
    if pts and reb:
        return "pts_reb"
    if pts and ast:
        return "pts_ast"
    if reb and ast:
        return "reb_ast"
    if stl and blk:
        return "stl_blk"
    if pts:
        return "points"
    if reb:
        return "rebounds"
    if ast:
        return "assists"
    if stl:
        return "steals"
    if blk:
        return "blocks"
    if "turnover" in s:
        return "turnovers"
    return None


COUNT_STATS = {"first_td", "td_1h", "td_1q", "receptions", "pass_tds", "pass_att", "pass_cmp", "ints", "rush_att", "anytime_td", "fg_made", "kick_pts",
               "tackles", "sacks", "threes", "steals", "blocks", "stl_blk", "turnovers"}
CV = {"pass_yds": 0.30, "rush_yds": 0.55, "rec_yds": 0.65, "rush_rec_yds": 0.50, "pass_rush_yds": 0.30,
      "long_rec": 0.55, "long_rush": 0.6, "long_pass": 0.35,
      "points": 0.32, "rebounds": 0.40, "assists": 0.45, "pra": 0.26, "pts_reb": 0.29, "pts_ast": 0.30, "reb_ast": 0.36}


# --------------------------------------------------------------------------------------
# Probability helpers
# --------------------------------------------------------------------------------------
def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def phi_inv(p):
    p = min(max(p, 1e-6), 1 - 1e-6)
    lo, hi = -8.0, 8.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if phi(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def pois_over(lam, line):
    """P(X > line) for Poisson(lam)."""
    k = math.floor(line)
    if lam <= 0:
        return 0.0
    cdf, term = 0.0, math.exp(-lam)
    for i in range(0, k + 1):
        if i > 0:
            term *= lam / i
        cdf += term
    return max(0.0, min(1.0, 1 - cdf))


def lam_from_over(p_over, line):
    lo, hi = 1e-4, 60.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if pois_over(mid, line) < p_over:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def parse_am(a):
    if a is None:
        return None
    if isinstance(a, str) and a.strip().upper() in ("EVEN", "EV"):
        return 100.0
    return float(a)


def am_to_prob(a):
    a = parse_am(a)
    return 100 / (a + 100) if a > 0 else -a / (-a + 100)


def am_to_dec(a):
    a = parse_am(a)
    return 1 + (a / 100 if a > 0 else 100 / -a)


def sigma_for(key, mu, sample):
    base = max(CV.get(key, 0.5) * max(mu, 1), 2.5)
    if len(sample) >= 4:
        m = sum(sample) / len(sample)
        sd = math.sqrt(sum((x - m) ** 2 for x in sample) / (len(sample) - 1))
        return math.sqrt(0.5 * sd ** 2 + 0.5 * base ** 2)
    return base


def p_over_from_mu(key, mu, line, sigma):
    if key in COUNT_STATS:
        return pois_over(max(mu, 0.01), line)
    return phi((mu - line) / max(sigma, 0.5))


def shift_line(key, book_line, p_over_book, target_line, sigma):
    """Given a fair P(over book_line), estimate fair P(over target_line)."""
    if abs(book_line - target_line) < 1e-9:
        return p_over_book
    if key in COUNT_STATS:
        lam = lam_from_over(p_over_book, book_line)
        return pois_over(lam, target_line)
    mu = book_line + sigma * phi_inv(p_over_book)
    return phi((mu - target_line) / sigma)


def breakevens(payout_packages):
    """Per-pick probability needed to break even for each Pick6 entry size."""
    out = {}
    for pkg in payout_packages or []:
        n = pkg["pickSetSize"]
        tiers = {t["numberOfPicksCorrect"]: t["guaranteedMultiplier"] for t in pkg["payoutTiers"]}
        lo, hi = 0.3, 0.95
        for _ in range(60):
            p = (lo + hi) / 2
            ev = sum(m * math.comb(n, k) * p ** k * (1 - p) ** (n - k) for k, m in tiers.items())
            if ev < 1:
                lo = p
            else:
                hi = p
        out[n] = {"breakeven": round((lo + hi) / 2, 4), "payouts": {str(k): v for k, v in sorted(tiers.items(), reverse=True)}}
    return out


# --------------------------------------------------------------------------------------
# DraftKings Pick6
# --------------------------------------------------------------------------------------
def pick6_sport(sport):
    root, got = None, None
    pill = {"NFL": "1-1", "NBA": "4-4", "CFB": "5-5"}.get(sport)
    for attempt in range(6):  # Pick6 sometimes falls back to another sport's page - retry (alternating URL styles)
        params = {"sport": sport} if attempt % 2 == 0 else {"sport": sport, "pill": pill}
        txt = get(f"{P6}/_root.data", params=params, as_text=True)
        try:
            r = turbo_decode(txt)["routes/_homeShared"]["data"] if txt else None
        except Exception as e:
            r = None
            log(f"[pick6] {sport}: decode failed {e}")
        got = (r or {}).get("selectedSportLeague", {}).get("league", {}).get("leagueAbbreviation")
        for sl in (r or {}).get("sportLeagues") or []:
            ab = (sl.get("league") or {}).get("leagueAbbreviation")
            if ab in SPORTS and sl.get("nextStartTimes"):
                NEXT_START[ab] = sl["nextStartTimes"][:3]
        if r and got == sport:
            root = r
            break
        time.sleep(3 + 3 * attempt)
    if not root:
        log(f"[pick6] {sport}: no active slate (page returned {got})")
        return [], {}
    payouts = breakevens(root.get("entryDetails", {}).get("payoutPackages"))
    groups = root.get("pickGroups") or []
    props = []
    seen = set()
    for g in groups:
        pg = g["pickGroupId"]
        slate = (g.get("startTimeSuffix") or "").strip(" ()") or "Main"
        cats = None
        if pg == int(root.get("pickGroupId") or 0):
            cats = root["pickCardsResponse"].get("orderedPickCategoryIds")
        else:
            t2 = get(f"{P6}/_root.data", params={"sport": sport, "pickGroup": pg, "pill": pill}, as_text=True)
            try:
                cats = turbo_decode(t2)["routes/_homeShared"]["data"]["pickCardsResponse"].get("orderedPickCategoryIds")
            except Exception:
                cats = None
        cats = cats or [1]
        for cat in cats:
            d = get(f"{P6}/resources/pickCardsByCategory/{pg}/{cat}")
            if not d:
                continue
            catname = (d.get("pickCategoryById", {}).get(str(cat)) or {}).get("categoryName", "")
            mkts = d.get("pickSixMarketById", {})
            ents = d.get("entityInfoByDkId", {})
            comps = d.get("competitionById", {})
            teams = d.get("displayTeamById", {})
            promos = {int(k): v.get("promotionalPickType") for k, v in (d.get("promotionalPickConfigurationsByPromotionTypeId") or {}).items()}
            for card in d.get("pickCardByPickableId", {}).values():
                pid = card["pickableId"]
                if pid in seen:
                    continue
                seen.add(pid)
                default = None
                ladder = []
                for m in card.get("activePickableMarkets", []):
                    sels = {s["statLinePropositionId"]: s["standingsMultiplier"] for s in m.get("activeSelections", [])}
                    if m["pickableMarketId"] == card.get("defaultPickableMarketId"):
                        default = (m, sels)
                    elif not m.get("isPaused"):
                        ladder.append({"line": m["targetValue"], "more": sels.get(1), "less": sels.get(2)})
                if not default:
                    continue
                m, sels = default
                mk = mkts.get(str(m["pickSixMarketId"]), {})
                names, team, opp, pos, game, start, comp_id = [], "", "", "", "", "", None
                for e in card.get("entities", []):
                    info = ents.get(str(e["dkId"]), {})
                    names.append(info.get("fullName") or info.get("name") or str(e["dkId"]))
                    for cid in e.get("compIds", []):
                        c = comps.get(str(cid))
                        if not c:
                            continue
                        comp_id = cid
                        game, start = c.get("name", ""), c.get("startTime", "")
                        ec = (c.get("entityCompByDkId") or {}).get(str(e["dkId"]), {})
                        tid = ec.get("teamId")
                        pos = ec.get("position", "")
                        team = (teams.get(str(tid)) or {}).get("name", "")
                        other = c.get("awayTeamId") if tid == c.get("homeTeamId") else c.get("homeTeamId")
                        opp = (teams.get(str(other)) or {}).get("name", "")
                img = (ents.get(str(card["entities"][0]["dkId"]), {}).get("imageUrls") or {}).get("160", "") if card.get("entities") else ""
                props.append({
                    "id": pid, "sport": sport, "pickGroupId": pg, "slate": slate, "category": catname,
                    "player": " + ".join(names), "dkIds": [e["dkId"] for e in card.get("entities", [])],
                    "team": team, "opp": opp, "pos": pos, "game": game, "start": start, "compId": comp_id,
                    "stat": mk.get("name", ""), "statKey": full_key(mk.get("name", ""), sport),
                    "line": m["targetValue"], "marketId": m["pickableMarketId"],
                    "moreMult": sels.get(1), "lessMult": sels.get(2),
                    "promo": promos.get(m.get("promoPickTypeId")) if m.get("promoPickTypeId") not in (None, 1) else None,
                    "ladder": sorted(ladder, key=lambda x: x["line"]), "img": img,
                    "url": f"{P6}/?sport={sport}",
                })
    log(f"[pick6] {sport}: {len(props)} props across {len(groups)} slates")
    return props, payouts


def pick6_card(p):
    d = get(f"{P6}/resources/pickableEntityCard/{p['id']}/{p['pickGroupId']}", params={"pickableMarketId": p["marketId"]})
    if not d:
        return
    try:
        stats = (d.get("statistics") or [{}])[0]
        games = []
        for g in stats.get("singleGameStatistics") or []:
            if g.get("isCurrentCompetition"):
                continue
            c = g.get("competition") or {}
            games.append({"opp": c.get("name", ""), "date": (c.get("startTime") or "")[:10], "wk": g.get("weekNumber"),
                          "val": g.get("statValue"), "score": f"{c.get('awayTeamScore', '')}-{c.get('homeTeamScore', '')}"})
        p["log"] = games
        p["seasonAvg"] = stats.get("seasonAverageStatValue")
        p["avgLabel"] = stats.get("averageStatisticDescription", "")
        news = d.get("news") or []
        if news:
            p["news"] = {"summary": news[0].get("summary", ""), "details": (news[0].get("details") or "")[:500], "date": (news[0].get("postedOnDateTime") or "")[:10]}
        tabs = []
        for t in d.get("infoTableTabs") or []:
            rows = [[c.get("itemValue") for c in sorted(r.get("tableRowColumnItems", []), key=lambda x: x.get("sortOrder", 0))]
                    for r in sorted(t.get("tableRows", []), key=lambda x: x.get("sortOrder", 0))]
            tabs.append({"name": t.get("tabName"), "caption": (t.get("tableDetail") or {}).get("detailCaption", ""),
                         "headers": [h.get("columnName") for h in t.get("tableColumnHeaders", [])], "rows": rows})
        p["matchup"] = tabs
        ent = (d.get("pickable", {}).get("pickableEntities") or [{}])[0]
        comp = ((ent.get("pickableCompetitions") or [{}])[0]).get("competitionSummary") or {}
        if comp:
            p["homeTeam"] = f"{comp.get('homeTeam', {}).get('city', '')} {comp.get('homeTeam', {}).get('name', '')}".strip()
            p["awayTeam"] = f"{comp.get('awayTeam', {}).get('city', '')} {comp.get('awayTeam', {}).get('name', '')}".strip()
        st = ((ent.get("pickableCompetitions") or [{}])[0]).get("statuses") or []
        if st:
            p["status"] = ", ".join(s.get("statusName") or s.get("name") or str(s) for s in st if isinstance(s, dict)) or ""
    except Exception as e:
        log(f"[pick6 card] {p['id']}: {e}")


# --------------------------------------------------------------------------------------
# Sportsbooks
# --------------------------------------------------------------------------------------
def add_line(book_lines, book, player, key, line, over, under, sport, fair=None):
    if key is None or line is None or not player:
        return
    e = {"book": book, "line": float(line), "over": over, "under": under}
    if fair is not None:
        e["fair"] = fair
    book_lines.setdefault((norm_name(player), key), []).append(e)


def add_multiway(book_lines, book, rows, key, sport):
    """rows = [(player, american)] for a one-winner market (e.g. first TD scorer): de-vig by the field total."""
    probs = [(pl, am_to_prob(a)) for pl, a in rows if pl and a]
    tot = sum(p for _, p in probs)
    if tot <= 0:
        return 0
    for pl, p in probs:
        add_line(book_lines, book, pl, key, 0.5, None, None, sport, fair=p / max(tot, 1.0))
    return len(probs)


def kambi(sport, book_lines, games):
    path = SPORTS[sport]["kambi"]
    lv = get(f"{KAMBI}/listView/{path}.json", params={"lang": "en_US", "market": "US"})
    if not lv:
        log(f"[kambi] {sport}: blocked/empty")
        return
    evs = [e["event"] for e in lv.get("events", []) if e.get("event", {}).get("state") != "FINISHED"]

    def one(ev):
        return ev, get(f"{KAMBI}/betoffer/event/{ev['id']}.json", params={"lang": "en_US", "market": "US", "includeParticipants": "true"})

    n = 0
    with ThreadPoolExecutor(6) as ex:
        for ev, bo in ex.map(one, evs):
            if not bo:
                continue
            g = games.setdefault(game_key(ev.get("awayName", ""), ev.get("homeName", "")),
                                 {"away": ev.get("awayName"), "home": ev.get("homeName"), "start": ev.get("start"), "sport": sport, "books": {}})
            gl = g["books"].setdefault("BetRivers", {})
            for offer in bo.get("betOffers", []):
                lab = offer.get("criterion", {}).get("label", "")
                outs = offer.get("outcomes", [])
                if "MAIN" in offer.get("tags", []) or offer.get("main"):
                    pass
                if lab in ("Moneyline", "Moneyline - Including Overtime") and len(outs) == 2 and "ml" not in gl:
                    gl["ml"] = {o.get("participant") or o.get("label"): o.get("oddsAmerican") for o in outs}
                if (lab == "Point Spread" or (lab.startswith("Point Spread") and "Including Overtime" in lab)) and "spread" not in gl and len(outs) == 2:
                    gl["spread"] = {o.get("participant") or o.get("label"): [o.get("line", 0) / 1000, o.get("oddsAmerican")] for o in outs}
                if lab.startswith("Total Points") and "Including Overtime" in lab and "total" not in gl and len(outs) == 2:
                    gl["total"] = [outs[0].get("line", 0) / 1000, {o["label"]: o.get("oddsAmerican") for o in outs}]
                sk = special_key(lab) if sport in ("NFL", "CFB") else None
                if sk == "first_td":
                    n += add_multiway(book_lines, "BetRivers", [(o.get("participant"), o.get("oddsAmerican")) for o in outs if o.get("participant")], sk, sport)
                    continue
                if sk in ("td_1h", "td_1q"):
                    for o in outs:
                        if o.get("participant") and o.get("oddsAmerican"):
                            add_line(book_lines, "BetRivers", o["participant"], sk, 0.5, o["oddsAmerican"], None, sport); n += 1
                    continue
                # player props
                is_player = "player" in lab.lower() or "by the" in lab.lower() or offer.get("betOfferType", {}).get("name", "").startswith("Player")
                if not is_player or PARTIAL.search(lab):
                    if not (lab in ("Touchdown Scorer",) or lab.startswith("Player to score a Touchdown - Including")):
                        continue
                key = stat_key(lab, sport)
                if key == "anytime_td":
                    for o in outs:
                        if o.get("participant") and o.get("oddsAmerican") and o.get("label", "").lower() in ("yes", o.get("participant", "").lower()):
                            add_line(book_lines, "BetRivers", o["participant"], key, 0.5, o["oddsAmerican"], None, sport)
                            n += 1
                    continue
                ov = next((o for o in outs if o.get("type") == "OT_OVER" or o.get("label") == "Over"), None)
                un = next((o for o in outs if o.get("type") == "OT_UNDER" or o.get("label") == "Under"), None)
                if ov and ov.get("participant") and ov.get("line") is not None:
                    add_line(book_lines, "BetRivers", ov["participant"], key, ov["line"] / 1000, ov.get("oddsAmerican"),
                             un.get("oddsAmerican") if un else None, sport)
                    n += 1
    log(f"[kambi] {sport}: {len(evs)} events, {n} player lines")


BOV_RE = re.compile(r"^(?P<stat>.+?) - (?P<player>[^()]+?)\s*(\((?P<team>[^)]+)\))?$")


def bovada(sport, book_lines, games):
    path = SPORTS[sport]["bovada"]
    lst = get(f"{BOVADA}/{path}", params={"marketFilterId": "def", "preMatchOnly": "true", "lang": "en"})
    if not lst:
        log(f"[bovada] {sport}: blocked/empty")
        return
    evs = [e for grp in lst for e in grp.get("events", [])]

    def one(e):
        return e, get(f"{BOVADA}{e['link']}", params={"lang": "en"})

    n = 0
    with ThreadPoolExecutor(6) as ex:
        for e, det in ex.map(one, evs):
            try:
                ev = det[0]["events"][0] if det else e
            except Exception:
                ev = e
            comps = ev.get("competitors", [])
            home = next((c["name"] for c in comps if c.get("home")), "")
            away = next((c["name"] for c in comps if not c.get("home")), "")
            g = games.setdefault(game_key(away, home), {"away": away, "home": home,
                                                         "start": datetime.fromtimestamp(ev.get("startTime", 0) / 1000, timezone.utc).isoformat(), "sport": sport, "books": {}})
            gl = g["books"].setdefault("Bovada", {})
            for dg in ev.get("displayGroups", []):
                for m in dg.get("markets", []):
                    per = m.get("period", {})
                    desc = m.get("description", "")
                    outs = m.get("outcomes", [])
                    pdesc = (per.get("description") or "").lower()
                    if desc == "Anytime Touchdown Scorer" and pdesc in ("first half", "1st quarter"):
                        k2 = "td_1h" if pdesc == "first half" else "td_1q"
                        for o in outs:
                            add_line(book_lines, "Bovada", o["description"], k2, 0.5, o["price"].get("american"), None, sport); n += 1
                        continue
                    if desc == "First Touchdown Scorer" and per.get("main"):
                        n += add_multiway(book_lines, "Bovada", [(o["description"], o["price"].get("american")) for o in outs], "first_td", sport)
                        continue
                    if not per.get("main"):
                        continue
                    if dg.get("description") == "Game Lines":
                        if desc == "Moneyline" and "ml" not in gl:
                            gl["ml"] = {o["description"]: o["price"].get("american") for o in outs}
                        elif desc == "Point Spread" and "spread" not in gl:
                            gl["spread"] = {o["description"]: [float(o["price"].get("handicap") or 0), o["price"].get("american")] for o in outs}
                        elif desc == "Total" and "total" not in gl and outs:
                            gl["total"] = [float(outs[0]["price"].get("handicap") or 0), {o["description"]: o["price"].get("american") for o in outs}]
                        continue
                    if "Anytime Touchdown Scorer" in desc:
                        for o in outs:
                            add_line(book_lines, "Bovada", o["description"], "anytime_td", 0.5, o["price"].get("american"), None, sport)
                            n += 1
                        continue
                    if desc.lower().startswith("alternate") or PARTIAL.search(desc):
                        continue
                    mm = BOV_RE.match(desc)
                    if not mm or len(outs) != 2:
                        continue
                    key = stat_key(mm.group("stat"), sport)
                    ov = next((o for o in outs if o.get("type") == "O" or o["description"] == "Over"), None)
                    un = next((o for o in outs if o.get("type") == "U" or o["description"] == "Under"), None)
                    if ov and ov["price"].get("handicap"):
                        add_line(book_lines, "Bovada", mm.group("player"), key, ov["price"]["handicap"], ov["price"].get("american"),
                                 un["price"].get("american") if un else None, sport)
                        n += 1
    log(f"[bovada] {sport}: {len(evs)} events, {n} player lines")


ODDSAPI_MARKETS = {
    "NFL": "player_pass_yds,player_rush_yds,player_reception_yds,player_receptions,player_rush_reception_yds,player_pass_tds,player_anytime_td",
    "CFB": "player_pass_yds,player_rush_yds,player_reception_yds,player_receptions,player_pass_tds",
    "NBA": "player_points,player_rebounds,player_assists,player_threes,player_points_rebounds_assists",
}
ODDSAPI_KEYMAP = {"player_pass_yds": "pass_yds", "player_rush_yds": "rush_yds", "player_reception_yds": "rec_yds", "player_receptions": "receptions",
                  "player_rush_reception_yds": "rush_rec_yds", "player_pass_tds": "pass_tds", "player_anytime_td": "anytime_td",
                  "player_points": "points", "player_rebounds": "rebounds", "player_assists": "assists", "player_threes": "threes",
                  "player_points_rebounds_assists": "pra"}


def odds_api(sport, book_lines, games, wanted_games):
    key = os.environ.get("ODDS_API_KEY")
    if not key:
        return
    sk = SPORTS[sport]["oddsapi"]
    evs = get(f"{ODDS_API}/sports/{sk}/events", params={"apiKey": key}) or []
    max_events = int(os.environ.get("ODDS_API_MAX_EVENTS", "16" if wanted_games is not None else "6"))
    if wanted_games is None:  # sportsbook mode: next ~30h of games only (saves API credits), soonest first
        horizon = datetime.now(timezone.utc) + timedelta(hours=30)
        evs = sorted((e for e in evs if (parse_t(e.get("commence_time")) or horizon) <= horizon
                      and (parse_t(e.get("commence_time")) or horizon) > datetime.now(timezone.utc)),
                     key=lambda e: e.get("commence_time", ""))[:max_events]
    else:
        evs = [e for e in evs if any(w in (e.get("home_team", "") + e.get("away_team", "")).lower() for w in wanted_games)][:max_events]
    n = 0
    for e in evs:
        d = get(f"{ODDS_API}/sports/{sk}/events/{e['id']}/odds",
                params={"apiKey": key, "regions": "us", "markets": ODDSAPI_MARKETS[sport], "oddsFormat": "american"})
        if not d:
            continue
        for bk in d.get("bookmakers", []):
            bname = bk.get("title", bk.get("key"))
            for m in bk.get("markets", []):
                ck = ODDSAPI_KEYMAP.get(m["key"])
                pairs = {}
                for o in m.get("outcomes", []):
                    pl = o.get("description") or o.get("name")
                    side = o.get("name", "").lower()
                    if ck == "anytime_td":
                        add_line(book_lines, bname, pl, ck, 0.5, o.get("price"), None, sport); n += 1
                        if "draftkings" in bname.lower():
                            SB_META[(norm_name(pl), ck)] = {"sport": sport, "player": pl, "game": f"{e.get('away_team')} @ {e.get('home_team')}", "start": e.get("commence_time", "")}
                        continue
                    pairs.setdefault((pl, o.get("point")), {})[side] = o.get("price")
                for (pl, pt), sides in pairs.items():
                    if pt is not None and "over" in sides:
                        add_line(book_lines, bname, pl, ck, pt, sides.get("over"), sides.get("under"), sport); n += 1
                        if "draftkings" in bname.lower():
                            SB_META[(norm_name(pl), ck)] = {"sport": sport, "player": pl, "game": f"{e.get('away_team')} @ {e.get('home_team')}", "start": e.get("commence_time", "")}
    log(f"[odds-api] {sport}: {len(evs)} events, {n} player lines")


SB_LABEL = {"pass_yds": ("Passing Yards", "Passing"), "rush_yds": ("Rushing Yards", "Rushing"), "rec_yds": ("Receiving Yards", "Receiving"),
            "receptions": ("Receptions", "Receiving"), "rush_rec_yds": ("Rush + Rec Yards", "Rushing"), "pass_tds": ("Passing TDs", "Passing"),
            "anytime_td": ("Anytime TD", "Touchdowns"), "points": ("Points", "Points"), "rebounds": ("Rebounds", "Rebounds"),
            "assists": ("Assists", "Assists"), "threes": ("3-Pointers Made", "3-Pointers"), "pra": ("Pts + Rebs + Asts", "Pts+Rebs+Asts")}
# A "play" must be likely to HIT (accuracy first), have a real price edge, and be confirmed by several agreeing books.
SB_MIN_EDGE, SB_MIN_OTHER_BOOKS, SB_MIN_PROB, SB_MAX_SPREAD = 0.03, 3, 0.55, 0.06
SB_TAIL_HAIRCUT = 0.03  # tails of the line-shift model are the least reliable part - shave probability to stay conservative


def sb_props(book_lines):
    """Props for sportsbook mode: everything DraftKings' sportsbook lists, with the other books as the price check."""
    out = []
    for (nm, key), meta in SB_META.items():
        dk = [e for e in book_lines.get((nm, key), []) if "draftkings" in e["book"].lower()]
        if not dk or key not in SB_LABEL:
            continue
        stat, cat = SB_LABEL[key]
        out.append({"id": zlib.crc32(f"{nm}|{key}|{meta['start']}".encode()), "sb": True, "sport": meta["sport"], "slate": "Sportsbook", "category": cat,
                    "player": meta["player"], "team": "", "opp": "", "pos": "", "game": meta["game"], "start": meta["start"],
                    "stat": stat, "statKey": key, "line": dk[0]["line"], "moreMult": 1, "lessMult": None if key == "anytime_td" else 1,
                    "promo": None, "ladder": [], "log": [], "img": "", "dkIds": [meta["player"]],
                    "homeTeam": meta["game"].split(" @ ")[-1], "awayTeam": meta["game"].split(" @ ")[0]})
    return out


def analyse_sb(p, book_lines):
    """Sportsbook mode: consensus of the OTHER books (de-vigged, moved to DraftKings' line) vs DraftKings' own price."""
    key, line = p["statKey"], p["line"]
    ents = book_lines.get((norm_name(p["player"]), key), [])
    dk = next((e for e in ents if "draftkings" in e["book"].lower() and abs(e["line"] - line) < 1e-9), None)
    others, seen = [], set()
    sigma = sigma_for(key, line or 1, [])
    for e in ents:
        if "draftkings" in e["book"].lower() or (e["book"], e["line"]) in seen:
            continue
        fo = fair_over(e)
        if fo is None:
            continue
        if abs(e["line"] - line) > max(1.0, 0.06 * line):  # a far-away line makes the line-shift guess noisy - ignore it
            continue
        seen.add((e["book"], e["line"]))
        others.append({"book": e["book"], "line": e["line"], "over": e["over"], "under": e["under"], "fair": round(fo, 3),
                       "atP6": round(shift_line(key, e["line"], fo, line, sigma), 3)})
    p["books"], p["basis"] = others, "market"
    cx = p.get("ctx") or {}
    if cx.get("out"):  # ruled out / doubtful on the injury report: no pick (a prop on a player who sits is void)
        p["pMore"] = p["pLess"] = p["pick"] = p["value"] = None
        p["play"], p["status"] = False, cx.get("status")
        return
    if not dk or not others:
        p["pMore"] = p["pLess"] = p["pick"] = p["value"] = None
        p["play"] = False
        return
    p_mkt = sum(b["atP6"] for b in others) / len(others)
    p_ctx = ctx_over(p, key, line)
    p["pMarket"] = round(p_mkt, 3)
    if p_ctx is not None and cx.get("n", 0) >= 6:
        w = 0.2 if key in ("anytime_td", "first_td", "td_1h", "td_1q") else 0.35  # market stays the anchor; context moves it
        p_over, p["basis"] = (1 - w) * p_mkt + w * p_ctx, "market+context"
    else:
        p_over, p_ctx = p_mkt, None
    p_over = min(max(p_over, 0.005), 0.995)
    opts = []
    if dk["over"] is not None:
        opts.append(("MORE", p_over, dk["over"]))
    if dk["under"] is not None:
        opts.append(("LESS", 1 - p_over, dk["under"]))
    if not opts:
        p["pMore"] = p["pLess"] = p["pick"] = p["value"] = None
        p["play"] = False
        return
    side, ps, price = max(opts, key=lambda o: o[1] * am_to_dec(o[2]))
    edge = ps * am_to_dec(price) - 1
    model_key = key
    p["pMore"] = round(p_over, 3)
    p["pLess"] = round(1 - p_over, 3) if dk["under"] is not None else None
    p["pick"], p["pPick"], p["value"] = side, round(ps, 3), round(edge, 3)
    p["proj"] = round(max(lam_from_over(p_over, line) if key in COUNT_STATS else line + sigma * phi_inv(p_over), 0), 1)
    p["boosted"] = False
    p["bestAlt"] = None
    spread = max(b["atP6"] for b in others) - min(b["atP6"] for b in others)
    p["spread"] = round(spread, 3)
    # "X+" thresholds with a high model hit chance (Kalshi-style legs): consensus line shifted to each threshold, minus a tail haircut
    p["safe"] = []
    if key != "anytime_td" and len(others) >= SB_MIN_OTHER_BOOKS and spread <= SB_MAX_SPREAD:
        step = 5 if key in ("pass_yds", "rush_yds", "rec_yds", "rush_rec_yds") else 1
        for t in range(step, int(line * 1.25) + step, step):
            pr = shift_line(key, line, p_over, t - 0.5, sigma) - SB_TAIL_HAIRCUT
            if 0.7 <= pr <= 0.97:
                p["safe"].append([t, round(pr, 3)])
    agree = apply_grade(p, side, p_ctx, p_mkt, key in LONGSHOT_KEYS)
    p["play"] = bool(edge >= SB_MIN_EDGE and ps >= SB_MIN_PROB and len(others) >= SB_MIN_OTHER_BOOKS and spread <= SB_MAX_SPREAD and agree)
    p["where"] = [{"venue": "DraftKings", "line": line, "price": str(price), "p": round(ps, 3), "score": round(edge, 3)}]
    p["bestVenue"] = "DraftKings"


def sb_headshots(props, prev):
    """ESPN headshot per player (same search call the Pick6 profile code uses); reuses last run's images."""
    league = {"NFL": "nfl", "CFB": "college-football", "NBA": "nba"}
    cached = {pk: v.get("img") for pk, v in (prev.get("players") or {}).items() if v.get("img")}
    todo = {}
    for p in props:
        if p["player"] in cached:
            p["img"] = cached[p["player"]]
        else:
            todo.setdefault((p["sport"], p["player"]), []).append(p)

    def find(k):
        sport, name = k
        d = get(f"{ESPN_WEB}/search", params={"query": name, "type": "player", "limit": 5}) or {}
        for it in d.get("items", []):
            if it.get("league") == league[sport] and norm_name(it.get("displayName")) == norm_name(name):
                return k, f"https://a.espncdn.com/i/headshots/{league[sport]}/players/full/{it['id']}.png"
        return k, None
    with ThreadPoolExecutor(8) as ex:
        for k, url in ex.map(find, list(todo)[:400]):
            for p in todo[k]:
                p["img"] = url or ""
    log(f"[headshots] {sum(1 for p in props if p.get('img'))}/{len(props)} props have a photo")


def game_key(away, home):
    return f"{norm_name(away)}@{norm_name(home)}"


# --------------------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------------------
def fair_over(entry):
    """No-vig probability of OVER at the book line."""
    if entry.get("fair") is not None:
        return entry["fair"]
    if entry["over"] is None:
        return None
    po = am_to_prob(entry["over"])
    if entry["under"] is not None:
        pu = am_to_prob(entry["under"])
        return cm.shin_two_way(po, pu)  # Shin method (same as DK-Research-Bot) instead of dividing by the sum
    return po / 1.07  # one-sided market (e.g. anytime TD): strip ~7% hold


LONGSHOT_KEYS = ("anytime_td", "first_td", "td_1h", "td_1q")


def ctx_over(p, key, line):
    """P(over line) from the context-adjusted expected stat (recency + home/road + defense + rest + travel + injuries...)."""
    c = p.get("ctx")
    if not c or c.get("mu") is None or line is None:
        return None
    mu = c["mu"]
    base = max(CV.get(key, 0.5) * max(mu, 1), 2.5)
    sigma = math.sqrt(0.5 * c["sd"] ** 2 + 0.5 * base ** 2) if c.get("sd") else base
    pc = p_over_from_mu(key, max(mu, 0.05), line, sigma)
    if key not in LONGSHOT_KEYS:
        pc = 0.5 + 0.8 * (pc - 0.5)  # small samples: don't let the stats model sound surer than it is
    return min(max(pc, 0.02), 0.98)


def apply_grade(p, side, p_ctx, p_mkt=None, longshot=False):
    """Attach the A-F matchup grade for the picked side (and the defense-only letter). Returns False if the context disagrees."""
    c = p.get("ctx") or {}
    if p_ctx is None:
        p["mg"] = p["dg"] = None
        return True
    mg, dg, sc = cm.grade(side, p_ctx, c.get("f") or {}, p_mkt, longshot)
    p["pCtx"], p["mg"], p["dg"], p["mscore"], p["ctxProj"] = round(p_ctx, 3), mg, dg, sc, round(c["mu"], 2)
    pc = p_ctx if side == "MORE" else 1 - p_ctx
    if longshot and p_mkt is not None:  # a long shot never reaches 50%: agree when the context is not below the market
        agree = pc >= (p_mkt if side == "MORE" else 1 - p_mkt) - 0.01
    else:
        agree = pc >= 0.5
    return agree and mg != "F"


def analyse(p, book_lines, best_be):
    key = p["statKey"]
    line = p["line"]
    vals = [g["val"] for g in p.get("log", []) if isinstance(g.get("val"), (int, float))]
    season = p.get("seasonAvg")
    l5 = sum(vals) / len(vals) if vals else None
    if season is not None and l5 is not None:
        mu = 0.55 * season + 0.45 * l5
    else:
        mu = season if season is not None else l5
    p["l5Avg"] = round(l5, 2) if l5 is not None else None
    p["hitL5"] = [sum(1 for v in vals if v > line), len(vals)] if vals else None
    p["proj"] = round(mu, 2) if mu is not None else None
    model_key = key or ("_count" if (line or 0) < 10 else "_cont")
    if model_key == "_count":
        COUNT_STATS.add("_count")
    sigma = sigma_for(model_key, mu or line or 1, vals)

    # 1) stats-only probability (shrunk toward 50% because a 5-game sample is small)
    p_stats = None
    longshot = model_key in ("anytime_td", "first_td", "td_1h", "td_1q") or (p.get("moreMult") or 1) >= 3
    if mu is not None:
        p_stats = p_over_from_mu(model_key, max(mu, 0.05), line, sigma)
        if not longshot:
            p_stats = 0.5 + 0.75 * (p_stats - 0.5)
    stats_only_shrink = 0.8  # extra caution when no sportsbook price backs the number
    pc_ = ctx_over(p, model_key, line)
    if pc_ is not None and (p.get("ctx") or {}).get("n", 0) >= 6:
        p_stats = pc_

    # 2) market probability: de-vigged sportsbook price, shifted to the Pick6 line
    books = []
    names = [norm_name(n) for n in p["player"].split(" + ")]
    if key and len(names) == 1:
        uniq = {}
        for e in book_lines.get((names[0], key), []):
            fo = fair_over(e)
            if fo is None:
                continue
            at_p6 = shift_line(key, e["line"], fo, line, sigma_for(key, e["line"], vals))
            uniq.setdefault((e["book"], e["line"]), {"book": e["book"], "line": e["line"], "over": e["over"], "under": e["under"],
                                                    "fair": round(fo, 3), "atP6": round(at_p6, 3)})
        books = list(uniq.values())
    p_mkt = sum(b["atP6"] for b in books) / len(books) if books else None

    if p_mkt is not None and p_stats is not None and longshot:
        p_over, basis = 0.9 * p_mkt + 0.1 * p_stats, "market+stats"
    elif p_mkt is not None and p_stats is not None:
        p_over, basis = 0.75 * p_mkt + 0.25 * p_stats, "market+stats"
    elif p_mkt is not None:
        p_over, basis = p_mkt, "market"
    elif p_stats is not None:
        p_over, basis = 0.5 + stats_only_shrink * (p_stats - 0.5), "stats"
    else:
        p_over, basis = None, "none"
    p["pStats"] = round(p_stats, 3) if p_stats is not None else None
    p["pMarket"] = round(p_mkt, 3) if p_mkt is not None else None
    p["basis"] = basis
    p["books"] = books
    if p_over is None:
        p["pMore"] = p["pLess"] = p["pick"] = None
        return
    if not longshot and basis != "none":
        # calibration (Nov 16 - Dec 6, 238 graded picks): picks priced ~57% hit 57%, but 60%+ picks hit only ~56% and the
        # model expected 57.6% overall vs 54.6% actual -> pull the probability toward 50% so weak edges stop passing as plays
        p_over = 0.5 + CAL_SHRINK * (p_over - 0.5)
    p_over = min(max(p_over, 0.005), 0.995)
    p["pMore"] = round(p_over, 3)
    # expected stat ("what he's projected to get") implied by the blended probability at the Pick6 line
    p["statProj"] = p["proj"]
    exp = lam_from_over(p_over, line) if model_key in COUNT_STATS else line + sigma * phi_inv(p_over)
    p["proj"] = round(max(exp, 0), 1)
    p["pLess"] = round(1 - p_over, 3) if p.get("lessMult") else None

    # value vs Pick6 break-even, multiplier aware (1.0 = neutral pick)
    v_more = p_over * (p.get("moreMult") or 1) / best_be - 1 if p.get("moreMult") else None
    v_less = (1 - p_over) * p["lessMult"] / best_be - 1 if p.get("lessMult") else None
    p["boosted"] = bool((p.get("moreMult") or 1) != 1 or (p.get("lessMult") not in (None, 1)))
    if v_less is not None and (v_more is None or v_less > v_more):
        side, p_side, val, mult = "LESS", 1 - p_over, v_less, p["lessMult"]
    else:
        side, p_side, val, mult = "MORE", p_over, v_more if v_more is not None else p_over / best_be - 1, p.get("moreMult") or 1
    p["pick"], p["pPick"], p["value"] = side, round(p_side, 3), round(val, 3)
    # "play" = a real recommendation: positive edge AND backed by at least one sportsbook price.
    # Stats-only numbers and forced one-sided picks (e.g. anytime TD has no Less) are shown, never counted as plays.
    p["play"] = bool(val > 0 and books and apply_grade(p, side, ctx_over(p, model_key, line), p_mkt, longshot))

    # alt ladder (MORE only on Pick6)
    lad = []
    for a in p.get("ladder", []):
        if not a.get("more"):
            continue
        pa = shift_line(model_key, line, p_over, a["line"], sigma)
        if 0.08 <= pa <= 0.95:
            lad.append({"line": a["line"], "mult": a["more"], "p": round(pa, 3), "value": round(pa * a["more"] / best_be - 1, 3)})
    p["ladder"] = [[a["line"], a["mult"], a["p"], a["value"]] for a in lad]
    best_alt = max(lad, key=lambda x: x["value"], default=None)
    p["bestAlt"] = best_alt if best_alt and best_alt["value"] > p["value"] else None

    # where to play: DraftKings only - Pick6 (main + alt line) and the DraftKings sportsbook when The Odds API supplies it
    where = [{"venue": "DK Pick6", "line": line, "price": f"{mult}x", "p": round(p_side, 3), "score": round(val, 3)}]
    if p["bestAlt"]:
        where.append({"venue": "DK Pick6 (alt)", "line": best_alt["line"], "price": f"{best_alt['mult']}x", "p": best_alt["p"], "score": best_alt["value"]})
    for b in books:
        if "draftkings" not in b["book"].lower():  # other books feed the probability but are never a place to play
            continue
        price = b["over"] if side == "MORE" else b["under"]
        if price is None:
            continue
        pb = shift_line(model_key, line, p_over, b["line"], sigma)
        pb = pb if side == "MORE" else 1 - pb
        where.append({"venue": b["book"], "line": b["line"], "price": str(price), "p": round(pb, 3), "score": round(pb * am_to_dec(price) - 1, 3)})
    where.sort(key=lambda w: w["score"], reverse=True)
    p["where"] = where
    p["bestVenue"] = where[0]["venue"]


# --------------------------------------------------------------------------------------
# Track record: every recommended pick is saved before kick-off / tip-off, then graded
# against the ESPN box score once the game is over. History lives inside props.json
# (the workflow re-downloads the last published copy at the start of every run).
# --------------------------------------------------------------------------------------
ESPN = "https://site.api.espn.com/apis/site/v2/sports"
ESPN_PATH = {"NFL": "football/nfl", "CFB": "football/college-football", "NBA": "basketball/nba"}
GRADE_AFTER_H = {"NFL": 4.5, "CFB": 4.5, "NBA": 3.5}
GIVE_UP_H = 72
CAL_SHRINK = 0.75  # revisit as the graded sample grows (track.cal in props.json)
WIN_UNIT = 0.909  # win payout (units) for a pick with no Pick6 multiplier, i.e. a standard -110 sportsbook price
GRADEABLE = {
    "NFL": {"pass_yds", "pass_tds", "pass_att", "pass_cmp", "ints", "rush_yds", "rush_att", "rec_yds", "receptions",
            "rush_rec_yds", "pass_rush_yds", "anytime_td", "long_rec", "long_rush", "fg_made", "kick_pts", "tackles", "sacks"},
    "NBA": {"points", "rebounds", "assists", "threes", "steals", "blocks", "turnovers", "pra", "pts_reb", "pts_ast", "reb_ast", "stl_blk"},
}
GRADEABLE["CFB"] = GRADEABLE["NFL"]


def parse_t(s):
    try:
        return datetime.fromisoformat(str(s)[:19]).replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _num(x):
    try:
        return float(x)
    except Exception:
        return None


def _split(x, i):
    """'6-10' / '29/40' -> number at position i."""
    m = re.match(r"\s*(\d+)\s*[-/]\s*(\d+)", str(x or ""))
    return float(m.group(i + 1)) if m else None


def espn_box(sport, event_id, cache):
    if event_id in cache:
        return cache[event_id]
    d = get(f"{ESPN}/{ESPN_PATH[sport]}/summary", params={"event": event_id}) or {}
    out = {}
    for team in d.get("boxscore", {}).get("players", []):
        for cat in team.get("statistics", []):
            labels = cat.get("labels") or cat.get("keys") or []
            name = cat.get("name") or "box"
            for a in cat.get("athletes", []):
                nm = norm_name((a.get("athlete") or {}).get("displayName", ""))
                if nm:
                    out.setdefault(nm, {})[name] = dict(zip(labels, a.get("stats") or []))
    cache[event_id] = out
    return out


def espn_day(sport, day, sb_cache, box_cache):
    """All players from completed games of one sport on one (US) date -> (boxes, all_games_final)."""
    key = (sport, day)
    if key not in sb_cache:
        params = {"dates": day.replace("-", "")}
        if sport == "CFB":
            params.update({"groups": "80", "limit": "400"})
        sb = get(f"{ESPN}/{ESPN_PATH[sport]}/scoreboard", params=params) or {}
        players, final = {}, True
        for ev in sb.get("events", []):
            if not ((ev.get("status") or {}).get("type") or {}).get("completed"):
                final = False
                continue
            players.update(espn_box(sport, ev["id"], box_cache))
        sb_cache[key] = (players, final and bool(sb.get("events")))
    return sb_cache[key]


def actual_value(sport, key, st):
    """Final stat for a player, None if it cannot be graded, 'dnp' if he did not play."""
    if sport == "NBA":
        r = next((v for v in st.values() if "PTS" in v), None)
        if not r or str(r.get("MIN", "")).strip() in ("", "0", "--", "DNP"):
            return "dnp"
        P, R, A = _num(r.get("PTS")), _num(r.get("REB")), _num(r.get("AST"))
        S, B = _num(r.get("STL")), _num(r.get("BLK"))
        vals = {"points": P, "rebounds": R, "assists": A, "threes": _split(r.get("3PT"), 0), "steals": S, "blocks": B,
                "turnovers": _num(r.get("TO"))}
        try:
            vals.update({"pra": P + R + A, "pts_reb": P + R, "pts_ast": P + A, "reb_ast": R + A, "stl_blk": S + B})
        except TypeError:
            pass
        return vals.get(key)
    pa, ru, rc = st.get("passing", {}), st.get("rushing", {}), st.get("receiving", {})
    de, ki = st.get("defensive", {}), st.get("kicking", {})

    def z(d, k):
        v = _num(d.get(k))
        return v if v is not None else 0.0
    vals = {"pass_yds": z(pa, "YDS"), "pass_tds": z(pa, "TD"), "ints": z(pa, "INT"),
            "pass_cmp": _split(pa.get("C/ATT"), 0) or 0.0, "pass_att": _split(pa.get("C/ATT"), 1) or 0.0,
            "rush_yds": z(ru, "YDS"), "rush_att": z(ru, "CAR"), "long_rush": z(ru, "LONG"),
            "rec_yds": z(rc, "YDS"), "receptions": z(rc, "REC"), "long_rec": z(rc, "LONG"),
            "anytime_td": z(ru, "TD") + z(rc, "TD"), "tackles": z(de, "TOT"), "sacks": z(de, "SACKS"),
            "fg_made": _split(ki.get("FG"), 0) or 0.0, "kick_pts": z(ki, "PTS")}
    vals["rush_rec_yds"] = vals["rush_yds"] + vals["rec_yds"]
    vals["pass_rush_yds"] = vals["pass_yds"] + vals["rush_yds"]
    return vals.get(key)


def update_track(track, all_props, now):
    track = track or {}
    if track.get("v") != 2:  # v2: only graded real plays (edge>0 + book-backed), with units + calibration
        track = {"v": 2, "since": now.date().isoformat(), "legacy": {"record": track.get("record"), "since": track.get("since"),
                                                                  "note": "v1 graded every forced pick incl. negative-edge TD props"}}
    pending = track.get("pending") or {}
    cal = track.get("cal") or {}
    rec = track.get("record") or {}
    if not track.get("uFix"):  # one-time: earlier runs paid wins 0 units when Pick6 was off, so u was just -losses
        for r_ in rec.values():
            if abs((r_.get("u") or 0) + r_.get("vl", 0)) < 0.01 and r_.get("vw"):
                r_["u"] = round(WIN_UNIT * r_["vw"] - r_["vl"], 3)
        track["uFix"] = True
    recent = track.get("recent") or []
    byg = track.get("byGrade") or {}
    clv = track.get("clv") or {"n": 0, "sum": 0.0}
    track.setdefault("since", now.date().isoformat())

    # 1) save / refresh every recommendation for games that have not started yet
    for p in all_props:
        t = parse_t(p.get("start"))
        if not p.get("play") or not t or t <= now or " + " in p.get("player", "") \
                or p.get("statKey") not in GRADEABLE.get(p["sport"], ()):
            continue
        pid_ = f"{p['sport']}|{p['id']}"
        old_ = pending.get(pid_) or {}
        pending[pid_] = {"s": p["sport"], "pl": p["player"], "st": p.get("stat"), "k": p["statKey"],
                         "line": p["line"], "pick": p["pick"], "pp": p.get("pPick"),
                         "v": p.get("value"), "t": p["start"][:19],
                         "m": (p.get("moreMult") if p["pick"] == "MORE" else p.get("lessMult")) or 1,
                         "b": p.get("basis"), "nb": len(p.get("books") or []),
                         "g": p.get("mg"), "pm": p.get("pMarket"),
                         "p0": old_.get("p0", p.get("pPick"))}  # first probability we saw: later movement toward our side = closing-line value

    # 2) grade finished games
    sb_cache, box_cache, graded = {}, {}, 0
    for pid, e in list(pending.items()):
        t = parse_t(e["t"])
        if not t or now < t + timedelta(hours=GRADE_AFTER_H.get(e["s"], 4)):
            continue
        days = {(t - timedelta(hours=6)).date().isoformat(), t.date().isoformat()}
        val, final = None, True
        for day in sorted(days):
            players, fin = espn_day(e["s"], day, sb_cache, box_cache)
            final = final and fin
            st = players.get(norm_name(e["pl"]))
            if st is not None:
                val = actual_value(e["s"], e["k"], st)
                break
        if val is None and not (final and now > t + timedelta(hours=12)) and now < t + timedelta(hours=GIVE_UP_H):
            continue  # box score not posted yet - try again next run
        del pending[pid]
        r = rec.setdefault(e["s"], {"w": 0, "l": 0, "push": 0, "void": 0, "vw": 0, "vl": 0, "u": 0.0, "exp": 0.0})
        if val is None or val == "dnp":
            r["void"] += 1
            continue
        res = "push" if val == e["line"] else ("w" if (val > e["line"]) == (e["pick"] == "MORE") else "l")
        r[res] += 1
        if res != "push":
            r["v" + res] += 1
            m_ = e.get("m") or 1
            r["u"] = round(r.get("u", 0.0) + ((m_ - 1 if m_ > 1 else WIN_UNIT) if res == "w" else -1), 3)  # units: Pick6 multiplier, or a -110-style win when there is none
            r["exp"] = round(r.get("exp", 0.0) + (e.get("pp") or 0), 3)  # expected wins, to compare with actual wins
            bk = f"{int((e.get('pp') or 0) * 20) / 20:.2f}"  # 5% probability buckets for calibration
            c = cal.setdefault(bk, [0, 0])
            c[1] += 1
            c[0] += res == "w"
            if e.get("g"):  # record by matchup grade: do A matchups really hit more than C / D ones?
                bg = byg.setdefault(e["g"], [0, 0])
                bg[1] += 1
                bg[0] += res == "w"
            if e.get("p0") is not None and e.get("pp") is not None:
                clv["n"] += 1
                clv["sum"] = round(clv["sum"] + (e["pp"] - e["p0"]), 4)
        graded += 1
        recent.append([e["s"], e["pl"], e["st"], e["line"], e["pick"], val, res, e["t"][:10], e.get("g")])
    track.update({"pending": pending, "record": rec, "recent": recent[-300:], "cal": cal, "byGrade": byg, "clv": clv})
    log(f"[track] graded {graded}, pending {len(pending)}")
    return track


# --------------------------------------------------------------------------------------
# ESPN player profiles: headshot, height, weight, age, school, experience, season averages,
# recent games and the full history vs. tonight's opponent (current + 2 previous seasons).
# --------------------------------------------------------------------------------------
ESPN_WEB = "https://site.web.api.espn.com/apis/common/v3"
ABBR_ALIAS = {"GSW": "GS", "NOP": "NO", "SAS": "SA", "WAS": "WSH", "UTA": "UTAH", "NYK": "NY", "PHO": "PHX", "JAC": "JAX", "LA": "LAR"}
GL_MAP = {
    "points": "points", "totalRebounds": "rebounds", "assists": "assists", "steals": "steals", "blocks": "blocks",
    "turnovers": "turnovers", "minutes": "min", "threePointFieldGoalsMade-threePointFieldGoalsAttempted": "threes",
    "passingYards": "pass_yds", "passingTouchdowns": "pass_tds", "completions": "pass_cmp", "passingAttempts": "pass_att",
    "longPassing": "long_pass", "rushingYards": "rush_yds", "rushingAttempts": "rush_att", "rushingTouchdowns": "rush_td",
    "longRushing": "long_rush", "receptions": "receptions", "receivingTargets": "targets", "receivingYards": "rec_yds",
    "receivingTouchdowns": "rec_td", "longReception": "long_rec", "totalTackles": "tackles", "soloTackles": "solo",
    "passesDefended": "pd", "fieldGoalsMade-fieldGoalAttempts": "fg_made", "totalKickingPoints": "kick_pts",
}
# columns shown in the player pop-up (key, label)
SHOW_COLS = {
    "NBA": [("min", "MIN"), ("points", "PTS"), ("rebounds", "REB"), ("assists", "AST"), ("threes", "3PM"),
            ("steals", "STL"), ("blocks", "BLK"), ("turnovers", "TO"), ("pra", "PRA")],
    "QB": [("pass_cmp", "CMP"), ("pass_att", "ATT"), ("pass_yds", "PYDS"), ("pass_tds", "PTD"), ("ints", "INT"),
           ("rush_att", "CAR"), ("rush_yds", "RYDS"), ("rush_td", "RTD")],
    "SKILL": [("receptions", "REC"), ("targets", "TGT"), ("rec_yds", "RECYD"), ("rec_td", "RECTD"), ("long_rec", "LNG"),
              ("rush_att", "CAR"), ("rush_yds", "RYDS"), ("rush_td", "RTD")],
    "DEF": [("tackles", "TKL"), ("solo", "SOLO"), ("sacks", "SACK"), ("ints", "INT"), ("pd", "PD")],
    "K": [("fg_made", "FGM"), ("kick_pts", "PTS")],
}


def espn_seasons(sport, now):
    if sport == "NBA":
        y = now.year + 1 if now.month >= 9 else now.year
    else:
        y = now.year if now.month >= 7 else now.year - 1
    return [y, y - 1, y - 2]


def gl_parse(sport, g):
    """ESPN gamelog JSON -> {eventId: {date, opp, oppName, at, res, score, season, s:{key:val}}}"""
    names = g.get("names") or []
    is_def = "totalTackles" in names
    is_qb = "QBRating" in names
    meta = g.get("events") or {}
    out = {}
    for st in g.get("seasonTypes") or []:
        label = st.get("displayName", "")
        if "preseason" in label.lower():
            continue
        for cat in st.get("categories") or []:
            if cat.get("type") != "event":
                continue
            for e in cat.get("events") or []:
                eid = e.get("eventId")
                m = meta.get(eid) or {}
                stats = {}
                for n, v in zip(names, e.get("stats") or []):
                    if n == "interceptions":
                        stats["ints"] = _num(v)
                    elif n == "sacks":
                        stats["sacked" if is_qb else "sacks"] = _num(v)
                    elif n in GL_MAP:
                        k = GL_MAP[n]
                        stats[k] = _split(v, 0) if "-" in n else _num(v)
                if sport == "NBA":
                    try:
                        P, R, A, S, B = (stats.get(x) for x in ("points", "rebounds", "assists", "steals", "blocks"))
                        stats.update({"pra": P + R + A, "pts_reb": P + R, "pts_ast": P + A, "reb_ast": R + A, "stl_blk": S + B})
                    except TypeError:
                        pass
                else:
                    if not is_def:
                        stats["rush_rec_yds"] = (stats.get("rush_yds") or 0) + (stats.get("rec_yds") or 0)
                        stats["pass_rush_yds"] = (stats.get("pass_yds") or 0) + (stats.get("rush_yds") or 0)
                        stats["anytime_td"] = (stats.get("rush_td") or 0) + (stats.get("rec_td") or 0)
                opp = m.get("opponent") or {}
                out[eid] = {"date": (m.get("gameDate") or "")[:10], "opp": opp.get("abbreviation", ""), "oppName": opp.get("displayName", ""),
                            "at": m.get("atVs", ""), "res": m.get("gameResult", ""), "score": m.get("score", ""), "season": label,
                            "s": {k: (int(v) if isinstance(v, float) and v.is_integer() else v) for k, v in stats.items() if v is not None}}
    return out


def _team_match(full, abbr, t):
    nf, nd = norm_name(full), norm_name(t.get("displayName", ""))
    if nf and (nf == nd or (t.get("location") and norm_name(t["location"]) == nf)):
        return True
    a = ABBR_ALIAS.get(abbr, abbr)
    return bool(a) and a.upper() == (t.get("abbreviation") or "").upper() and (not nf or nf.split()[-1] in nd.split() or nd.split()[0] in nf)


def form_stats(games, start):
    """Rest, workload and travel from the player's recent game log (most recent first)."""
    t = parse_t(start)
    try:
        ds = [datetime.fromisoformat(g["date"]).replace(tzinfo=timezone.utc) for g in games if g.get("date")]
    except Exception:
        return None
    if not ds or not t:
        return None
    last = ds[0]
    days = (t.date() - last.date()).days
    road = 0
    for g in games:
        if g.get("at") == "@":
            road += 1
        else:
            break
    return {"restDays": max(days - 1, 0), "b2b": days == 1,
            "last7": sum(1 for d in ds if 0 < (t - d).days <= 7), "last14": sum(1 for d in ds if 0 < (t - d).days <= 14),
            "roadStreak": road, "lastAway": bool(games and games[0].get("at") == "@")}


# NFL stadiums: (lat, lon, roof). roof: open | dome | retract (retractable - weather shown, roof may be closed)
NFL_STADIUMS = {
    "cardinals": (33.5276, -112.2626, "retract"), "falcons": (33.7554, -84.4009, "retract"), "ravens": (39.2780, -76.6227, "open"),
    "bills": (42.7738, -78.7870, "open"), "panthers": (35.2258, -80.8528, "open"), "bears": (41.8623, -87.6167, "open"),
    "bengals": (39.0954, -84.5160, "open"), "browns": (41.5061, -81.6995, "open"), "cowboys": (32.7473, -97.0945, "retract"),
    "broncos": (39.7439, -105.0201, "open"), "lions": (42.3400, -83.0456, "dome"), "packers": (44.5013, -88.0622, "open"),
    "texans": (29.6847, -95.4107, "retract"), "colts": (39.7601, -86.1639, "retract"), "jaguars": (30.3239, -81.6373, "open"),
    "chiefs": (39.0489, -94.4839, "open"), "raiders": (36.0909, -115.1833, "dome"), "chargers": (33.9535, -118.3392, "dome"),
    "rams": (33.9535, -118.3392, "dome"), "dolphins": (25.9580, -80.2389, "open"), "vikings": (44.9738, -93.2575, "dome"),
    "patriots": (42.0909, -71.2643, "open"), "saints": (29.9511, -90.0812, "dome"), "giants": (40.8135, -74.0745, "open"),
    "jets": (40.8135, -74.0745, "open"), "eagles": (39.9008, -75.1675, "open"), "steelers": (40.4468, -80.0158, "open"),
    "49ers": (37.4030, -121.9700, "open"), "seahawks": (47.5952, -122.3316, "open"), "buccaneers": (27.9759, -82.5033, "open"),
    "titans": (36.1665, -86.7713, "open"), "commanders": (38.9076, -76.8645, "open"),
}


def add_weather(all_props):
    """Kickoff-hour forecast (Open-Meteo, no key) for NFL games; domes are marked indoors."""
    cache = {}
    for p in all_props:
        if p.get("sport") != "NFL" or not p.get("start"):
            continue
        home = (p.get("homeTeam") or (p.get("game", "").split("@")[-1] if "@" in p.get("game", "") else "")).strip()
        st = NFL_STADIUMS.get(home.split()[-1].lower()) if home else None
        if not st:
            continue
        key = (home, p["start"][:13])
        if key not in cache:
            wx = {"roof": st[2]}
            if st[2] != "dome":
                t = parse_t(p["start"])
                d = get("https://api.open-meteo.com/v1/forecast", params={
                    "latitude": st[0], "longitude": st[1], "hourly": "temperature_2m,precipitation_probability,wind_speed_10m,wind_gusts_10m,wind_direction_10m",
                    "wind_speed_unit": "mph", "temperature_unit": "fahrenheit", "timezone": "UTC", "forecast_days": 7}) if t else None
                try:
                    h = d["hourly"]
                    i = h["time"].index(t.strftime("%Y-%m-%dT%H:00"))
                    wx.update({"temp": round(h["temperature_2m"][i]), "wind": round(h["wind_speed_10m"][i]), "gust": round(h["wind_gusts_10m"][i]),
                               "rain": h["precipitation_probability"][i], "dir": h["wind_direction_10m"][i]})
                except Exception:
                    pass
            cache[key] = wx
        p["wx"] = cache[key]


def _vals_mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


VENUES = {**cm.NBA_ARENAS, **{k: (v[0], v[1]) for k, v in NFL_STADIUMS.items()}}


KALSHI_MARKETS = "https://api.elections.kalshi.com/trade-api/v2/markets"
KALSHI_SERIES = {
    "NBA": {"KXNBAPTS": "points", "KXNBAREB": "rebounds", "KXNBAAST": "assists", "KXNBA3PT": "threes", "KXNBASTL": "steals",
            "KXNBABLK": "blocks", "KXNBAPRA": "pra"},
    "NFL": {"KXNFLPASSYDS": "pass_yds", "KXNFLRSHYDS": "rush_yds", "KXNFLRECYDS": "rec_yds", "KXNFLREC": "receptions",
            "KXNFLPASSTDS": "pass_tds", "KXNFLRRYDS": "rush_rec_yds", "KXNFLPASSCOMP": "pass_cmp", "KXNFLPASSATT": "pass_att"},
}


def kalshi_tickers():
    """{(player, statKey): {threshold: market ticker}} for open Kalshi 'X+' player markets (public data, no key needed)."""
    out = {}
    for sport, series in KALSHI_SERIES.items():
        for ser, key in series.items():
            cursor = None
            for _ in range(6):
                params = {"series_ticker": ser, "status": "open", "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                d = get(KALSHI_MARKETS, params=params) or {}
                for m in d.get("markets", []):
                    name = (m.get("yes_sub_title") or m.get("title") or "").split(":")[0]
                    fs = m.get("floor_strike")
                    if not name or fs is None:
                        continue
                    th, cur = int(round(fs + 0.5)), out.setdefault((norm_name(name), key), {})
                    ct = m.get("close_time") or ""
                    if th not in cur or ct < cur[th][1]:  # the soonest game if a player has two open
                        cur[th] = (m["ticker"], ct)
                cursor = d.get("cursor")
                time.sleep(0.25)  # be gentle with Kalshi's public API
                if not cursor:
                    break
    log(f"[kalshi] {len(out)} player markets with tickers")
    return {k: {t: v[0] for t, v in ths.items()} for k, ths in out.items()}


def espn_enrich(all_props):
    """Returns {pk: profile} and adds p['vs'] (history vs opponent for that stat) to each prop."""
    now = datetime.now(timezone.utc)
    profiles = {}
    by_sport = {}
    for p in all_props:
        if " + " in p.get("player", "") or not p.get("dkIds"):
            continue
        g = p.get("game", "")
        home_abbr = g.split("@")[-1].strip() if "@" in g else ""
        p["_teamFull"] = p.get("homeTeam", "") if p.get("team") == home_abbr else p.get("awayTeam", "")
        p["_oppFull"] = p.get("awayTeam", "") if p.get("team") == home_abbr else p.get("homeTeam", "")
        by_sport.setdefault(p["sport"], {}).setdefault(str(p["dkIds"][0]), p)

    LC, AV, TEAMS = {}, {}, {}
    for sport, players in by_sport.items():
        path = ESPN_PATH[sport]
        tl = get(f"{ESPN}/{path}/teams", params={"limit": 1000}) or {}
        teams = [x["team"] for x in ((tl.get("sports") or [{}])[0].get("leagues") or [{}])[0].get("teams", [])]
        need = {}
        tname = {t["id"]: t.get("displayName", "") for t in teams}
        for pk, p in players.items():
            t = next((t for t in teams if _team_match(p["_teamFull"], p.get("team", ""), t)), None)
            if t:
                need.setdefault(t["id"], []).append(pk)
            if p.get("sb"):  # sportsbook props don't say which team the player is on - look on both rosters
                t2 = next((t for t in teams if _team_match(p["_oppFull"], "", t)), None)
                if t2:
                    need.setdefault(t2["id"], []).append(pk)

        def roster(tid):
            r = get(f"{ESPN}/{path}/teams/{tid}/roster") or {}
            ath = r.get("athletes") or []
            if ath and isinstance(ath[0], dict) and "items" in ath[0]:
                ath = [a for grp in ath for a in grp.get("items", [])]
            return tid, {norm_name(a.get("fullName") or a.get("displayName")): a for a in ath}

        rosters = {}
        with ThreadPoolExecutor(8) as ex:
            for tid, r in ex.map(roster, list(need)):
                rosters[tid] = r
        found = {}
        for tid, pks in need.items():
            for pk in pks:
                a = rosters.get(tid, {}).get(norm_name(players[pk]["player"]))
                if a and pk not in found:
                    found[pk] = a
                    p = players[pk]
                    if p.get("sb"):  # now we know his real team, so tonight's opponent is the other one
                        mine = tname.get(tid, "")
                        p["_myTeam"] = mine
                        p["_myOpp"] = p["_oppFull"] if cm.nick(mine) == cm.nick(p["_teamFull"]) else p["_teamFull"]
                    else:
                        p["_myTeam"], p["_myOpp"] = p["_teamFull"], p["_oppFull"]
                    TEAMS[(sport, pk)] = (p["_myTeam"], p["_myOpp"])
        # fallback: ESPN search by name for players not on a matched roster
        league = {"NFL": "nfl", "CFB": "college-football", "NBA": "nba"}[sport]
        miss = [pk for pk in players if pk not in found][:250]

        def search(pk):
            d = get(f"{ESPN_WEB}/search", params={"query": players[pk]["player"], "type": "player", "limit": 5}) or {}
            for it in d.get("items", []):
                if it.get("league") == league and norm_name(it.get("displayName")) == norm_name(players[pk]["player"]):
                    return pk, {"id": it["id"], "fullName": it.get("displayName")}
            return pk, None
        with ThreadPoolExecutor(8) as ex:
            for pk, a in ex.map(search, miss):
                if a:
                    found[pk] = a
        seasons = espn_seasons(sport, now)

        def logs(pk):
            aid = found[pk]["id"]
            games = {}
            for yr in seasons:
                gj = get(f"{ESPN_WEB}/sports/{path}/athletes/{aid}/gamelog", params={"season": yr})
                if gj:
                    games.update(gl_parse(sport, gj))
            return pk, games

        with ThreadPoolExecutor(10) as ex:
            gl_all = dict(ex.map(logs, list(found)))

        LC[sport] = cm.league_context(get, ESPN, path, seasons[0], norm_name, log)
        av_cache = {}

        def avgs_of(aid, _sport=sport, _path=path, _seasons=seasons, _cache=av_cache):
            """Season per-game averages of a teammate who is out (current season only)."""
            if aid not in _cache:
                gj = get(f"{ESPN_WEB}/sports/{_path}/athletes/{aid}/gamelog", params={"season": _seasons[0]})
                gm = list(gl_parse(_sport, gj).values()) if gj else []
                keys = set().union(*[g["s"].keys() for g in gm]) if gm else set()
                _cache[aid] = {k: _vals_mean([g["s"][k] for g in gm if isinstance(g["s"].get(k), (int, float))]) for k in keys}
            return _cache[aid]
        AV[sport] = avgs_of

        for pk, a in found.items():
            p = players[pk]
            games = sorted(gl_all.get(pk, {}).values(), key=lambda x: x["date"], reverse=True)
            exp = a.get("experience") or {}
            bio = {k: v for k, v in {
                "espnId": a.get("id"),
                "img": (a.get("headshot") or {}).get("href") or f"https://a.espncdn.com/i/headshots/{'college-football' if sport == 'CFB' else sport.lower()}/players/full/{a.get('id')}.png",
                "ht": a.get("displayHeight"), "wt": a.get("displayWeight"), "age": a.get("age"),
                "dob": (a.get("dateOfBirth") or "")[:10] or None, "jersey": a.get("jersey"),
                "pos": (a.get("position") or {}).get("displayName"),
                "college": (a.get("college") or {}).get("name") if sport != "CFB" else None,
                "cls": exp.get("displayValue") if sport == "CFB" else None,
                "exp": (f"{exp['years']} yr" + ("s" if exp.get("years") != 1 else "")) if sport != "CFB" and exp.get("years") is not None else None,
                "home": (a.get("birthPlace") or {}).get("displayText") or ", ".join(x for x in [(a.get("birthPlace") or {}).get("city"), (a.get("birthPlace") or {}).get("state") or (a.get("birthPlace") or {}).get("country")] if x) or None,
                "status": (a.get("status") or {}).get("name") if (a.get("status") or {}).get("name") not in (None, "Active") else None,
                "inj": ((a.get("injuries") or [{}])[0] or {}).get("status"),
                "team": None if p.get("sb") else p["_teamFull"],
            }.items() if v not in (None, "", [])}
            # which column set to show
            if sport == "NBA":
                cols = SHOW_COLS["NBA"]
            else:
                ks = set().union(*[g["s"].keys() for g in games[:10]]) if games else set()
                cols = SHOW_COLS["QB"] if "pass_yds" in ks and (p.get("pos") == "QB" or "pass_att" in ks and any((g["s"].get("pass_att") or 0) > 5 for g in games[:10])) \
                    else SHOW_COLS["DEF"] if "tackles" in ks else SHOW_COLS["K"] if "kick_pts" in ks else SHOW_COLS["SKILL"]
            ckeys = [c[0] for c in cols]

            def row(g):
                return [g["date"], g["at"], g["opp"], g["res"], g["score"]] + [g["s"].get(k) for k in ckeys]
            cur = [g for g in games if g["season"] == (games[0]["season"] if games else "")]
            avg = {}
            for k in ckeys:
                vs_ = [g["s"][k] for g in cur if isinstance(g["s"].get(k), (int, float))]
                if vs_:
                    avg[k] = round(sum(vs_) / len(vs_), 1)
            opp_full = p.get("_myOpp") or p["_oppFull"]
            vs_games = [g for g in games if _team_match(opp_full, p.get("opp", ""), {"displayName": g["oppName"], "abbreviation": g["opp"]})]
            profiles[pk] = {"bio": bio, "cols": [c[1] for c in cols], "keys": ckeys, "season": cur[0]["season"] if cur else "", "gp": len(cur),
                            "avg": [avg.get(k) for k in ckeys], "recent": [row(g) for g in games[:10]],
                            "vsOpp": p.get("opp", ""), "vs": [row(g) + [g["season"][:7]] for g in vs_games[:15]],
                            "form": form_stats(games, p.get("start")),
                            "_games": games, "_vs": vs_games}
        log(f"[espn] {sport}: {len(found)}/{len(players)} players matched, {sum(1 for pk in found if profiles.get(pk, {}).get('vs'))} with games vs opponent")

    # per-prop history vs opponent for the prop's own stat
    ctx_n = 0
    for p in all_props:
        pk = str(p["dkIds"][0]) if p.get("dkIds") else None
        pr = profiles.get(pk)
        mine, myopp = TEAMS.get((p["sport"], pk), (None, None))
        p.pop("_myTeam", None)
        p.pop("_myOpp", None)
        p.pop("_teamFull", None)
        p.pop("_oppFull", None)
        p.pop("_teamAlt", None)
        if not pr or not p.get("statKey"):
            continue
        if mine and myopp and p["sport"] in LC:
            try:
                tonight = {"team": mine, "opp": myopp, "home": cm.nick(mine) == cm.nick(p.get("homeTeam", "")), "start": parse_t(p["start"]),
                           "venues": VENUES, "name_key": norm_name(p["player"]), "player": p["player"]}
                c = cm.adjust(p["sport"], p["statKey"], pr["_games"], tonight, LC[p["sport"]], AV[p["sport"]], pr["_vs"], p.get("wx"))
                if c:
                    c["notes"] = c["notes"][:7]
                    c["mu"], c["base"] = round(c["mu"], 3), round(c["base"], 3)
                    c["sd"] = round(c["sd"], 3) if c.get("sd") is not None else None
                    p["ctx"] = c
                    p["opp"] = p.get("opp") or cm.nick(myopp).title()  # sportsbook props had no opponent label
                    ctx_n += 1
            except Exception as e:  # noqa: BLE001
                log(f"[ctx] {p.get('player')} {p.get('stat')}: {e}")
        vals = [g["s"][p["statKey"]] for g in pr["_vs"] if isinstance(g["s"].get(p["statKey"]), (int, float))]
        if vals:
            p["vs"] = [sum(1 for v in vals if v > p["line"]), len(vals), round(sum(vals) / len(vals), 1)]
        allv = [g["s"][p["statKey"]] for g in pr["_games"][:10] if isinstance(g["s"].get(p["statKey"]), (int, float))]
        if allv:
            p["l10"] = [sum(1 for v in allv if v > p["line"]), len(allv), round(sum(allv) / len(allv), 1)]
    for pr in profiles.values():
        pr.pop("_games", None)
        pr.pop("_vs", None)
    log(f"[ctx] context model on {ctx_n}/{len(all_props)} props")
    return profiles


def load_prev():
    try:
        with open("data/props.json") as f:
            return json.load(f)
    except Exception:
        return {}


# --------------------------------------------------------------------------------------
def main():
    t0 = time.time()
    cache = os.environ.get("DEV_CACHE")
    if cache and os.path.exists(cache):
        import pickle
        all_props, payouts_by_sport, book_lines, games = pickle.load(open(cache, "rb"))
        return finish(t0, all_props, payouts_by_sport, book_lines, games)
    all_props, payouts_by_sport = [], {}
    pick6_on = os.environ.get("PICK6_ENABLED", "1") != "0"
    if pick6_on:
        for sport in SPORTS:
            props, payouts = pick6_sport(sport)
            all_props += props
            if payouts:
                payouts_by_sport[sport] = payouts

        log(f"[pick6] fetching {len(all_props)} player cards...")
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(pick6_card, all_props))
    else:
        log("[mode] Pick6 off (PICK6_ENABLED=0): sportsbook mode - DraftKings sportsbook is the place to play")

    book_lines, games = {}, {}
    for sport in SPORTS:
        if pick6_on and not any(p["sport"] == sport for p in all_props):
            continue
        for fn in (kambi, bovada):
            try:
                fn(sport, book_lines, games)
            except Exception as e:
                log(f"[{fn.__name__}] {sport} failed: {e}")
        try:
            wanted = {w.lower().split()[-1] for p in all_props if p["sport"] == sport
                      for w in (p.get("homeTeam", ""), p.get("awayTeam", "")) if w} if pick6_on else None
            odds_api(sport, book_lines, games, wanted)
        except Exception as e:
            log(f"[odds-api] {sport} failed: {e}")

    if not pick6_on:
        all_props = sb_props(book_lines)
        try:
            sb_headshots(all_props, load_prev())
        except Exception as e:
            log(f"[headshots] failed: {e}")
        log(f"[sportsbook] {len(all_props)} DraftKings props")
    if cache:
        import pickle
        pickle.dump((all_props, payouts_by_sport, book_lines, games), open(cache, "wb"))
    finish(t0, all_props, payouts_by_sport, book_lines, games)


def finish(t0, all_props, payouts_by_sport, book_lines, games):
    pay = next(iter(payouts_by_sport.values()), {})
    best_be = min((v["breakeven"] for v in pay.values()), default=0.55)
    try:
        add_weather(all_props)  # before the model: wind / rain / cold feed the NFL context factors
    except Exception as e:
        log(f"[weather] failed: {e}")
    try:
        profiles = espn_enrich(all_props)
    except Exception as e:
        profiles = {}
        log(f"[espn] failed: {e}")
    for p in all_props:
        try:
            if p.get("sb"):
                analyse_sb(p, book_lines)
                continue
            analyse(p, book_lines, best_be)
        except Exception as e:
            log(f"[model] {p.get('player')} {p.get('stat')}: {e}")

    try:
        kt = kalshi_tickers()
        for p in all_props:
            ths = kt.get((norm_name(p.get("player", "")), p.get("statKey")))
            if ths and p.get("safe"):  # only legs the combo builder can use
                p["kt"] = sorted([int(th), tk] for th, tk in ths.items())  # every X+ market Kalshi lists for this stat
    except Exception as e:
        log(f"[kalshi] ticker lookup failed: {e}")

    # match game lines to Pick6 games (by team nickname)
    def find_game(p):
        h, a = (p.get("homeTeam") or "").lower(), (p.get("awayTeam") or "").lower()
        if not h:
            return None
        def same(full, book):
            full, book = norm_name(full), norm_name(book)
            if not full or not book:
                return False
            return full.split()[-1] in book.split() or book in full or full in book
        for gk, g in games.items():
            if g["sport"] == p["sport"] and same(h, g.get("home") or "") and same(a, g.get("away") or ""):
                return gk
        return None

    used = {}
    for p in all_props:
        gk = find_game(p)
        if gk:
            used[gk] = games[gk]
            p["gk"] = gk

    # shrink output: matchup tables / news are shared, store once
    tables, players = {}, {}
    for p in all_props:
        mt = p.pop("matchup", None)
        if mt:
            k = f"{p.get('opp')}|{p.get('statKey') or p.get('stat')}|{mt[0].get('caption')}"
            tables.setdefault(k, mt)
            p["mt"] = k
        pk = str(p["dkIds"][0]) if p.get("dkIds") else p["player"]
        pl = players.setdefault(pk, {})
        if pk in profiles and "bio" not in pl:
            pl.update(profiles[pk])
        if p.get("news"):
            pl["news"] = p.pop("news")
        if p.get("img"):
            pl["img"] = p.pop("img")
        p["pk"] = pk
        for k in ("dkIds", "marketId", "url", "compId"):
            p.pop(k, None)
        p["log"] = [[g["opp"], g["date"], g["val"]] for g in p.get("log", [])]
        p["books"] = [[b["book"], b["line"], b["over"], b["under"], b["atP6"]] for b in p.get("books", [])]
        p["where"] = [[w["venue"], w["line"], w["price"], w["p"], w["score"]] for w in p.get("where", [])]
        for k in ("avgLabel", "homeTeam", "awayTeam", "pickGroupId"):
            p.pop(k, None)

    prev = load_prev()
    # a sport between slates (e.g. NBA overnight) keeps last run's lines that have not started yet,
    # so the tab never disappears
    now_ = datetime.now(timezone.utc)
    have = {p["sport"] for p in all_props}
    for sp in SPORTS:
        if sp in have:
            continue
        keep = [q for q in prev.get("props", []) if q.get("sport") == sp and (parse_t(q.get("start")) or now_) > now_]
        if keep:
            all_props += keep
            for q in keep:
                if q.get("pk") in (prev.get("players") or {}):
                    players.setdefault(q["pk"], prev["players"][q["pk"]])
                if q.get("mt") in (prev.get("tables") or {}):
                    tables.setdefault(q["mt"], prev["tables"][q["mt"]])
            log(f"[pick6] {sp}: no lines this run - kept {len(keep)} upcoming props from last run")
    track = prev.get("track")
    try:
        track = update_track(track, all_props, datetime.now(timezone.utc))
    except Exception as e:
        log(f"[track] failed: {e}")
    out = {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "payouts": pay,
        "bestBreakeven": best_be,
        "props": all_props,
        "players": players,
        "tables": tables,
        "games": used,
        "nextStart": NEXT_START,
        "sources": (["DraftKings Pick6"] if any(not q.get("sb") for q in all_props) else ["DraftKings Sportsbook"]) + sorted({b["book"] for v in book_lines.values() for b in v}),
        "log": LOG[-60:],
        "runtimeSec": round(time.time() - t0, 1),
        "track": track,
    }
    os.makedirs("data", exist_ok=True)
    if not all_props and prev:
        log("No Pick6 props scraped - keeping previous data file")
        prev["track"] = track
        with open("data/props.json", "w") as f:
            json.dump(prev, f, separators=(",", ":"))
        sys.exit(0)
    with open("data/props.json", "w") as f:
        json.dump(out, f, separators=(",", ":"))
    log(f"Wrote {len(all_props)} props, {len(used)} games in {out['runtimeSec']}s")


if __name__ == "__main__":
    main()
