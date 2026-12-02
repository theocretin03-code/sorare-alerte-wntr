#!/usr/bin/env python3
"""
Alerte Sorare : cartes Premier League avec Skin WNTR mises en vente.

Usage :
  python sorare_alert.py schema   # cherche les champs "skin" dans le schéma Sorare
  python sorare_alert.py test     # envoie une notification de test
  python sorare_alert.py run      # surveille le marché en boucle
  python sorare_alert.py scan     # une seule fois : liste toutes les cartes skinnées déjà en vente
  python sorare_alert.py once     # une seule vérification
  python sorare_alert.py window   # vérifie chaque minute pendant ~28 min (GitHub Actions)

Variables d'environnement :
  DISCORD_WEBHOOK_URL            (option 1) webhook d'un salon Discord
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   (option 2)
  SORARE_APIKEY                  (facultatif) clé API, limite de requêtes plus haute
  POLL_SECONDS                   (défaut 60) ; sans clé API : 20 requêtes/min max
  QUERY_FILE                     (facultatif) fichier .graphql qui remplace la requête par défaut
  LEAGUE_KEYWORD                 (défaut "English League Players,Premier League,Ligue 1" : noms exacts acceptés, séparés par des virgules)
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
import sys
import time

import requests

API = "https://api.sorare.com/graphql"
SCHEMA_URL = "https://api.sorare.com/graphql/schema"
SEEN_FILE = "seen.json"
POLL = int(os.getenv("POLL_SECONDS", "60"))
LOOKBACK_MIN = int(os.getenv("LOOKBACK_MINUTES", "10"))  # on regarde les offres mises à jour dans les X dernières minutes
MAX_PAGES = int(os.getenv("MAX_PAGES", "12"))
# Sans clé API, Sorare refuse les requêtes trop « complexes » (max 500) : on lit donc de petites pages.
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "20"))
CHECK_OK = False  # vrai si la dernière vérification s'est bien passée
# Noms exacts acceptés pour le championnat, séparés par des virgules.
# Sorare range les joueurs de Premier League sous « English League Players ».
LEAGUE_NAMES = [n.strip().lower() for n in os.getenv("LEAGUE_KEYWORD", "English League Players,Premier League,Ligue 1").split(",") if n.strip()]
LEAGUE_LABEL = os.getenv("LEAGUE_LABEL", "Premier League et Ligue 1")


def is_target_league(nom):
    """Le championnat de la carte est-il celui qu'on cherche ? (nom exact, pour éviter par exemple une autre « Premier League »)"""
    return (nom or "").strip().lower() in LEAGUE_NAMES
