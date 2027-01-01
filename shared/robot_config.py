"""Configuration des robots d'investissement (Afranga, Income Marketplace, Lendermarket,
Mintos, PeerBerry, Swaper)
lue depuis l'onglet Google Sheets "config robots".

Structure de l'onglet (une ligne d'en-tête, repérée par la cellule "Nom"
(quelle que soit sa colonne), puis un bloc par plateforme : la ligne de la plateforme suivie d'une ligne
par loan/lender/loan originator jusqu'à la plateforme ou la section
suivante) :

- Nom : nom de la plateforme (ligne de bloc) ou du loan.
- Pays : pays du loan (peut être vide).
- Actif marché primaire : "x" = le robot peut investir sur ce loan.
- Taux min / Taux max : bornes du taux d'intérêt des prêts acceptés
  (vide = pas de borne).
- Pourcentage max du solde par pays : sur la ligne de la plateforme,
  plafond par pays en % du solde total (investi + non investi), ou en montant
  fixe si la cellule contient un € (ex. "1000 €").
- Pourcentage max du solde par loan : plafond par loan, même syntaxe (% du même
  solde, ou montant fixe en €).
- Montant min / max par investissement : bornes d'un investissement dans
  un prêt.
- Répartition équivalente entre les prêts si possible : "x" = le budget
  est réparti à parts égales entre les prêts disponibles du run (de même
  durée restante en jours : les plus courts sont toujours servis d'abord).
- Priorité (colonne facultative, ligne de chaque loan) : 1 = servi en
  premier, puis 2, etc. Un loan prioritaire est rempli (jusqu'à ses
  plafonds) avant le suivant, même si ce dernier est plus loin de sa cible.
  Même numéro = départage par l'écart à la cible (% max du solde par loan).
  Vide = après tous les loans numérotés (tous vides = seul l'écart compte).
- Actif marché secondaire : "x" = le robot peut acheter ce loan sur le marché
  secondaire (colonnes optionnelles ci-dessous, ignorées sur le marché primaire).
  Si aucun loan de la plateforme n'est actif (primaire ou secondaire), le
  robot s'arrête dès le début du run, avant le jitter.
- Durée restante min / max : durée restante du prêt, en mois (Income Marketplace :
  mois avant l'échéance réelle du prêt, sans compter la période de rachat
  anticipé, sauf si l'option "Early buyback" du loan est cochée).
- décote / prime min / max : en % du principal, négatif = décote, positif = prime.
- Temps planification solde insuffisant / suffisant (colonnes facultatives,
  lues sur la LIGNE DE LA PLATEFORME uniquement) : intervalle entre deux
  exécutions du robot (cron-job.org) quand le solde est sous / au-dessus du
  minimum d'investissement. Format : un ou plusieurs "<nombre><unité>" avec
  unité min / h / j, ex. "5min", "1h", "1h 5min", "2j", "1j 12h", "1h30"
  (nombre seul = minutes). Obligatoire : vide ou invalide = le robot s'arrête
  avec une erreur.
  cron-job.org ne sait exprimer exactement que : diviseurs de 60 min, heures
  entières divisant 24, jours entiers ; le reste est arrondi au plus proche.
- Sonde sociétés de prêt (colonne facultative, ligne de la PLATEFORME) :
  noms des sociétés lues par la sonde, séparés par ";" (ex. "Lendivo;
  Stikcredit"), indépendants des lignes de sociétés du robot. Vide ou colonne
  absente = la sonde ne lit rien. La web app la remplit ; un nom introuvable
  sur la plateforme est signalé par mail.
- Temps planification sonde marché (colonne facultative, ligne de la
  PLATEFORME, même format) : intervalle entre deux sondes du marché
  (monitors/market_probe.py, workflow séparé du robot). Vide = pas de sonde.
  La web app (Apps Script) l'applique au job cron-job.org de la sonde, et la
  sonde le remet à jour comme un bot si la feuille a changé.
- Sonde marché primaire / secondaire (colonnes facultatives, ligne de la
  PLATEFORME) : "x" = la sonde lit ce marché. Le secondaire n'est lu que sur
  Afranga et Mintos. Colonne absente = marché lu.
- Sonde attente borne inférieure / supérieure (colonnes facultatives, ligne de
  la PLATEFORME, même format) : la sonde attend une durée aléatoire entre ces
  deux bornes avant de lire le marché. Les deux vides = pas d'attente ; une
  seule renseignée = avertissement et pas d'attente.
- Sonde plage horaire début / fin (colonnes facultatives, ligne de la
  PLATEFORME, même format que la plage horaire du robot) : la sonde ne lit le
  marché que dans cette plage. La web app restreint aussi son cron aux heures
  de la plage.
- Sonde boucle / Sonde pause de boucle (colonnes facultatives, ligne de la
  PLATEFORME, mêmes formats que "Boucle" / "Pause de boucle") : la sonde relit
  le marché en boucle tant que sa plage horaire est ouverte ; la fréquence de la
  sonde n'est alors pas nécessaire. Vide = une seule lecture.
- Sonde boucle secondaire / Sonde plage horaire secondaire début / fin
  (colonnes facultatives, Afranga et Mintos uniquement) : comme pour le robot,
  "Sonde boucle" et "Sonde plage horaire" ne concernent alors que le marché
  primaire. Seuls les marchés cochés comptent. Si un seul est en boucle,
  l'autre est lu à la fréquence de la sonde (vide = il n'est pas lu).
- Temps attente avant démarrage borne inférieure / supérieure (colonnes
  facultatives, ligne de la PLATEFORME, même format) : le robot attend une
  durée aléatoire (jitter) entre ces deux bornes avant de démarrer (0min =
  pas d'attente). Les deux bornes sont obligatoires : vide ou invalide = le
  robot s'arrête avec une erreur.
- Boucle (colonne facultative, ligne de la PLATEFORME) : "x" = pendant un run,
  le robot relit le marché et achète en boucle, tant que le solde le permet et
  que sa plage horaire est ouverte (sans plage : toute la journée). La plage
  donne la durée et les temps de planification ne servent pas : le cron lance
  la boucle une fois au début de la plage (8h sans plage), et
  shared/loop_relaunch.py la relance si le run échoue ou atteint la limite de
  temps d'un job GitHub. Vide = un seul passage.
- Boucle secondaire / Plage horaire secondaire début de run / fin de run
  (colonnes facultatives, ligne de la PLATEFORME, Afranga et Mintos
  uniquement) : sur ces deux robots, "Boucle" et "Plage horaire" ne concernent
  que le marché primaire, ces colonnes sont leurs équivalents pour le
  secondaire (vides = pas de boucle / toute la journée). Un marché sans loan
  actif ne compte pas. Chaque marché n'est lu que dans sa plage. Si tous les
  marchés servis sont en boucle, le cron lance le robot au début de chaque
  plage. Sinon il garde la fréquence de la feuille, sur les heures des deux
  plages : la boucle démarre au premier lancement dans sa plage, et l'autre
  marché y est relu à la fréquence "solde suffisant".
- Pause de boucle (colonne facultative, ligne de la PLATEFORME, en secondes,
  ex. "0,2" ou "10") : attente entre deux passages de la boucle. Vide = 5 s.
- Garder non investi (colonne facultative, ligne de la PLATEFORME, en €) :
  somme que le robot laisse non investie. Il n'investit que le solde
  disponible au-delà de cette somme (et seulement si l'excédent atteint le
  montant minimum d'investissement). Vide ou invalide = tout le solde est
  investissable.
- Inclure prêts extensibles (colonne facultative, propre à Income Marketplace,
  lue sur la ligne de chaque loan) : "x" = le robot accepte les prêts dont
  l'échéancier est prolongeable ; vide = il les ignore (option "Exclude
  extendable loans" du site). Colonne absente = ces prêts sont acceptés.
- Early buyback (colonne facultative, propre à Income Marketplace, lue sur la
  ligne de chaque loan) : "x" = la durée restante min / max se compte jusqu'à
  la date de rachat anticipé du prêt (comme le filtre "Remaining Term" du
  site) ; vide = jusqu'à l'échéance réelle. Colonne absente = échéance réelle.
- Plage horaire début / fin (colonnes facultatives, ligne de la PLATEFORME, heure
  du fuseau Europe/Paris, ex. "21:00" et "22:00") : le robot ne tourne que dans
  cette plage quotidienne (début inclus, fin exclue ; fin <= début = plage qui
  passe minuit, ex. 22:00 -> 02:00). Le cron cron-job.org est aussi restreint
  aux heures de la plage. Les deux vides = tourne toute la journée ; une seule
  renseignée ou valeur invalide = avertissement et plage ignorée.
"""

