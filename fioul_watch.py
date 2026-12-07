"""Surveille les creneaux de livraison de fioul sur fioulmarket.fr et envoie un SMS
(API Free Mobile) des qu'un creneau se libere pour la commune configuree.

Aucune dependance externe : bibliotheque standard Python uniquement.

Usage :
    python fioul_watch.py             # verification normale (envoie un SMS si besoin)
    python fioul_watch.py --dry-run   # affiche le SMS au lieu de l'envoyer, ne modifie pas l'etat
    python fioul_watch.py --test-sms  # envoie un SMS de test pour verifier les identifiants

Identifiants Free Mobile (variables d'environnement) : FREE_SMS_USER, FREE_SMS_PASS
"""

from __future__ import annotations

import argparse
import csv
import html
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

BASE_URL = "https://www.fioulmarket.fr"
FREE_SMS_URL = "https://smsapi.free-mobile.fr/sendmsg"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
PRODUCT_NAMES = {1: "ordinaire", 2: "superieur"}
# Nombre d'echecs consecutifs avant d'envoyer un SMS d'alerte "le script ne marche plus"
ERRORS_BEFORE_ALERT = 3

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
HISTORY_PATH = HERE / "history.csv"
HISTORY_COLUMNS = [
    "date_heure",
    "statut",
    "prix_litre",
    "total_eur",
    "nb_creneaux_ouverts",
    "creneaux_ouverts",
    "sms_envoye",
    "erreur",
]


class WatchError(Exception):
    pass


@dataclass
class Slot:
    label: str  # ex : "Jeudi 17 Décembre, 13h-19h"
    fee_eur: str  # surcout de livraison du creneau
    is_quote: bool  # True = "Devis : prix non garanti", False = "Prix definitif"


@dataclass
class Offer:
    price_per_liter: float | None
    total_eur: str | None
    slots: list[Slot]


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# --------------------------------------------------------------------------- fioulmarket


class FioulmarketClient:
    def __init__(self) -> None:
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def _request(self, path: str, data: dict | None = None, ajax: bool = False) -> str:
        headers = {"User-Agent": USER_AGENT, "Accept-Language": "fr-FR,fr;q=0.9"}
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(BASE_URL + path, data=body, headers=headers)
        try:
            with self.opener.open(req, timeout=30) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except urllib.error.HTTPError as e:
            raise WatchError(f"HTTP {e.code} sur {path}") from e
        except urllib.error.URLError as e:
            raise WatchError(f"Reseau indisponible ({e.reason}) sur {path}") from e

    def fetch_offer(self, cfg: dict) -> Offer:
        # 1. Ouvre une session (cookies)
        self._request("/")
        # 2. Saisie du code postal (comme le formulaire de la page d'accueil)
        step1 = self._request("/commande/individuel/etape-1", {"postal": cfg["postalCode"]})
        if f'value="{cfg["townInsee"]}"' not in step1:
            raise WatchError(
                f"Commune {cfg['townInsee']} absente de la liste pour {cfg['postalCode']}"
            )
        # 3. Volume / produit / commune -> calendrier des creneaux (HTML)
        calendar = self._request(
            "/commande/set-command-session",
            {
                "form[volume]": str(cfg["volumeLiters"]),
                "form[product]": str(cfg["product"]),
                "form[town]": cfg["townInsee"],
            },
            ajax=True,
        )
        if calendar.lstrip().startswith("{"):
            try:
                err = json.loads(calendar).get("error", {}).get("message", calendar[:200])
            except ValueError:
                err = calendar[:200]
            raise WatchError(f"Le site a refuse la demande : {err}")
        slots = parse_slots(calendar)
        # 4. Recapitulatif -> prix au litre et total
        recap = self._request("/commande/panier/recapitulatif/1", ajax=True)
        price, total = parse_price(recap)
        return Offer(price_per_liter=price, total_eur=total, slots=slots)


