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
    """Cote juste : on retire la marge de Pinnacle (méthode proportionnelle)."""
    inv = {o["name"] + str(o.get("point", "")): 1 / o["price"] for o in outcomes}
    total = sum(inv.values())
    return {k: total / v for k, v in inv.items()}


def kelly_stake(odds, fair):
    p = 1 / fair
    f = (p * odds - 1) / (odds - 1)
    bk = CONFIG["bankroll"]
    stake = max(0.0, min(bk * f * CONFIG["kelly_fraction"], bk * CONFIG["max_stake_pct"] / 100))
    return round(stake * 2) / 2


def find_values(events, sport_key):
    found = []
    books = CONFIG["bookmakers"]
    for ev in events:
        by_book = {b["key"]: b for b in ev.get("bookmakers", [])}
        sharp = by_book.get(CONFIG["sharp_bookmaker"])
        if not sharp:
            continue
        for market in sharp["markets"]:
            fair = fair_odds(market["outcomes"])
            for bkey, bname in books.items():
                book = by_book.get(bkey)
                if not book:
                    continue
                bm = next((m for m in book["markets"] if m["key"] == market["key"]), None)
                if not bm:
                    continue
                for o in bm["outcomes"]:
                    k = o["name"] + str(o.get("point", ""))
                    if k not in fair:
                        continue
                    price, f = o["price"], fair[k]
                    edge = price / f - 1
                    if not (CONFIG["min_odds"] <= price <= CONFIG["max_odds"]):
                        continue
                    if edge * 100 < CONFIG["min_value_pct"]:
                        continue
                    found.append({
                        "id": f'{ev["id"]}|{bkey}|{market["key"]}|{k}',
                        "sport": ev.get("sport_title", sport_key),
                        "match": f'{ev["home_team"]} – {ev["away_team"]}',
                        "start": ev["commence_time"],
                        "market": market["key"],
                        "pick": ("Match nul" if o["name"] == "Draw" else o["name"]) + (f' {o["point"]:+g}' if "point" in o else ""),
                        "bookmaker": bname,
                        "odds": price,
                        "fair": round(f, 3),
                        "value": round(edge, 4),
                        "stake": kelly_stake(price, f),
                    })
    return found


def near_misses(events):
    """Meilleurs écarts, même sous le seuil : pour vérifier que tout fonctionne."""
    out = []
    for ev in events:
        by_book = {b["key"]: b for b in ev.get("bookmakers", [])}
        sharp = by_book.get(CONFIG["sharp_bookmaker"])
        if not sharp:
            continue
        fair = fair_odds(sharp["markets"][0]["outcomes"])
        for bkey in CONFIG["bookmakers"]:
            for m in by_book.get(bkey, {}).get("markets", [])[:1]:
                for o in m["outcomes"]:
                    k = o["name"] + str(o.get("point", ""))
                    if k in fair:
                        out.append((round(o["price"] / fair[k] - 1, 4), ev["home_team"], ev["away_team"], o["name"], bkey, o["price"], round(fair[k], 2)))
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

    values, near = [], []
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
        values += find_values(events, key)
        near += near_misses(events)
        time.sleep(1)

    values.sort(key=lambda v: v["value"], reverse=True)
    near.sort(reverse=True)
    print("Meilleurs écarts (même sous le seuil) :")
    for n in near[:8]:
        print("  ", n)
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
    VALUES_FILE.write_text(json.dumps({"updated": now, "credits_left": remaining, "values": values},
                                      indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"{len(values)} values trouvées, {sent_today} alertes envoyées aujourd'hui.")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print("Erreur API :", e.code, e.read().decode()[:300])
        sys.exit(1)