import logging
import os
import re
import time
import unicodedata
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import groupby
from math import floor, inf
from pathlib import Path

from shared.cron_schedule import (
    DEFAULT_STATE as CRON_DEFAULT_STATE,
    ensure_schedule_interval,
    format_run_window,
    in_run_window,
    parse_duration_minutes,
    parse_run_window,
)
from shared.google_sheet import _call_with_retry, get_worksheet_by_name
from shared.state import load_state

log = logging.getLogger(__name__)

CONFIG_SHEET_NAME = "config robots"

DAYS_PER_MONTH = 30.4375
# A GitHub job is killed after 6 h: a loop still running stops this long after the start of the run (startup
# wait included), which leaves time for the job's setup and for saving the state.
RUN_LIMIT_MINUTES = 345
DEFAULT_LOOP_PAUSE_SECONDS = 5.0
# With "Boucle" the sheet's frequency is not used: the cron job launches the loop once a day, at the start of the
# time window (8:00 without one), and shared/loop_relaunch.py relaunches it if it stops early.
LOOP_CRON_MINUTES = 1440
# Bots that also buy on the secondary market (same list in the web app, ConfigRobotsCron.js)
SECONDARY_MARKET_PLATFORMS = ("afranga", "mintos")
_RUN_STARTED = time.monotonic()

# Lignes qui ouvrent un nouveau bloc (autres plateformes/sections) et donc
# terminent le bloc de la plateforme courante - un loan ne porte jamais l'un
# de ces noms.
_BLOCK_BOUNDARY_NAMES = {
    "crowdlending", "afranga", "bienpreter", "debitum",
    "income marketplace", "iuvo", "lendermarket", "loanch", "mintos", "nectaro",
    "peerberry", "swaper", "crowdlending savings", "monefit", "go & grow",
    "crowdlending agricole", "lande", "crowdfunding immobilier", "bricks", "bourse",
}

_COLUMN_PREFIXES = {
    "name": "nom",
    "country": "pays",
    "active": "actif",
    "min_rate": "taux min",
    "max_rate": "taux max",
    "country_pct": "pourcentage max du solde par pays",
    "loan_pct": "pourcentage max du solde par loan",
    "min_amount": "montant min",
    "max_amount": "montant max",
    "equal_split": "repartition equivalente",
}

# Colonnes facultatives : absentes = fonctionnalité marché secondaire désactivée.
_OPTIONAL_COLUMN_PREFIXES = {
    "secondary_active": "actif marche secondaire",
    "min_months": "duree restante min",
    "max_months": "duree restante max",
    "min_premium": "decote / prime min",
    "max_premium": "decote / prime max",
    "keep_uninvested": "garder non investi",
    "include_extendable": "inclure prets extensibles",
    "early_buyback": "early buyback",
    "priority": "priorite",
    "loop": "boucle",
    "loop_pause": "pause de boucle",
    "run_start": "plage horaire debut",
    "run_end": "plage horaire fin",
    "loop_secondary": "boucle secondaire",
    "secondary_start": "plage horaire secondaire debut",
    "secondary_end": "plage horaire secondaire fin",
    "probe_companies": "sonde societes de pret",
    "probe_primary": "sonde marche primaire",
    "probe_secondary": "sonde marche secondaire",
    "probe_wait_min": "sonde attente borne inf",
    "probe_wait_max": "sonde attente borne sup",
    "probe_start": "sonde plage horaire debut",
    "probe_end": "sonde plage horaire fin",
    "probe_loop": "sonde boucle",
    "probe_loop_pause": "sonde pause de boucle",
    "probe_loop_secondary": "sonde boucle secondaire",
    "probe_secondary_start": "sonde plage horaire secondaire debut",
    "probe_secondary_end": "sonde plage horaire secondaire fin",
    "robot_off": "robot desactive",
    "probe_off": "sonde desactivee",
}


def _schedule_column_key(normalized_header: str) -> str | None:
    """Colonnes "Temps planification solde (in)suffisant" et "Temps attente
    avant démarrage borne inférieure / supérieure", tolérant aux fautes de
    frappe de l'en-tête ("plannficiation", "insufisant"...)."""
    if normalized_header.startswith("temps attente"):
        if "inf" in normalized_header:
            return "startup_wait_min"
        if "sup" in normalized_header:
            return "startup_wait_max"
        return None
    if not normalized_header.startswith("temps plan"):
        return None
    if "sonde" in normalized_header:
        return "schedule_probe"
    if "insuf" in normalized_header:
        return "schedule_insufficient"
    if "suf" in normalized_header:
        return "schedule_sufficient"
    return None


def _norm(text) -> str:
    ascii_text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", ascii_text).strip().casefold()


def match_name(raw_name, names, partial: bool = True) -> str | None:
    """Retourne l'élément de `names` correspondant à `raw_name` : égalité
    exacte puis (si `partial`) sous-chaîne, insensible à la casse/aux accents.
    Sert à relier un nom saisi dans la sheet "config robots" au nom réel
    d'une société/originator sur la plateforme."""
    value = _norm(raw_name)
    if not value:
        return None
    names = list(names)
    for name in names:
        if _norm(name) == value:
            return name
    if partial:
        for name in names:
            normalized = _norm(name)
            if normalized and (normalized in value or value in normalized):
                return name
    return None


def _split_names(raw) -> list:
    """'A; B' (ou un nom par ligne) -> ['A', 'B'], sans doublon."""
    names: dict = {}
    for part in re.split(r"[;\n]", str(raw or "")):
        if part.strip():
            names.setdefault(_norm(part), part.strip())
    return list(names.values())


def _parse_number(raw):
    """'8,00%' / '10,00 €' / '1 234,5' -> float ; vide/non numérique -> None."""
    cleaned = re.sub(r"[\s\u202f\u00a0€%]", "", str(raw or "")).replace(",", ".")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_cap(raw) -> tuple:
    """Plafond saisi en % du solde ou en montant fixe : '20%' / '20' -> (20.0, False),
    '1 000,00 €' / '1000 EUR' -> (1000.0, True) ; vide/invalide -> (None, False).
    Un montant se reconnaît à son symbole € (ou 'eur') ; sans unité, c'est un %."""
    text = str(raw or "").strip()
    is_amount = "€" in text or "eur" in text.casefold()
    cleaned = re.sub(r"[\s\u202f\u00a0€%]|eur", "", text, flags=re.IGNORECASE)
    if "," in cleaned and "." in cleaned:
        decimal = "," if cleaned.rfind(",") > cleaned.rfind(".") else "."
        cleaned = cleaned.replace("." if decimal == "," else ",", "")
        cleaned = cleaned.replace(decimal, ".")
    else:
        cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned), is_amount
    except ValueError:
        return None, False


