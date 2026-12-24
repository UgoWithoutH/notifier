"""Synchronise les bilans financiers P2P de liberte-financiere.net dans l'onglet
Google Sheet "notes bilans".

Pour chaque plateforme listée dans l'onglet (sections "Crowdlending", ...) :
- les sociétés de prêts liées à la plateforme sur le site (filtre "plateforme")
  sont ajoutées sous la plateforme si elles manquent ;
- une société déjà présente dans l'onglet mais non liée à la plateforme est
  recherchée par son nom dans toutes les sociétés du site (filtre "société de
  prêts" sans plateforme) ;
- sous chaque société (et sous la plateforme elle-même pour ses propres bilans),
  une ligne par bilan est (ré)écrite avec tous les détails, y compris le détail
  de la note par critère ;
- le pays du siège de chaque société de prêts (colonne "Pays du siège", écrite sur
  la ligne de la société, en français) est lu dans les données de la page.

Les pondérations de la note sont lues dans la page du site (valeurs de secours sinon). Un email
signale tout changement des barèmes ou des règles du site (voir scripts/bilans_methodo.py).
L'identifiant du site est mémorisé sur chaque plateforme / société : un renommage est suivi sans
changer le libellé du Sheet. Les noms sans correspondance entre onglets sont signalés par email
(voir scripts/name_matching.py).
Données : bilans, plateformes, sociétés et liens embarqués dans la page publique (payload Next.js), la
suite des bilans étant chargée via /api/public/bilans-financiers/tous (les filtres du site sont purement
côté navigateur) ; seuls les bilans des plateformes / sociétés du Sheet reçoivent leur analyse.
L'API liste /api/public/bilans-financiers exige désormais une connexion, de même que /{id}/ia-analyse
(texte de l'analyse) : connexion par API (LAURENT_EMAIL / LAURENT_PASSWORD) ; sans connexion, les
analyses déjà présentes dans le Sheet sont conservées. Pas de navigateur.

Lancement : python -m scripts.sync_bilans_financiers   (DRY_RUN=1 pour ne rien écrire)
"""
import json
import logging
import os
import random
import re
import time
import traceback
import unicodedata
from pathlib import Path
from collections import Counter
from datetime import datetime

import requests
from gspread.utils import rowcol_to_a1

from scripts.bilans_methodo import methodo_changes, parse_methodo
from scripts.name_matching import check_names
from scripts.site_drift import new_keys, new_values, notify_novelties
from shared.google_sheet import _call_with_retry, get_worksheet_by_name
from shared.notifier import send_bilans_sync_issues_email, send_new_bilans_email

log = logging.getLogger(__name__)

SHEET_NAME = "notes bilans"
PAGE_URL = "https://liberte-financiere.net/bilans-financiers-p2p"
API_URL = "https://liberte-financiere.net/api/public/bilans-financiers"
LOGIN_URL = "https://app.liberte-financiere.net/api/auth/login"
HEADERS_HTTP = {"User-Agent": "Mozilla/5.0"}
BROWSER_HEADERS = {
    **HEADERS_HTTP,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    "Referer": PAGE_URL,
}
# L'API d'analyse limite à ~60 requêtes/minute : appels séquentiels, bien en dessous de la limite,
# à intervalle irrégulier (comme un humain qui clique), pause sur 429.
ANALYSIS_DELAY = (1.5, 3.5)
ANALYSIS_RETRIES = 5
RATE_LIMIT_WAIT = (25, 40)
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
DRIFT_STATE_FILE = Path(__file__).parent / "bilans_site_drift_state.json"

# Plateformes du Sheet absentes de la liste des plateformes du site.
EXTRA_PLATFORMS = {"bondora"}

COLUMNS = [
    "Exercice", "Type de compte", "Pays du siège", "Audit", "Auditeur", "Opinion d'audit", "Normes comptables",
    "Devise", "Taux (1 € =)",
    "CA brut (devise)", "CA brut (€)", "Résultat net (devise)",
    "Total actif (devise)", "Trésorerie (devise)", "Total dettes (devise)",
    "Capitaux propres (devise)", "Dépréciations (devise)", "Charges d'exploitation (devise)",
    "Marge (%)", "ROE (%)", "Dettes/CP", "Dettes nettes/CP",
    "Rentabilité (%)", "Fonds propres (%)", "Impayés (%)", "Trésorerie (%)", "Trésorerie (mois)",
    "Score rentabilité", "Score fonds propres", "Score impayés", "Score trésorerie", "Score fiabilité",
    "Détail de la note", "Note /5", "Alertes", "PDF 1", "PDF 2", "PDF 3", "Analyse IA", "Mis à jour le",
    "Commentaire plateforme / société",
    # Identifiant ("P12" plateforme, "S45" société) et nom sur le site : suivi des renommages.
    "ID site", "Nom sur le site",
]
FIRST_DATA_COL = 2  # colonne B (la colonne A contient les noms)
INTEGER_COLUMNS = {"CA brut (devise)", "CA brut (€)", "Résultat net (devise)",
                   "Total actif (devise)", "Trésorerie (devise)",
                   "Total dettes (devise)", "Capitaux propres (devise)",
                   "Dépréciations (devise)", "Charges d'exploitation (devise)"}
