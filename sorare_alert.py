#!/usr/bin/env python3
"""
Alerte Sorare : cartes Ligue 1 avec Skin WNTR mises en vente.

Usage :
  python sorare_alert.py schema   # cherche les champs "skin" dans le schéma Sorare
  python sorare_alert.py test     # envoie une notification de test
  python sorare_alert.py run      # surveille le marché en boucle
  python sorare_alert.py once     # une seule vérification
  python sorare_alert.py window   # vérifie chaque minute pendant ~28 min (GitHub Actions)

Variables d'environnement :
  DISCORD_WEBHOOK_URL            (option 1) webhook d'un salon Discord
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   (option 2)
  SORARE_APIKEY                  (facultatif) clé API, limite de requêtes plus haute
  POLL_SECONDS                   (défaut 60) ; sans clé API : 20 requêtes/min max
  QUERY_FILE                     (facultatif) fichier .graphql qui remplace la requête par défaut
  LEAGUE_KEYWORD                 (défaut "ligue 1")
"""
import json
import os
from datetime import datetime, timedelta, timezone
import sys
import time

import requests

API = "https://api.sorare.com/graphql"
SCHEMA_URL = "https://api.sorare.com/graphql/schema"
SEEN_FILE = "seen.json"
POLL = int(os.getenv("POLL_SECONDS", "60"))
LOOKBACK_MIN = int(os.getenv("LOOKBACK_MINUTES", "10"))  # on regarde les offres mises à jour dans les X dernières minutes
MAX_PAGES = int(os.getenv("MAX_PAGES", "8"))
LEAGUE_KEYWORD = os.getenv("LEAGUE_KEYWORD", "ligue 1").lower()
ALERT_MODE = os.getenv("ALERT_MODE", "skin")  # "skin" = seulement les cartes skinnées de Ligue 1 ; "all" = toutes les nouvelles cartes (sans filtre de ligue)

# ---------------------------------------------------------------------------
# REQUÊTE PAR DÉFAUT : point de départ écrit de mémoire, NON TESTÉ.
# Les noms de champs (surtout celui du Skin) doivent être vérifiés avec
# `python sorare_alert.py schema`, puis corrigés ici ou dans QUERY_FILE.
# Les champs doivent faire apparaître : un identifiant, le nom du joueur,
# la ligue/le club, le prix et le Skin.
# ---------------------------------------------------------------------------
DEFAULT_QUERY = """
query LiveOffers($first: Int!, $after: String, $since: ISO8601DateTime) {
  tokens {
    liveSingleSaleOffers(first: $first, after: $after, sport: FOOTBALL, updatedAfter: $since) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        senderSide {
          anyCards {
            slug
            anyPlayer { displayName }
            ... on Card { cardSkin { __typename } }
          }
        }
        receiverSide { amounts { eurCents } }
      }
    }
  }
}
"""

# Sans clé API, Sorare limite la profondeur des requêtes à 7. La ligue du joueur
# est donc demandée à part, seulement pour les cartes skinnées (voir league_of).
LEAGUE_QUERY = """
query L($slug: String!) {
  football { card(slug: $slug) { anyPlayer { activeClub { name domesticLeague { name } } } } }
}
"""


def headers():
    h = {"content-type": "application/json"}
    if os.getenv("SORARE_APIKEY"):
        h["APIKEY"] = os.environ["SORARE_APIKEY"]
    return h


def load_query():
    path = os.getenv("QUERY_FILE")
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read()
    return DEFAULT_QUERY


def notify(text):
    sent = False
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    if hook:
        requests.post(hook, json={"content": text}, timeout=15)
        sent = True
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        rep = requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            data={"chat_id": chat, "text": text},
            timeout=15,
        )
        if rep.status_code != 200:
            print("Telegram a refusé le message :", rep.text)
        sent = True
    if not sent:
        print("[alerte]", text)


