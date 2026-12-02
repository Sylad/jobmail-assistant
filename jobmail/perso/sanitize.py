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
    r"doctolib|maiia|keldoc|m[ée]decin|m[ée]dical|docteur|\bdr\.?\s|\bpr\.?\s|clinique|h[ôo]pita|"
    r"hospitali|\bchu\b|\bchr\b|\bchi\b|\behpad\b|\bsamu\b|urgences|"
    r"cabinet\s+(?:m[ée]d|dentaire|de\s+kin|d'orth|infirm|de\s+radio)|dentist|dentaire|"
    r"orthodont|kin[ée]|ost[ée]opath|infirmi|pharmac|laboratoire|\blabo\b|"
    r"biolog|radiolog|radiograph|\bradio\b|imagerie|[ée]chograph|\birm\b|scanner|mammograph|"
    r"cardio|dermato|gyn[ée]co|ophtalmo|\borl\b|psychi|psycholog|psychoth[ée]rap|p[ée]diatr|"
    r"oncolog|canc[ée]r|neurolog|urolog|gastro|rhumato|endocrin|pneumo|allergo|chirurg|anesth|"
    r"op[ée]ratoire|sage-femme|maternit|vaccin|orthophon|orthopt|podolog|p[ée]dicure|"
    r"audioproth|opticien|di[ée]t[ée]ti|nutritionni|"
    r"mutuelle|\bcpam\b|ameli|assurance\s+maladie|ordonnance|t[ée]l[ée]consult|"
    r"sant[ée]|patient|\bsoins\b|analyses?\s+(?:de\s+)?sang|bilan\s+sanguin|prise\s+de\s+sang|"
    r"r[ée]sultats?\s+d.{0,3}(?:examens?|analyses?)|examens?\s+(?:m[ée]dic|biolog|sanguin|radio)",
    re.IGNORECASE,
)