TEXT_COLUMNS = {"PDF 1", "PDF 2", "PDF 3", "Exercice", "Type de compte", "Pays du siège", "Audit", "Auditeur",
                "Opinion d'audit", "Normes comptables", "Devise", "Détail de la note", "Alertes",
                "Analyse IA", "Mis à jour le", "Commentaire plateforme / société", "ID site", "Nom sur le site"}

# Pondérations de secours de la note /5 (V2), utilisées seulement si la page du site ne peut
# pas être lue. Un critère sans objet (score absent) est retiré et la note est ramenée
# sur 5 avec les poids restants.
WEIGHTS = {
    "preteur": {"rentabilite": .20, "fonds_propres": .25, "impayes": .25, "tresorerie": .10, "fiabilite": .20},
    "plateforme": {"rentabilite": .25, "fonds_propres": .30, "tresorerie": .25, "fiabilite": .20},
}
CRITERIA_LABELS = {"rentabilite": "Rentabilité", "fonds_propres": "Fonds propres", "impayes": "Impayés",
                   "tresorerie": "Trésorerie", "fiabilite": "Fiabilité"}
ACCOUNT_TYPES = {"preteur": "Prêteur", "vehicule": "Véhicule de financement", "holding": "Holding",
                 "emprunteur": "Emprunteur", "plateforme_intermediaire": "Plateforme (intermédiaire)",
                 "plateforme_risque": "Plateforme (avec actif au bilan)"}
AUDIT_OPINIONS = {"sans_reserve": "Sans réserve", "avec_reserve": "Avec réserve",
                  "examen_limite": "Examen limité", "non_audite": "Non audité", "extrait": "Extrait des comptes",
                  "non_disponible": "Non disponible"}
ACCOUNTING_STANDARDS = {"ifrs": "IFRS", "local": "Normes locales"}

# Champs du site connus (lus ou volontairement ignorés). Tout champ absent de ces listes est signalé
# par email : il faut alors l'intégrer, ou l'ajouter ici pour l'ignorer.
KNOWN_ROW_KEYS = {
    "alerte_continuite", "alerte_covenant", "audite", "auditeur_nom", "aussi_societe_pret", "ca_brut",
    "charges_exploitation", "computed", "computed_sans_actifs", "created_at", "depreciations", "devise",
    "est_holding", "exercice_label", "ia_analyse", "id", "normes_comptables", "opinion_audit", "pdf_fichier_1",
    "pdf_fichier_2", "pdf_fichier_3", "plateforme_id", "plateforme_nom", "resultat_net", "societe_pret_id",
    "societe_pret_nom", "taux_vers_eur", "total_actif", "total_capitaux_propres", "total_dettes", "tresorerie",
    "type_compte", "updated_at"}
KNOWN_COMPUTED_KEYS = {"alertes", "charges_manquantes", "grille", "note_sur_5", "ratios", "scores",
                       "trimestriel", "v2_complet", "computed_sans_actifs"}
KNOWN_RATIO_KEYS = {"dettes_sur_cp", "fiabilite", "fonds_propres", "impayes", "marge", "rentabilite", "roe",
                    "tresorerie", "tresorerie_mois"}
KNOWN_SCORE_KEYS = set(CRITERIA_LABELS)
KNOWN_PLATFORM_KEYS = {
    "id", "indicateurs_performance_last_check", "logo_media_id", "logo_url", "nom", "note_externe", "note_interne",
    "pays_siege", "plateforme_cloturee_le", "plateforme_seuil_liquidites", "plateforme_themes",
    "societe_proprietaire_id", "tx_parrain_as_bonus", "url_indicateurs_performance"}
KNOWN_COMPANY_KEYS = {"id", "nom", "note_externe", "note_interne", "pays_siege", "societe_mere_id"}
KNOWN_LINK_KEYS = {"plateforme_id", "societe_pret_id"}

# Code ISO du site (pays_siege) -> nom français, tel qu'utilisé dans les autres onglets du Sheet
# (la web app en déduit le drapeau). Un code absent est écrit tel quel.
COUNTRY_NAMES_FR = {
    "AE": "Émirats arabes unis", "AL": "Albanie", "AM": "Arménie", "AR": "Argentine", "AT": "Autriche",
    "AU": "Australie", "BG": "Bulgarie", "BW": "Botswana", "CA": "Canada", "CH": "Suisse",
    "CO": "Colombie", "CY": "Chypre", "CZ": "République tchèque", "DK": "Danemark", "EE": "Estonie", "ES": "Espagne",
    "FI": "Finlande", "FR": "France", "GB": "Royaume-Uni", "GE": "Géorgie", "HK": "Hong Kong", "HR": "Croatie",
    "ID": "Indonésie", "IE": "Irlande", "IS": "Islande", "IT": "Italie", "KE": "Kenya", "KY": "Îles Caïmans",
    "KZ": "Kazakhstan", "LT": "Lituanie", "LU": "Luxembourg", "LV": "Lettonie", "MD": "Moldavie",
    "MK": "Macédoine du Nord", "MT": "Malte", "MU": "Maurice", "MX": "Mexique", "MY": "Malaisie", "NA": "Namibie",
    "NG": "Nigeria", "PE": "Pérou", "PH": "Philippines", "PL": "Pologne", "PT": "Portugal",
    "RO": "Roumanie", "SE": "Suède", "SG": "Singapour", "SK": "Slovaquie", "UG": "Ouganda",
    "US": "États-Unis", "UZ": "Ouzbékistan", "VN": "Vietnam", "XK": "Kosovo", "ZA": "Afrique du Sud",
}


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", text.casefold())


