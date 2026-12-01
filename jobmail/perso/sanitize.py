"""Garde-fous sur ce qui est gardé et affiché par le tri perso.

Le modèle peut se tromper ou recopier trop de choses : ces règles s'appliquent après lui,
quoi qu'il réponde.
"""
from __future__ import annotations

import re
from datetime import date

# Vocabulaire médical : un rendez-vous qui en contient est un rendez-vous de santé, et un
# champ qui en contient n'est pas gardé (critère 5 : aucun détail médical).
_MEDICAL = re.compile(
    r"doctolib|maiia|keldoc|m[ée]decin|m[ée]dical|docteur|\bdr\.?\s|\bpr\.?\s|clinique|h[ôo]pital|"
    r"\bchu\b|\bchr\b|cabinet\s+(?:m[ée]d|dentaire|de\s+kin|d'orth|infirm)|dentist|dentaire|"
    r"orthodont|kin[ée]|ost[ée]opath|infirmi|pharmac|laboratoire\s+d'analyses|\blabo\b|"
    r"biolog|radiolog|[ée]chograph|\birm\b|scanner|mammograph|cardio|dermato|gyn[ée]co|"
    r"ophtalmo|\borl\b|psychi|psycholog|p[ée]diatr|oncolog|canc[ée]r|neurolog|urolog|"
    r"gastro|rhumato|endocrin|pneumo|allergo|chirurg|anesth|sage-femme|maternit|vaccin|"
    r"mutuelle|\bcpam\b|ameli|assurance\s+maladie|ordonnance|t[ée]l[ée]consult|"
    r"sant[ée]|patient|\bsoins\b|analyses?\s+(?:de\s+)?sang|bilan\s+sanguin",
    re.IGNORECASE,
)

_AMOUNT = re.compile(
    r"(?:[-+]?\d[\d\s.,]*\s*(?:€|eur\b|euros?\b))|(?:€\s*\d[\d\s.,]*)", re.IGNORECASE
)
_LONG_NUMBER = re.compile(r"\b(?:FR\d{2}[\s\d A-Z]{10,})|\d[\d\s-]{4,}\d", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_DIGITS = re.compile(r"\d")
_SPACES = re.compile(r"\s+")
_TIME = re.compile(r"^([01]?\d|2[0-3])[:hH]([0-5]\d)$")

HEALTH_SUBJECT = "Rendez-vous santé"


def is_medical(*texts: str) -> bool:
    return any(t and _MEDICAL.search(t) for t in texts)


def _clean(text: str, limit: int) -> str:
    text = _EMAIL.sub("", text or "")
    text = _AMOUNT.sub("", text)
    text = _LONG_NUMBER.sub("", text)
    text = _SPACES.sub(" ", text).strip(" -–—:,;·|")
    return text[:limit].strip()


def clean_organisation(name: str) -> str:
    """Nom d'organisme seul : aucun chiffre (numéro de compte, de client, montant)."""
    text = _clean(name, 80)
    text = _DIGITS.sub("", text)
    return _SPACES.sub(" ", text).strip(" -–—:,;·|<>\"'")[:60]


def organisation_from_sender(sender: str) -> str:
    """« Banque X <noreply@banque-x.fr> » → « Banque X » ; à défaut, le domaine."""
    sender = sender or ""
    name = sender.split("<", 1)[0].strip().strip('"')
    if name and "@" not in name:
        return clean_organisation(name)
    match = re.search(r"@([\w.-]+)", sender)
    if not match:
        return ""
    parts = match.group(1).lower().split(".")
    core = parts[-2] if len(parts) >= 2 else parts[0]
    return clean_organisation(core.replace("-", " ").title())


def clean_text(text: str, limit: int = 120) -> str:
    """Objet ou lieu d'un rendez-vous ordinaire : sans montant, numéro long ni adresse mail."""
    return _clean(text, limit)


_DAY_FIRST = re.compile(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})$")


def clean_date(value: str) -> str:
    """AAAA-MM-JJ ; accepte aussi JJ/MM/AAAA, JJ-MM-AAAA (vu avec llama3.1:8b) et JJ.MM.AAAA."""
    value = (value or "").strip()[:10]
    match = _DAY_FIRST.match(value)
    if match:
        day, month, year = match.groups()
        value = f"{year}-{int(month):02d}-{int(day):02d}"
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def clean_time(value: str) -> str:
    match = _TIME.match((value or "").strip())
    if not match:
        return ""
    return f"{int(match.group(1)):02d}:{match.group(2)}"