def walk(node):
    """Parcourt le JSON et renvoie tous les dictionnaires."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def has_skin(node):
    """Vrai si la carte a un Skin appliqué (champ cardSkin non nul)."""
    for d in walk(node):
        if "cardSkin" in d and d["cardSkin"] is not None:
            return True  # même un objet vide {} veut dire : il y a un Skin
        for k, v in d.items():
            if "skin" in k.lower() and k != "cardSkin" and v not in (None, "", [], {}, False):
                return True
    return False


def cmd_schema():
    sdl = requests.get(SCHEMA_URL, timeout=60).text
    lines = sdl.splitlines()
    current = ""
    for line in lines:
        if line and not line.startswith((" ", "}", "#", '"')):
            current = line.strip()
        if "skin" in line.lower():
            print(f"{current}\n    {line.strip()}")
    print("\nChamps utiles à repérer aussi : liveSingleSaleOffers, domesticLeague.")


def first_value(node, key):
    for d in walk(node):
        if d.get(key) not in (None, "", [], {}):
            return d[key]
    return None


def summarize(offer):
    """Une ligne lisible : joueur, club, prix, lien."""
    joueur = first_value(offer, "displayName") or "Joueur ?"
    club = offer.get("_club", "")
    cents = first_value(offer, "eurCents")
    prix = f"{int(cents) / 100:.2f} EUR" if cents else "prix ?"
    slug = first_value(offer, "slug")
    lien = f"\nhttps://sorare.com/football/cards/{slug}" if slug else ""
    return f"- {joueur} ({club}) : {prix}{lien}"


def league_of(offer):
    """Renvoie (club, ligue) de la carte, ou None si la recherche échoue."""
    slug = first_value(offer, "slug")
    if not slug:
        return None
    try:
        r = requests.post(
            API,
            headers=headers(),
            json={"query": LEAGUE_QUERY, "variables": {"slug": slug}},
            timeout=30,
        )
        club = r.json()["data"]["football"]["card"]["anyPlayer"]["activeClub"] or {}
        ligue = (club.get("domesticLeague") or {}).get("name", "")
        return club.get("name", ""), ligue
    except Exception as e:
        print("Erreur ligue :", e)
        return None


def check(seen, query, silent=False):
    """Une vérification du marché. Renvoie True si de nouvelles offres ont été vues."""
    nouvelles = []
    try:
        since = (datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MIN)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pages, after = [], None
        for _ in range(MAX_PAGES):
            r = requests.post(
                API,
                headers=headers(),
                json={"query": query, "variables": {"first": 50, "after": after, "since": since}},
                timeout=30,
            )
            data = r.json()
            if "errors" in data:
                print("Erreur GraphQL :", data["errors"][0].get("message"))
                return False
            pages.append(data.get("data"))
            info = ((data.get("data") or {}).get("tokens") or {}).get("liveSingleSaleOffers") or {}
            page = info.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            after = page.get("endCursor")
        for offer in (o for pg in pages for o in walk(pg)):
            oid = offer.get("id")
            if not oid or oid in seen or "senderSide" not in offer:
                continue
            if ALERT_MODE == "skin":
                if not has_skin(offer):
                    continue
                seen.add(oid)  # on ne revérifie pas cette offre à chaque minute
                info = league_of(offer)
                if info is not None:
                    if LEAGUE_KEYWORD not in info[1].lower():
                        continue
                    offer["_club"], offer["_ligue"] = info
            else:
                seen.add(oid)
            nouvelles.append(offer)
    except Exception as e:  # réseau, JSON, etc.
        print("Erreur :", e)
        return False
    if nouvelles and not silent:
        lignes = [summarize(o) for o in nouvelles[:10]]
        plus = f"\n(+ {len(nouvelles) - 10} autres)" if len(nouvelles) > 10 else ""
        notify("Cartes en vente (Skin, Ligue 1) :\n" + "\n".join(lignes) + plus)
    return bool(nouvelles)


def load_seen():
    if os.path.exists(SEEN_FILE):
        return set(json.load(open(SEEN_FILE)))
    return set()


def save_seen(seen):
    json.dump(sorted(seen), open(SEEN_FILE, "w"))


def cmd_once():
    """Une seule vérification (pour GitHub Actions)."""
    seen = load_seen()
    if check(seen, load_query()):
        save_seen(seen)


def cmd_window():
    """Vérifie toutes les POLL secondes pendant RUN_SECONDS, puis s'arrête (GitHub Actions)."""
    run_seconds = int(os.getenv("RUN_SECONDS", "1700"))
    if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":  # lancement manuel : message de confirmation
        notify("Bot Sorare démarré : tu seras alerté ici pour les cartes skinnées de Ligue 1.")
    premier = not os.path.exists(SEEN_FILE)
    seen = load_seen()
    query = load_query()
    end = time.time() + run_seconds
    changed = False
    if premier:  # premier lancement : on note l'existant sans alerter
        check(seen, query, silent=True)
        save_seen(seen)
    while True:
        if check(seen, query):
            changed = True
            save_seen(seen)  # sauvegarde immédiate, au cas où le job serait coupé
        if time.time() + POLL >= end:
            break
        time.sleep(POLL)
    if changed:
        save_seen(seen)


def cmd_run():
    premier = not os.path.exists(SEEN_FILE)
    seen = load_seen()
    query = load_query()
    if premier:
        check(seen, query, silent=True)
        save_seen(seen)
    print(f"Surveillance lancée (toutes les {POLL}s). Ctrl+C pour arrêter.")
    while True:
        if check(seen, query):
            save_seen(seen)
        time.sleep(POLL)


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "run"
    if action == "schema":
        cmd_schema()
    elif action == "window":
        cmd_window()
    elif action == "once":
        cmd_once()
    elif action == "test":
        notify("Test : le bot Sorare est bien configuré.")
    else:
        cmd_run()