ALERT_MODE = os.getenv("ALERT_MODE", "skin")  # "skin" = seulement les cartes skinnées du championnat choisi ; "all" = toutes les nouvelles cartes (sans filtre de ligue)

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
      }
    }
  }
}
"""

# Sans clé API, Sorare limite la profondeur des requêtes à 7. La ligue du joueur
# est donc demandée à part, seulement pour les cartes skinnées (voir league_of).
LEAGUE_QUERY = """
query L($slug: String!) {
  football { card(slug: $slug) { anyPlayer { slug activeClub { name domesticLeague { name } } } } }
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


# Prix le plus bas d'un joueur (carte la moins chère en vente). NON TESTÉ sur la vraie API :
# les noms de champs viennent du schéma, mais le résultat n'a pas été vérifié.
FLOOR_QUERY = """
query F($slug: String!, $inSeason: Boolean, $rarity: Rarity) {
  football { player(slug: $slug) { lowestPriceAnyCard(inSeason: $inSeason, rarity: $rarity) {
    slug liveSingleSaleOffer { receiverSide { amounts { eurCents wei referenceCurrency } } } } } }
}
"""
FLOOR_QUERY_NO_WEI = FLOOR_QUERY.replace("eurCents wei referenceCurrency", "eurCents referenceCurrency")
RARITY = os.getenv("FLOOR_RARITY", "limited")
_floor_cache = {}
_rate_cache = {"t": 0.0, "v": None}


def season_year():
    """Année de début de la saison en cours (la saison commence l'été). Réglable avec CURRENT_SEASON."""
    if os.getenv("CURRENT_SEASON"):
        return int(os.environ["CURRENT_SEASON"])
    now = datetime.now(timezone.utc)
    return now.year if now.month >= 7 else now.year - 1


def card_year(slug):
    """Année de saison lue dans l'identifiant de la carte (ex. matthieu-udol-2025-limited-924 -> 2025)."""
    m = re.search(r"-(\d{4})-(?:limited|rare|super_rare|unique|common)-\d+$", slug or "")
    return int(m.group(1)) if m else None


def eth_eur():
    """Cours ETH/EUR approximatif (CoinGecko), gardé 10 minutes."""
    if _rate_cache["v"] and time.time() - _rate_cache["t"] < 600:
        return _rate_cache["v"]
    try:
        r = requests.get("https://api.coingecko.com/api/v3/simple/price?ids=ethereum&vs_currencies=eur", timeout=10)
        _rate_cache.update(t=time.time(), v=float(r.json()["ethereum"]["eur"]))
        return _rate_cache["v"]
    except Exception as e:
        print("Cours ETH indisponible :", e)
        return None


def euros(x):
    return f"{x:,.2f}".replace(",", " ").replace(".", ",") + " €"


def floor_text(offer, player_slug):
    """Ligne « Prix le plus bas In-Season/Classic : ... » ou chaîne vide si on ne peut pas la calculer."""
    year = card_year(first_value(offer, "slug"))
    if not player_slug or year is None:
        return ""
    in_season = year == season_year()
    label = "In-Season" if in_season else "Classic"
    cle = (player_slug, in_season)
    hit = _floor_cache.get(cle)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    var = {"slug": player_slug, "inSeason": in_season, "rarity": RARITY}
    r = gql(FLOOR_QUERY, var)
    if "errors" in r:  # le champ « wei » est peut-être refusé : on réessaie sans lui
        r = gql(FLOOR_QUERY_NO_WEI, var)
    if "errors" in r:
        print("Erreur prix plancher :", r["errors"][0].get("message"))
        return ""
    try:
        carte = r["data"]["football"]["player"]["lowestPriceAnyCard"]
        if not carte:
            txt = f"Prix le plus bas {label} : aucune carte en vente"
        else:
            amounts = ((carte.get("liveSingleSaleOffer") or {}).get("receiverSide") or {}).get("amounts") or {}
            if isinstance(amounts, list):
                amounts = amounts[0] if amounts else {}
            cents, wei = amounts.get("eurCents"), amounts.get("wei")
            if cents:
                prix = euros(int(cents) / 100)
            elif isinstance(wei, (int, str)) and str(wei).isdigit():
                eth = int(wei) / 1e18
                taux = eth_eur()
                prix = f"≈ {euros(eth * taux)} ({eth:.4f} ETH)" if taux else f"{eth:.4f} ETH"
            else:
                prix = "prix indisponible"
            txt = f"Prix le plus bas {label} : {prix}"
    except Exception as e:
        print("Erreur lecture prix :", e)
        return ""
    _floor_cache[cle] = (time.time(), txt)
    return txt


def summarize(offer):
    """Texte d'une carte : joueur, club, prix le plus bas, lien."""
    joueur = first_value(offer, "displayName") or "Joueur ?"
    club = offer.get("_club", "")
    slug = first_value(offer, "slug")
    lien = f"\nhttps://sorare.com/football/cards/{slug}" if slug else ""
    plancher = f"\n{offer['_floor']}" if offer.get("_floor") else ""
    return f"- {joueur} ({club}){plancher}{lien}"


def league_of(offer):
    """Renvoie (club, ligue, slug du joueur) de la carte, ou None si la recherche échoue."""
    slug = first_value(offer, "slug")
    if not slug:
        return None
    try:
        r = gql(LEAGUE_QUERY, {"slug": slug})
        joueur = r["data"]["football"]["card"]["anyPlayer"]
        club = joueur.get("activeClub") or {}
        ligue = (club.get("domesticLeague") or {}).get("name", "")
        return club.get("name", ""), ligue, joueur.get("slug")
    except Exception as e:
        print("Erreur ligue :", e)
        return None


def check(seen, query, silent=False, since_dt=None):
    """Une vérification du marché. Renvoie True si de nouvelles offres ont été vues."""
    global CHECK_OK
    CHECK_OK = False
    nouvelles = []
    try:
        depuis = since_dt or (datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MIN))
        since = depuis.strftime("%Y-%m-%dT%H:%M:%SZ")
        pages, after = [], None
        for _ in range(MAX_PAGES):
            r = requests.post(
                API,
                headers=headers(),
                json={"query": query, "variables": {"first": PAGE_SIZE, "after": after, "since": since}},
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
                    if not is_target_league(info[1]):
                        continue
                    offer["_club"], offer["_ligue"], pslug = info
                    offer["_floor"] = floor_text(offer, pslug)
            else:
                seen.add(oid)
            nouvelles.append(offer)
    except Exception as e:  # réseau, JSON, etc.
        print("Erreur :", e)
        return False
    CHECK_OK = True
    if nouvelles and not silent:
        lignes = [summarize(o) for o in nouvelles[:10]]
        plus = f"\n(+ {len(nouvelles) - 10} autres)" if len(nouvelles) > 10 else ""
        notify(f"Cartes en vente (Skin, {LEAGUE_LABEL}) :\n" + "\n".join(lignes) + plus)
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
        notify(f"Bot Sorare démarré : tu seras alerté ici pour les cartes skinnées de {LEAGUE_LABEL}.")
    premier = not os.path.exists(SEEN_FILE)
    seen = load_seen()
    query = load_query()
    end = time.time() + run_seconds
    changed = False
    if premier:  # premier lancement : on note l'existant sans alerter
        check(seen, query, silent=True)
        save_seen(seen)
    since_dt = None  # première vérification : fenêtre de LOOKBACK_MINUTES
    while True:
        t0 = datetime.now(timezone.utc)
        if check(seen, query, since_dt=since_dt):
            changed = True
            save_seen(seen)  # sauvegarde immédiate, au cas où le job serait coupé
        if CHECK_OK:  # ensuite : seulement ce qui a bougé depuis la dernière vérification réussie
            since_dt = t0 - timedelta(seconds=120)
        if time.time() + POLL >= end:
            break
        time.sleep(POLL)
    if changed:
        save_seen(seen)


def gql(query, variables, tentatives=8):
    """Requête GraphQL. Si Sorare répond « trop de requêtes » (429), on attend de plus en plus longtemps."""
    for i in range(tentatives):
        r = requests.post(
            API,
            headers=headers(),
            json={"query": query, "variables": variables},
            timeout=30,
        )
        if r.status_code == 429:
            try:
                attente = int(r.headers.get("Retry-After", 0))
            except ValueError:
                attente = 0
            attente = max(attente, 60) + 30 * i
            print(f"Trop de requêtes (429), pause de {attente}s (essai {i + 1}/{tentatives})...")
            time.sleep(attente)
            continue
        try:
            return r.json()
        except ValueError:
            time.sleep(10)
    return {"errors": [{"message": "Sorare répond trop de requêtes (429) ou une réponse illisible, même après plusieurs pauses"}]}


def cmd_scan():
    """Parcourt TOUTES les offres football en vente et envoie les cartes skinnées du championnat choisi (une seule fois)."""
    query = load_query()
    pause = float(os.getenv("SCAN_PAUSE", "5"))  # environ 12 requêtes par minute, large marge sous la limite de Sorare
    max_pages = int(os.getenv("SCAN_MAX_PAGES", "3000"))
    jours = float(os.getenv("SCAN_DAYS", "0") or 0)  # 0 = tout le marché ; sinon seulement les offres mises à jour récemment
    if jours > 0:
        depuis = (datetime.now(timezone.utc) - timedelta(days=jours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        depuis = "2020-01-01T00:00:00Z"
    portee = f"mises à jour ces {jours:g} derniers jours" if jours > 0 else "actuellement en vente"
    notify(f"Scan du marché lancé : je t'envoie les cartes de {LEAGUE_LABEL} avec Skin {portee}. Pas de message tant qu'il n'y en a pas.")
    after, pages, examinees, vues, trouvees, tampon = None, 0, 0, set(), 0, []
    depuis_tampon = 0.0  # heure d'arrivée de la plus ancienne carte pas encore envoyée

    def vider():
        nonlocal tampon
        if tampon:
            notify(f"Cartes en vente (Skin, {LEAGUE_LABEL}) :\n" + "\n".join(summarize(o) for o in tampon))
            tampon = []
            time.sleep(1)

    while pages < max_pages:
        data = gql(query, {"first": PAGE_SIZE, "after": after, "since": depuis})
        if "errors" in data:
            msg = data["errors"][0].get("message")
            print("Erreur GraphQL :", msg)
            notify(f"Scan arrêté par une erreur : {msg}")
            break
        info = ((data.get("data") or {}).get("tokens") or {}).get("liveSingleSaleOffers") or {}
        for offer in walk(info.get("nodes")):
            oid = offer.get("id")
            if not oid or oid in vues or "senderSide" not in offer:
                continue
            vues.add(oid)
            examinees += 1
            if not has_skin(offer):
                continue
            time.sleep(pause)
            res = league_of(offer)
            if res is not None:
                if not is_target_league(res[1]):
                    continue
                offer["_club"], offer["_ligue"], pslug = res
                time.sleep(pause)
                offer["_floor"] = floor_text(offer, pslug)
            trouvees += 1
            if not tampon:
                depuis_tampon = time.time()
            tampon.append(offer)
            if len(tampon) >= 8:
                vider()
        if tampon and time.time() - depuis_tampon >= 120:  # on n'attend jamais plus de 2 minutes pour envoyer
            vider()
        pages += 1
        if pages % 20 == 0:
            print(f"{pages} pages, {examinees} offres examinées, {trouvees} cartes trouvées")
        page = info.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
        time.sleep(pause)
    vider()
    notify(f"Scan terminé : {examinees} offres examinées, {trouvees} cartes de {LEAGUE_LABEL} avec Skin trouvées.")


def cmd_run():
    premier = not os.path.exists(SEEN_FILE)
    seen = load_seen()
    query = load_query()
    if premier:
        check(seen, query, silent=True)
        save_seen(seen)
    print(f"Surveillance lancée (toutes les {POLL}s). Ctrl+C pour arrêter.")
    since_dt = None
    while True:
        t0 = datetime.now(timezone.utc)
        if check(seen, query, since_dt=since_dt):
            save_seen(seen)
        if CHECK_OK:
            since_dt = t0 - timedelta(seconds=120)
        time.sleep(POLL)


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "run"
    if action == "schema":
        cmd_schema()
    elif action == "window":
        cmd_window()
    elif action == "scan":
        cmd_scan()
    elif action == "once":
        cmd_once()
    elif action == "test":
        notify("Test : le bot Sorare est bien configuré.")
    else:
        cmd_run()