class AnalysisUnavailable(Exception):
    """L'API d'analyse exige une connexion (401/403) : inutile d'insister."""


def page_payload(page: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page, flags=re.S)
    return "".join(json.loads('"' + c + '"') for c in chunks)


def fetch_remaining_rows() -> list[dict]:
    """Suite des bilans : la page n'en embarque que les premiers (`publicDeferredLoad`) et le site charge
    le reste via cet appel (celui de la page elle-même). Les filtres du site (plateforme, société)
    ne s'appliquent que côté navigateur : il n'existe pas de filtre côté serveur."""
    r = requests.get(f"{API_URL}/tous", headers=BROWSER_HEADERS, timeout=60)
    r.raise_for_status()
    return r.json().get("rows") or []


def extract_rows(page: str) -> list[dict]:
    """Tous les bilans du site : ceux embarqués dans la page publique, complétés par le reste
    si la page annonce un total supérieur."""
    payload = page_payload(page)
    idx = payload.find('"rows":[{"id"')
    if idx < 0:
        raise RuntimeError("Bilans introuvables dans la page des bilans.")
    rows, _ = json.JSONDecoder().raw_decode(payload[idx + len('"rows":'):])
    total = re.search(r'"publicDeferredLoad":\{"totalCount":(\d+)', payload)
    log.info("%d bilans dans la page (total annoncé : %s).", len(rows), total.group(1) if total else "?")
    if total and len(rows) < int(total.group(1)):
        known = {r["id"] for r in rows}
        rows += [r for r in fetch_remaining_rows() if r["id"] not in known]
        log.info("%d bilans après chargement de la suite.", len(rows))
        if len(rows) < int(total.group(1)):
            raise RuntimeError(f"Bilans incomplets : {len(rows)} bilans sur {total.group(1)}.")
    return rows


def login() -> requests.Session | None:
    """Session connectée au site (cookie `lfl_token` partagé par tout le domaine), ou None si les
    identifiants LAURENT_EMAIL / LAURENT_PASSWORD sont absents ou refusés."""
    email = os.environ.get("LAURENT_EMAIL", "").strip()
    password = os.environ.get("LAURENT_PASSWORD", "")
    if not email or not password:
        log.warning("LAURENT_EMAIL / LAURENT_PASSWORD absents : pas de connexion au site.")
        return None
    session = requests.Session()
    session.headers.update(BROWSER_HEADERS)
    session.headers["Origin"] = "https://app.liberte-financiere.net"
    try:
        r = session.post(LOGIN_URL, json={"email": email, "password": password, "rememberMe": True}, timeout=30)
        data = r.json() if r.ok else {}
    except (requests.RequestException, ValueError) as exc:
        log.warning("Connexion au site impossible : %s", exc)
        return None
    if not data.get("ok") or "lfl_token" not in session.cookies:
        log.warning("Connexion au site refusée (HTTP %s).", r.status_code)
        return None
    log.info("Connecté au site.")
    return session


def fetch_analysis(session: requests.Session, bilan_id: int) -> str:
    """Analyse du bilan : la page renvoie toujours `ia_analyse: null`, le texte est servi par un
    appel dédié (celui du clic sur un bilan), réservé aux utilisateurs connectés."""
    last_error = None
    for attempt in range(ANALYSIS_RETRIES):
        try:
            r = session.get(f"{API_URL}/{bilan_id}/ia-analyse", timeout=30)
            if r.status_code in (401, 403):
                raise AnalysisUnavailable(f"HTTP {r.status_code}")
            if r.status_code == 429:
                time.sleep(random.uniform(*RATE_LIMIT_WAIT))
                last_error = "HTTP 429"
                continue
            r.raise_for_status()
            return (r.json().get("ia_analyse") or "").strip()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Analyse du bilan {bilan_id} illisible : {last_error}")


def fetch_analyses(rows: list[dict]) -> bool:
    """Renseigne `ia_analyse` de chaque bilan et renvoie True si l'API les a servies. Une erreur
    annule la synchronisation plutôt que d'effacer des analyses déjà présentes dans le Sheet ;
    si la connexion est impossible ou refusée, les analyses ne sont pas touchées (voir restore_analyses)."""
    session = login()
    if session is None:
        log.warning("Analyses IA indisponibles (pas de connexion) : analyses du Sheet conservées.")
        return False
    analyses = []
    try:
        for row in rows:
            analyses.append(fetch_analysis(session, row["id"]))
            time.sleep(random.uniform(*ANALYSIS_DELAY))
    except AnalysisUnavailable as exc:
        log.warning("Analyses IA indisponibles (%s : connexion refusée) : analyses du Sheet conservées.", exc)
        return False
    for row, analysis in zip(rows, analyses):
        row["ia_analyse"] = analysis
    log.info("%d analyses sur %d bilans.", sum(1 for a in analyses if a), len(rows))
    return True