def format_cap(pct, amount) -> str | None:
    """'20%' (part du solde) ou '1000 €' (montant fixe), None si aucun plafond."""
    if amount is not None:
        return f"{amount:g} €"
    if pct is not None:
        return f"{pct:g}%"
    return None


def add_months(day: date, months: float) -> date:
    total = day.year * 12 + day.month - 1 + int(months)
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def months_from_days(days: float | None, today: date | None = None) -> float | None:
    """Durée en mois calendaires d'un prêt à `days` jours de son échéance
    (un prêt qui finit dans exactement 6 mois vaut 6, pas 6,05)."""
    if days is None:
        return None
    today = today or date.today()
    end = today + timedelta(days=round(days))
    if end <= today:
        return 0.0
    whole = max(0, int(days / DAYS_PER_MONTH) - 1)
    while add_months(today, whole + 1) <= end:
        whole += 1
    start = add_months(today, whole)
    return whole + (end - start).days / (add_months(today, whole + 1) - start).days


@dataclass
class LoanConfig:
    name: str
    country: str | None
    active: bool
    min_rate: float | None
    max_rate: float | None
    max_loan_pct: float | None
    min_amount: float | None
    max_amount: float | None
    equal_split: bool
    secondary_active: bool = False
    min_months: float | None = None
    max_months: float | None = None
    min_premium: float | None = None
    max_premium: float | None = None
    include_extendable: bool = True
    early_buyback: bool = False
    max_loan_amount: float | None = None
    priority: float | None = None

    @property
    def priority_rank(self) -> float:
        return inf if self.priority is None else self.priority

    @property
    def has_cap(self) -> bool:
        return self.max_loan_pct is not None or self.max_loan_amount is not None

    def cap_label(self) -> str | None:
        return format_cap(self.max_loan_pct, self.max_loan_amount)

    def secondary_rejection_reason(self, rate, premium, months) -> str | None:
        """None si un prêt du marché secondaire (taux, prime en % -
        négatif = décote, durée restante en mois) peut être acheté."""
        if not self.secondary_active:
            return "loan non actif sur le marché secondaire"
        for label, value, low, high in (
            ("taux", rate, self.min_rate, self.max_rate),
            ("décote/prime", premium, self.min_premium, self.max_premium),
            ("durée restante", months, self.min_months, self.max_months),
        ):
            if low is None and high is None:
                continue
            if value is None:
                return f"{label} inconnu(e)"
            if low is not None and value < low:
                return f"{label} {value} < min {low}"
            if high is not None and value > high:
                return f"{label} {value} > max {high}"
        return None

    def rejection_reason(self, rate) -> str | None:
        """None si un prêt de taux `rate` peut être pris pour ce loan."""
        if not self.active:
            return "loan non actif"
        if self.min_rate is not None or self.max_rate is not None:
            if rate is None:
                return "taux du prêt inconnu"
            if self.min_rate is not None and rate < self.min_rate:
                return f"taux {rate}% < taux min {self.min_rate}%"
            if self.max_rate is not None and rate > self.max_rate:
                return f"taux {rate}% > taux max {self.max_rate}%"
        return None

    def term_rejection_reason(self, months) -> str | None:
        """None si la durée restante `months` respecte "Durée restante min / max"."""
        if self.min_months is None and self.max_months is None:
            return None
        if months is None:
            return "durée restante inconnue"
        if self.min_months is not None and months < self.min_months:
            return f"durée restante {months:.2f} mois < min {self.min_months:g}"
        if self.max_months is not None and months > self.max_months:
            return f"durée restante {months:.2f} mois > max {self.max_months:g}"
        return None


def _cron_window(windows: list) -> tuple | None:
    windows = list(dict.fromkeys(windows))
    return windows[0] if len(windows) == 1 else tuple(windows)


@dataclass
class PlatformConfig:
    platform: str
    country_max_pct: float | None
    loans: dict = field(default_factory=dict)
    schedule_insufficient_minutes: int | None = None
    schedule_sufficient_minutes: int | None = None
    startup_wait_min_minutes: int | None = None
    startup_wait_max_minutes: int | None = None
    keep_uninvested: float = 0.0
    country_max_amount: float | None = None
    run_window: tuple | None = None
    loop: bool = False
    loop_pause_seconds: float | None = None
    probe_minutes: int | None = None
    probe_companies: list = field(default_factory=list)
    probe_primary: bool = True
    probe_secondary: bool = True
    probe_wait_min_minutes: int | None = None
    probe_wait_max_minutes: int | None = None
    probe_window: tuple | None = None
    probe_loop: bool = False
    probe_loop_pause_seconds: float | None = None
    robot_off: bool = False
    probe_off: bool = False
    # "loop" and "run_window" are the primary market's
    loop_secondary: bool = False
    secondary_window: tuple | None = None
    probe_loop_secondary: bool = False
    probe_secondary_window: tuple | None = None

    def served_markets(self) -> list:
        """Marchés qui comptent pour la boucle, les plages et le cron : ceux qui ont un loan actif."""
        if _norm(self.platform) not in SECONDARY_MARKET_PLATFORMS:
            return ["primary"]
        active = (("primary", self.active_names()), ("secondary", self.secondary_names()))
        return [market for market, names in active if names] or ["primary"]

    def market_loop(self, market: str) -> bool:
        return self.loop_secondary if market == "secondary" else self.loop

    def market_window(self, market: str) -> tuple | None:
        return self.secondary_window if market == "secondary" else self.run_window

    def open_markets(self) -> set:
        return {market for market in self.served_markets() if in_run_window(self.market_window(market))}

    @property
    def cron_loop(self) -> bool:
        """True si tous les marchés servis sont en boucle : un lancement par début de plage suffit."""
        return all(self.market_loop(market) for market in self.served_markets())

    @property
    def any_loop(self) -> bool:
        return any(self.market_loop(market) for market in self.served_markets())

    @property
    def cron_window(self) -> tuple | None:
        """Plage(s) du cron, au format attendu par ensure_schedule_interval()."""
        return _cron_window([self.market_window(market) for market in self.served_markets()])

    def probe_served_markets(self) -> list:
        """Comme served_markets() pour la sonde : les marchés cochés, qui ont une boucle ou une fréquence."""
        markets = ["primary"] if self.probe_primary else []
        if self.probe_secondary and _norm(self.platform) in SECONDARY_MARKET_PLATFORMS:
            markets.append("secondary")
        return [market for market in markets or ["primary"] if self.probe_market_loop(market) or self.probe_minutes]

    def probe_market_loop(self, market: str) -> bool:
        return self.probe_loop_secondary if market == "secondary" else self.probe_loop

    def probe_market_window(self, market: str) -> tuple | None:
        return self.probe_secondary_window if market == "secondary" else self.probe_window

    def probe_open_markets(self) -> set:
        return {market for market in self.probe_served_markets() if in_run_window(self.probe_market_window(market))}

    @property
    def probe_cron_loop(self) -> bool:
        markets = self.probe_served_markets()
        return bool(markets) and all(self.probe_market_loop(market) for market in markets)

    @property
    def probe_any_loop(self) -> bool:
        return any(self.probe_market_loop(market) for market in self.probe_served_markets())

    @property
    def probe_cron_window(self) -> tuple | None:
        return _cron_window([self.probe_market_window(market) for market in self.probe_served_markets()] or [self.probe_window])

    @property
    def probe_schedule_minutes(self) -> int | None:
        """Intervalle du cron de la sonde : sa fréquence, ou un lancement par jour si tous ses marchés sont
        en boucle (None = pas de sonde)."""
        if not self.probe_served_markets():
            return None
        return LOOP_CRON_MINUTES if self.probe_cron_loop else self.probe_minutes

    def country_cap_label(self) -> str | None:
        return format_cap(self.country_max_pct, self.country_max_amount)

    def investable_balance(self, balance: float) -> float:
        """Part du solde disponible que le robot peut investir : le solde moins
        la somme à garder non investie (jamais négatif), arrondi au centime
        inférieur : arrondir au plus proche peut dépasser le solde réel."""
        return max(0.0, floor((balance - self.keep_uninvested) * 100 + 1e-6) / 100)

    @property
    def disabled(self) -> bool:
        """True si aucune société de prêt de la plateforme n'est active (ni sur
        le marché primaire ni sur le secondaire) : le robot ne doit rien faire."""
        return not (self.active_names() or self.secondary_names())

    def startup_wait_range(self) -> tuple:
        """(borne basse, borne haute) en minutes du jitter de démarrage ; les
        deux colonnes doivent être renseignées (RuntimeError sinon)."""
        low, high = self.startup_wait_min_minutes, self.startup_wait_max_minutes
        if low is None or high is None:
            raise RuntimeError(
                f"Config robot {self.platform} : 'Temps attente avant démarrage' borne inférieure et supérieure "
                f"obligatoires (0min accepté). Choisis-les dans la page Configuration robots."
            )
        return min(low, high), max(low, high)

    def active_names(self) -> list:
        return [name for name, loan in self.loans.items() if loan.active]

    def schedule_minutes(self, sufficient: bool) -> int:
        """Intervalle (minutes) entre deux exécutions du robot selon que le
        solde est suffisant ou non ; la cellule doit être renseignée
        (RuntimeError sinon). Tous les marchés servis en boucle : un lancement par jour."""
        if self.cron_loop:
            return LOOP_CRON_MINUTES
        value = self.schedule_sufficient_minutes if sufficient else self.schedule_insufficient_minutes
        if value is None:
            raise RuntimeError(
                f"Config robot {self.platform} : 'Temps planification solde {'suffisant' if sufficient else 'insuffisant'}' "
                f"obligatoire. Choisis-le dans la page Configuration robots."
            )
        return value

    def find_loan(self, raw_name) -> LoanConfig | None:
        """Retrouve le loan dont le nom correspond à `raw_name` (exact puis
        sous-chaîne, insensible à la casse/aux accents)."""
        name = match_name(raw_name, self.loans)
        return self.loans[name] if name is not None else None

    def secondary_names(self) -> list:
        return [name for name, loan in self.loans.items() if loan.secondary_active]

    def lowest_min_rate(self, secondary: bool = False, names=None) -> float | None:
        """Plus petit taux min parmi les loans actifs (None si au moins un
        loan actif n'a pas de taux min) - sert de pré-filtre côté API.
        `names` restreint le calcul à ces loans (ex. ceux sous leurs plafonds)."""
        rates = []
        for loan in self.loans.values():
            if not (loan.secondary_active if secondary else loan.active):
                continue
            if names is not None and loan.name not in names:
                continue
            if loan.min_rate is None:
                return None
            rates.append(loan.min_rate)
        return min(rates) if rates else None

    def secondary_bounds(self, low_attr: str, high_attr: str) -> tuple:
        """(min des bornes basses, max des bornes hautes) sur les loans actifs
        du marché secondaire ; None si un loan n'a pas cette borne - sert de
        pré-filtre côté API."""
        loans = [loan for loan in self.loans.values() if loan.secondary_active]
        lows = [getattr(loan, low_attr) for loan in loans]
        highs = [getattr(loan, high_attr) for loan in loans]
        low = None if not lows or any(v is None for v in lows) else min(lows)
        high = None if not highs or any(v is None for v in highs) else max(highs)
        return low, high