def parse_slots(page: str) -> list[Slot]:
    """Lit TOUT le calendrier, y compris les jours masques derriere "Jour suivant"
    (la pagination est faite cote navigateur, le HTML contient deja tous les jours)."""
    start = page.find('id="chl-calendar-desktop"')
    if start < 0:
        raise WatchError("Calendrier des creneaux introuvable (le site a peut-etre change)")
    end = page.find("</table>", start)
    table = page[start : end if end > 0 else None]

    cells = re.findall(r'<td\b[^>]*class="([^"]*)"[^>]*>(.*?)</td>', table, re.S)
    if not cells:
        raise WatchError("Aucune case trouvee dans le calendrier (le site a peut-etre change)")

    slots: list[Slot] = []
    seen: set[str] = set()
    for classes, inner in cells:
        class_list = classes.split()
        if "open" not in class_list:
            continue  # "closed" = Complet
        m_label = re.search(r'visually-hidden">\s*(.*?)\s*</span>', inner, re.S)
        m_fee = re.search(r'data-price="([^"]*)"', inner)
        label = html.unescape(m_label.group(1)).strip().rstrip(",").strip() if m_label else "?"
        label = re.sub(r"\s+", " ", label)
        if label in seen:
            continue
        seen.add(label)
        slots.append(
            Slot(
                label=label,
                fee_eur=m_fee.group(1) if m_fee else "?",
                is_quote="quotation-slot" in class_list,
            )
        )
    return slots


def parse_price(recap_html: str) -> tuple[float | None, str | None]:
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", recap_html)))
    m_price = re.search(r"Prix au litre\s*:\s*(\d+,\d+)", text)
    m_total = re.search(r"Total TTC\s*:\s*([\d\s \xa0]+,\d+)", text)
    price = float(m_price.group(1).replace(",", ".")) if m_price else None
    total = re.sub(r"[\s \xa0]", " ", m_total.group(1)).strip() if m_total else None
    return price, total


# --------------------------------------------------------------------------- notification


def send_sms(message: str) -> None:
    user = os.environ.get("FREE_SMS_USER")
    password = os.environ.get("FREE_SMS_PASS")
    if not user or not password:
        raise WatchError("Variables FREE_SMS_USER / FREE_SMS_PASS non definies")
    body = json.dumps({"user": user, "pass": password, "msg": message}).encode()
    req = urllib.request.Request(
        FREE_SMS_URL, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30):
            pass
    except urllib.error.HTTPError as e:
        reasons = {
            400: "parametre manquant",
            402: "trop de SMS envoyes en peu de temps",
            403: "service non active sur l'espace abonne Free, ou identifiants faux",
            500: "erreur cote Free, reessayer plus tard",
        }
        raise WatchError(f"Envoi SMS Free echoue : HTTP {e.code} ({reasons.get(e.code, '?')})") from e


def build_message(cfg: dict, offer: Offer) -> str:
    product = PRODUCT_NAMES.get(cfg["product"], str(cfg["product"]))
    price = f"{offer.price_per_liter:.3f}".replace(".", ",") if offer.price_per_liter else "?"
    lines = [
        f"Fioul dispo a {cfg['townName']} !",
        f"{price} EUR/L - {cfg['volumeLiters']} L {product}"
        + (f" = {offer.total_eur} EUR" if offer.total_eur else ""),
        "Creneaux :",
    ]
    max_slots = int(cfg.get("maxSlotsInSms", 6))
    for s in offer.slots[:max_slots]:
        kind = "devis" if s.is_quote else "prix definitif"
        lines.append(f"- {s.label} (+{s.fee_eur} EUR, {kind})")
    if len(offer.slots) > max_slots:
        lines.append(f"... et {len(offer.slots) - max_slots} autre(s)")
    lines.append(BASE_URL)
    return "\n".join(lines)


# --------------------------------------------------------------------------- etat


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def now_paris() -> datetime:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Europe/Paris"))
    except Exception:  # base des fuseaux absente (ex : Windows sans tzdata)
        return datetime.now().astimezone()