def restore_analyses(rows: list[dict], existing: list[list[str]]) -> None:
    """Reprend l'« Analyse IA » déjà présente dans le Sheet, repérée par l'identifiant du bilan
    (lien PDF) ou, à défaut, par (propriétaire, exercice)."""
    # Colonnes lues dans l'en-tête du Sheet (et non dans COLUMNS) : sa disposition peut précéder un ajout de colonne.
    idx = {str(c).strip(): i for i, c in enumerate(existing[0] if existing else [])}
    if not all(c in idx for c in ("Analyse IA", "PDF 1", "PDF 2", "PDF 3")):
        return
    by_id, by_owner = {}, {}
    for owner, exercice, raw in bilan_entries(existing):
        analysis = str(raw[idx["Analyse IA"]]).strip() if len(raw) > idx["Analyse IA"] else ""
        if not analysis:
            continue
        for col in ("PDF 1", "PDF 2", "PDF 3"):
            m = re.search(r"/fichier/(\d+)/", str(raw[idx[col]]) if len(raw) > idx[col] else "")
            if m:
                by_id[int(m.group(1))] = analysis
        by_owner.setdefault((norm(owner), exercice), analysis)
    restored = 0
    for row in rows:
        if row.get("ia_analyse"):
            continue
        analysis = by_id.get(row["id"])
        if analysis is None:
            for name in (row.get("plateforme_nom"), row.get("societe_pret_nom")):
                analysis = by_owner.get((norm(name or ""), row.get("exercice_label") or ""))
                if analysis:
                    break
        if analysis:
            row["ia_analyse"] = analysis
            restored += 1
    log.info("%d analyses reprises du Sheet sur %d bilans.", restored, len(rows))


def fetch_page() -> str:
    r = requests.get(PAGE_URL, headers=HEADERS_HTTP, timeout=30)
    r.raise_for_status()
    return r.text


def fetch_reference_data(page: str) -> tuple[list[dict], list[dict], list[dict]]:
    """Plateformes, sociétés de prêts et liens plateforme/société (payload RSC)."""
    payload = page_payload(page)
    payload_bytes = payload.encode("utf-8")
    decoder = json.JSONDecoder()

    def resolve_text(value):
        """Les textes longs sont des références "$<id>" vers un chunk "<id>:T<longueur hex>,<texte>"
        (longueur en octets UTF-8, chunks parfois collés sans saut de ligne)."""
        if not isinstance(value, str) or not re.fullmatch(r"\$[0-9a-f]+", value):
            return value
        m = re.search(rb"(?<![0-9A-Za-z])" + re.escape(value[1:].encode()) + rb":T([0-9a-f]+),", payload_bytes)
        if not m:
            log.warning("Référence de texte %s introuvable dans la page des bilans.", value)
            return ""
        start = m.end()
        return payload_bytes[start:start + int(m.group(1), 16)].decode("utf-8")

    def extract(key: str) -> list[dict]:
        idx = payload.find(f'"{key}":[')
        if idx < 0:
            raise RuntimeError(f"Clé '{key}' introuvable dans la page des bilans.")
        value, _ = decoder.raw_decode(payload[idx + len(key) + 3:])
        for item in value:
            if "note_externe" in item:
                item["note_externe"] = resolve_text(item["note_externe"])
        return value

    return extract("plateformes"), extract("societesPrets"), extract("associationLinks")


def find_societe(name: str, societes: list[dict]) -> dict | None:
    """Filtre "société de prêts" seul : nom exact, sinon inclusion (>= 4 car.)."""
    target = norm(name)
    if not target:
        return None
    for s in societes:
        if norm(s["nom"]) == target:
            return s
    for s in societes:
        n = norm(s["nom"])
        if len(min(n, target, key=len)) >= 4 and (n in target or target in n):
            return s
    return None


def country_label(societe: dict | None) -> str:
    code = ((societe or {}).get("pays_siege") or "").strip().upper()
    return COUNTRY_NAMES_FR.get(code, code)


def audit_label(row: dict) -> str:
    if not row.get("audite"):
        return "Non audité"
    return f"Audité par {row['auditeur_nom']}" if row.get("auditeur_nom") else "Bilan audité"


def pct(value):
    return "" if value is None else round(value * 100, 2)


def num(value, digits=2):
    return "" if value is None else round(value, digits)


def fr(value) -> str:
    return f"{value:g}".replace(".", ",")


