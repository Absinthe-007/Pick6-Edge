import sys; import os; sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from datetime import datetime, timezone
import context_model as cm

def am(a): return 100/(a+100) if a>0 else -a/(-a+100)

def test_shin_sums_and_beats_proportional():
    po,pu=am(-110),am(-110)
    assert abs(cm.shin_two_way(po,pu)-0.5)<1e-6
    # heavy favourite: Shin gives the favourite a HIGHER fair prob than dividing by the sum (favourite-longshot bias)
    po,pu=am(-400),am(300)
    prop=po/(po+pu); shin=cm.shin_two_way(po,pu)
    assert shin>prop and 0.5<shin<1
    # no margin -> unchanged
    assert abs(cm.shin_two_way(0.6,0.4)-0.6)<1e-9

def game(date,at,opp,val,season="2026-27 Regular Season",mn=30):
    return {"date":date,"at":at,"opp":opp[:3].upper(),"oppName":opp,"season":season,"s":{"points":val,"min":mn}}

def test_adjust_b2b_travel_defense():
    games=[game("2026-11-20","@","Boston Celtics",20)]+[game(f"2026-11-{19-i:02d}","vs" if i%2 else "@","Miami Heat",20+(i%3)) for i in range(0,12)]
    lc={"def":{"lakers":{"pa":125.0,"pf":110.0,"gp":15}},"lg_pa":115.0,"lg_pf":115.0,"inj":{},"status":{}}
    t={"team":"Miami Heat","opp":"Los Angeles Lakers","home":False,"start":datetime(2026,11,21,3,0,tzinfo=timezone.utc),"venues":cm.NBA_ARENAS,"name_key":"x","player":"X"}
    c=cm.adjust("NBA","points",games,t,lc,lambda i:{})
    assert c and c["f"]["defense"]>1.02          # soft defense helps scoring
    assert c["f"]["rest"]<1                       # back-to-back
    assert c["f"]["travel"]<1                     # Boston -> LA
    assert any("Back-to-back" in n for n in c["notes"])

def test_teammate_out_adds_minutes():
    games=[game(f"2026-11-{19-i:02d}","vs","Miami Heat",18,mn=28) for i in range(12)]
    lc={"def":{},"lg_pa":None,"inj":{"heat":[{"id":"9","name":"Star Guy","pos":"G","status":"Out"}]},"status":{}}
    t={"team":"Miami Heat","opp":"Boston Celtics","home":True,"start":datetime(2026,11,21,3,0,tzinfo=timezone.utc),"venues":cm.NBA_ARENAS,"name_key":"x","player":"X"}
    c=cm.adjust("NBA","points",games,t,lc,lambda i:{"min":34.0,"points":25})
    assert c["f"]["teammatesOut"]>1.03 and c["mu"]>c["base"]

def test_out_status_and_grade():
    games=[game(f"2026-11-{19-i:02d}","vs","Miami Heat",18) for i in range(8)]
    lc={"def":{},"lg_pa":None,"inj":{},"status":{"x":"Out"}}
    t={"team":"Miami Heat","opp":"Boston Celtics","home":True,"start":datetime(2026,11,21,3,0,tzinfo=timezone.utc),"venues":cm.NBA_ARENAS,"name_key":"x","player":"X"}
    assert cm.adjust("NBA","points",games,t,lc,lambda i:{})["out"] is True
    assert cm.grade("MORE",0.75,{"_defRatio":1.1})[0] == "A"
    assert cm.grade("MORE",0.5,{"_defRatio":1.0})[0] == "C"
    assert cm.grade("MORE",0.30,{"_defRatio":0.9})[0] == "F"
    assert cm.grade("LESS",0.30,{"_defRatio":0.9})[0] == "A"

def test_longshot_graded_vs_market():
    # anytime TD: 9% context vs 6% market is a GOOD spot for MORE; below market is a bad one
    assert cm.grade("MORE",0.09,{"_defRatio":1.1},0.06,True)[0] in ("A","B")
    assert cm.grade("MORE",0.04,{"_defRatio":0.9},0.06,True)[0] in ("D","F")

def test_low_count_skips_splits():
    games=[game(f"2026-11-{19-i:02d}","vs" if i%2 else "@","Miami Heat",1 if i%3==0 else 0) for i in range(12)]
    for g in games: g["s"]["anytime_td"]=g["s"]["points"]
    lc={"def":{},"lg_pa":None,"inj":{},"status":{}}
    t={"team":"Miami Heat","opp":"Boston Celtics","home":True,"start":datetime(2026,11,21,3,0,tzinfo=timezone.utc),"venues":cm.NBA_ARENAS,"name_key":"x","player":"X"}
    c=cm.adjust("NFL","anytime_td",games,t,lc,lambda i:{})
    assert "homeRoad" not in c["f"] and "vsOpp" not in c["f"]
