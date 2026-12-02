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

CATEGORIES = ("rendez_vous", "releve", "virement", "echeance", "autre")
VIREMENT_STATES = ("recu", "annonce")
CLOUD_PROVIDERS = frozenset({"claude", "openai"})


class CloudProviderRefused(RuntimeError):
    """Le tri perso n'envoie jamais un mail à un fournisseur en ligne."""


class ClassifierUnavailable(RuntimeError):
    """L'IA locale n'a pas répondu : le tri s'arrête sans avancer son curseur.

    Le message est une phrase française finie par un point ; `kind` choisit le remède
    affiché (« ollama » : démarrer Ollama ; « modele » : installer le modèle) ; `detail`
    garde le texte technique, affiché en petit."""

    def __init__(self, message: str, *, kind: str = "ollama", detail: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


class MailUnreadable(RuntimeError):
    """Ollama répond, mais pas sur CE mail (réponse illisible, délai dépassé) : le mail est
    compté en échec et le tri passe aux suivants ; au bout de quelques tris, il est sauté."""


@dataclass(slots=True)
class Classification:
    categorie: str = "autre"  # rendez_vous | releve | virement | echeance | autre
    sante: bool = False
    organisme: str = ""
    objet: str = ""
    date: str = ""  # AAAA-MM-JJ
    heure: str = ""  # HH:MM
    lieu: str = ""
    virement: str = ""  # recu | annonce | "" (catégorie virement seulement)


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
        "virement": {"type": "string", "enum": ["recu", "annonce", ""]},
    },
    "required": ["categorie", "sante", "organisme", "objet", "date", "heure", "lieu", "virement"],
}

PROMPT = """Tu tries le courrier personnel d'un particulier. Réponds UNIQUEMENT par un objet JSON.

Catégories :
- "rendez_vous" : le mail fixe, confirme ou rappelle un rendez-vous à une date précise
  (médecin, administration, garage, banque, entretien…). Pas une publicité ni un webinaire :
  un mail commercial qui invite à « prendre rendez-vous » ou à « rendez-vous en magasin »
  est "autre".
- "releve" : une banque ou un organisme de crédit prévient qu'un relevé, un e-relevé,
  un récapitulatif ou un document de compte est disponible. Par exemple La Banque Postale
  (compte courant, livret A, LDD, CEL, PEL), Sofinco, Cofidis, Floa, Carrefour Banque.
- "virement" : un organisme annonce un paiement ou un virement en votre faveur (de l'argent
  REÇU), par exemple l'avis de paiement ou l'avis de virement de France Travail (ex-Pôle emploi).
- "echeance" : un organisme de crédit (Sofinco, Cofidis, Floa, Carrefour Banque…) annonce une
  échéance, une mensualité ou un prélèvement sur votre compte (de l'argent qui PART). Ce n'est
  jamais un "virement".
- "autre" : tout le reste (publicité, newsletter, facture, offre d'emploi, conversation…).
  Une offre commerciale de ces organismes (prêt, carte, promotion) est "autre".

Champs :
- "sante" : true si le mail touche à la santé (médecin, soins, laboratoire, mutuelle, Doctolib…).
- "organisme" : nom de la banque, de l'organisme ou de l'interlocuteur, SANS numéro.
- "objet" : l'objet du rendez-vous en quelques mots ("" pour un relevé).
- "date" : date du rendez-vous au format AAAA-MM-JJ ("" si inconnue). Le mail a été reçu
  le {received} : sers-t'en pour une date relative ("demain", "jeudi 4").
- "heure" : heure de début au format HH:MM, heure de Paris ("" si inconnue).
- "lieu" : adresse ou lieu du rendez-vous ("" si absent ou en visio).
- "virement" : pour un virement, "recu" s'il a été fait, "annonce" s'il est à venir ;
  "" sinon. Pour un virement, "date" est la date du virement ; pour une échéance, la date
  du prélèvement.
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
        url = f"{self._base_url}/api/generate"
        try:
            resp = httpx.post(
                url,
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
        except httpx.ReadTimeout as exc:
            raise MailUnreadable("délai de réponse dépassé") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 404:
                raise ClassifierUnavailable(
                    f"Ollama ne trouve pas le modèle {self._model}.", kind="modele", detail=str(exc)
                ) from exc
            raise ClassifierUnavailable(
                f"Ollama a répondu par une erreur (code {status}).", detail=str(exc)
            ) from exc
        except httpx.HTTPError as exc:
            raise ClassifierUnavailable(
                f"Ollama ne répond pas sur {self._base_url}.", detail=str(exc) or type(exc).__name__
            ) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise MailUnreadable("réponse illisible") from exc
        if not isinstance(payload, dict):
            raise MailUnreadable("réponse qui n'est pas un objet JSON")
        categorie = str(payload.get("categorie") or "autre")
        return Classification(
            categorie=categorie if categorie in CATEGORIES else "autre",
            sante=bool(payload.get("sante", False)),
            organisme=str(payload.get("organisme") or ""),
            objet=str(payload.get("objet") or ""),
            date=str(payload.get("date") or ""),
            heure=str(payload.get("heure") or ""),
            lieu=str(payload.get("lieu") or ""),
            virement=str(payload.get("virement") or ""),
        )


def _received_label(value: datetime) -> str:
    return value.strftime("%A %d %B %Y").lower() + f" ({value.date().isoformat()})"


_MOCK_RDV = re.compile(r"rendez-vous|\brdv\b", re.IGNORECASE)
_MOCK_RELEVE = re.compile(r"relev[ée]|r[ée]capitulatif|document.{0,20}disponible", re.IGNORECASE)
_MOCK_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\D{1,6}(\d{1,2})[h:](\d{2}))?")
_MOCK_VIREMENT = re.compile(r"avis de (?:paiement|virement)|virement|paiement", re.IGNORECASE)
_MOCK_ECHEANCE = re.compile(r"[ée]ch[ée]ance|pr[ée]l[èe]vement|mensualit[ée]", re.IGNORECASE)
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
        for pattern, categorie in ((_MOCK_ECHEANCE, "echeance"), (_MOCK_VIREMENT, "virement")):
            if pattern.search(email.subject):
                found = _MOCK_DATE.search(text)
                day = ""
                if found:
                    d, m, y = found.groups()[:3]
                    day = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
                return Classification(categorie=categorie, sante=sante, date=day)
        return Classification()