def note_detail(computed: dict, all_weights: dict) -> str:
    """Décompose la note : score × poids de chaque critère (critères sans objet retirés)."""
    weights = all_weights.get(computed.get("grille"))
    scores = computed.get("scores") or {}
    if not weights or computed.get("note_sur_5") is None:
        return ""
    used = {k: w for k, w in weights.items() if scores.get(k) is not None}
    parts = [f"{CRITERIA_LABELS[k]} {fr(scores[k])}/5 × {round(w * 100):g} %" for k, w in used.items()]
    skipped = [CRITERIA_LABELS[k] for k in weights if k not in used]
    text = " + ".join(parts)
    if skipped:
        text += f" (sans objet : {', '.join(skipped)} ; ramené sur 5)"
    return f"{text} = {fr(round(computed['note_sur_5'], 2))}/5"


def money(value):
    return "" if value is None else value


def net_debt_to_equity(row: dict):
    """(Dettes − trésorerie) ÷ capitaux propres : le site l'affiche mais ne le fournit pas dans ses données."""
    debts, cash, equity = row.get("total_dettes"), row.get("tresorerie"), row.get("total_capitaux_propres")
    if debts is None or cash is None or not equity:
        return ""
    return num((debts - cash) / equity)


def bilan_line(row: dict, weights: dict = WEIGHTS) -> list:
    computed = row.get("computed") or {}
    ratios, scores = computed.get("ratios") or {}, computed.get("scores") or {}
    rate = row.get("taux_vers_eur") or 1
    ca = row.get("ca_brut")
    values = {
        "Exercice": row.get("exercice_label") or "",
        "Type de compte": ACCOUNT_TYPES.get(row.get("type_compte"), row.get("type_compte") or ""),
        "Pays du siège": "",
        "Audit": audit_label(row),
        "Auditeur": row.get("auditeur_nom") or "",
        "Opinion d'audit": AUDIT_OPINIONS.get(row.get("opinion_audit"), row.get("opinion_audit") or ""),
        "Normes comptables": ACCOUNTING_STANDARDS.get(row.get("normes_comptables"),
                                                       row.get("normes_comptables") or ""),
        "Devise": row.get("devise") or "",
        "Taux (1 € =)": row.get("taux_vers_eur") if row.get("taux_vers_eur") is not None else "",
        "CA brut (devise)": "" if ca is None else ca,
        "CA brut (€)": "" if ca is None else round(ca / rate),
        "Résultat net (devise)": "" if row.get("resultat_net") is None else row["resultat_net"],
        "Total actif (devise)": "" if row.get("total_actif") is None else row["total_actif"],
        "Trésorerie (devise)": "" if row.get("tresorerie") is None else row["tresorerie"],
        "Total dettes (devise)": "" if row.get("total_dettes") is None else row["total_dettes"],
        "Capitaux propres (devise)": "" if row.get("total_capitaux_propres") is None else row["total_capitaux_propres"],
        "Dépréciations (devise)": money(row.get("depreciations")),
        "Charges d'exploitation (devise)": money(row.get("charges_exploitation")),
        "Marge (%)": pct(ratios.get("marge")),
        "ROE (%)": pct(ratios.get("roe")),
        "Dettes/CP": num(ratios.get("dettes_sur_cp")),
        "Dettes nettes/CP": net_debt_to_equity(row),
        "Rentabilité (%)": pct(ratios.get("rentabilite")),
        "Fonds propres (%)": pct(ratios.get("fonds_propres")),
        "Impayés (%)": pct(ratios.get("impayes")),
        "Trésorerie (%)": pct(ratios.get("tresorerie")),
        "Trésorerie (mois)": num(ratios.get("tresorerie_mois")),
        "Score rentabilité": num(scores.get("rentabilite")),
        "Score fonds propres": num(scores.get("fonds_propres")),
        "Score impayés": num(scores.get("impayes")),
        "Score trésorerie": num(scores.get("tresorerie")),
        "Score fiabilité": num(scores.get("fiabilite")),
        "Détail de la note": note_detail(computed, weights),
        "Note /5": num(computed.get("note_sur_5")),
        "Alertes": " ; ".join(a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
                              for a in computed.get("alertes") or []),
        "PDF 1": row.get("pdf_fichier_1") or "",
        "PDF 2": row.get("pdf_fichier_2") or "",
        "PDF 3": row.get("pdf_fichier_3") or "",
        "Analyse IA": row.get("ia_analyse") or "",
        "Mis à jour le": row.get("updated_at") or "",
        "Commentaire plateforme / société": "",
        "ID site": "",
        "Nom sur le site": "",
    }
    return [values[c] for c in COLUMNS]


def sorted_bilans(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: (r.get("exercice_label") or "", r["id"]), reverse=True)