# Montants : avec une devise avant ou après (« 15 000 € », « EUR 2500 », « 2500 euros »).
_AMOUNT = re.compile(
    r"(?:[-+]?\d[\d\s.,]*\s*(?:€|eur\b|euros?\b))|(?:(?:€|\beur(?:os?)?\b)\s*[-+]?\d[\d\s.,]*)",
    re.IGNORECASE,
)
# Un nombre après un mot d'argent, avec ou sans mot de liaison (« prêt de 15000 », « Montant
# 999,99 », « Mensualité 350 », « Facture 89.90 ») : le mot reste, le nombre et la liaison
# partent. Une heure (« 14h30 », « 14 h »), une date (« 12/12/2026 », « du 12 décembre ») et un
# numéro de rue (« 12 rue… ») restent.
_MONTHS = (
    r"(?:janv(?:ier)?|f[ée]vr(?:ier)?|mars|avr(?:il)?|mai|juin|juil(?:let)?|ao[uû]t|"
    r"sept(?:embre|\.)|oct(?:obre)?|nov(?:embre)?|d[ée]c(?:embre)?)(?!\w)"
)
_MONEY_WORD = re.compile(
    r"(\b(?:montants?|soldes?|sommes?|prix|total|totaux|co[uû]ts?|mensualit[ée]s?|[ée]ch[ée]ances?|"
    r"pr[êe]ts?|cr[ée]dits?|emprunts?|financements?|capital|versements?|virements?|paiements?|"
    r"remboursements?|d[ée]couverts?|frais|loyers?|allocations?|indemnit[ée]s?|factures?|"
    r"pr[ée]l[èe]vements?|cotisations?|acomptes?|arri[ée]r[ée]s?|impay[ée]s?|salaires?|primes?|"
    r"tarifs?|devis|r[èe]glements?|avoirs?|dettes?|[ée]pargne|apports?|honoraires|pensions?|"
    r"rentes?|retraits?|d[ée]p[ôo]ts?|cautions?|redevances?|int[ée]r[êe]ts?|d[ée]bits?|budgets?|"
    r"plafonds?|taxes?|imp[ôo]ts?|amendes?|p[ée]nalit[ée]s?|agios|charges|d[ûu]s?)\b)"
    r"\s*(?:(?:de|du|d['’]un|d['’]une|:|=|à|a|n°)\s*)?"
    r"[-+]?\d+(?:[\s.]\d{3})*(?:[.,]\d{1,2})?"
    r"(?![\d/hH:]|[.,-]\d|\s*(?:h\b|heures?\b|er\b|(?:" + _MONTHS + r")|"
    r"(?:bis|ter)\b|,?\s*(?:rue|avenue|av\.|boulevard|bd|place|chemin|all[ée]e|impasse|route|quai|cours)\b))|"
    r"(?<=\s)[-+]?\d+(?:[\s.]\d{3})*,\d{2}\b",
    re.IGNORECASE,
)
# Identifiant après son mot (« Compte 12345 », « contrat n° AB-778 », « réf. 99A12 ») : un
# mot qui contient un chiffre, ou une suite de tels mots ; une heure (« 14h30 », « 14:30 ») reste.
_ID_WORD = re.compile(
    r"(\b(?:comptes?|contrats?|dossiers?|clients?|iban|bic|cartes?|r[ée]f[ée]rences?|r[ée]f\.?|"
    r"n°|num[ée]ros?|no\.|polices?|adh[ée]rents?|soci[ée]taires?|identifiants?|livrets?|"
    r"pr[êe]ts?|cr[ée]dits?)"
    r"(?:\s*(?:n°|no\.?|num[ée]ro|:|#)\s*|\s+))(?!\d{1,2}\s?(?:[hH]|:\d{2})(?:\s?\d{2})?\b)"
    r"[\w-]*\d[\w-]*(?:\s+[\w-]*\d[\w-]*)*",
    re.IGNORECASE,
)
# IBAN français (FR + 25 caractères, par groupes de 4 ou d'un seul tenant) : le motif s'arrête
# à l'IBAN, la suite du texte reste (« … 189 AGENCE PARIS » garde « AGENCE PARIS »).
_IBAN = re.compile(r"\bFR\d{2}(?:\s?[0-9A-Z]{4}){5}\s?[0-9A-Z]{3}\b|\bFR\d{25}\b", re.IGNORECASE)
# Suite de chiffres longue (numéro de compte, de carte, de téléphone…).
_LONG_NUMBER = re.compile(r"\d[\d\s-]{4,}\d")
# Pour un objet : tout nombre de 4 chiffres ou plus, ou par milliers (« 15 000 »).
_NUM_DATE = re.compile(r"\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b")
_BIG_NUMBER = re.compile(r"\b\d{1,3}(?:[\s.,]\d{3})+\b|\b\d{4,}\b")
_ORPHAN = re.compile(r"(?<!\w)(?:n°|no\.)\s*(?=[^\w\s]|$)", re.IGNORECASE)
_TRAILING_LINK = re.compile(r"\s+(?:de|du|d['’]un|d['’]une|à|n°)$", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_DIGITS = re.compile(r"\d")
_SPACES = re.compile(r"\s+")
_TIME = re.compile(r"^([01]?\d|2[0-3])[:hH]([0-5]\d)$")

HEALTH_SUBJECT = "Rendez-vous santé"


def is_medical(*texts: str) -> bool:
    return any(t and _MEDICAL.search(t) for t in texts)


def _clean(text: str, limit: int, *, strict: bool = False) -> str:
    """`strict` (objet d'un rendez-vous) : retire aussi tout nombre de 4 chiffres ou plus ;
    sans lui (lieu), un code postal ou un numéro de rue reste."""
    text = _EMAIL.sub("", text or "")
    text = _IBAN.sub("", text)
    text = _AMOUNT.sub("", text)
    text = _MONEY_WORD.sub(lambda m: m.group(1) or "", text)
    text = _ID_WORD.sub(lambda m: m.group(1), text)
    text = _LONG_NUMBER.sub("", text)
    if strict:
        text = _NUM_DATE.sub("", text)  # la date est affichée à part
        text = _BIG_NUMBER.sub("", text)
    text = _SPACES.sub(" ", text).strip(" -–—:,;·|")
    text = _ORPHAN.sub("", text)  # « n° » dont le numéro est parti
    text = re.sub(r"\s+([,.)])", r"\1", text)
    text = _SPACES.sub(" ", text).strip(" -–—:,;·|")
    text = _TRAILING_LINK.sub("", text)  # « prêt de » : le montant est parti
    return text[:limit].strip(" -–—:,;·|")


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
    """Lieu d'un rendez-vous : sans montant, numéro de compte, IBAN ni adresse mail ; le code
    postal et le numéro de rue restent."""
    return _clean(text, limit)


def clean_subject(text: str, limit: int = 120) -> str:
    """Objet d'un rendez-vous : sans montant, aucun nombre de 4 chiffres ou plus, aucun
    numéro de compte, de contrat ni IBAN (critère 4)."""
    return _clean(text, limit, strict=True)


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


# Organismes nommés par Sylvain (note du lot L25, 01-12) : leur nom affiché est fixé ici,
# quoi que recopie le modèle, et leurs avis sont reconnus même si le modèle les classe
# « autre ». Motifs cherchés dans l'expéditeur (nom et domaine) et le nom donné par le modèle.
KNOWN_ORGANISATIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("La Banque Postale", re.compile(r"banque[\s-]*postale|labanquepostale", re.IGNORECASE)),
    ("Sofinco", re.compile(r"sofinco", re.IGNORECASE)),
    ("Cofidis", re.compile(r"cofidis", re.IGNORECASE)),
    ("Floa", re.compile(r"\bfloa(?:\s*bank)?\b|floabank", re.IGNORECASE)),
    ("Carrefour Banque", re.compile(r"carrefour[\s.-]*banque|banque[\s.-]*carrefour", re.IGNORECASE)),
    ("France Travail", re.compile(r"france[\s-]*travail|francetravail|p[ôo]le[\s-]*emploi", re.IGNORECASE)),
)
# Organismes qui versent de l'argent (seuls leurs avis sont des virements) et organismes de
# crédit, dont un avis de paiement est une échéance ou un prélèvement, jamais un virement (L26).
PAYERS = frozenset({"France Travail"})
CREDITORS = frozenset({"Sofinco", "Cofidis", "Floa", "Carrefour Banque"})

