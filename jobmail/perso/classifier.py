"""Classification des mails du tri perso, par l'IA locale seulement (critère 2).

`get_perso_classifier` refuse tout fournisseur en ligne : le tri perso lit des mails
privés (banque, santé, rendez-vous), qui ne quittent jamais la machine.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime

import httpx

from ..config import Settings
from ..models import RawEmail

logger = logging.getLogger(__name__)

CATEGORIES = ("rendez_vous", "releve", "autre")
CLOUD_PROVIDERS = frozenset({"claude", "openai"})


class CloudProviderRefused(RuntimeError):
    """Le tri perso n'envoie jamais un mail à un fournisseur en ligne."""


class ClassifierUnavailable(RuntimeError):
    """L'IA locale n'a pas répondu : le tri s'arrête sans avancer son curseur."""


@dataclass(slots=True)
class Classification:
    categorie: str = "autre"  # rendez_vous | releve | autre
    sante: bool = False
    organisme: str = ""
    objet: str = ""
    date: str = ""  # AAAA-MM-JJ
    heure: str = ""  # HH:MM
    lieu: str = ""


class PersoClassifier:
    label = ""

    def classify(self, email: RawEmail) -> Classification:  # pragma: no cover - interface
        raise NotImplementedError


SCHEMA = {
    "type": "object",
    "properties": {
        "categorie": {"type": "string", "enum": list(CATEGORIES)},
        "sante": {"type": "boolean"},
        "organisme": {"type": "string"},
        "objet": {"type": "string"},
        "date": {"type": "string"},
        "heure": {"type": "string"},
        "lieu": {"type": "string"},
    },
    "required": ["categorie", "sante", "organisme", "objet", "date", "heure", "lieu"],
}

PROMPT = """Tu tries le courrier personnel d'un particulier. Réponds UNIQUEMENT par un objet JSON.

Catégories :
- "rendez_vous" : le mail fixe, confirme ou rappelle un rendez-vous à une date précise
  (médecin, administration, garage, banque, entretien…). Pas une publicité ni un webinaire.
- "releve" : une banque ou un organisme de crédit prévient qu'un relevé, un e-relevé,
  un récapitulatif ou un document de compte est disponible.
- "autre" : tout le reste (publicité, newsletter, facture, offre d'emploi, conversation…).

Champs :
- "sante" : true si le mail touche à la santé (médecin, soins, laboratoire, mutuelle, Doctolib…).
- "organisme" : nom de la banque, de l'organisme ou de l'interlocuteur, SANS numéro.
- "objet" : l'objet du rendez-vous en quelques mots ("" pour un relevé).
- "date" : date du rendez-vous au format AAAA-MM-JJ ("" si inconnue). Le mail a été reçu
  le {received} : sers-t'en pour une date relative ("demain", "jeudi 4").
- "heure" : heure de début au format HH:MM, heure de Paris ("" si inconnue).
- "lieu" : adresse ou lieu du rendez-vous ("" si absent ou en visio).
Ne recopie jamais un montant, un solde, un numéro de compte, d'IBAN ou de carte.
Pour un mail de santé, ne recopie aucun motif ni aucun détail médical.

Mail :
De : {sender}
Sujet : {subject}
---
{body}
"""


def get_perso_classifier(settings: Settings) -> PersoClassifier:
    provider = settings.llm_provider
    if provider in CLOUD_PROVIDERS:
        raise CloudProviderRefused(
            f"Le tri perso n'utilise que l'IA locale Ollama ; LLM_PROVIDER={provider} est refusé "
            "(aucun mail personnel ne part vers un service en ligne)."
        )
    if provider == "ollama":
        return OllamaPersoClassifier(settings)
    if provider == "mock":
        return MockPersoClassifier()
    raise CloudProviderRefused(f"Fournisseur inconnu pour le tri perso : {provider!r}.")


class OllamaPersoClassifier(PersoClassifier):
    def __init__(self, settings: Settings) -> None:
        self._base_url = settings.ollama_base_url.rstrip("/")
        self._model = settings.ollama_model
        self.label = f"Ollama · {self._model}"

    def available(self) -> bool:
        try:
            httpx.get(f"{self._base_url}/api/tags", timeout=3).raise_for_status()
        except httpx.HTTPError:
            return False
        return True

    def classify(self, email: RawEmail) -> Classification:
        prompt = PROMPT.format(
            received=_received_label(email.received_at),
            sender=email.sender[:200],
            subject=email.subject[:300],
            body=(email.body_text or "")[:3000],
        )
        try:
            resp = httpx.post(
                f"{self._base_url}/api/generate",
                json={
                    "model": self._model,
                    "prompt": prompt,
                    "stream": False,
                    "format": SCHEMA,
                    "think": False,
                    "keep_alive": "10m",
                    "options": {"temperature": 0, "num_predict": 400},
                },
                timeout=180,
            )
            resp.raise_for_status()
            payload = json.loads(resp.json().get("response", "{}"))
        except (httpx.HTTPError, json.JSONDecodeError, ValueError) as exc:
            raise ClassifierUnavailable(f"Ollama n'a pas répondu correctement : {exc}") from exc
        if not isinstance(payload, dict):
            raise ClassifierUnavailable("Ollama a répondu autre chose qu'un objet JSON.")
        categorie = str(payload.get("categorie") or "autre")
        return Classification(
            categorie=categorie if categorie in CATEGORIES else "autre",
            sante=bool(payload.get("sante", False)),
            organisme=str(payload.get("organisme") or ""),
            objet=str(payload.get("objet") or ""),
            date=str(payload.get("date") or ""),
            heure=str(payload.get("heure") or ""),
            lieu=str(payload.get("lieu") or ""),
        )


def _received_label(value: datetime) -> str:
    return value.strftime("%A %d %B %Y").lower() + f" ({value.date().isoformat()})"


_MOCK_RDV = re.compile(r"rendez-vous|\brdv\b", re.IGNORECASE)
_MOCK_RELEVE = re.compile(r"relev[ée]|r[ée]capitulatif|document.{0,20}disponible", re.IGNORECASE)
_MOCK_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\D{1,6}(\d{1,2})[h:](\d{2}))?")
_MOCK_PLACE = re.compile(r"(?:adresse|lieu)\s*:\s*([^\n]+)", re.IGNORECASE)


class MockPersoClassifier(PersoClassifier):
    """Classifieur de démonstration et de test (LLM_PROVIDER=mock) : quelques règles fixes,
    aucun appel réseau."""

    label = "démonstration (sans IA)"

    def classify(self, email: RawEmail) -> Classification:
        text = f"{email.subject}\n{email.body_text}"
        sante = bool(re.search(r"doctolib|m[ée]decin|docteur|cabinet m[ée]dical", text, re.IGNORECASE))
        if _MOCK_RDV.search(email.subject):
            found = _MOCK_DATE.search(text)
            day = time = ""
            if found:
                d, m, y, hh, mm = found.groups()
                day = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
                time = f"{int(hh):02d}:{mm}" if hh else ""
            place = _MOCK_PLACE.search(email.body_text or "")
            return Classification(
                categorie="rendez_vous", sante=sante, organisme="",
                objet=email.subject, date=day, heure=time,
                lieu=place.group(1).strip() if place else "",
            )
        if _MOCK_RELEVE.search(email.subject):
            return Classification(categorie="releve", sante=sante)
        return Classification()
