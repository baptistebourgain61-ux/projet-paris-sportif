"""Scanner de values : compare Winamax / Betclic à la cote juste de Pinnacle.

Lancé par GitHub Actions quelques fois par jour (version gratuite de The Odds API :
500 crédits par mois). Envoie les meilleures values sur Telegram et écrit
data/values.json pour le site.

Variables d'environnement (secrets GitHub) :
  ODDS_API_KEY        clé The Odds API
  TELEGRAM_TOKEN      token du bot (BotFather)
  TELEGRAM_CHAT_ID    ton identifiant Telegram
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "bot" / "config.json").read_text(encoding="utf-8"))
STATE_FILE = ROOT / "data" / "state.json"
VALUES_FILE = ROOT / "data" / "values.json"
API = "https://api.the-odds-api.com/v4"


def get(path, **params):
    params["apiKey"] = os.environ["ODDS_API_KEY"]
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=30) as r:
        remaining = r.headers.get("x-requests-remaining")
        return json.loads(r.read()), (int(float(remaining)) if remaining else None)


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"rotation": 0, "sent": {}, "sent_per_day": {}}


def pick_sports(active, state):
    """Choisit les compétitions à scanner ce tour-ci, à tour de rôle."""
    wanted = []
    for key in active:
        if key in CONFIG["sports_fixed"] or any(key.startswith(p) for p in CONFIG["sports_prefix"]):
            wanted.append(key)
    if not wanted:
        return []
    n = CONFIG["sports_per_run"]
    start = state["rotation"] % len(wanted)
    chosen = (wanted[start:] + wanted[:start])[:n]
    state["rotation"] = start + n
    return chosen


def fair_odds(outcomes):
    """Cote juste : on retire la marge de Pinnacle (méthode proportionnelle), ligne par ligne."""
    groups = {}
    for o in outcomes:
        groups.setdefault(abs(o.get("point", 0)), []).append(o)
    fair = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        total = sum(1 / o["price"] for o in group)
        for o in group:
            fair[o["name"] + str(o.get("point", ""))] = 1 / ((1 / o["price"]) / total)
    return fair


def kelly_stake(odds, fair):
    p = 1 / fair
    f = (p * odds - 1) / (odds - 1)
    bk = CONFIG["bankroll"]
    stake = max(0.0, min(bk * f * CONFIG["kelly_fraction"], bk * CONFIG["max_stake_pct"] / 100))
    return round(stake * 2) / 2


def compare(events, sport_key):
    """Toutes les comparaisons Winamax/Betclic vs cote juste, dans la fourchette de cotes."""
    rows = []
    for ev in events:
        by_book = {b["key"]: b for b in ev.get("bookmakers", [])}
        sharp = by_book.get(CONFIG["sharp_bookmaker"])
        if not sharp:
            continue
        for market in sharp["markets"]:
            fair = fair_odds(market["outcomes"])
            for bkey, bname in CONFIG["bookmakers"].items():
                book = by_book.get(bkey)
                bm = next((m for m in book["markets"] if m["key"] == market["key"]), None) if book else None
                if not bm:
                    continue
                for o in bm["outcomes"]:
                    k = o["name"] + str(o.get("point", ""))
                    price = o["price"]
                    if k not in fair or not (CONFIG["min_odds"] <= price <= CONFIG["max_odds"]):
                        continue
                    f = fair[k]
                    name = {"Draw": "Match nul", "Over": "Plus de", "Under": "Moins de"}.get(o["name"], o["name"])
                    point = o.get("point")
                    if point is not None:
                        name += f' {point:g}' if market["key"] == "totals" else f' {point:+g}'
                    rows.append({
                        "id": f'{ev["id"]}|{bkey}|{market["key"]}|{k}',
                        "event": ev["id"],
                        "sport_key": sport_key,
                        "sport": ev.get("sport_title", sport_key),
                        "match": f'{ev["home_team"]} – {ev["away_team"]}',
                        "start": ev["commence_time"],
                        "market": market["key"],
                        "pick": name.replace(".", ","),
                        "bookmaker": bname,
                        "odds": price,
                        "fair": round(f, 3),
                        "value": round(price / f - 1, 4),
                        "stake": kelly_stake(price, f),
                    })
    return rows


def build_matches(events, sport_key):
    """Grille façon site de paris : chaque match avec ses issues, la cote juste et les cotes des bookmakers."""
    out = []
    names = {"Draw": "Nul", "Over": "Plus de", "Under": "Moins de"}
    for ev in events:
        by_book = {b["key"]: b for b in ev.get("bookmakers", [])}
        sharp = by_book.get(CONFIG["sharp_bookmaker"])
        if not sharp:
            continue
        markets = {}
        for market in sharp["markets"]:
            fair = fair_odds(market["outcomes"])
            outs = []
            for o in market["outcomes"]:
                k = o["name"] + str(o.get("point", ""))
                if k not in fair:
                    continue
                books = {}
                for bkey, bname in CONFIG["bookmakers"].items():
                    bm = next((m for m in by_book.get(bkey, {}).get("markets", []) if m["key"] == market["key"]), None)
                    bo = next((x for x in (bm or {}).get("outcomes", []) if x["name"] + str(x.get("point", "")) == k), None)
                    if bo:
                        books[bname] = bo["price"]
                if not books:
                    continue
                label = names.get(o["name"], o["name"])
                if o.get("point") is not None:
                    label += f' {o["point"]:g}'.replace(".", ",")
                outs.append({"id": f'{ev["id"]}|{market["key"]}|{k}', "pick": label, "fair": round(fair[k], 3), "books": books})
            if outs:
                if market["key"] == "h2h":  # ordre 1 N 2
                    order = {ev["home_team"]: 0, "Nul": 1, ev["away_team"]: 2}
                    outs.sort(key=lambda x: order.get(x["pick"], 1))
                markets[market["key"]] = outs
        if markets:
            out.append({"event": ev["id"], "sport_key": sport_key, "sport": ev.get("sport_title", sport_key),
                        "home": ev["home_team"], "away": ev["away_team"], "start": ev["commence_time"], "markets": markets})
    return out


def tier(v):
    if v >= 0.08:
        return "🟢 ÉNORME VALUE"
    if v >= 0.05:
        return "🟡 BONNE VALUE"
    return "⚪ VALUE CORRECTE"


def fmt1(x):
    return f"{x:.1f}".replace(".", ",")


def fmt(x):
    return f"{x:.2f}".replace(".", ",")


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram non configuré, message non envoyé :\n" + text)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20)


def message(v):
    start = datetime.fromisoformat(v["start"].replace("Z", "+00:00")).astimezone()
    return (
        f'{tier(v["value"])} +{fmt1(v["value"] * 100)} %\n'
        f'{v["sport"]} · {start:%d/%m %H:%M}\n'
        f'{v["match"]}\n'
        f'➜ {v["pick"]} @ {fmt(v["odds"])} ({v["bookmaker"]})\n'
        f'Cote juste : {fmt(v["fair"])}\n'
        f'Mise conseillée : {fmt(v["stake"])} €'
    )


def main():
    state = load_state()
    sports, remaining = get("/sports")  # gratuit, ne coûte aucun crédit
    active = [s["key"] for s in sports if s.get("active") and not s.get("has_outrights")]
    chosen = pick_sports(active, state)
    print("Compétitions scannées :", chosen, "| crédits restants :", remaining)

    rows, scanned, matches = [], [], []
    for key in chosen:
        if remaining is not None and remaining < CONFIG["keep_credits"]:
            print("Plus assez de crédits ce mois-ci, on s'arrête.")
            break
        events, remaining = get(
            f"/sports/{key}/odds",
            regions=CONFIG["regions"],
            markets=CONFIG["markets"],
            oddsFormat="decimal",
            bookmakers=",".join([CONFIG["sharp_bookmaker"], *CONFIG["bookmakers"]]),
        )
        seen = sorted({b["key"] for e in events for b in e.get("bookmakers", [])})
        print(f"  {key}: {len(events)} matchs, bookmakers vus : {seen}")
        rows += compare(events, key)
        matches += build_matches(events, key)
        scanned.append(key)
        time.sleep(1)

    rows.sort(key=lambda v: v["value"], reverse=True)
    values = [r for r in rows if r["value"] * 100 >= CONFIG["min_value_pct"]]
    print("Meilleurs écarts (même sous le seuil) :")
    for r in rows[:8]:
        print(f'   {r["value"]:+.2%}  {r["match"]}  {r["pick"]}  {r["bookmaker"]} {r["odds"]} (juste {r["fair"]:.2f})')
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sent_today = state["sent_per_day"].get(today, 0)
    for v in values:
        if sent_today >= CONFIG["max_alerts_per_day"]:
            break
        if v["value"] * 100 < CONFIG["alert_value_pct"] or v["id"] in state["sent"]:
            continue
        telegram(message(v))
        state["sent"][v["id"]] = v["start"]
        sent_today += 1
    state["sent_per_day"] = {today: sent_today}
    now = datetime.now(timezone.utc).isoformat()
    state["sent"] = {k: s for k, s in state["sent"].items() if s > now}  # oublie les matchs passés

    STATE_FILE.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")

    # Tableau pour le site : on garde les compétitions non rescannées, on remplace les autres.
    try:
        old = json.loads(VALUES_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        old = {}
    keep = lambda r: r.get("sport_key") not in scanned and r["start"] > now
    first_seen = {r["id"]: r.get("seen", now) for r in old.get("values", [])}
    for v in values:
        v["seen"] = first_seen.get(v["id"], now)
    board = {
        "updated": now,
        "credits_left": remaining,
        "last_scan": scanned,
        "values": sorted([r for r in old.get("values", []) if keep(r)] + values, key=lambda v: -v["value"]),
        "matches": sorted([m for m in old.get("matches", []) if keep(m)] + matches, key=lambda m: m["start"]),
    }
    VALUES_FILE.write_text(json.dumps(board, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"{len(values)} values trouvées, {sent_today} alertes envoyées aujourd'hui.")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print("Erreur API :", e.code, e.read().decode()[:300])
        sys.exit(1)
