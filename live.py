"""Live Room: host screen (/host) + phone voting (/play), updated by polling.

State lives in this process's memory, so run ONE worker (gunicorn -w 1).
"""
import os
import re
import random
import secrets
import socket
import threading
from functools import wraps

from flask import (Blueprint, render_template, request, session,
                   redirect, url_for, jsonify)

from scenarios import SCENARIOS, QUICK_INDEXES, get_rank
from why import WHY

live_bp = Blueprint("live", __name__)

HOST_PASSWORD = os.environ.get("HOST_PASSWORD", "peace")
MAX_PLAYERS = 300
PLEDGE_MAX = 110
PLEDGE_MIN = 3
PLEDGE_PROMPT = ("If a small conflict happens between you and a friend or classmate tomorrow, "
                 "what is the first step you will try instead of escalating?")
PID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
LOCK = threading.Lock()
ROOM = {}


def _reset_room():
    ROOM.clear()
    ROOM.update({
        "phase": "lobby",          # lobby | question | reveal | final
        "mode": "full",
        "order": list(range(len(SCENARIOS))),
        "pos": 0,
        "seed": random.randint(1, 10 ** 6),
        "players": {},             # pid -> {"name": str, "votes": {sid: choice}}
        "banned": set(),           # pids removed by the host (cleared on reset)
        "gen": secrets.token_hex(4),   # changes on every reset / restart
        "pledges": {},             # pid -> {"id": int, "text": str, "hidden": 0 | hide-order}
        "spot": None,              # id of the spotlighted pledge
        "seq": 0,                  # counter for pledge ids and hide order
    })


_reset_room()


def _clean_pledge(raw):
    t = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw or ""))
    return re.sub(r"\s+", " ", t).strip()[:PLEDGE_MAX]


def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))   # sends nothing; just picks a route
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


def _choices(si):
    """Choices in a shuffled (but stable for this game) order. No scoring info."""
    order = [0, 1, 2]
    random.Random(ROOM["seed"] * 1000 + si).shuffle(order)
    sc = SCENARIOS[si]
    return [{"letter": "ABC"[pos], "value": o,
             "label": sc["choices"][o][1], "text": sc["choices"][o][2]}
            for pos, o in enumerate(order)]


def _totals(player):
    raw = 0
    styles = {"aggressive": 0, "avoidant": 0, "calm": 0}
    for si, c in player["votes"].items():
        style, _label, _text, pts = SCENARIOS[si]["choices"][c]
        raw += pts
        styles[style] += 1
    return raw, styles


def _scaled(raw):
    return round(raw / (len(ROOM["order"]) * 3) * 30)


def _final_stats():
    rows, style_tot = [], {"aggressive": 0, "avoidant": 0, "calm": 0}
    tiers = {"Master Peacekeeper": 0, "Borderline Diplomat": 0,
             "Accidental Flame-Starter": 0}
    for p in ROOM["players"].values():
        if not p["votes"]:
            continue
        raw, styles = _totals(p)
        scaled = _scaled(raw)
        rank = get_rank(scaled)
        tiers[rank["name"]] += 1
        rows.append({"name": p["name"], "scaled": scaled})
        for k, v in styles.items():
            style_tot[k] += v
    n = len(rows)
    answers = sum(style_tot.values())
    pct = lambda x, d: round(x * 100 / d) if d else 0
    return {
        "players": n,
        "average": round(sum(r["scaled"] for r in rows) / n, 1) if n else 0,
        "tiers": [{"name": k, "count": v, "percent": pct(v, n)} for k, v in tiers.items()],
        "styles": {k: pct(v, answers) for k, v in style_tot.items()},
        "top": sorted(rows, key=lambda r: -r["scaled"])[:5],
    }