# Sujet d'un avis de relevé, et d'un avis de paiement ou de virement.
_STATEMENT_SUBJECT = re.compile(
    r"relev[ée]|e-relev|r[ée]capitulatif|document.{0,40}disponible|disponible.{0,40}document",
    re.IGNORECASE,
)
_PAYMENT_SUBJECT = re.compile(r"avis\s+de\s+(?:paiement|virement)|virement|paiement|versement", re.IGNORECASE)
_PAID = re.compile(
    r"a\s+[ée]t[ée]\s+(?:effectu|vers|vir|r[ée]gl|pay)|avons\s+(?:effectu|vers|vir|proc[ée]d)|"
    r"virement\s+(?:effectu|re[çc]u)|paiement\s+effectu",
    re.IGNORECASE,
)
_DEBIT_SUBJECT = re.compile(r"[ée]ch[ée]ance|pr[ée]l[èe]vement|mensualit[ée]", re.IGNORECASE)
# Mail commercial : un « rendez-vous » qu'il contient n'en est pas un (L26). Sujet de
# promotion, ou lien de désinscription d'une liste de diffusion.
_COMMERCIAL_SUBJECT = re.compile(
    r"promo|soldes|offres?\s+(?:sp[ée]ciale|exclusive|limit[ée]e|du\s+moment)|\d+\s*%|"
    r"r[ée]duction|bon\s+plan|newsletter|webinai?re|jeu[\s-]+concours|gagnez|profitez|"
    r"d[ée]couvrez|black\s+friday|vente\s+priv[ée]e|prenez\s+rendez-vous|en\s+magasin",
    re.IGNORECASE,
)
_UNSUBSCRIBE = re.compile(
    r"d[ée]sinscri|d[ée]sabonn|unsubscribe|ne\s+plus\s+recevoir|liste\s+de\s+diffusion|"
    r"communications?\s+commerciales?",
    re.IGNORECASE,
)
_ANNOUNCED = re.compile(r"sera\s+(?:effectu|vers|vir|cr[ée]dit)|interviendra|prochain|[àa]\s+venir", re.IGNORECASE)


def known_organisation(*texts: str) -> str:
    """Nom fixé d'un organisme nommé (« La Banque Postale »…), ou vide."""
    for name, pattern in KNOWN_ORGANISATIONS:
        if any(t and pattern.search(t) for t in texts):
            return name
    return ""


def looks_like_statement(subject: str) -> bool:
    return bool(_STATEMENT_SUBJECT.search(subject or ""))


def looks_like_payment(subject: str) -> bool:
    return bool(_PAYMENT_SUBJECT.search(subject or ""))


def looks_like_debit(subject: str) -> bool:
    """Échéance, prélèvement ou mensualité : de l'argent qui part."""
    return bool(_DEBIT_SUBJECT.search(subject or ""))


def looks_commercial(subject: str, body: str = "") -> bool:
    """Publicité ou lettre d'information : sujet de promotion, ou corps avec un lien de
    désinscription."""
    return bool(_COMMERCIAL_SUBJECT.search(subject or "") or _UNSUBSCRIBE.search(body or ""))


def payment_state(model_state: str, text: str, payment_day: str, mail_day: str) -> str:
    """« reçu » ou « annoncé » : l'avis du modèle, à défaut le texte du mail, à défaut la date
    du virement comparée à celle du mail ; « annoncé » si rien ne tranche."""
    if model_state == "recu":
        return "reçu"
    if model_state == "annonce":
        return "annoncé"
    if _PAID.search(text or ""):
        return "reçu"
    if _ANNOUNCED.search(text or ""):
        return "annoncé"
    if payment_day and mail_day and payment_day <= mail_day[:10]:
        return "reçu"
    return "annoncé"
