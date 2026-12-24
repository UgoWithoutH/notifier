"""Synchronise les fiches des plateformes de liberte-financiere.net (cadre réglementaire,
sièges sociaux, sociétés de prêts, fiscalité, notes...) dans l'onglet Google Sheet
"plateformes".

Sources (pages publiques, aucun login, pas de navigateur ; payload Next.js des pages) :
- /carte-p2p : plateformes (catégorie, pays du siège) et sociétés de prêts (pays du siège,
  groupe, pays d'activité) ;
- /bilans-financiers-p2p : plateformes et sociétés absentes de la carte, société mère,
  commentaires du site ;
- /comparateur-p2p : pour chaque plateforme du comparateur, cadre réglementaire (ECSP,
  MiFID II, ...), adresse du siège, autorité de surveillance, indemnisation, fonds séparés,
  sanctions, nature du contrat, fiscalité (WHT, IFU, 3916...), ticket minimal, AutoInvest,
  Trustpilot, avantages / inconvénients, notes ;
- /reglementation-p2p : pays d'agrément et modèle économique de chaque plateforme, entité qui
  gère le compte (formulaire 3916) et avis de changement d'entité / d'adresse.

L'onglet est entièrement réécrit à chaque lancement : une section par catégorie, une ligne
par plateforme et, dessous, une ligne par société de prêts rattachée. Les plateformes masquées du
comparateur public (`affichage: false`) sont ignorées, avec les sociétés qui ne dépendent que d'elles.
Les commentaires internes du site ne sont pas lus.

Lancement : python -m scripts.sync_plateformes   (DRY_RUN=1 pour ne rien écrire)
"""
import html
import json
import logging
import math
import os
import re
import traceback
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import gspread
import requests
from gspread.utils import rowcol_to_a1

from scripts.site_drift import PREFIX, new_keys, new_values, notify_novelties, split_novelties
from scripts.sync_bilans_financiers import (COUNTRY_NAMES_FR, HEADERS_HTTP, PAGE_URL as BILANS_URL, norm,
                                            fetch_reference_data)
from shared.google_sheet import _call_with_retry, get_worksheet_by_name
from shared.notifier import send_plateformes_changes_email, send_plateformes_sync_issues_email

log = logging.getLogger(__name__)

SHEET_NAME = "plateformes"
COMPARATOR_SHEET_NAME = "comparateur"  # valeurs du comparateur : une ligne par plateforme et par critère
CRITERIA_SHEET_NAME = "comparateur critères"  # barèmes et explications : une ligne par critère
ANCHOR_SHEET_NAME = "notes bilans"  # onglet voisin, sert uniquement à retrouver le classeur si SHEET_NAME est absent
BASE_URL = "https://liberte-financiere.net"
MAP_URL = f"{BASE_URL}/carte-p2p"
COMPARATOR_URL = f"{BASE_URL}/comparateur-p2p"
REGULATION_URL = f"{BASE_URL}/reglementation-p2p"
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
DRIFT_STATE_FILE = Path(__file__).parent / "plateformes_site_drift_state.json"

COUNTRY_NAMES = {**COUNTRY_NAMES_FR, "DK": "Danemark", "NL": "Pays-Bas", "LK": "Sri Lanka",
                 "UA": "Ukraine", "HU": "Hongrie", "DE": "Allemagne", "BE": "Belgique", "VC": "Saint-Vincent"}
THEMES = [("p2p_crowdlending", "Crowdlending"), ("crowdfunding_immobilier", "Crowdfunding immobilier"),
          ("immobilier_fractionne", "Immobilier fractionné"), ("autres", "Autres")]
OTHER_SECTION = "Autres"
ORPHAN_SECTION = "Sociétés de prêts sans plateforme (groupes, holdings)"

# Champs du site connus (lus ou volontairement ignorés). Tout champ absent de ces listes est signalé
# par email : il faut alors l'intégrer, ou l'ajouter ici pour l'ignorer.
KNOWN_MAP_PLATFORM_KEYS = {"id", "logo", "nom", "pays", "proprietaireId", "themes"}
KNOWN_MAP_COMPANY_KEYS = {"id", "mereId", "nom", "pays", "plateformeIds", "siege", "type",
                          "groupeNom", "groupeSiege"}
KNOWN_BROKER_KEYS = {"affichage", "bitlyLienId", "bonusText", "comparatifTypes", "id", "logoUrl", "name",
                     "plateformeId"}
KNOWN_TAB_KEYS = {"actif", "description", "descriptionExterne", "descriptionInterne", "id", "label",
                  "libellePublic", "notation", "poids", "synthese", "systeme"}
KNOWN_CRITERION_KEYS = {"affichage", "descriptionExterne", "descriptionInterne", "detailNote", "id", "label",
                        "libelleNote", "lienNote", "line", "notation", "pointsMax", "tabId", "values"}
KNOWN_CELL_KEYS = {"text", "note", "commentaireInterne", "commentaireExterne", "horsNote", "lignesDetail"}
KNOWN_CRITERION_ID_PREFIXES = {"rollup", "rollup-note", "notation"}
# Critères calculés par le site (ids non numériques), lus uniquement via leurs points.
KNOWN_CRITERION_ID_STARTS = ("p2p-local-", "solidite-p2p-")
# Critères du comparateur volontairement non repris en colonne : ils n'apparaissent que dans le détail des points.
IGNORED_CRITERIA = {"Note de départ", "Note de la plateforme", "Note des prêteurs"}
# En-têtes des tableaux de la page réglementation qui ne sont volontairement pas repris.
IGNORED_REGULATION_TABLES = {("Cadre", "Exemples de plateformes"), ("Plateforme", "Pays"),
                             ("Plateforme", "Siège")}

FEE_LABELS = ["Frais dépôt IBAN", "Frais dépôt CB", "Frais de retrait", "Frais du robot", "Frais de revente",
              "Frais sortie anticipée", "Frais d'inactivité"]