def parse_sheet(grid: list[list[str]], platform_names: set[str]) -> list[dict]:
    """Lignes de structure du Sheet : section / plateforme (+ sociétés existantes), avec pour chacune
    l'identifiant et le nom du site mémorisés ("site")."""
    header = [str(c).strip() for c in (grid[0] if grid else [])]
    columns = [header.index(c) if c in header else None for c in ("ID site", "Nom sur le site")]
    items: list[dict] = []
    current_platform = None
    section_has_platform = False
    for i, raw in enumerate(grid):
        b = (raw[0] if raw else "").strip()
        if i == 0 or not b:
            continue  # titre ou ligne de bilan (régénérée)
        n = norm(b)
        site = tuple(str(raw[c]).strip() if c is not None and len(raw) > c else "" for c in columns)
        if n.startswith("crowd") or n == "bourse":
            items.append({"kind": "section", "b": b})
            current_platform, section_has_platform = None, False
        elif n in platform_names or n in EXTRA_PLATFORMS or not section_has_platform or site[0].startswith("P"):
            current_platform = {"kind": "platform", "b": b, "companies": [], "site": site, "company_sites": {}}
            items.append(current_platform)
            section_has_platform = True
        else:
            current_platform["companies"].append(b)
            current_platform["company_sites"][b] = site
    # Une plateforme dupliquée (ex. ligne société ajoutée par erreur) : on garde la dernière.
    last_index = {norm(i["b"]): idx for idx, i in enumerate(items) if i["kind"] == "platform"}
    return [i for idx, i in enumerate(items) if i["kind"] != "platform" or last_index[norm(i["b"])] == idx]


def build_grid(header: list[str], items: list[dict], rows: list[dict],
               plateformes: list[dict], societes: list[dict], links: list[dict],
               weights: dict = WEIGHTS, kept_bilan_ids: set | None = None, renames: list | None = None):
    """`kept_bilan_ids`, s'il est fourni, reçoit les identifiants des bilans retenus pour le Sheet
    (permet de ne récupérer les analyses que de ceux-là). Les plateformes et sociétés sont retrouvées
    par leur identifiant mémorisé, sinon par leur nom ; le libellé du Sheet est conservé et `renames`
    reçoit (libellé, ancien nom, nouveau nom) quand le site les a renommées."""
    by_platform_id = {}
    by_societe_id = {}
    for r in rows:
        if r.get("plateforme_id"):
            by_platform_id.setdefault(r["plateforme_id"], []).append(r)
        if r.get("societe_pret_id"):
            by_societe_id.setdefault(r["societe_pret_id"], []).append(r)
    platform_by_norm = {norm(p["nom"]): p for p in plateformes}
    platform_by_id = {p["id"]: p for p in plateformes}
    societe_by_id = {s["id"]: s for s in societes}
    sheet_platforms = {norm(i["b"]) for i in items if i["kind"] == "platform"}
    width = 1 + len(COLUMNS)
    comment_idx = 1 + COLUMNS.index("Commentaire plateforme / société")

    country_idx = 1 + COLUMNS.index("Pays du siège")
    site_idx = 1 + COLUMNS.index("ID site")

    def line(name="", data=None, comment="", country="", site=("", "")):
        out = [name] + (data if data is not None else [""] * len(COLUMNS))
        out[comment_idx] = comment
        out[site_idx:site_idx + 2] = site
        if country:
            out[country_idx] = country
        return out

    def by_site_id(site, prefix, index):
        site_id = site[0]
        return index.get(int(site_id[1:])) if site_id[:1] == prefix and site_id[1:].isdigit() else None

    def site_of(label, previous, prefix, entity):
        """(ID, nom du site) à écrire ; les valeurs mémorisées sont gardées si l'entité a disparu."""
        if not entity:
            return previous
        if renames is not None and previous[1] and norm(previous[1]) != norm(entity["nom"]):
            renames.append((label, previous[1], entity["nom"]))
        return f"{prefix}{entity['id']}", entity["nom"]

    grid, kinds, issues = [header], ["header"], []

    def add_bilans(entity_rows):
        if kept_bilan_ids is not None:
            kept_bilan_ids.update(r["id"] for r in entity_rows)
        for r in sorted_bilans(entity_rows):
            grid.append(line(data=bilan_line(r, weights)))
            kinds.append("bilan")

    for item in items:
        if item["kind"] == "section":
            grid.append(line(item["b"]))
            kinds.append("section")
            continue

        previous = item.get("site", ("", ""))
        platform = by_site_id(previous, "P", platform_by_id) or platform_by_norm.get(norm(item["b"]))
        own_rows = list(by_platform_id.get(platform["id"], [])) if platform else []
        same_name = find_societe(item["b"], societes) if not platform else None
        if same_name and norm(same_name["nom"]) == norm(item["b"]):
            own_rows += by_societe_id.get(same_name["id"], [])
        else:
            same_name = None
        if not platform and not same_name and norm(item["b"]) not in EXTRA_PLATFORMS:
            issues.append(f"Plateforme '{item['b']}' introuvable sur le site")
        grid.append(line(item["b"],
                         comment=(platform or {}).get("note_externe") or (same_name or {}).get("note_externe") or "",
                         country=country_label(same_name),
                         site=site_of(item["b"], previous, "P", platform)))
        kinds.append("platform")
        add_bilans(own_rows)

        companies: dict[str, dict | None] = {}
        for name in item["companies"]:
            previous = item.get("company_sites", {}).get(name, ("", ""))
            societe = by_site_id(previous, "S", societe_by_id) or find_societe(name, societes)
            companies[norm(name)] = {"label": name, "societe": societe, "site": previous}
        linked_ids = {l["societe_pret_id"] for l in links if platform and l["plateforme_id"] == platform["id"]}
        used_ids = {c["societe"]["id"] for c in companies.values() if c["societe"]}
        new = [societe_by_id[i] for i in linked_ids
               if i in societe_by_id and i not in used_ids
               and norm(societe_by_id[i]["nom"]) not in sheet_platforms]
        for s in sorted(new, key=lambda s: s["nom"].casefold()):
            companies.setdefault(norm(s["nom"]), {"label": s["nom"], "societe": s})
            if kept_bilan_ids is None:
                log.info("Société ajoutée sous %s : %s", item["b"], s["nom"])

        for entry in companies.values():
            s = entry["societe"]
            if s is None:
                issues.append(f"Société '{entry['label']}' (sous {item['b']}) introuvable sur le site")
            grid.append(line(entry["label"], comment=(s or {}).get("note_externe") or "",
                             country=country_label(s),
                             site=site_of(entry["label"], entry.get("site", ("", "")), "S", s)))
            kinds.append("company")
            if s:
                add_bilans(by_societe_id.get(s["id"], []))
    return grid, kinds, issues