def get_platform_config(platform: str) -> PlatformConfig:
    """Lit le bloc `platform` de l'onglet "config robots"."""
    worksheet = get_worksheet_by_name(CONFIG_SHEET_NAME)
    grid = _call_with_retry(worksheet.get_all_values)

    header_idx = next((i for i, row in enumerate(grid) if any(_norm(c) == "nom" for c in row)), None)
    if header_idx is None:
        raise RuntimeError(f"En-tête 'Nom' introuvable dans l'onglet '{CONFIG_SHEET_NAME}'.")

    all_prefixes = {**_COLUMN_PREFIXES, **_OPTIONAL_COLUMN_PREFIXES}
    columns = {}
    for col_idx, header in enumerate(grid[header_idx]):
        normalized = _norm(header)
        schedule_key = _schedule_column_key(normalized)
        if schedule_key:
            columns.setdefault(schedule_key, col_idx)
            continue
        matches = [(len(prefix), key) for key, prefix in all_prefixes.items() if normalized.startswith(prefix)]
        if matches:
            key = max(matches)[1]
            columns.setdefault(key, col_idx)
    missing = [key for key in _COLUMN_PREFIXES if key not in columns]
    if missing:
        raise RuntimeError(f"Colonnes introuvables dans '{CONFIG_SHEET_NAME}' : {missing}")

    def cell(row, key) -> str:
        idx = columns.get(key)
        return row[idx].strip() if idx is not None and idx < len(row) else ""

    target = _norm(platform)
    platform_idx = next(
        (i for i in range(header_idx + 1, len(grid)) if _norm(cell(grid[i], "name")) == target),
        None,
    )
    if platform_idx is None:
        raise RuntimeError(f"Plateforme '{platform}' introuvable dans l'onglet '{CONFIG_SHEET_NAME}'.")

    country_pct, country_is_amount = _parse_cap(cell(grid[platform_idx], "country_pct"))
    config = PlatformConfig(
        platform=platform,
        country_max_pct=None if country_is_amount else country_pct,
        country_max_amount=country_pct if country_is_amount else None,
    )
    for key, attr in (
        ("schedule_insufficient", "schedule_insufficient_minutes"),
        ("schedule_sufficient", "schedule_sufficient_minutes"),
        ("startup_wait_min", "startup_wait_min_minutes"),
        ("startup_wait_max", "startup_wait_max_minutes"),
        ("schedule_probe", "probe_minutes"),
        ("probe_wait_min", "probe_wait_min_minutes"),
        ("probe_wait_max", "probe_wait_max_minutes"),
    ):
        raw = cell(grid[platform_idx], key)
        minutes = parse_duration_minutes(raw, allow_zero="_wait_" in key)
        if raw and minutes is None:
            log.warning(
                "Config robot %s : durée '%s' invalide (ex. '5min', '1h 5min', '2j'), valeur par défaut utilisée.",
                platform, raw,
            )
        setattr(config, attr, minutes)

    for key in ("probe_primary", "probe_secondary"):
        setattr(config, key, key not in columns or cell(grid[platform_idx], key).lower() == "x")
    config.probe_companies = _split_names(cell(grid[platform_idx], "probe_companies"))
    for key in ("loop", "loop_secondary", "probe_loop", "probe_loop_secondary", "robot_off", "probe_off"):
        setattr(config, key, cell(grid[platform_idx], key).lower() == "x")

    keep_raw = cell(grid[platform_idx], "keep_uninvested")
    keep = _parse_number(keep_raw)
    if keep_raw and keep is None:
        log.warning("Config robot %s : 'Garder non investi' = '%s' invalide (ex. '200'), aucune somme gardée.", platform, keep_raw)
    config.keep_uninvested = max(0.0, keep or 0.0)

    for key, attr, label in (
        ("loop_pause", "loop_pause_seconds", "Pause de boucle"),
        ("probe_loop_pause", "probe_loop_pause_seconds", "Sonde pause de boucle"),
    ):
        pause_raw = cell(grid[platform_idx], key)
        pause = _parse_number(pause_raw)
        if pause_raw and (pause is None or pause < 0):
            log.warning("Config robot %s : '%s' = '%s' invalide (secondes, ex. '0,2'), valeur par défaut utilisée.", platform, label, pause_raw)
            pause = None
        setattr(config, attr, pause)

    try:
        config.run_window = parse_run_window(cell(grid[platform_idx], "run_start"), cell(grid[platform_idx], "run_end"))
    except ValueError as exc:
        log.warning("Config robot %s : %s, le robot tourne toute la journée.", platform, exc)
    try:
        config.secondary_window = parse_run_window(
            cell(grid[platform_idx], "secondary_start"), cell(grid[platform_idx], "secondary_end"))
    except ValueError as exc:
        log.warning("Config robot %s : marché secondaire, %s, il est lu toute la journée.", platform, exc)
    try:
        config.probe_window = parse_run_window(cell(grid[platform_idx], "probe_start"), cell(grid[platform_idx], "probe_end"))
    except ValueError as exc:
        log.warning("Config robot %s : sonde, %s, elle tourne toute la journée.", platform, exc)
    try:
        config.probe_secondary_window = parse_run_window(
            cell(grid[platform_idx], "probe_secondary_start"), cell(grid[platform_idx], "probe_secondary_end"))
    except ValueError as exc:
        log.warning("Config robot %s : sonde, marché secondaire, %s, il est lu toute la journée.", platform, exc)
    for row in grid[platform_idx + 1:]:
        name = cell(row, "name")
        if not name:
            continue
        if _norm(name) in _BLOCK_BOUNDARY_NAMES:
            break
        loan_cap, loan_cap_is_amount = _parse_cap(cell(row, "loan_pct"))
        priority_raw = cell(row, "priority")
        priority = _parse_number(priority_raw)
        if priority_raw and (priority is None or priority < 1):
            log.warning("Config robot %s : priorité '%s' de %s invalide (1, 2, 3...), ignorée.", platform, priority_raw, name)
            priority = None
        config.loans[name] = LoanConfig(
            priority=priority,
            name=name,
            country=cell(row, "country") or None,
            active=cell(row, "active").lower() == "x",
            min_rate=_parse_number(cell(row, "min_rate")),
            max_rate=_parse_number(cell(row, "max_rate")),
            max_loan_pct=None if loan_cap_is_amount else loan_cap,
            max_loan_amount=loan_cap if loan_cap_is_amount else None,
            min_amount=_parse_number(cell(row, "min_amount")),
            max_amount=_parse_number(cell(row, "max_amount")),
            equal_split=cell(row, "equal_split").lower() == "x",
            secondary_active=cell(row, "secondary_active").lower() == "x",
            min_months=_parse_number(cell(row, "min_months")),
            max_months=_parse_number(cell(row, "max_months")),
            min_premium=_parse_number(cell(row, "min_premium")),
            max_premium=_parse_number(cell(row, "max_premium")),
            include_extendable=(
                "include_extendable" not in columns or cell(row, "include_extendable").lower() == "x"
            ),
            early_buyback=cell(row, "early_buyback").lower() == "x",
        )

    log.info(
        "Config robot %s : %d loan(s) dont %d actif(s) et %d actif(s) marché secondaire, plafond par pays=%s.",
        platform, len(config.loans), len(config.active_names()), len(config.secondary_names()), config.country_cap_label(),
    )
    return config