def _state(pid, host=False):
    ph = ROOM["phase"]
    players = ROOM["players"]
    out = {"phase": ph, "mode": ROOM["mode"], "total": len(ROOM["order"]),
           "number": ROOM["pos"] + 1, "players": len(players), "gen": ROOM["gen"]}
    me = players.get(pid) if isinstance(pid, str) else None
    out["registered"] = me is not None
    if host:
        cur = ROOM["order"][ROOM["pos"]] if ph in ("question", "reveal") else None
        out["roster"] = [{"id": k, "name": p["name"], "voted": cur is not None and cur in p["votes"]}
                         for k, p in players.items()]

    if ph in ("question", "reveal"):
        si = ROOM["order"][ROOM["pos"]]
        sc = SCENARIOS[si]
        choices = _choices(si)
        out["sid"] = si
        out["scenario"] = {"title": sc["title"], "badge": sc["badge"], "text": sc["text"]}
        out["choices"] = choices
        out["voted"] = sum(1 for p in players.values() if si in p["votes"])
        my_vote = me["votes"].get(si) if me else None
        out["my_vote"] = my_vote
        if ph == "reveal":
            counts = [0, 0, 0]
            for p in players.values():
                c = p["votes"].get(si)
                if c is not None:
                    counts[c] += 1
            out["results"] = [{
                "letter": c["letter"], "label": c["label"],
                "style": sc["choices"][c["value"]][0],
                "points": sc["choices"][c["value"]][3],
                "count": counts[c["value"]],
            } for c in choices]
            out["why"] = WHY[si]
            if my_vote is not None:
                out["my_points"] = sc["choices"][my_vote][3]
                out["my_style"] = sc["choices"][my_vote][0]
            if me:
                out["my_total"] = _totals(me)[0]

    if ph == "pledge":
        pledges = ROOM["pledges"]
        mine = pledges.get(pid) if isinstance(pid, str) else None
        out["prompt"] = PLEDGE_PROMPT
        out["pledge_max"] = PLEDGE_MAX
        out["pledge_total"] = len(pledges)
        out["my_pledge"] = mine["text"] if mine else None
        if host:
            vis = sorted((v for v in pledges.values() if not v["hidden"]), key=lambda v: v["id"])
            out["pledges"] = [{"id": v["id"], "text": v["text"]} for v in vis]   # anonymous: no player ids
            out["pledge_hidden"] = len(pledges) - len(vis)
            out["spot"] = ROOM["spot"]

    if ph == "final":
        out["final"] = _final_stats()
        if me and me["votes"]:
            raw, styles = _totals(me)
            out["me"] = {"raw": raw, "scaled": _scaled(raw), "styles": styles,
                         "rank": get_rank(_scaled(raw))}
    return out


# ---------------------------------------------------------------- pages
@live_bp.route("/play")
def play():
    return render_template("play.html")


def host_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("host"):
            if request.path.startswith("/api/"):
                return jsonify(error="auth"), 401
            return redirect(url_for("live.host_login"))
        return fn(*a, **kw)
    return wrapper


@live_bp.route("/host/login", methods=["GET", "POST"])
def host_login():
    error = None
    if request.method == "POST":
        pw = request.form.get("password", "")
        if secrets.compare_digest(pw.encode(), HOST_PASSWORD.encode()):
            session["host"] = True
            return redirect(url_for("live.host"))
        error = "Wrong password"
    return render_template("host_login.html", error=error)


@live_bp.route("/host/logout")
def host_logout():
    session.pop("host", None)
    return redirect(url_for("index"))


@live_bp.route("/host")
@host_required
def host():
    return render_template("host.html", lan_ip=_lan_ip() or "")