def bilan_entries(grid: list[list]) -> list[tuple[str, str, list]]:
    """(propriétaire, exercice, ligne) pour chaque ligne de bilan (colonne A vide)."""
    owner, out = "", []
    for raw in grid[1:]:
        name = str(raw[0]).strip() if raw else ""
        if name:
            owner = name
            continue
        exercice = str(raw[1]).strip() if len(raw) > 1 else ""
        if exercice:
            out.append((owner, exercice, raw))
    return out


def find_new_bilans(existing: list[list[str]], grid: list[list], kinds: list[str]) -> list[dict]:
    """Bilans du nouveau tableau absents de l'ancien (clé : propriétaire + exercice).

    `kinds` est aligné sur `grid` et permet de rattacher chaque bilan à sa plateforme.
    """
    seen = Counter((o, e) for o, e, _ in bilan_entries(existing))
    idx = {c: 1 + i for i, c in enumerate(COLUMNS)}
    new = []
    platform = owner = ""
    for raw, kind in list(zip(grid, kinds))[1:]:
        name = str(raw[0]).strip() if raw else ""
        if name:
            owner = name
            if kind == "platform":
                platform = name
            continue
        exercice = str(raw[1]).strip() if len(raw) > 1 else ""
        if not exercice:
            continue
        if seen[(owner, exercice)] > 0:
            seen[(owner, exercice)] -= 1
            continue
        new.append({"platform": platform, "owner": owner, "exercice": exercice,
                    "note": raw[idx["Note /5"]]})
    return new


def apply_format(ws, kinds: list[str], total_rows: int) -> None:
    last_col = rowcol_to_a1(1, 1 + len(COLUMNS))[:-1]
    full = f"A2:{last_col}{total_rows}"
    formats = [{"range": full, "format": {
        "textFormat": {"bold": False, "italic": False, "fontSize": 10},
        "backgroundColor": {"red": 1, "green": 1, "blue": 1},
        "horizontalAlignment": "LEFT", "numberFormat": {"type": "TEXT"}}},
        {"range": f"A1:{last_col}1", "format": {
            "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
            "backgroundColor": {"red": 0.07, "green": 0.23, "blue": 0.26},
            "wrapStrategy": "WRAP"}}]
    for col, name in enumerate(COLUMNS, start=FIRST_DATA_COL):
        letter = rowcol_to_a1(1, col)[:-1]
        if name in INTEGER_COLUMNS:
            fmt = {"type": "NUMBER", "pattern": "#,##0"}
        elif name in TEXT_COLUMNS:
            continue
        else:
            fmt = {"type": "NUMBER", "pattern": "0.0#"}
        formats.append({"range": f"{letter}2:{letter}{total_rows}", "format": {"numberFormat": fmt}})
    for idx, kind in enumerate(kinds, start=1):
        style = {
            "section": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.85, "green": 0.9, "blue": 0.92}},
            "platform": {"textFormat": {"bold": True}},
            "company": {"textFormat": {"italic": True}, "horizontalAlignment": "RIGHT"},
        }.get(kind)
        if style:
            formats.append({"range": f"A{idx}:{last_col}{idx}", "format": style})
    ws.batch_format(formats)
    ws.freeze(rows=1, cols=1)