def begin_run(platform: str, cron_job_id, state_file: Path) -> tuple:
    """À appeler tout au début du run, avant le jitter de démarrage. Lit
    "config robots" et remet le cron cron-job.org au bon intervalle si besoin :
    celui des colonnes "Temps planification solde suffisant / insuffisant"
    correspondant à l'état du solde enregistré dans `state_file` au dernier
    run (rien ne change si l'intervalle en cache est déjà bon ou si l'état du
    solde est inconnu). Retourne (arrêter, plage du jitter) : `arrêter` est
    True si aucune société de prêt de la plateforme n'est active (marché
    primaire ou secondaire) ou si l'heure actuelle est hors de la plage horaire
    quotidienne du robot ("Plage horaire début / fin") ; une config illisible
    ne bloque pas le run (False, (0, 0) : pas d'attente, cron
    inchangé), mais des temps de planification / d'attente non renseignés
    l'arrêtent (RuntimeError)."""
    try:
        config = get_platform_config(platform)
    except Exception:
        log.exception("Config robot %s illisible, vérifications de début de run ignorées (aucune attente).", platform)
        return False, (0, 0)

    wait_range = config.startup_wait_range()
    sufficient = load_state(state_file, CRON_DEFAULT_STATE).get("cron_schedule_sufficient")
    if isinstance(sufficient, bool):
        ensure_schedule_interval(
            config.schedule_minutes(sufficient),
            cron_job_id=cron_job_id, state_file=state_file, sufficient=sufficient, window=config.cron_window,
        )
    elif config.cron_window:
        # Solde du dernier run inconnu : on restreint quand même les heures du cron (intervalle "insuffisant",
        # recalculé en fin de run), sinon un run hors plage ne corrigerait jamais le cron.
        ensure_schedule_interval(
            config.schedule_minutes(False),
            cron_job_id=cron_job_id, state_file=state_file, sufficient=False, window=config.cron_window,
        )
    else:
        log.info("%s : état du solde du dernier run inconnu, planification vérifiée après lecture du solde.", platform)

    if config.disabled:
        log.info("%s : aucune société de prêt active (primaire ou secondaire) dans 'config robots', run ignoré.", platform)
        return True, wait_range
    if not config.open_markets():
        log.info("%s : hors de la plage horaire du robot (%s), run ignoré.", platform, format_run_window(config.cron_window))
        return True, wait_range
    return False, wait_range


def loop_passes(config: "PlatformConfig | None", sleep=time.sleep, clock=time.monotonic, probe: bool = False):
    """Numéros des passages d'un run : 1, puis, avec "Boucle", 2, 3... tant que la plage horaire est ouverte
    (sans plage : jusqu'à la limite du job GitHub), avec "Pause de boucle" entre deux. `probe` : réglages
    "Sonde ..." au lieu de ceux du robot. L'appelant sort dès qu'il n'y a plus rien à faire. Arrêtée par la
    limite du job, la boucle pose LOOP_TIME_LIMIT pour l'étape de relance (shared/loop_relaunch.py)."""
    deadline = _loop_deadline(clock)
    yield 1
    if config is None:
        return
    if probe:
        loop, pause, window = config.probe_loop, config.probe_loop_pause_seconds, config.probe_window
    else:
        loop, pause, window = config.loop, config.loop_pause_seconds, config.run_window
    if not loop:
        return
    pause = DEFAULT_LOOP_PAUSE_SECONDS if pause is None else pause
    number = 1
    while clock() + pause < deadline:
        sleep(pause)
        if not in_run_window(window):
            return
        number += 1
        yield number
    if in_run_window(window):
        _signal_time_limit()


def market_passes(config: PlatformConfig, sleep=time.sleep, clock=time.monotonic, skipped=frozenset(),
                  probe: bool = False):
    """loop_passes() des robots et sondes à deux marchés : chaque passage est (numéro, marchés à lire). Le
    premier lit les marchés dont la plage est ouverte ; les suivants durent tant qu'un marché en boucle est
    ouvert, et relisent un marché sans boucle à sa fréquence (robot : "solde suffisant"). `skipped` :
    marchés que le robot abandonne en cours de run (ensemble lu à chaque passage)."""
    deadline = _loop_deadline(clock)
    if probe:
        served, open_markets = config.probe_served_markets, config.probe_open_markets
        market_loop, pause = config.probe_market_loop, config.probe_loop_pause_seconds
        frequency = lambda: config.probe_minutes
    else:
        served, open_markets = config.served_markets, config.open_markets
        market_loop, pause = config.market_loop, config.loop_pause_seconds
        frequency = lambda: config.schedule_minutes(True)

    def looping() -> bool:
        return any(market_loop(market) for market in open_markets() - skipped)

    # the caller has checked the windows: a run they closed on meanwhile (startup wait, login) still reads once
    markets = (open_markets() or set(served())) - skipped
    read_at = dict.fromkeys(markets, clock())
    yield 1, markets
    pause = DEFAULT_LOOP_PAUSE_SECONDS if pause is None else pause
    number = 1
    while looping() and clock() + pause < deadline:
        sleep(pause)
        if not looping():
            return
        now = clock()
        due = {
            market for market in open_markets() - skipped
            if market_loop(market) or now - read_at.get(market, -inf) >= frequency() * 60
        }
        read_at.update(dict.fromkeys(due, now))
        number += 1
        yield number, due
    if looping():
        _signal_time_limit()