# Libellé du critère du comparateur -> colonne. Les trois premiers sont indispensables : s'ils
# disparaissent du site, l'écriture est annulée plutôt que de vider ces colonnes.
REQUIRED_CRITERIA = {"Cadre réglementaire": "Cadre réglementaire", "Pays Siège Social": "Pays du siège",
                     "Adresses Plateformes": "Adresse Cerfa 3916"}
COMPARATOR_CRITERIA = {
    **REQUIRED_CRITERIA,
    "Autorité de surveillance": "Autorité de surveillance",
    "Indemnisation plafond": "Indemnisation plafond",
    "Fonds séparés": "Fonds séparés",
    "Sanctions du régulateur": "Sanctions du régulateur",
    "Nature du contrat": "Nature du contrat",
    "WHT Tax": "WHT",
    "Document fiscal": "Document fiscal",
    "Compte étranger 3916": "Compte étranger 3916",
    "Impôts": "Impôts",
    "Ticket minimal": "Ticket minimal",
    "AutoInvest": "AutoInvest",
    "Invest. manuel": "Invest. manuel",
    "Cash drag": "Cash drag",
    "Rendement actuel": "Rendement actuel",
    "Rendement historique": "Rendement historique",
    **{label: label for label in FEE_LABELS},
    "Durée dépôt et retrait": "Durée dépôt et retrait",
    "Prêts courts": "Prêts courts",
    "Sortie rapide": "Sortie rapide",
    "Décote ou surcote": "Décote ou surcote",
    "Année lancement": "Année lancement",
    "Défauts % investisseurs": "Défauts % investisseurs",
    "Défauts € investisseurs": "Défauts € investisseurs",
    "Points de vigilance": "Points de vigilance",
    "Dernier bilan": "Dernier bilan",
    "Garantie de groupe": "Garantie de groupe",
    "Rachat / garantie réelle": "Rachat / garantie réelle",
    "Principaux prêteurs": "Principaux prêteurs",
    "Diversif. géographique": "Diversif. géographique",
    "TrustPilot Note": "Trustpilot note",
    "TrustPilot Nb Avis": "Trustpilot nb avis",
    "Bonus": "Bonus",
}
# Critères dont les valeurs sont regroupées dans une seule colonne.
PROS_LABELS = [f"Avantage {i}" for i in range(1, 5)]
CONS_LABELS = [f"Inconvénient {i}" for i in range(1, 5)]
# Notes /5 du comparateur (critères "notation:*"), une colonne par libellé.
NOTE_LABELS = ["Note globale", "Solidité prêteurs", "Solidité plateforme", "Historique et performance",
               "Réglementation", "Frais", "Usage et rendement", "Liquidité", "Fiscalité"]
NOTE_COLUMNS = {label: label if label == "Note globale" else f"Note {label}" for label in NOTE_LABELS}
# Pour les colonnes "commentaire" dédiées, les autres critères alimentent "Autres commentaires".
OWN_COMMENT_COLUMNS = {"Cadre réglementaire": "Commentaire cadre", "Sanctions du régulateur": "Commentaire sanctions"}

COLUMNS = [
    "Catégorie", "Cadre réglementaire", "Pays du siège",
    "Pays d'agrément", "Adresse Cerfa 3916", "Entité gestionnaire 3916", "Avis de changement 3916",
    "Autorité de surveillance", "Indemnisation plafond",
    "Fonds séparés", "Sanctions du régulateur", "Nature du contrat", "Modèle économique",
    *NOTE_COLUMNS.values(), "Base de la note globale", "Détail des points",
    "WHT", "Document fiscal", "Compte étranger 3916", "Impôts", "Ticket minimal", "AutoInvest",
    "Invest. manuel", "Cash drag", "Rendement actuel", "Rendement historique", *FEE_LABELS,
    "Durée dépôt et retrait", "Prêts courts", "Sortie rapide", "Décote ou surcote",
    "Année lancement", "Défauts % investisseurs", "Défauts € investisseurs", "Points de vigilance",
    "Dernier bilan", "Garantie de groupe", "Rachat / garantie réelle", "Principaux prêteurs",
    "Diversif. géographique", "Trustpilot note", "Trustpilot nb avis", "Bonus", "Avantages", "Inconvénients",
    "Groupe", "Pays du siège du groupe", "Pays d'activité",
    "Commentaire cadre", "Commentaire sanctions", "Autres commentaires comparateur", "Commentaire du site",
]
WIDTH = 1 + len(COLUMNS)
# Noms (normalisés) de la page réglementation différents de ceux de la carte.
REGULATION_ALIASES = {"bondora": "goandgrow", "gogrow": "goandgrow", "monefitsmartsaver": "monefit"}


def fetch_page(url: str) -> str:
    r = requests.get(url, headers=HEADERS_HTTP, timeout=30)
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text


def rsc_payload(page: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page, flags=re.S)
    return "".join(json.loads('"' + c + '"') for c in chunks)


RSC_MARKERS = {"$undefined": None, "$-0": 0, "$NaN": None}