def append_history(
    offer: Offer | None, sms_sent: bool = False, error: str = ""
) -> None:
    """Ajoute une ligne a history.csv (separateur ';', lisible directement dans Excel FR)."""
    is_new = not HISTORY_PATH.exists()
    row = {
        "date_heure": now_paris().isoformat(timespec="seconds"),
        "statut": "erreur" if error else "ok",
        "prix_litre": "",
        "total_eur": "",
        "nb_creneaux_ouverts": "",
        "creneaux_ouverts": "",
        "sms_envoye": "oui" if sms_sent else "non",
        "erreur": error,
    }
    if offer is not None:
        if offer.price_per_liter is not None:
            row["prix_litre"] = f"{offer.price_per_liter:.3f}".replace(".", ",")
        row["total_eur"] = offer.total_eur or ""
        row["nb_creneaux_ouverts"] = str(len(offer.slots))
        row["creneaux_ouverts"] = " | ".join(
            f"{s.label} (+{s.fee_eur}EUR{', devis' if s.is_quote else ''})" for s in offer.slots
        )
    # utf-8-sig : BOM en tete de fichier pour qu'Excel lise bien les accents
    with HISTORY_PATH.open("a", encoding="utf-8-sig" if is_new else "utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_COLUMNS, delimiter=";")
        if is_new:
            writer.writeheader()
        writer.writerow(row)


# --------------------------------------------------------------------------- main


def run(cfg: dict, dry_run: bool) -> int:
    state = load_state()
    notify = (lambda msg: print("----- SMS (dry-run) -----\n" + msg + "\n-------------------------")) if dry_run else send_sms

    try:
        offer = FioulmarketClient().fetch_offer(cfg)
    except WatchError as e:
        errors = int(state.get("consecutiveErrors", 0)) + 1
        state["consecutiveErrors"] = errors
        log(f"ERREUR ({errors} d'affilee) : {e}")
        today = date.today().isoformat()
        if errors >= ERRORS_BEFORE_ALERT and state.get("lastErrorAlert") != today:
            try:
                notify(f"Surveillance fioul : le script echoue depuis {errors} essais.\n{e}")
                state["lastErrorAlert"] = today
            except WatchError as sms_err:
                log(f"Impossible d'envoyer l'alerte : {sms_err}")
        if not dry_run:
            save_state(state)
            append_history(None, error=str(e))
        return 1

    state["consecutiveErrors"] = 0
    price_txt = f"{offer.price_per_liter} EUR/L" if offer.price_per_liter else "prix inconnu"
    log(f"{price_txt}, {len(offer.slots)} creneau(x) ouvert(s) : "
        + (", ".join(s.label for s in offer.slots) or "aucun"))

    eligible = offer.slots
    max_price = cfg.get("maxPricePerLiter")
    if max_price and offer.price_per_liter and offer.price_per_liter > float(max_price):
        log(f"Prix au-dessus du seuil ({max_price} EUR/L) : pas d'alerte")
        eligible = []

    already = set(state.get("notifiedSlots", []))
    new_slots = [s for s in eligible if s.label not in already]
    if new_slots:
        log(f"Nouveau(x) creneau(x) : {', '.join(s.label for s in new_slots)} -> envoi SMS")
        try:
            notify(build_message(cfg, Offer(offer.price_per_liter, offer.total_eur, eligible)))
        except WatchError as e:
            log(f"ERREUR SMS : {e}")
            if not dry_run:
                append_history(offer, error=str(e))
            return 1
    else:
        log("Rien de nouveau a signaler")

    if not dry_run:
        append_history(offer, sms_sent=bool(new_slots))

    # On ne garde que les creneaux encore ouverts : si un creneau se ferme puis se
    # rouvre plus tard, il sera signale de nouveau.
    state["notifiedSlots"] = [s.label for s in eligible]
    state["lastCheck"] = datetime.now().isoformat(timespec="seconds")
    state["lastPricePerLiter"] = offer.price_per_liter
    if not dry_run:
        save_state(state)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Surveillance des creneaux fioulmarket.fr")
    parser.add_argument("--dry-run", action="store_true", help="affiche le SMS sans l'envoyer")
    parser.add_argument("--test-sms", action="store_true", help="envoie un SMS de test")
    args = parser.parse_args()

    if args.test_sms:
        try:
            send_sms("Test surveillance fioul : les SMS fonctionnent.")
        except WatchError as e:
            log(str(e))
            return 1
        log("SMS de test envoye")
        return 0

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return run(cfg, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