def _loop_deadline(clock) -> float:
    return clock() + RUN_LIMIT_MINUTES * 60 - (time.monotonic() - _RUN_STARTED)


def _signal_time_limit() -> None:
    if os.environ.get("GITHUB_ENV"):
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as env_file:
            env_file.write("LOOP_TIME_LIMIT=1\n")


def is_platform_disabled(platform: str) -> bool:
    """True si aucune société de prêt de `platform` n'est active dans l'onglet
    "config robots" : à appeler au tout début du run, qui s'arrête
    alors sans rien faire. Une lecture impossible ne bloque pas le robot."""
    try:
        config = get_platform_config(platform)
    except Exception:
        log.exception("Config robot %s illisible, vérification d'activation ignorée.", platform)
        return False
    if config.disabled:
        log.info("%s : aucune société de prêt active (primaire ou secondaire) dans 'config robots', run ignoré.", platform)
    return config.disabled


def resolve_schedule_minutes(platform: str, sufficient: bool, config: "PlatformConfig | None" = None) -> int | None:
    """Intervalle de planification cron-job.org du robot `platform` : lu dans
    l'onglet "config robots" (`config` s'il a déjà été lu ce run). None si la
    feuille est illisible (le cron reste inchangé) ; une cellule vide lève
    une RuntimeError."""
    if config is None:
        try:
            config = get_platform_config(platform)
        except Exception:
            log.exception("Config robot %s illisible, planification inchangée.", platform)
            return None
    return config.schedule_minutes(sufficient)


class CapTracker:
    """Plafonds par pays / par loan, en % du budget total (investi + non
    investi) ou en montant fixe (€). `country_invested`/`loan_invested` sont conservés par
    référence et mis à jour par l'appelant (add() ou resynchronisation)."""

    def __init__(self, config: PlatformConfig, total_budget: float, country_invested: dict,
                 loan_invested: dict, loan_countries: dict):
        self.config = config
        self.total_budget = total_budget
        self.country_invested = country_invested
        self.loan_invested = loan_invested
        self.loan_countries = loan_countries

    def country_of(self, loan_name: str) -> str | None:
        return self.loan_countries.get(loan_name)

    def country_cap_amount(self) -> float | None:
        if self.config.country_max_amount is not None:
            return self.config.country_max_amount
        if self.config.country_max_pct is None or self.total_budget <= 0:
            return None
        return self.config.country_max_pct / 100.0 * self.total_budget

    def loan_cap_amount(self, loan_name: str) -> float | None:
        loan = self.config.loans.get(loan_name)
        if loan is None:
            return None
        if loan.max_loan_amount is not None:
            return loan.max_loan_amount
        if loan.max_loan_pct is None or self.total_budget <= 0:
            return None
        return loan.max_loan_pct / 100.0 * self.total_budget

    def country_room(self, country: str | None, extra: float = 0.0) -> float:
        cap = self.country_cap_amount()
        if cap is None or not country:
            return inf
        return max(0.0, cap - self.country_invested.get(country, 0.0) - extra)

    def loan_room(self, loan_name: str, extra: float = 0.0) -> float:
        cap = self.loan_cap_amount(loan_name)
        if cap is None:
            return inf
        return max(0.0, cap - self.loan_invested.get(loan_name, 0.0) - extra)

    def add(self, loan_name: str, amount: float) -> None:
        self.loan_invested[loan_name] = self.loan_invested.get(loan_name, 0.0) + amount
        country = self.country_of(loan_name)
        if country:
            self.country_invested[country] = self.country_invested.get(country, 0.0) + amount

    def sync_live_invested(self, live_amounts) -> None:
        """Replace the invested amount of every configured loan by its live figure.

        "Répartition géographique" is only refreshed by the hourly diversification
        report, while the bots run every few minutes: purchases made since would be
        invisible and the caps overshot. `live_amounts` is an iterable of
        (platform originator name, outstanding amount); the difference with the
        sheet is carried over to the country amounts and the total budget."""
        live = {}
        for raw_name, amount in live_amounts:
            loan = self.config.find_loan(raw_name)
            if loan is not None:
                live[loan.name] = live.get(loan.name, 0.0) + amount
        for name in self.config.loans:
            delta = live.get(name, 0.0) - self.loan_invested.get(name, 0.0)
            if abs(delta) < 0.005:
                continue
            log.info("%s: live invested %.2f EUR vs %.2f EUR in the sheet.", name, live.get(name, 0.0), self.loan_invested.get(name, 0.0))
            self.loan_invested[name] = live.get(name, 0.0)
            self.total_budget += delta
            country = self.country_of(name)
            if country:
                self.country_invested[country] = self.country_invested.get(country, 0.0) + delta

    def blocked_countries(self) -> list:
        cap = self.country_cap_amount()
        if cap is None:
            return []
        return sorted(c for c, amount in self.country_invested.items() if amount >= cap)

    def investable_names(self, default_min_amount: float, names: list | None = None) -> list:
        """Loans actifs (ou `names`) pour lesquels il reste, sous les plafonds du loan et de
        son pays, de la place pour au moins le montant minimum d'un achat."""
        investable = []
        for name in self.config.active_names() if names is None else names:
            loan = self.config.loans[name]
            min_amount = loan.min_amount if loan.min_amount is not None else default_min_amount
            room = min(self.loan_room(name), self.country_room(self.country_of(name)))
            if room + 1e-9 >= min_amount:
                investable.append(name)
        return investable

    def blocked_loans(self) -> list:
        return sorted(
            name for name in self.config.loans
            if self.loan_cap_amount(name) is not None and self.loan_room(name) <= 0
        )

    def country_status(self, countries=None) -> dict:
        """{pays: {"invested", "threshold_amount", "blocked"}} pour les emails
        (tous les pays connus du tracker si `countries` est None)."""
        cap = self.country_cap_amount()
        names = set(countries) if countries is not None else set(self.country_invested)
        return {
            country: {
                "invested": self.country_invested.get(country, 0.0),
                "threshold_amount": cap,
                "blocked": cap is not None and self.country_invested.get(country, 0.0) >= cap,
            }
            for country in names
        }

    def loan_cap_status(self) -> dict:
        """{loan: {"invested", "max_percentage", "max_label", "threshold_amount", "blocked"}}
        pour les loans ayant un plafond configuré (`max_percentage` est None
        pour un plafond en montant fixe ; `max_label` vaut '20%' ou '1000 €')."""
        return {
            name: {
                "invested": self.loan_invested.get(name, 0.0),
                "max_percentage": loan.max_loan_pct,
                "max_label": loan.cap_label(),
                "threshold_amount": self.loan_cap_amount(name),
                "blocked": self.loan_room(name) <= 0,
            }
            for name, loan in self.config.loans.items()
            if loan.has_cap and loan.active
        }