def _clean_rsc(value):
    """Remplace les marqueurs de sérialisation Next.js ("$undefined", "$-0"...) par leur valeur."""
    if isinstance(value, str):
        return RSC_MARKERS.get(value, value)
    if isinstance(value, list):
        return [_clean_rsc(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean_rsc(v) for k, v in value.items()}
    return value


def extract_list(payload: str, key: str) -> list[dict]:
    idx = payload.find(f'"{key}":[')
    if idx < 0:
        raise RuntimeError(f"Clé '{key}' introuvable dans la page.")
    value, _ = json.JSONDecoder().raw_decode(payload[idx + len(key) + 3:])
    return _clean_rsc(value)


def country_name(code: str | None) -> str:
    code = (code or "").strip().upper()
    return COUNTRY_NAMES.get(code, code)


def strip_decorations(text: str | None) -> str:
    """Retire drapeaux et pictogrammes d'alerte ("🇧🇬 Bulgarie" -> "Bulgarie", "ECSP ⚠️" -> "ECSP")."""
    text = re.sub("[\U0001F1E6-\U0001F1FF\u26A0\uFE0F]", "", text or "")
    return re.sub(r"\s+", " ", text).strip()


def fr_number(value) -> str:
    if not isinstance(value, (int, float)):
        return str(value)
    return f"{round(value, 2):g}".replace(".", ",")


def site_note(cell: dict) -> str:
    """Note /5 telle que l'affiche le comparateur P2P du site : arrondie à 0,05, deux décimales
    (le texte de la cellule, lui, n'a qu'une décimale)."""
    text = (cell.get("text") or "").strip()
    if text == "—":
        return ""
    note = cell.get("note")
    if not text or not isinstance(note, (int, float)):
        return text
    # Arrondi comme le Math.round du site (la demie vers le haut)
    return f"{math.floor(note / 0.05 + 0.5) * 0.05:.2f}".replace(".", ",")


def lines_detail(cell: dict) -> list[str]:
    """Sous-lignes de calcul d'une note ("Stikcredit 38,9 % 3,95 / 5"), indentées sous leur critère."""
    out = []
    for line in cell.get("lignesDetail") or []:
        if not isinstance(line, dict) or line.get("points") is None:
            continue
        label = " ".join(str(x) for x in (line.get("libelle"), line.get("valeur")) if x)
        points = f"{label} {fr_number(line['points'])}"
        out.append("↳ " + points + (f" / {fr_number(line['max'])}" if line.get("max") else ""))
    return out


def score_breakdown(tabs: list[dict], criteria: list[dict], broker_id: str) -> tuple[str, str]:
    """(base de la note globale, détail des points) d'une plateforme.

    Le site calcule la note globale comme la moyenne, pondérée par le poids de chaque onglet,
    des seules notes renseignées. Chaque note d'onglet est elle-même la somme des points de ses
    critères notés rapportée à leur maximum ("rollup:<onglet>")."""
    def cell(criterion: dict) -> dict:
        return criterion["values"].get(broker_id) or {}

    rated = [t for t in tabs if t.get("notation")
             and any(c["id"] == f"notation:{t['id']}" and cell(c).get("note") is not None for c in criteria)]
    weighted = [t for t in tabs if t.get("notation") and t.get("poids") is not None]
    filled = [t for t in rated if t.get("poids") is not None]
    base = ""
    if filled:
        base = (f"{len(filled)}/{len(weighted)} notes renseignées · poids "
                f"{fr_number(sum(t['poids'] for t in filled))}/{fr_number(sum(t['poids'] for t in weighted))}")

    lines = []
    for tab in rated:
        parts = []
        for c in criteria:
            if c["tabId"] != tab["id"] or not c.get("notation"):
                continue
            points = cell(c).get("note")
            if points is None or cell(c).get("horsNote"):
                continue
            maximum = c.get("pointsMax")
            label = c.get("libelleNote") or c["label"]
            parts.append(f"{label} {fr_number(points)}" + (f" / {fr_number(maximum)}" if maximum else ""))
            parts += lines_detail(cell(c))
        if not parts:
            continue
        total = next((cell(c).get("text") for c in criteria if c["id"] == f"rollup:{tab['id']}"), "") or ""
        lines.append(f"{tab['label']} | {total} | {' ; '.join(parts)}")
    return base, "\n".join(lines)


def parse_comparator(page: str) -> tuple[dict[int, dict[str, str]], list[str]]:
    """plateformeId -> valeurs par colonne (vide si le critère n'est pas renseigné), et la
    liste des critères attendus qui ont disparu du comparateur (colonnes alors vides)."""
    payload = rsc_payload(page)
    brokers = extract_list(payload, "brokers")
    criteria = extract_list(payload, "criteria")
    tabs = extract_list(payload, "tabs")
    by_label = {c["label"]: c for c in criteria if not c["id"].startswith(("rollup", "notation"))}
    notes = {c["label"]: c for c in criteria if c["id"].startswith("notation:")}
    missing = set(REQUIRED_CRITERIA) - set(by_label)
    if missing:
        raise RuntimeError(f"Critères introuvables dans le comparateur : {sorted(missing)}")
    absent = (set(COMPARATOR_CRITERIA) | set(PROS_LABELS) | set(CONS_LABELS)) - set(by_label)
    absent |= set(NOTE_LABELS) - set(notes)
    problems = []
    if absent:
        log.warning("Critères du comparateur absents (colonnes vides) : %s", sorted(absent))
        problems.append(f"Comparateur : critères introuvables sur le site (colonnes vides) : {sorted(absent)}")

    used_labels = set(COMPARATOR_CRITERIA) | set(PROS_LABELS) | set(CONS_LABELS) | IGNORED_CRITERIA
    for label in sorted(set(by_label) - used_labels):
        problems.append(f"{PREFIX} : critère « {label} » du comparateur (onglet "
                        f"« {next((t['label'] for t in tabs if t['id'] == by_label[label]['tabId']), '?')} »)")
    for label in sorted(set(notes) - set(NOTE_LABELS)):
        problems.append(f"{PREFIX} : note « {label} » du comparateur")
    for c in criteria:
        prefix = c["id"].split(":")[0]
        if (not prefix.isdigit() and prefix not in KNOWN_CRITERION_ID_PREFIXES
                and not c["id"].startswith(KNOWN_CRITERION_ID_STARTS)):
            problems.append(f"{PREFIX} : type de critère « {c['id']} » ({c['label']}) du comparateur")
    problems += new_keys("comparateur, plateforme", brokers, KNOWN_BROKER_KEYS)
    problems += new_keys("comparateur, onglet", tabs, KNOWN_TAB_KEYS)
    problems += new_keys("comparateur, critère", criteria, KNOWN_CRITERION_KEYS)
    problems += new_keys("comparateur, valeur d'un critère",
                         [v for c in criteria for v in c["values"].values()], KNOWN_CELL_KEYS)

    def value(label: str, broker_id: str, source=by_label) -> dict:
        return (source.get(label, {}).get("values", {}).get(broker_id)) or {}

    out = {}
    for broker in brokers:
        if broker.get("affichage") is False:  # masquée du comparateur public : on ne reprend pas ses données
            continue
        bid = broker["id"]
        fields = {}
        for label, column in COMPARATOR_CRITERIA.items():
            fields[column] = (value(label, bid).get("text") or "").strip()
        for label, column in NOTE_COLUMNS.items():
            fields[column] = site_note(value(label, bid, notes))
        fields["Base de la note globale"], fields["Détail des points"] = score_breakdown(tabs, criteria, bid)
        fields["Avantages"] = " ; ".join(t for t in ((value(l, bid).get("text") or "").strip()
                                                     for l in PROS_LABELS) if t)
        fields["Inconvénients"] = " ; ".join(t for t in ((value(l, bid).get("text") or "").strip()
                                                          for l in CONS_LABELS) if t)
        others = []
        for label, c in by_label.items():
            comment = (c["values"].get(bid) or {}).get("commentaireExterne", "").strip()
            if not comment:
                continue
            if label in OWN_COMMENT_COLUMNS:
                fields[OWN_COMMENT_COLUMNS[label]] = comment
            else:
                others.append(f"{label} : {comment}")
        fields["Autres commentaires comparateur"] = "\n".join(others)
        out[broker["plateformeId"]] = fields
    return out, problems


COMPARATOR_HEADER = ["Plateforme", "Rubrique", "Critère", "Texte", "Points", "Max", "Commentaire", "Détail"]
CRITERIA_HEADER = ["Rubrique", "Groupe", "Poids", "Critère", "Libellé du calcul", "Points max", "Noté", "Barème",
                   "Explication"]
# Note Sécurité (rubriques 1 à 4, 65 % de la note globale) et note Usage (5 à 8, 35 %) du comparateur.
RUBRIC_GROUPS = {"Historique et performance": "Sécurité", "Réglementation": "Sécurité",
                 "Solidité plateforme": "Sécurité", "Solidité prêteurs": "Sécurité",
                 "Usage et rendement": "Usage", "Liquidité": "Usage", "Frais": "Usage", "Fiscalité": "Usage"}


def comparator_tables(page: str, names: dict[int, str]) -> tuple[list[list[str]], list[list[str]], list[str]]:
    """Reproduit le comparateur du site : (valeurs, critères, anomalies).

    Valeurs : une ligne par plateforme, rubrique et critère (texte affiché, points, maximum,
    commentaire public, détail du calcul) ; une ligne de rubrique (critère vide) porte la note /5 et
    le total de points. Critères : barème et explication de chaque critère, poids de chaque rubrique."""
    payload = rsc_payload(page)
    brokers = extract_list(payload, "brokers")
    criteria = extract_list(payload, "criteria")
    tabs = [t for t in extract_list(payload, "tabs") if t.get("actif", True) and not t.get("systeme")]
    problems = [f"{PREFIX} : rubrique « {t['label']} » du comparateur (groupe Sécurité / Usage inconnu)"
                for t in tabs if t.get("notation") and t["label"] not in RUBRIC_GROUPS]

    def cell(criterion: dict, broker_id: str) -> dict:
        return criterion["values"].get(broker_id) or {}

    def special(tab_id: str, prefix: str) -> dict | None:
        return next((c for c in criteria if c["id"] == f"{prefix}:{tab_id}"), None)

    by_tab = {t["id"]: sorted((c for c in criteria if c["tabId"] == t["id"]
                               and not c["id"].startswith(("rollup", "notation"))),
                              key=lambda c: c.get("line") or 0) for t in tabs}

    criteria_rows = [CRITERIA_HEADER]
    for t in tabs:
        group = RUBRIC_GROUPS.get(t["label"], "Synthèse" if t.get("synthese") else "")
        criteria_rows.append([t["label"], group, "" if t.get("poids") is None else fr_number(t["poids"]), "", "", "",
                              "", "", t.get("descriptionExterne") or ""])
        for c in by_tab[t["id"]]:
            criteria_rows.append([t["label"], group, "", c["label"], c.get("libelleNote") or "",
                                  "" if c.get("pointsMax") is None else fr_number(c["pointsMax"]),
                                  "Oui" if c.get("notation") else "Non", c.get("descriptionExterne") or "",
                                  c.get("detailNote") or ""])

    rows = [COMPARATOR_HEADER]
    for broker in brokers:
        name = names.get(broker["plateformeId"])
        if not name:
            continue
        bid = broker["id"]
        for t in tabs:
            note = special(t["id"], "notation")
            rollup = special(t["id"], "rollup")
            note_cell = cell(note, bid) if note else {}
            note_text = site_note(note_cell)
            section = []
            for c in by_tab[t["id"]]:
                v = cell(c, bid)
                text = (v.get("text") or "").strip()
                points = v.get("note")
                comment = (v.get("commentaireExterne") or "").strip()
                detail = "\n".join(" | ".join(str(line.get(k, "")) for k in ("libelle", "valeur", "points", "max", "niveau"))
                                   for line in (v.get("lignesDetail") or []) if isinstance(line, dict))
                if not (text or points is not None or comment or detail):
                    continue
                section.append([name, t["label"], c["label"], text, "" if points is None else fr_number(points),
                                "" if c.get("pointsMax") is None else fr_number(c["pointsMax"]), comment, detail])
            if not note_text and not section:
                continue
            if t.get("notation"):
                # Colonne « Points » de la ligne de rubrique : note exacte, pour les notes Sécurité et Usage
                exact = note_cell.get("note")
                rows.append([name, t["label"], "", note_text,
                             f"{exact:.4f}".replace(".", ",") if note_text and isinstance(exact, (int, float)) else "",
                             "", "", (cell(rollup, bid).get("text") or "").strip() if rollup else ""])
            rows += section
    return rows, criteria_rows, problems


def hidden_platform_ids(page: str) -> set[int]:
    """Plateformes masquées du comparateur public (`affichage: false`)."""
    brokers = extract_list(rsc_payload(page), "brokers")
    return {b["plateformeId"] for b in brokers if b.get("affichage") is False}


def drop_hidden(plateformes: list[dict], societes: list[dict], hidden: set[int]) -> tuple[list[dict], list[dict]]:
    """Retire les plateformes masquées et les sociétés de prêts qui n'étaient rattachées qu'à elles
    (les sociétés sans aucune plateforme restent, elles ne dépendent pas du comparateur)."""
    kept_societes = []
    for s in societes:
        if s["plateformeIds"] and s["plateformeIds"] <= hidden:
            continue
        kept_societes.append({**s, "plateformeIds": s["plateformeIds"] - hidden})
    return [p for p in plateformes if p["id"] not in hidden], kept_societes


def regulation_key(name: str) -> str:
    key = norm(name.replace("*", ""))
    return REGULATION_ALIASES.get(key, key)


REGULATION_TABLES = {
    "agrement": ("« Plateforme / Pays d'agrément »", "Pays d'agrément"),
    "modele": ("« Plateforme / Pays / Modèle »", "Modèle économique"),
}
# Colonnes alimentées par la page réglementation : table -> colonne. Les deux dernières viennent de la
# liste des adresses du formulaire 3916 (`platforms3916`), pas d'un tableau HTML.
REGULATION_COLUMNS = {**{key: column for key, (_, column) in REGULATION_TABLES.items()},
                      "entite3916": "Entité gestionnaire 3916", "avis3916": "Avis de changement 3916"}
KNOWN_3916_KEYS = {"name", "accountManagerDesignation", "country", "street", "postalLine", "addressNotice"}
KNOWN_3916_NOTICE_KEYS = {"message", "accountManagerDesignation", "country", "street", "postalLine"}


def parse_3916(payload: str) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Liste des adresses du formulaire 3916 : entité qui gère le compte et avis de changement
    (nouvelle entité / adresse), par nom de plateforme normalisé. Contient aussi des courtiers et
    des plateformes crypto absents du Sheet : ils sont simplement sans correspondance."""
    try:
        entries = extract_list(payload, "platforms3916")
    except RuntimeError:
        return {"entite3916": {}, "avis3916": {}}, [
            "Page réglementation : liste des adresses 3916 introuvable (la structure de la page a changé) ; "
            "les colonnes « Entité gestionnaire 3916 » et « Avis de changement 3916 » sont vides."]
    problems = new_keys("réglementation, adresse 3916", entries, KNOWN_3916_KEYS)
    problems += new_keys("réglementation, avis de changement 3916",
                         [e["addressNotice"] for e in entries if isinstance(e.get("addressNotice"), dict)],
                         KNOWN_3916_NOTICE_KEYS)
    entities, notices = {}, {}
    for entry in entries:
        key = regulation_key(entry.get("name") or "")
        entities[key] = (entry.get("accountManagerDesignation") or "").strip()
        notice = entry.get("addressNotice")
        if isinstance(notice, dict):
            address = ", ".join(str(notice[k]).strip() for k in
                                ("accountManagerDesignation", "street", "postalLine", "country") if notice.get(k))
            message = (notice.get("message") or "").strip()
            notices[key] = f"{message} Nouvelle entité : {address}." if address else message
    return {"entite3916": entities, "avis3916": notices}, problems


def parse_regulation(page: str) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Données de la page réglementation, indexées par nom de plateforme normalisé :
    {"agrement": {plateforme: pays}, "modele": {plateforme: modèle},
    "entite3916": {plateforme: entité}, "avis3916": {plateforme: avis}},
    et la liste des tableaux attendus qui n'ont pas été trouvés (colonnes alors vides)."""
    payload = rsc_payload(page)
    out = {"agrement": {}, "modele": {}}
    unknown_tables = []
    for table in re.findall(r"<table>.*?</table>", payload, flags=re.S):
        rows = [[html.unescape(re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip()
                 for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, flags=re.S)]
                for row in re.findall(r"<tr>(.*?)</tr>", table, flags=re.S)]
        if not rows:
            continue
        header = rows[0]
        if len(header) == 2 and "agrément" in header[1].casefold():
            for name, country in (r for r in rows[1:] if len(r) == 2):
                out["agrement"][regulation_key(name)] = country
        elif header[:1] == ["Plateforme"] and "Modèle" in header:
            idx = header.index("Modèle")
            for row in (r for r in rows[1:] if len(r) > idx):
                out["modele"][regulation_key(row[0])] = row[idx]
        elif tuple(header) not in IGNORED_REGULATION_TABLES:
            unknown_tables.append(" / ".join(header))
    problems = [f"Page réglementation : tableau {label} introuvable (la structure de la page a changé) ; "
                f"la colonne « {column} » est vide pour toutes les plateformes."
                for key, (label, column) in REGULATION_TABLES.items() if not out[key]]
    problems += [f"{PREFIX} : tableau « {name} » de la page réglementation" for name in unknown_tables]
    out_3916, problems_3916 = parse_3916(payload)
    return {**out, **out_3916}, problems + problems_3916


def merge_sources(map_plateformes: list[dict], map_societes: list[dict], bilans_plateformes: list[dict],
                  bilans_societes: list[dict], bilans_links: list[dict]) -> tuple[list[dict], list[dict]]:
    """Fusionne la carte et la page des bilans (par id) en plateformes / sociétés homogènes."""
    platforms: dict[int, dict] = {}
    for p in bilans_plateformes:
        themes = [t for t in (p.get("plateforme_themes") or "").split(",") if t]
        platforms[p["id"]] = {
            "id": p["id"], "nom": p["nom"], "pays": p.get("pays_siege"), "themes": themes,
            "commentaire": p.get("note_externe") or ""}
    for p in map_plateformes:
        merged = platforms.setdefault(p["id"], {"id": p["id"], "commentaire": ""})
        merged.update(nom=p["nom"], pays=p.get("pays") or merged.get("pays"),
                      themes=p.get("themes") or merged.get("themes") or [])

    societes: dict[int, dict] = {}
    for s in bilans_societes:
        societes[s["id"]] = {"id": s["id"], "nom": s["nom"], "siege": s.get("pays_siege"), "mere_id": s.get("societe_mere_id"),
                             "groupe": "", "siege_groupe": "", "pays": [], "plateformeIds": set(),
                             "commentaire": s.get("note_externe") or ""}
    for s in map_societes:
        merged = societes.setdefault(s["id"], {"id": s["id"], "nom": s["nom"], "mere_id": None, "commentaire": "",
                                               "plateformeIds": set()})
        merged.update(siege=s.get("siege") or merged.get("siege"), pays=s.get("pays") or [],
                      groupe=s.get("groupeNom") or "", siege_groupe=s.get("groupeSiege") or "")
        merged["plateformeIds"].update(s.get("plateformeIds") or [])
    for link in bilans_links:
        if link["societe_pret_id"] in societes:
            societes[link["societe_pret_id"]]["plateformeIds"].add(link["plateforme_id"])
    for s in societes.values():
        parent = societes.get(s.get("mere_id"))
        if parent:
            s["groupe"], s["siege_groupe"] = parent["nom"], parent.get("siege") or ""
        if norm(s["groupe"]) == norm(s["nom"]):
            s["groupe"] = s["siege_groupe"] = ""
    return list(platforms.values()), list(societes.values())


def platform_section(platform: dict) -> str:
    themes = platform.get("themes") or []
    return next((label for code, label in THEMES if code in themes), OTHER_SECTION)


def build_grid(plateformes: list[dict], societes: list[dict], comparator: dict[int, dict],
               regulation: dict[str, dict[str, str]]) -> tuple[list[list[str]], list[str], list[str]]:
    """Tableau complet (en-tête inclus), type de chaque ligne et anomalies relevées."""
    issues: list[str] = []
    companies_by_platform = defaultdict(list)
    linked = set()
    for s in societes:
        for pid in s["plateformeIds"]:
            companies_by_platform[pid].append(s)
            linked.add(s["id"])

    def line(name="", **values) -> list[str]:
        return [name] + [values.get(c, "") for c in COLUMNS]

    def company_line(s: dict) -> list[str]:
        return line(s["nom"], **{
            "Pays du siège": country_name(s.get("siege")), "Groupe": s["groupe"],
            "Pays du siège du groupe": country_name(s["siege_groupe"]),
            "Pays d'activité": ", ".join(sorted(country_name(c) for c in s["pays"])),
            "Commentaire du site": s["commentaire"]})

    grid, kinds = [line("Nom", **{c: c for c in COLUMNS})], ["header"]
    by_section = defaultdict(list)
    for p in plateformes:
        by_section[platform_section(p)].append(p)

    used_regulation = set()
    for section in [label for _, label in THEMES]:
        platforms = sorted(by_section.get(section, []), key=lambda p: p["nom"].casefold())
        if not platforms:
            continue
        grid.append(line(section))
        kinds.append("section")
        for p in platforms:
            key = regulation_key(p["nom"])
            site_country = country_name(p.get("pays"))
            labels = [label for code, label in THEMES if code in (p.get("themes") or [])]
            values = {"Catégorie": " / ".join(labels), "Pays du siège": site_country,
                      "Commentaire du site": p["commentaire"]}
            info = comparator.get(p["id"])
            if info:
                cadre = strip_decorations(info["Cadre réglementaire"])
                comparator_country = strip_decorations(info["Pays du siège"])
                if comparator_country and site_country and norm(comparator_country) != norm(site_country):
                    issues.append(f"{p['nom']} : pays du siège différent (carte : {site_country}, "
                                  f"comparateur : {comparator_country})")
                info = {**info, "Cadre réglementaire": cadre, "Pays du siège": comparator_country or site_country,
                        "Fonds séparés": strip_decorations(info["Fonds séparés"]),
                        "Adresse Cerfa 3916": ", ".join(part.strip() for part in
                                                        info["Adresse Cerfa 3916"].splitlines() if part.strip())}
                values.update(info)
            for table, column in REGULATION_COLUMNS.items():
                if key in regulation.get(table, {}):
                    values[column] = strip_decorations(regulation[table][key])
                    used_regulation.add((table, key))
            grid.append(line(p["nom"], **values))
            kinds.append("platform")
            for s in sorted(companies_by_platform.get(p["id"], []), key=lambda s: s["nom"].casefold()):
                grid.append(company_line(s))
                kinds.append("company")

    orphans = sorted((s for s in societes if s["id"] not in linked), key=lambda s: s["nom"].casefold())
    if orphans:
        grid.append(line(ORPHAN_SECTION))
        kinds.append("section")
        for s in orphans:
            grid.append(company_line(s))
            kinds.append("company")

    for table in ("agrement", "modele"):
        for key in regulation[table]:
            if (table, key) not in used_regulation:
                issues.append(f"Page réglementation ({table}) : '{key}' ne correspond à aucune plateforme")
    unknown = sorted(set(comparator) - {p["id"] for p in plateformes})
    if unknown:
        issues.append(f"Plateformes du comparateur absentes de la carte (ids) : {unknown}")
    return grid, kinds, issues


def apply_format(ws, kinds: list[str], total_rows: int) -> None:
    last_col = rowcol_to_a1(1, WIDTH)[:-1]
    formats = [
        {"range": f"A2:{last_col}{total_rows}", "format": {
            "textFormat": {"bold": False, "italic": False, "fontSize": 10},
            "backgroundColor": {"red": 1, "green": 1, "blue": 1},
            "horizontalAlignment": "LEFT", "wrapStrategy": "CLIP", "numberFormat": {"type": "TEXT"}}},
        {"range": f"A1:{last_col}1", "format": {
            "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
            "backgroundColor": {"red": 0.07, "green": 0.23, "blue": 0.26}, "wrapStrategy": "WRAP"}},
    ]
    for idx, kind in enumerate(kinds, start=1):
        style = {
            "section": {"textFormat": {"bold": True},
                        "backgroundColor": {"red": 0.85, "green": 0.9, "blue": 0.92}},
            "platform": {"textFormat": {"bold": True}},
            "company": {"textFormat": {"italic": True}, "horizontalAlignment": "RIGHT"},
        }.get(kind)
        if style:
            formats.append({"range": f"A{idx}:{last_col}{idx}", "format": style})
    ws.batch_format(formats)
    ws.freeze(rows=1, cols=1)


def get_or_create_worksheet():
    try:
        return get_worksheet_by_name(SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        log.info("Onglet '%s' absent : création.", SHEET_NAME)
        spreadsheet = get_worksheet_by_name(ANCHOR_SHEET_NAME).spreadsheet
        return _call_with_retry(spreadsheet.add_worksheet, title=SHEET_NAME, rows=500, cols=WIDTH)


def _clean(value) -> str:
    return " ".join(str(value).split())


def _short(value: str, limit: int = 160) -> str:
    return value if len(value) <= limit else value[:limit - 1] + "…"


def emptied_columns(existing: list[list[str]], grid: list[list[str]]) -> list[str]:
    """Colonnes renseignées dans l'onglet actuel mais entièrement vides dans le nouveau tableau :
    signe qu'une donnée du site n'est plus lue (changement de structure) et que l'écriture va l'effacer."""
    if len(existing) < 2:
        return []
    old_header = [_clean(c) for c in existing[0]]
    issues = []
    for i, column in enumerate(COLUMNS, start=1):
        if column not in old_header:
            continue
        old_idx = old_header.index(column)
        was_filled = any(old_idx < len(r) and _clean(r[old_idx]) for r in existing[1:])
        is_filled = any(_clean(r[i]) for r in grid[1:])
        if was_filled and not is_filled:
            issues.append(f"Colonne « {column} » : renseignée dans l'onglet mais plus aucune valeur n'est "
                          "lue sur le site ; elle vient d'être vidée.")
    return issues


def dropped_columns(existing: list[list[str]]) -> list[str]:
    """Colonnes de l'onglet actuel qui ne figurent plus dans COLUMNS (supprimées par cette écriture)."""
    if not existing:
        return []
    dropped = [c for c in (_clean(h) for h in existing[0][1:]) if c and c not in COLUMNS]
    return [f"Colonne(s) supprimée(s) de l'onglet car absente(s) du site : {', '.join(dropped)}."] if dropped else []


def find_changes(existing: list[list[str]], grid: list[list[str]]) -> tuple[list[str], list[str], list[dict]]:
    """(ajouts, suppressions, modifications) entre l'onglet actuel et le nouveau tableau.

    Les lignes sont appariées par nom et rang d'apparition (une société peut figurer sous
    plusieurs plateformes). Seules les colonnes présentes dans l'ancien en-tête sont comparées.
    """
    def index(rows):
        seen, result = defaultdict(int), {}
        for row in rows[1:]:
            name = _clean(row[0]) if row else ""
            if name:
                seen[name] += 1
                result[(name, seen[name])] = row
        return result

    old_header = [_clean(c) for c in existing[0]]
    columns = [(c, old_header.index(c), 1 + i) for i, c in enumerate(COLUMNS) if c in old_header]
    old_rows, new_rows = index(existing), index(grid)
    added = [name for name, n in new_rows if (name, n) not in old_rows]
    removed = [name for name, n in old_rows if (name, n) not in new_rows]
    modified = []
    for key, new_row in new_rows.items():
        old_row = old_rows.get(key)
        if old_row is None:
            continue
        changes = []
        for column, old_idx, new_idx in columns:
            old = _clean(old_row[old_idx]) if old_idx < len(old_row) else ""
            new = _clean(new_row[new_idx]) if new_idx < len(new_row) else ""
            if old != new:
                changes.append((column, _short(old), _short(new)))
        if changes:
            modified.append({"name": key[0], "changes": changes})
    return added, removed, modified


def write_table(title: str, rows: list[list[str]]) -> None:
    """Réécrit entièrement l'onglet `title` (créé si absent) avec `rows` (en-tête compris)."""
    try:
        ws = get_worksheet_by_name(title)
    except gspread.exceptions.WorksheetNotFound:
        log.info("Onglet '%s' absent : création.", title)
        spreadsheet = get_worksheet_by_name(ANCHOR_SHEET_NAME).spreadsheet
        ws = _call_with_retry(spreadsheet.add_worksheet, title=title, rows=max(len(rows), 100), cols=len(rows[0]))
    width = len(rows[0])
    if ws.row_count < len(rows) or ws.col_count < width:
        _call_with_retry(ws.resize, rows=max(ws.row_count, len(rows)), cols=max(ws.col_count, width))
    _call_with_retry(ws.clear)
    _call_with_retry(ws.update, values=rows, range_name=f"A1:{rowcol_to_a1(len(rows), width)}", raw=True)
    _call_with_retry(ws.batch_format, [
        {"range": f"A1:{rowcol_to_a1(1, width)}", "format": {
            "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
            "backgroundColor": {"red": 0.07, "green": 0.23, "blue": 0.26}, "wrapStrategy": "WRAP"}}])
    _call_with_retry(ws.freeze, rows=1)
    log.info("Onglet '%s' mis à jour (%d lignes).", title, len(rows) - 1)


def run() -> None:
    try:
        sync()
    except Exception:
        log.exception("Échec de la synchronisation des plateformes.")
        if not DRY_RUN:
            send_plateformes_sync_issues_email([], error=traceback.format_exc())
        raise


def sync() -> None:
    map_payload = rsc_payload(fetch_page(MAP_URL))
    map_plateformes, map_societes = extract_list(map_payload, "plateformes"), extract_list(map_payload, "societes")
    bilans_plateformes, bilans_societes, bilans_links = fetch_reference_data(fetch_page(BILANS_URL))
    comparator_page = fetch_page(COMPARATOR_URL)
    comparator, problems = parse_comparator(comparator_page)
    hidden = hidden_platform_ids(comparator_page)
    try:
        regulation, regulation_problems = parse_regulation(fetch_page(REGULATION_URL))
    except Exception as exc:
        log.exception("Page réglementation illisible : colonnes correspondantes laissées vides.")
        regulation = {"agrement": {}, "modele": {}}
        regulation_problems = [f"Page réglementation illisible ({type(exc).__name__} : {exc}) ; les colonnes "
                               "« Pays d'agrément » et « Modèle économique » sont vides pour toutes les plateformes."]
    problems += regulation_problems
    plateformes, societes = merge_sources(map_plateformes, map_societes, bilans_plateformes,
                                          bilans_societes, bilans_links)
    problems += new_keys("carte, plateforme", map_plateformes, KNOWN_MAP_PLATFORM_KEYS)
    problems += new_keys("carte, société de prêts", map_societes, KNOWN_MAP_COMPANY_KEYS)
    problems += new_values("thème de plateforme", (t for p in plateformes for t in p.get("themes") or []),
                           [code for code, _ in THEMES])
    codes = [c for p in plateformes for c in [p.get("pays")]]
    codes += [c for s in societes for c in [s.get("siege"), s.get("siege_groupe"), *(s.get("pays") or [])]]
    problems += new_values("code pays (affiché tel quel dans le sheet)",
                           (c.strip().upper() for c in codes if c and c.strip()), COUNTRY_NAMES)
    hidden_keys = {regulation_key(p["nom"]) for p in plateformes if p["id"] in hidden}
    plateformes, societes = drop_hidden(plateformes, societes, hidden)
    regulation = {table: {k: v for k, v in rows.items() if k not in hidden_keys}
                  for table, rows in regulation.items()}
    log.info("Site : %d plateformes (%d masquées du comparateur, ignorées), %d sociétés, "
             "%d plateformes au comparateur, %d agréments.",
             len(plateformes), len(hidden), len(societes), len(comparator), len(regulation["agrement"]))
    if not plateformes or not societes or not comparator:
        raise RuntimeError("Données du site vides : écriture annulée.")

    grid, kinds, issues = build_grid(plateformes, societes, comparator, regulation)
    value_rows, criteria_rows, table_problems = comparator_tables(
        comparator_page, {p["id"]: p["nom"] for p in plateformes})
    issues = problems + table_problems + issues
    issues, novelties = split_novelties(issues)
    counts = {k: kinds.count(k) for k in ("section", "platform", "company")}
    log.info("Tableau final : %d lignes (%s) ; comparateur : %d lignes de valeurs, %d critères.",
             len(grid), counts, len(value_rows) - 1, len(criteria_rows) - 1)
    if DRY_RUN:
        for issue in issues + novelties:
            log.warning(issue)
        for row, kind in list(zip(grid, kinds))[:40]:
            log.info("[%s] %s | %s", kind, row[0], row[1:5])
        for row in value_rows[:12] + criteria_rows[:12]:
            log.info("[comparateur] %s", [_short(c, 40) for c in row])
        log.info("DRY_RUN : aucune écriture.")
        return

    ws = get_or_create_worksheet()
    existing = _call_with_retry(ws.get_all_values)
    issues += emptied_columns(existing, grid)
    issues += dropped_columns(existing)
    for issue in issues + novelties:
        log.warning(issue)
    if issues:
        send_plateformes_sync_issues_email(issues)
    notify_novelties("Plateformes", novelties, DRIFT_STATE_FILE)
    existing_rows = len(existing)
    total_rows = max(len(grid), existing_rows)
    padded = [r + [""] * (WIDTH - len(r)) for r in grid] + [[""] * WIDTH for _ in range(total_rows - len(grid))]
    if ws.row_count < total_rows or ws.col_count < WIDTH:
        _call_with_retry(ws.resize, rows=max(ws.row_count, total_rows), cols=max(ws.col_count, WIDTH))
    _call_with_retry(ws.update, values=padded, range_name=f"A1:{rowcol_to_a1(total_rows, WIDTH)}", raw=True)
    old_width = max((len(r) for r in existing), default=0)
    if old_width > WIDTH:  # colonnes supprimées : les dernières, décalées vers la gauche, restent à effacer
        _call_with_retry(ws.batch_clear, [f"{rowcol_to_a1(1, WIDTH + 1)}:{rowcol_to_a1(total_rows, old_width)}"])
    _call_with_retry(apply_format, ws, kinds, total_rows)
    log.info("Onglet '%s' mis à jour (%s).", SHEET_NAME, datetime.now().strftime("%Y-%m-%d %H:%M"))

    # Onglet vide (première exécution) : rien à comparer, pas de mail.
    if len(existing) > 1:
        added, removed, modified = find_changes(existing, grid)
        if added or removed or modified:
            log.info("Changements : %d ajout(s), %d suppression(s), %d modification(s).",
                     len(added), len(removed), len(modified))
            send_plateformes_changes_email(added, removed, modified)
    write_table(COMPARATOR_SHEET_NAME, value_rows)
    write_table(CRITERIA_SHEET_NAME, criteria_rows)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    run()