# ----------------------------------------------------------------- API
@live_bp.after_request
def no_cache(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@live_bp.get("/api/state")
def api_state():
    with LOCK:
        return jsonify(_state(request.args.get("pid", "")))


@live_bp.post("/api/join")
def api_join():
    d = request.get_json(silent=True) or {}
    pid = d.get("pid")
    if not isinstance(pid, str) or not PID_RE.match(pid):
        return jsonify(error="bad id"), 400
    name = re.sub(r"\s+", " ", str(d.get("name") or "")).strip()[:16] or "Guest"
    with LOCK:
        players = ROOM["players"]
        if pid in ROOM["banned"]:
            return jsonify(dict(_state(pid), error="kicked"))
        if pid in players:
            players[pid]["name"] = name
        elif len(players) >= MAX_PLAYERS:
            return jsonify(dict(_state(pid), error="full"))
        else:
            players[pid] = {"name": name, "votes": {}}
        return jsonify(_state(pid))


@live_bp.post("/api/vote")
def api_vote():
    d = request.get_json(silent=True) or {}
    pid = d.get("pid")
    try:
        sid, choice = int(d.get("sid")), int(d.get("choice"))
    except (TypeError, ValueError):
        return jsonify(ok=False), 400
    with LOCK:
        p = ROOM["players"].get(pid) if isinstance(pid, str) else None
        if (p is None or ROOM["phase"] != "question" or choice not in (0, 1, 2)
                or sid != ROOM["order"][ROOM["pos"]]):
            return jsonify(ok=False), 409
        p["votes"][sid] = choice          # voting again just changes the answer
        return jsonify(ok=True, state=_state(pid))


@live_bp.post("/api/pledge")
def api_pledge():
    d = request.get_json(silent=True) or {}
    pid = d.get("pid")
    text = _clean_pledge(d.get("text"))
    with LOCK:
        p = ROOM["players"].get(pid) if isinstance(pid, str) else None
        if p is None or ROOM["phase"] != "pledge":
            return jsonify(ok=False, error="closed"), 409
        if pid in ROOM["pledges"]:                       # one pledge per player
            return jsonify(ok=False, error="already", state=_state(pid)), 409
        if len(text) < PLEDGE_MIN:
            return jsonify(ok=False, error="short"), 400
        ROOM["seq"] += 1
        ROOM["pledges"][pid] = {"id": ROOM["seq"], "text": text, "hidden": 0}
        return jsonify(ok=True, state=_state(pid))


@live_bp.get("/api/host/state")
@host_required
def api_host_state():
    with LOCK:
        return jsonify(_state(None, host=True))


@live_bp.post("/api/host/action")
@host_required
def api_host_action():
    if not request.is_json:
        return jsonify(error="json only"), 415
    data = request.get_json(silent=True) or {}
    act = data.get("action")
    with LOCK:
        ph = ROOM["phase"]
        if act in ("start_full", "start_quick"):
            quick = act == "start_quick"
            ROOM["mode"] = "quick" if quick else "full"
            ROOM["order"] = list(QUICK_INDEXES) if quick else list(range(len(SCENARIOS)))
            ROOM["pos"] = 0
            ROOM["seed"] = random.randint(1, 10 ** 6)
            for p in ROOM["players"].values():
                p["votes"] = {}
            ROOM["pledges"], ROOM["spot"] = {}, None
            ROOM["phase"] = "question"
        elif act == "reveal" and ph == "question":
            ROOM["phase"] = "reveal"
        elif act == "next" and ph == "reveal":
            if ROOM["pos"] + 1 >= len(ROOM["order"]):
                ROOM["phase"] = "pledge"             # last scenario done -> Pledge Wall
            else:
                ROOM["pos"] += 1
                ROOM["phase"] = "question"
        elif act == "to_final" and (ph == "pledge" or (
                ph == "reveal" and ROOM["pos"] + 1 >= len(ROOM["order"]))):
            ROOM["phase"] = "final"                  # finish / skip the Pledge Wall
        elif act == "pledge_spotlight" and ph == "pledge":
            vis = [v for v in ROOM["pledges"].values() if not v["hidden"]]
            if data.get("random"):
                ROOM["spot"] = random.choice(vis)["id"] if vis else None
            elif data.get("id") is None:
                ROOM["spot"] = None
            elif any(v["id"] == data.get("id") for v in vis):
                ROOM["spot"] = data["id"]
        elif act == "pledge_hide" and ph == "pledge":
            for v in ROOM["pledges"].values():
                if v["id"] == data.get("id") and not v["hidden"]:
                    ROOM["seq"] += 1
                    v["hidden"] = ROOM["seq"]
                    if ROOM["spot"] == v["id"]:
                        ROOM["spot"] = None
        elif act == "pledge_restore" and ph == "pledge":
            hid = [v for v in ROOM["pledges"].values() if v["hidden"]]
            if hid:
                max(hid, key=lambda v: v["hidden"])["hidden"] = 0
        elif act == "kick":                  # remove ONE player (and block re-joining)
            kid = data.get("pid")
            if isinstance(kid, str) and kid in ROOM["players"]:
                del ROOM["players"][kid]
                ROOM["banned"].add(kid)
                gone = ROOM["pledges"].pop(kid, None)
                if gone and ROOM["spot"] == gone["id"]:
                    ROOM["spot"] = None
        elif act == "lobby":                 # new game, keep the same players
            for p in ROOM["players"].values():
                p["votes"] = {}
            ROOM["pledges"], ROOM["spot"] = {}, None
            ROOM["phase"] = "lobby"
        elif act == "reset":                 # wipe everything
            _reset_room()
        else:
            return jsonify(error="bad action"), 400
        return jsonify(_state(None, host=True))