def site_changes(rows: list[dict], plateformes: list[dict], societes: list[dict], links: list[dict]) -> list[str]:
    """Nouveautés du site (champ, type de compte, code pays...) que ce script ne connaît pas."""
    computed = [r.get("computed") or {} for r in rows]
    issues = new_keys("bilans, bilan", rows, KNOWN_ROW_KEYS)
    issues += new_keys("bilans, note calculée", computed, KNOWN_COMPUTED_KEYS)
    issues += new_keys("bilans, ratio", [c.get("ratios") or {} for c in computed], KNOWN_RATIO_KEYS)
    issues += new_keys("bilans, score", [c.get("scores") or {} for c in computed], KNOWN_SCORE_KEYS)
    issues += new_keys("page des bilans, plateforme", plateformes, KNOWN_PLATFORM_KEYS)
    issues += new_keys("page des bilans, société de prêts", societes, KNOWN_COMPANY_KEYS)
    issues += new_keys("page des bilans, lien plateforme/société", links, KNOWN_LINK_KEYS)
    issues += new_values("type de compte", (r.get("type_compte") for r in rows), ACCOUNT_TYPES)
    issues += new_values("opinion d'audit", (r.get("opinion_audit") for r in rows), AUDIT_OPINIONS)
    issues += new_values("normes comptables", (r.get("normes_comptables") for r in rows), ACCOUNTING_STANDARDS)
    issues += new_values("grille de notation", (c.get("grille") for c in computed), WEIGHTS)
    issues += new_values("code pays (affiché tel quel dans le sheet)",
                         (s.get("pays_siege", "").strip().upper() for s in societes if s.get("pays_siege")),
                         COUNTRY_NAMES_FR)
    return issues


def run() -> None:
    try:
        _run()
    except Exception:
        log.exception("Échec de la synchronisation des bilans.")
        if not DRY_RUN:
            send_bilans_sync_issues_email([], error=traceback.format_exc())
        raise


def _run() -> None:
    page = fetch_page()
    rows = extract_rows(page)
    plateformes, societes, links = fetch_reference_data(page)
    log.info("Site : %d plateformes, %d sociétés, %d liens.", len(plateformes), len(societes), len(links))

    methodo = None
    try:
        methodo = parse_methodo(page)
        if len(methodo["weights"]) != 2 or not all(c["scale"] for c in methodo["criteria"]):
            raise ValueError("méthode de notation incomplète dans la page")
    except Exception:
        log.exception("Méthode de notation illisible : pondérations de secours utilisées.")
        methodo = None
    weights = methodo["weights"] if methodo else WEIGHTS

    ws = get_worksheet_by_name(SHEET_NAME)
    existing = _call_with_retry(ws.get_all_values)
    platform_names = {norm(p["nom"]) for p in plateformes}
    items = parse_sheet(existing, platform_names)
    header_name = (existing[0][0] if existing and existing[0] else "") or "Nom"
    header = [header_name] + COLUMNS

    # Seuls les bilans des plateformes / sociétés du Sheet sont utiles : on ne récupère que leurs analyses.
    kept_ids: set = set()
    build_grid(header, items, rows, plateformes, societes, links, weights, kept_ids)
    wanted = [r for r in rows if r["id"] in kept_ids]
    log.info("%d bilans retenus sur %d.", len(wanted), len(rows))
    if not fetch_analyses(wanted):
        restore_analyses(wanted, existing)

    renames: list = []
    grid, kinds, issues = build_grid(header, items, rows, plateformes, societes, links, weights, renames=renames)
    for label, old, new in renames:
        log.info("Renommé sur le site : '%s' -> '%s' (libellé conservé : '%s').", old, new, label)
    novelties = site_changes(rows, plateformes, societes, links)
    if methodo:
        novelties += methodo_changes(methodo)
    else:
        issues.append("Méthode de notation illisible sur le site : changements de barème non vérifiés")
    for issue in issues + novelties:
        log.warning(issue)
    if not DRY_RUN:
        if issues:
            send_bilans_sync_issues_email(issues)
        notify_novelties("Bilans", novelties, DRIFT_STATE_FILE)

    counts = {k: kinds.count(k) for k in ("platform", "company", "bilan")}
    log.info("Tableau final : %d lignes (%s).", len(grid), counts)
    if DRY_RUN:
        for row, kind in list(zip(grid, kinds))[:60]:
            log.info("[%s] %s | %s", kind, row[0], row[1:4])
        log.info("DRY_RUN : aucune écriture.")
        return

    width = 1 + len(COLUMNS)
    total_rows = max(len(grid), len(existing))
    padded = [r + [""] * (width - len(r)) for r in grid]
    padded += [[""] * width for _ in range(total_rows - len(grid))]
    if ws.row_count < total_rows or ws.col_count < width:
        _call_with_retry(ws.resize, rows=max(ws.row_count, total_rows), cols=max(ws.col_count, width))

    _call_with_retry(ws.update, values=padded, range_name=f"A1:{rowcol_to_a1(total_rows, width)}", raw=True)
    _call_with_retry(apply_format, ws, kinds, total_rows)
    log.info("Onglet '%s' mis à jour (%s).", SHEET_NAME, datetime.now().strftime("%Y-%m-%d %H:%M"))

    try:
        check_names(ws.spreadsheet, renames)
    except Exception as exc:
        log.exception("Vérification des noms impossible.")
        send_bilans_sync_issues_email([f"Vérification des noms entre onglets impossible : {exc}"])

    # Premier remplissage (aucun bilan existant) : pas d'email, tout serait "nouveau".
    if bilan_entries(existing):
        new_bilans = find_new_bilans(existing, grid, kinds)
        if new_bilans:
            log.info("%d nouveau(x) bilan(s) ajouté(s).", len(new_bilans))
            send_new_bilans_email(new_bilans)


if __name__ == "__main__":
    run()
