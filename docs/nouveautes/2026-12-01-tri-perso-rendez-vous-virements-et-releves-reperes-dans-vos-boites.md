---
title: "Tri perso : rendez-vous, virements et relevés repérés dans vos boîtes"
date: 2026-12-01
created: 2026-12-01T21:56+01:00
lots: [L25]
captures:
  - { file: captures/L25-tri-perso-virements-telephone.png, alt: "Page Tri perso au téléphone : section Virements avec « Virement France Travail annoncé pour le jeudi 3 décembre 2026 », section Relevés disponibles avec La Banque Postale et Sofinco, et en bas le message « Virement France Travail du mardi 1er décembre 2026 marqué comme traité » avec les boutons Annuler et Fermer" }
---
Une nouvelle page, « Tri perso », liste ce que l'IA locale repère dans vos boîtes Thunderbird : les rendez-vous, les avis de virement de France Travail et les relevés disponibles de La Banque Postale, Sofinco, Cofidis, Floa et Carrefour Banque. Aucun mail ne part en ligne, et aucun montant ni numéro de compte n'est gardé.

- Chaque rendez-vous daté donne un fichier agenda (.ics) à ouvrir dans Google Agenda ; la date affiche le jour de la semaine.
- Un rendez-vous de santé n'affiche que sa date, son heure et une adresse : ni motif, ni praticien, ni établissement.
- Un virement s'affiche « reçu le » ou « annoncé pour le » avec sa date, sans le montant.
- Après « Marquer comme traité », la page reste à sa place, passe à l'élément suivant et confirme l'action, avec un bouton Annuler.
- Si Ollama ne répond pas, la page le dit et donne la commande pour le démarrer. Un mail que l'IA n'arrive pas à lire est sauté au bout de trois essais et signalé, sans bloquer les tris suivants.
- La lancer depuis le dossier de JobMail : `.venv/bin/python -m jobmail perso`.