@dataclass
class Candidate:
    id: object
    loan_name: str
    available: float
    rate: float | None
    days: float | None = None  # durée restante, pour servir les plus courts d'abord
    yield_rate: float | None = None  # rendement réel en % : le meilleur passe avant la durée
    prefiltered: bool = False  # règles du marché secondaire déjà vérifiées par l'appelant
    min_amount: float = 0.0  # achat minimal imposé par la plateforme sur ce prêt
    min_remaining: float = 0.0  # reliquat non nul minimal qu'un achat peut laisser sur ce prêt


def _term_key(days: float | None) -> float:
    return inf if days is None else round(days)


def _order_key(candidate: Candidate) -> tuple:
    """Rendements égaux à 0,1 point près : la durée la plus courte d'abord."""
    rate = 0.0 if candidate.yield_rate is None else round(candidate.yield_rate, 1)
    return -rate, _term_key(candidate.days)


def _floor2(value: float) -> float:
    return floor(value * 100 + 1e-9) / 100


def _split_equally(budget: float, items: list) -> dict:
    """items: [(id, cap, min_amount)] dans l'ordre du listing. Parts égales ;
    un prêt dont le plafond est inférieur à la part est plafonné et l'excédent
    redistribué ; si une part est sous le minimum d'un prêt, le dernier prêt
    de la liste est abandonné.

    Si cette répartition laisse une partie du budget inutilisée (les prêts
    gardés ont un plafond trop bas), on réessaie en abandonnant plutôt le prêt
    au plus petit plafond, et on garde le résultat qui place le plus : le
    résultat reste identique dès que le premier place déjà tout le budget."""
    shares = _split_equally_dropping(budget, items, drop_smallest=False)
    if sum(shares.values()) >= budget - 0.005:
        return shares
    alternative = _split_equally_dropping(budget, items, drop_smallest=True)
    if sum(alternative.values()) > sum(shares.values()) + 0.005:
        return alternative
    return shares


def _split_equally_dropping(budget: float, items: list, drop_smallest: bool) -> dict:
    active = [item for item in items if item[1] > 0 and item[1] >= item[2]]
    shares = {}
    remaining = budget
    while active and remaining > 0:
        equal = remaining / len(active)
        if any(min_amount > equal + 1e-9 for _id, _cap, min_amount in active):
            if drop_smallest:
                smallest = min(range(len(active)), key=lambda i: (active[i][1], -i))
                active = active[:smallest] + active[smallest + 1:]
            else:
                active = active[:-1]
            continue
        capped = [item for item in active if item[1] <= equal]
        if capped:
            for loan_id, cap, _min in capped:
                shares[loan_id] = _floor2(cap)
                remaining -= cap
            active = [item for item in active if item not in capped]
            continue
        for loan_id, _cap, _min in active:
            shares[loan_id] = _floor2(equal)
        break
    return _distribute_leftover_cents(budget, items, shares)


def _distribute_leftover_cents(budget: float, items: list, shares: dict) -> dict:
    """L'arrondi au centime inférieur laisse quelques centimes sur le solde
    (ex. 141.05 / 3 -> 3 x 47.01 = 141.03) : on les redistribue 1 ct par prêt,
    dans l'ordre du listing, tant que le plafond du prêt le permet."""
    caps = {item[0]: item[1] for item in items}
    leftover = round((budget - sum(shares.values())) * 100)
    progressed = True
    while leftover > 0 and progressed:
        progressed = False
        for loan_id in shares:
            if leftover <= 0:
                break
            if shares[loan_id] + 0.01 <= caps[loan_id] + 1e-9:
                shares[loan_id] = round(shares[loan_id] + 0.01, 2)
                leftover -= 1
                progressed = True
    return shares


# Deux écarts au plafond du loan sont considérés équivalents sous ce seuil (€).
_LEVEL_TOLERANCE = 0.02


def _level_budget(loans: list, budget: float, country_room) -> dict:
    """Répartit `budget` entre des loans plafonnés pour égaliser leur écart au
    plafond configuré (plafond du loan - montant déjà investi), et retourne
    {loan: montant}.

    loans : [(loan, écart, capacité, montant_min, pays)] dans l'ordre du listing.
    Le loan le plus éloigné de son plafond est servi seul jusqu'à atteindre
    l'écart du suivant, puis les loans à écart équivalent sont servis
    ensemble à parts égales, et ainsi de suite. Si le solde ne permet pas de
    servir tout le groupe (montants min), les derniers du listing sont écartés
    et le premier est pris. `country_room(pays)` : place restante du pays."""
    amounts = {loan[0]: 0.0 for loan in loans}
    spent_country: dict = {}
    dead: set = set()
    remaining = budget
    for _ in range(6 * len(loans) + 6):
        if remaining < 0.01:
            break
        active = []
        for name, deficit, capacity, min_amount, country in loans:
            if name in dead:
                continue
            room = min(capacity - amounts[name], country_room(country) - spent_country.get(country, 0.0))
            need_min = max(0.0, min_amount - amounts[name])
            if room <= 0.004 or room + 1e-9 < need_min:
                continue
            active.append((name, deficit - amounts[name], room, need_min, country))
        if not active:
            break
        top = max(entry[1] for entry in active)
        group = [entry for entry in active if entry[1] >= top - _LEVEL_TOLERANCE]
        lower = [entry[1] for entry in active if entry[1] < top - _LEVEL_TOLERANCE]
        next_level = max(lower) if lower else 0.0
        shares = _split_equally(
            remaining,
            [(name, min(room, max(top - next_level, need_min)), need_min) for name, _gap, room, need_min, _c in group],
        )
        if not shares:
            dead.add(group[0][0])
            continue
        placed = 0.0
        for name, _gap, _room, need_min, country in group:
            share = _floor2(min(shares.get(name, 0.0), country_room(country) - spent_country.get(country, 0.0)))
            if share <= 0 or share + 1e-9 < need_min:
                if name in shares:
                    dead.add(name)
                continue
            amounts[name] += share
            placed += share
            if country:
                spent_country[country] = spent_country.get(country, 0.0) + share
        if placed <= 0:
            break
        remaining -= placed
    return {name: round(amount, 2) for name, amount in amounts.items() if amount > 0}


def plan_allocations(candidates: list, tracker: CapTracker, budget: float, default_min_amount: float,
                     min_remaining: float = 0.0) -> dict:
    """Répartit `budget` entre les prêts candidats (dans l'ordre du listing)
    et retourne {id: montant}, dans l'ordre d'achat.

    Un prêt est écarté si son loan est inactif, hors bornes de taux, ou si les
    plafonds par pays / par loan sont atteints (les bornes de durée sont
    filtrées par l'appelant). Le montant d'un prêt est borné par sa
    disponibilité, le montant max configuré et la place restante sous les
    plafonds, et doit être >= au montant min configuré (à défaut
    `default_min_amount`).

    Les loans sont servis par "Priorité" croissante (sans priorité en
    dernier) : un niveau reçoit tout ce qu'il peut prendre avant le suivant.
    À priorité égale, les loans ayant un plafond (% max du solde par loan)
    sont servis en premier, selon l'écart entre leur plafond et leur taux
    réel (voir `_level_budget`) : le budget est réparti entre loans pour
    égaliser ces écarts, sans tout investir dans le plus éloigné. Un loan sans
    prêt disponible dans le run n'y participe pas : le budget va aux autres.
    Les loans sans plafond sont servis après avec le solde restant :
    "répartition équivalente" d'abord, puis les autres séquentiellement.

    Au sein d'un loan (et entre loans sans plafond), les meilleurs rendements
    (`yield_rate`, s'il est renseigné) passent d'abord, puis les prêts à la durée la
    plus courte (au jour près) ; "répartition
    équivalente" partage à parts égales entre prêts de même rang, sinon le
    premier prend le maximum possible, puis le suivant, etc. Si le reste
    passait sous le minimum du prêt suivant, l'achat plus court est réduit
    d'autant pour que tout soit placé.

    `min_remaining` > 0 (ex. Swaper) : la plateforme refuse un achat qui laisse
    sur le prêt un reliquat non nul inférieur à ce montant. Un achat qui le
    ferait est porté à tout le prêt si budget, plafonds et montant max le
    permettent, sinon réduit pour laisser `min_remaining`, sinon abandonné.
    Les `min_amount` / `min_remaining` d'un candidat relèvent ces minimums
    pour ce seul prêt."""
    config = tracker.config
    available_by_id = {candidate.id: candidate.available for candidate in candidates}
    min_remaining_by_id = {candidate.id: max(min_remaining, candidate.min_remaining) for candidate in candidates}
    equal_items, greedy_items = [], []
    capped_items: dict = {}
    for candidate in candidates:
        loan = config.loans.get(candidate.loan_name)
        if loan is None or (not candidate.prefiltered and loan.rejection_reason(candidate.rate) is not None):
            continue
        min_amount = max(
            loan.min_amount if loan.min_amount is not None else default_min_amount, candidate.min_amount,
        )
        max_amount = loan.max_amount if loan.max_amount else inf
        country = tracker.country_of(candidate.loan_name)
        cap = min(
            candidate.available, max_amount,
            tracker.loan_room(candidate.loan_name), tracker.country_room(country),
        )
        item = (candidate.id, cap, min_amount, candidate.loan_name, country, _order_key(candidate))
        if tracker.loan_cap_amount(candidate.loan_name) is not None:
            capped_items.setdefault(candidate.loan_name, []).append(item)
        else:
            (equal_items if loan.equal_split else greedy_items).append(item)

    plan = {}
    spent_loan: dict = {}
    spent_country: dict = {}
    remaining = budget

    def commit(item, amount):
        nonlocal remaining
        loan_id, _cap, min_amount, loan_name, country, _term = item
        amount = min(
            amount, remaining,
            tracker.loan_room(loan_name, spent_loan.get(loan_name, 0.0)),
            tracker.country_room(country, spent_country.get(country, 0.0)),
        )
        amount = _floor2(amount)
        available = available_by_id[loan_id]
        min_remaining = min_remaining_by_id[loan_id]
        if min_remaining > 0 and amount > 0 and 0 < available - amount < min_remaining - 1e-9:
            max_amount = config.loans[loan_name].max_amount or inf
            ceiling = min(
                remaining, max_amount,
                tracker.loan_room(loan_name, spent_loan.get(loan_name, 0.0)),
                tracker.country_room(country, spent_country.get(country, 0.0)),
            )
            amount = _floor2(available) if available <= ceiling + 1e-9 else _floor2(available - min_remaining)
        if amount <= 0 or amount < min_amount:
            return
        plan[loan_id] = amount
        remaining -= amount
        spent_loan[loan_name] = spent_loan.get(loan_name, 0.0) + amount
        if country:
            spent_country[country] = spent_country.get(country, 0.0) + amount

    levelled_by_rank: dict = {}
    for name, items in capped_items.items():
        capacity = min(
            # Un reste de prêt sous le minimum ne peut pas être acheté : ne rien lui réserver.
            sum(item[1] for item in items if item[1] >= item[2]),
            tracker.loan_cap_amount(name) - tracker.loan_invested.get(name, 0.0),
        )
        if capacity > 0:
            levelled_by_rank.setdefault(config.loans[name].priority_rank, []).append((
                name, tracker.loan_cap_amount(name) - tracker.loan_invested.get(name, 0.0),
                capacity, min(item[2] for item in items), items[0][4],
            ))

    def fill(items, amount, equal_split):
        """Place jusqu'à `amount` sur `items`, les durées les plus courtes d'abord."""
        items = sorted((item for item in items if item[1] > 0), key=lambda item: item[5])
        groups = (
            [list(group) for _term, group in groupby(items, key=lambda item: item[5])]
            if equal_split else [[item] for item in items]
        )
        placed_before = sum(plan.values())
        for index, group in enumerate(groups):
            left = amount - (sum(plan.values()) - placed_before)
            # Ce que les prêts plus longs devront prendre ne doit pas passer sous leur minimum.
            later = [item[2] for longer in groups[index + 1:] for item in longer if item[1] >= item[2]]
            if later:
                reserve = min(later)
                if 0.005 < left - sum(item[1] for item in group) < reserve and left - reserve >= min(i[2] for i in group):
                    left -= reserve
            if not equal_split:
                commit(group[0], min(group[0][1], left))
                continue
            shares = _split_equally(left, [(i[0], i[1], i[2]) for i in group])
            for item in group:
                if item[0] in shares:
                    commit(item, shares[item[0]])

    def of_rank(items, rank):
        return [item for item in items if config.loans[item[3]].priority_rank == rank]

    ranks = sorted({
        config.loans[item[3]].priority_rank
        for items in (*capped_items.values(), equal_items, greedy_items) for item in items
    })
    for rank in ranks:
        shares = _level_budget(
            levelled_by_rank.get(rank, []), remaining,
            lambda country: tracker.country_room(country, spent_country.get(country, 0.0)),
        )
        for name, amount in shares.items():
            fill(capped_items[name], amount, config.loans[name].equal_split)
        fill(of_rank(equal_items, rank), remaining, True)
        fill(of_rank(greedy_items, rank), remaining, False)

    # Reliquat (montants min, plafonds partagés) : complète les achats prévus plutôt que de le laisser dormir.
    items_by_id = {
        item[0]: item for items in (*capped_items.values(), equal_items, greedy_items) for item in items
    }
    for loan_id in plan:
        _id, cap, _min, loan_name, country, _term = items_by_id[loan_id]
        amount = plan[loan_id] + _floor2(min(
            remaining, cap - plan[loan_id],
            tracker.loan_room(loan_name, spent_loan.get(loan_name, 0.0)),
            tracker.country_room(country, spent_country.get(country, 0.0)),
        ))
        available = available_by_id[loan_id]
        left_min = min_remaining_by_id[loan_id]
        if left_min > 0 and 0 < available - amount < left_min - 1e-9:
            amount = _floor2(available - left_min)
        extra = round(amount - plan[loan_id], 2)
        if extra <= 0:
            continue
        plan[loan_id] = round(amount, 2)
        remaining -= extra
        spent_loan[loan_name] = spent_loan.get(loan_name, 0.0) + extra
        if country:
            spent_country[country] = spent_country.get(country, 0.0) + extra

    return plan


def build_tracker(config: PlatformConfig, balance: float, geo_snapshot: dict | None) -> CapTracker:
    """CapTracker amorcé avec le relevé de "Répartition géographique" (montants
    déjà investis par pays et par loan, tous loans confondus, actifs ou non).

    Budget total = solde disponible `balance` + total investi (somme des
    montants par pays). Pays d'un loan : colonne Pays de la config, à défaut
    le pays unique déduit de la feuille "Répartition géographique". Les noms
    de loans de la feuille géographique sont réalignés sur ceux de la config
    quand ils correspondent."""
    geo_snapshot = geo_snapshot or {}
    country_invested = dict(geo_snapshot.get("country_amounts") or {})

    def aligned(name: str) -> str:
        loan = config.find_loan(name)
        return loan.name if loan else name

    loan_invested = {}
    for name, amount in (geo_snapshot.get("loan_invested") or {}).items():
        key = aligned(name)
        loan_invested[key] = loan_invested.get(key, 0.0) + amount

    loan_countries = {aligned(name): country for name, country in (geo_snapshot.get("loan_countries") or {}).items()}
    for name, loan in config.loans.items():
        if loan.country:
            loan_countries[name] = loan.country

    total_budget = balance + sum(country_invested.values())
    return CapTracker(config, total_budget, country_invested, loan_invested, loan_countries)
