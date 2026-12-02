# JobMail Assistant

[![Built with Claude Code](https://img.shields.io/badge/Built%20with-Claude%20Code-D97757?logo=anthropic&logoColor=white)](https://claude.com/claude-code)
[![Coded with Codex](https://img.shields.io/badge/Coded%20with-Codex-111827?logo=openai&logoColor=white)](https://openai.com/codex)
[![Prompts by ChatGPT](https://img.shields.io/badge/Prompts%20by-ChatGPT-10A37F?logo=openai&logoColor=white)](https://chat.openai.com)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Vue 3](https://img.shields.io/badge/Vue-3-42B883?logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![TypeScript](https://img.shields.io/badge/TypeScript-6-3178C6?logo=typescript&logoColor=white)](https://www.typescriptlang.org)
[![Vite](https://img.shields.io/badge/Vite-6-646CFF?logo=vite&logoColor=white)](https://vite.dev)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind-4-06B6D4?logo=tailwindcss&logoColor=white)](https://tailwindcss.com)
[![shadcn-vue style](https://img.shields.io/badge/UI-shadcn--vue%20style-111827?logo=shadcnui&logoColor=white)](https://www.shadcn-vue.com)
[![Reka UI](https://img.shields.io/badge/Reka%20UI-accessible%20primitives-7C3AED)](https://reka-ui.com)
[![SQLite](https://img.shields.io/badge/SQLite-local-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org)
[![Ollama](https://img.shields.io/badge/Ollama-llama3.1%3A8b-000000?logo=ollama&logoColor=white)](https://ollama.com)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Local, privacy-first triage of job-recruitment emails.
Reads your mailbox (IMAP or Thunderbird MBOX), filters **locally**, and only sends
**job-related** emails to an LLM (Ollama / Claude / OpenAI) for structured extraction.

Since 2026-06-09, JobMail can also talk to Thunderbird through a local
WebExtension bridge. Thunderbird reads and moves messages through its own API;
JobMail keeps the local filtering, extraction and cleaner decisions.

**Prompts and feature framing generated with [ChatGPT](https://chat.openai.com);
implementation pair-programmed with [Claude Code](https://claude.com/claude-code)
and [OpenAI Codex](https://openai.com/codex).**

> **Privacy invariant** — the full mailbox is **never** sent to a cloud API. A 100% local
> keyword filter runs first; only mails that pass it ever reach an LLM. Verified by
> [`tests/test_pipeline_privacy.py`](tests/test_pipeline_privacy.py).

## What it does

JobMail Assistant has two complementary workflows:

1. **Job-offer triage** — reads mails from IMAP or Thunderbird MBOX, classifies
   them locally, sends only job-related mails to the selected LLM provider, then
   stores structured offers in SQLite.
2. **Nettoyeur de boîte** (mailbox cleaner) — scans old newsletters/promotional mails in dry-run,
   displays a reviewable report, then moves explicitly confirmed selections to a
   quarantine/trash folder without permanent deletion.
3. **Tri perso** (personal sort, `/tri-perso`) — reads the same local Thunderbird
   mailboxes and lets the **local** Ollama model spot appointments and « statement
   available » mails from banks and credit bodies (see [Tri perso](#tri-perso)).

Main capabilities:

- IMAP fetcher (`.env` driven) and Thunderbird MBOX reader with incremental offsets.
- Local rule-based job filter (FR + EN keywords + target stack:
  Java/GeoServer/OpenLayers/K8s/PostGIS/Spring/Docker…).
- Pluggable LLM providers: `mock` (default, offline), `ollama` (local), `claude`, `openai`.
- Dry-run mode: reads and classifies locally, with no LLM provider instantiation.
- SQLite storage: a single local DB file, no external server.
- FastAPI/Jinja dashboard with a Vue 3 mini-app for interactive cleaner workflows.
- CLI: `jobmail fetch | dry-run | watch | extract | serve | seed | classify | perso`.

## How it works

```
IMAP / Thunderbird MBOX
          │
          ▼
mail parser + body normalizer
          │
          ▼
local privacy filter ──────► not job-related ──────► stored locally, no LLM call
          │
          ▼
job-related only
          │
          ▼
LLM extractor (mock / Ollama / Claude / OpenAI)
          │
          ▼
SQLite offers + FastAPI dashboard
```

Cleaner actions follow a separate path:

```
Thunderbird MBOX / IMAP / parsed jobs
          │
          ▼
dry-run scan with age, regex and safety checks
          │
          ▼
review report + selected candidates
          │
          ▼
explicit confirmation
          │
          ▼
move to Thunderbird Trash or IMAP ToDelete, never permanent delete
```

Preferred Thunderbird bridge path:

```
Thunderbird WebExtension
          │
          ├── selected / unread mails
          │        ▼
          │   POST /api/thunderbird/import
          │        ▼
          │   local JobMail pipeline + SQLite
          │
          └── cleaner move request
                   ▲
                   │ GET /api/thunderbird/cleaner/latest-request
                   │
JobMail cleaner dry-run report ───────► extension resolves Message-Id
                                           │
                                           ▼
                                   Thunderbird API trash move
```

The bridge exists because rewriting Thunderbird MBOX files while Thunderbird is
open is fragile. The safer split is: JobMail decides, Thunderbird executes.

## Web UI

- `/` shows extracted job offers, filters by status/technology/sender/score, and
  lets offers be marked `new`, `interesting`, `ignored`, or `replied`.
- `/offers/{id}` opens the extracted offer details and links back to the original
  job URL when one was found in the mail.
- `/cleaner` scans old promotional mails from Thunderbird MBOX or IMAP.
- `/cleaner/jobs` lists already parsed low-value job mails that can be moved out
  after review.
- `/cleaner/duplicates` detects Orange-to-Gmail forwarded duplicates by
  `Message-Id` and proposes only the redundant Orange copies.
- `/tri-perso` (Tri perso) lists the appointments and bank statements found by
  `jobmail perso` (see [Tri perso](#tri-perso)), each with « Marquer comme traité ».
- `/nouveautes` (Nouveautés) is the changelog of what changed on screen, most
  recent first, with captures. A badge on the « Nouveautés » link counts the
  entries not seen yet (memory in the browser's `localStorage`, key
  `jobmail.news.seen-v1`); each entry has a « Copier le lien » button
  (`/nouveautes#<slug>`).

- `/plan-de-travail` (Plan de travail) shows what is in progress, planned and
  recently delivered (the 8 most recent), read on each request from
  `.cadence/raf.yaml` (the [cadence](https://github.com/Sylad/cadence) plan).
  Only an allow-list is rendered: the lot's **public title**, its state, its
  delivery date and its number of steps done — never notes, review verdicts,
  reasons, raw titles or step titles. A lot appears only if it is
  `visible: true`, not dropped, and has a public title: its `public:` field (one
  line of reader-facing French, ≤ 80 characters, no `/`, file name or lot id),
  otherwise — for delivered lots only — the title of its Nouveautés entry;
  « Revue … » lots need an explicit `public:`. A missing or unreadable plan shows
  an error message, not an empty page. (The Docker image does not ship the plan:
  the page then says « Le plan de travail n'est pas disponible dans cette
  installation. »)

Both pages are linked from the sidebar and, under 900 px, from the top bar of
every page (including the dashboard `/`).

### Adding a Nouveautés entry

Entries live in `docs/nouveautes/*.md` (captures in `docs/nouveautes/captures/`),
written with [cadence](https://github.com/Sylad/cadence): `cadence news new L6`.
Captures must show no real e-mail, sender, company or offer (empty demo instance
or synthetic data only). Then compile and **commit** the result:

```bash
scripts/build-news.sh   # cadence news build → jobmail/web/static/nouveautes-data/
```

The compiled JSON and captures are versioned, so a fresh clone runs without the
cadence CLI. `pytest` fails when the committed build no longer matches
`docs/nouveautes/` (the exact comparison is skipped when cadence is not installed).

The dashboard keeps FastAPI/Jinja for simple server-rendered pages. The cleaner
is now a focused Vue 3 + TypeScript mini-app mounted inside that shell: source
selection, saved regex rules, progressive scan feedback, cancellation, reports,
move progress, sender include/exclude controls, and candidate selection all run
client-side.

## Install — Windows

Requires **Python 3.12+**. Open *PowerShell* in the project directory.

```powershell
# 1. virtualenv
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. base install (mock extractor only, no API needed)
pip install -e .

# 3. optional providers
pip install -e ".[claude]"   # Anthropic Claude
pip install -e ".[openai]"   # OpenAI (stub for now)
# Ollama needs no extra Python deps — only the Ollama server running on localhost.

# 4. dev tools (tests, lint)
pip install -e ".[dev]"
```

If `Activate.ps1` is blocked:
```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

## Configuration

Copy `.env.example` → `.env` and fill what you need.

```dotenv
# Leave IMAP_HOST empty to disable IMAP and use mock data
IMAP_HOST=imap.example.com
IMAP_USER=you@example.com
IMAP_PASSWORD=app-specific-password   # Gmail: app password; Outlook: app password
IMAP_FOLDER=INBOX
IMAP_FETCH_LIMIT=50

CLEANER_MIN_AGE_DAYS=7               # default age threshold for /cleaner
CLEANER_MAX_MAILS=250                # scan cap for safety/latency
CLEANER_DELETE_FOLDER=ToDelete       # IMAP folder used by the move action
CLEANER_MBOX_GLOBS="/mnt/c/Users/Sylvain Ladoire/AppData/Roaming/Thunderbird/Profiles/*.default*/Mail/pop.*/Inbox"

LLM_PROVIDER=mock                     # mock | ollama | claude | openai
DRY_RUN=false                         # true = classify only, no LLM calls
ANTHROPIC_API_KEY=sk-ant-...          # if LLM_PROVIDER=claude
ANTHROPIC_MODEL=claude-sonnet-4-6
OLLAMA_MODEL=llama3.1                 # if LLM_PROVIDER=ollama
OPENAI_API_KEY=sk-...                 # if LLM_PROVIDER=openai
OPENAI_MODEL=gpt-4o-mini
TARGET_PROFILE="Java senior, GeoServer, OpenLayers, Kubernetes, PostGIS, Spring, Docker"
```

> **No `.env` ?** The app starts on mock data — perfect for demoing the UI without
> exposing any credentials.

## Run

```powershell
# 1. seed the DB with 10 mock emails (no IMAP, no LLM call) — instant demo
python -m jobmail seed

# 2. open the dashboard
python -m jobmail serve
# → http://127.0.0.1:8765/
```

## Lancer comme une appli de bureau (Windows)

JobMail tourne dans WSL mais peut se lancer comme une appli Windows.

**Installer (une seule fois)** — depuis l'Explorateur Windows, aller dans
`\\wsl.localhost\Ubuntu\home\sylvain_ladoire\projects\developpeur\jobmail-assistant\scripts\desktop\windows\`,
clic droit sur `install.ps1` → « Exécuter avec PowerShell ».
Crée un raccourci **JobMail** sur le Bureau et dans le menu Démarrer.

**Utiliser** — double-clic sur l'icône **JobMail** :
1. ollama démarre (seulement s'il ne tourne pas déjà) + le serveur démarre dans WSL ;
2. une fenêtre dédiée s'ouvre sur le dashboard (Edge en mode app, sans barre d'URL) ;
3. **fermer la fenêtre éteint tout** — le serveur, et ollama uniquement si JobMail l'avait démarré.

Re-double-cliquer alors que l'app tourne déjà ouvre simplement une seconde fenêtre.
Si le serveur ne démarre pas en 30 s, une boîte de dialogue affiche les dernières
lignes du log (`~/.jobmail/jobmail.log`).

## Tableau de bord (`/`)

- Les quatre compteurs du haut portent toujours sur **toutes** les offres ; seul le tableau suit les filtres, et son titre indique « N offres sur TOTAL » quand un filtre est actif.
- Statuts, modes et contrats sont affichés en français (`status_fr`, `mode_fr`, `contract_fr` dans `jobmail/web/app.py`) ; les valeurs des paramètres d'URL (`?status=interesting`) restent en anglais ; un statut inconnu (`?status=inconnu`) est refusé en 422, comme un `min_score` hors 0–10, et `?status=` (« Tous ») reste accepté.
- Les libellés suivent le nombre : « 1 offre détectée », « 1 offre » (au pluriel dès 2). En cartes, la cellule Score porte son libellé « SCORE ».
- Les textes secondaires restent à ≥ 4,5:1 (WCAG 1.4.3) ; les ratios annotés dans `style.css` sont vérifiés par `test_L15_R5_…`.
- Sous 900 px, le tableau devient une liste de cartes (aucun défilement horizontal, boutons d'action de 44 px).
- La liste des offres (filtres + tableau) vient avant les panneaux Pont Thunderbird et Analyse Ollama, à toute largeur, dans le DOM comme à l'écran (`.dashboard-stack` dans `dashboard.html`, aucun `order` dans `style.css`), avec 20 px d'écart après la liste. Tests : `tests/test_dashboard_phone_order.py`.
- Les boutons icônes portent un `aria-label` qui cite le titre de l'offre.
- Tests : `tests/test_dashboard_web.py`.

## Frontend assets

The dashboard is server-rendered with Jinja, and the « Nettoyeur de boîte » (mailbox cleaner) is a
Vue 3/Vite/TypeScript mini-app embedded in the page. It handles scans,
progress/cancellation, regex rule editing, reports, sender filters, candidate
selection, and move feedback without leaving the cleaner screen. The frontend
uses shadcn-style primitives on top of Tailwind CSS, Reka UI,
class-variance-authority, and tailwind-merge.

```bash
cd frontend
npm install
npm run typecheck
npm run build
```

The build writes `jobmail/web/static/assets/cleaner.js` and
`jobmail/web/static/assets/cleaner.css`, which are committed so the local Python
server can run without a separate Vite dev server.

Once configured:

```powershell
# Fetch from IMAP, filter locally, extract via the configured provider
python -m jobmail fetch

# Read and classify only; never instantiates or calls an LLM provider
python -m jobmail fetch --dry-run
python -m jobmail dry-run

# Re-classify cached emails after editing rules.py (no LLM call)
python -m jobmail classify
```

## Tri perso

`python -m jobmail perso [--mbox PATH]… [--since-days N] [--limit N]` reads the
Thunderbird MBOX files (`PERSO_MBOX_GLOBS`, comma-separated globs; empty = the
`CLEANER_MBOX_GLOBS` boxes) with the existing incremental MBOX reader and asks the
local model (`LLM_PROVIDER=ollama`, `OLLAMA_MODEL`) to sort each new mail into
appointment, statement, transfer, deadline (« échéance ») or other. Results show on
`/tri-perso`: appointments, transfers, then statements and deadlines, side by side
in up to three balanced columns on a computer (a long list continues in the next
column), one column on a phone.

- **Named organisations** (`jobmail/perso/sanitize.py`, `KNOWN_ORGANISATIONS`):
  La Banque Postale (livrets included), Sofinco, Cofidis, Floa, Carrefour Banque
  and France Travail get a fixed display name. A statement notice from one of the
  banks counts even if the model said « other »; a France Travail payment notice
  (« avis de paiement / de virement ») becomes « Virement France Travail reçu le … »
  or « annoncé pour le … », with the date and never the amount.
- **Transfers are money received only** (`PAYERS`, France Travail). A payment,
  direct-debit or instalment notice from a credit organisation (`CREDITORS` in
  `sanitize.py`: Sofinco, Cofidis, Floa, Carrefour Banque) is a deadline,
  « Échéance ou prélèvement X le … », listed with the statements (a statement
  notice stays a statement), never a transfer, whatever the model said. Transfers kept by a run before L26 from one
  of these organisations are turned into deadlines when the database opens, and
  that run's summary moves them from its transfer count to its deadline count.
- **Appointments worth listing**: a mail that talks about an appointment but
  gives neither a date nor a place, or an advertisement inviting you to « prendre
  rendez-vous », is not kept; older rows without date or place are no longer
  shown. An appointment with a place but no date shows its sender, to find the mail in
  Thunderbird. Upcoming appointments come first (nearest at the top); past ones
  are folded at the bottom of the section.
- **Sort in progress**: while `jobmail perso` runs, the page shows « Tri en
  cours » with the share of the boxes read and the counts so far; it polls
  `/api/tri-perso/statut` every 5 s and reloads on the summary when the run ends.
  A run that has not written its progress for 15 minutes (`PERSO_STALE_MINUTES`)
  is shown as interrupted, in the alert colour, with the command to run it again
  (it resumes where it stopped).

- **Local AI only**: with `LLM_PROVIDER=claude` or `openai` the command (exit 2)
  and the classifier refuse to run; `mock` uses fixed demo rules, no AI. If
  Ollama does not answer, nothing is read.
- **Own cursor**: table `perso_mbox_state`, separate from the job `fetch` cursor;
  each classified mail leaves only a SHA-256 fingerprint in `perso_seen`, so a
  rerun (even after a Thunderbird compaction) adds no duplicate and does not call
  the model again. If Ollama does not answer, the run stops, records the error
  (shown on the page in French with its remedy) and keeps the cursor on the last
  classified mail. If Ollama answers but cannot read ONE mail (unreadable answer,
  timeout), that mail is counted, the run goes on with the next ones, and after
  3 failed runs (`store.MAX_ATTEMPTS`) the mail is skipped and listed on the page
  (mail date and cleaned sender only). `--since-days` (default
  30, `0` = all) skips older mails; `--limit` classifies at most N new mails.
- **What is kept** (`perso_items`): never the subject or body of a mail.
  Appointment: date, time, place, subject, organisation; statement: « Relevé
  disponible chez X » and the mail date, with digits, amounts and e-mail addresses
  stripped. An appointment subject loses amounts (with or without a currency),
  account, contract and IBAN numbers and any number of 4 digits or more; a place
  keeps its postcode. Health mails (forced by a local medical vocabulary, whatever the model
  says: hospital, clinic, CHU, laboratory, imaging, radiology, medical practice…):
  appointments only, subject replaced by « Rendez-vous santé », no
  practitioner, no organisation, place dropped if it names anything medical.
- **Calendar**: nothing is written to any calendar. Each dated appointment offers
  `/tri-perso/{id}/agenda.ics` (RFC 5545, `VTIMEZONE` Europe/Paris, one hour by
  default; all-day event when no time was found), to open in Google Agenda.

## Nettoyeur de boîte (mailbox cleaner)

Open `/cleaner` in the dashboard to scan old promotional/newsletter mails from
Thunderbird POP3 MBOX files, IMAP, or already parsed job mails. The primary
action is always a dry-run: it reports scanned mails, candidates, top senders,
and the candidate list with reasons.

Scan modes:

- **Thunderbird MBOX**: broad promotional/newsletter detection on local MBOX files.
- **Regex Thunderbird**: explicit sender/subject regex rules for large cleanup passes.
- **Jobs deja parses**: already extracted job mails linked to ignored or low-score offers.
- **Doublons Orange/Gmail**: duplicate detection by `Message-Id` where Orange copies
  also exist in Gmail.
- **IMAP**: old promotional mails through the configured IMAP account.

Safety rules:

- No permanent deletion.
- Promotional scans exclude mails containing `facture`. Other account/security/job
  notifications can be handled by explicit sender/subject regex rules.
- Candidates are selected by default, but can be included/excluded in bulk by
  sender from the "Top expediteurs" table. Excluded senders are visibly marked.
- Thunderbird scans support a "skip first N mails" offset plus a "scan next
  batch" button, so large MBOX files can be processed in windows instead of
  rescanning the same first messages every time.
- Regex scans can match the full Thunderbird mailbox with several readable
  sender/subject rules. Inside a rule, every filled field must match; rules are
  combined as a global OR. Use `0` as max-mails for an unbounded pass. Regex
  moves replay the same rules after the dry-run and move every matching result
  in one Thunderbird rewrite.
- Scans launched from the web UI run in the background with live Vue-powered
  progress: scanned mail count, candidate count, current mailbox, elapsed time,
  cancellation button, then the final report is loaded automatically.
- Regex move actions reuse the completed scan result shown in the UI, so the
  mailbox is not rescanned before moving candidates to Thunderbird trash.
- Regex move actions also run with live progress while the Thunderbird MBOX is
  backed up and rewritten.
- Regex rules are saved locally to `data/cleaner-regex-rules.json` whenever a
  regex scan/export/move is launched, then reloaded on the next `/cleaner` visit.
- A report is shown before any move, and confirmation checkboxes are required.
- Logs never include the full mail content.

### Thunderbird extension bridge

The `thunderbird-extension/` folder contains a small WebExtension packaged as a
local `.xpi` during development. It is deliberately thin:

- imports selected mails into JobMail;
- imports unread recent mails manually or on a timer;
- reads cleaner configuration from `/cleaner/state`;
- can run a lightweight cleaner scan from Thunderbird Inbox folders, as a
  preview only ("Aperçu nettoyage"): it moves nothing and keeps no list to move
  (the former "Corbeille candidats" bulk action was removed);
- can move — its only move path — the selection confirmed in `/cleaner`
  ("Confier la sélection à l'extension Thunderbird", `POST /api/thunderbird/cleaner/request`), read
  through `/api/thunderbird/cleaner/latest-request`: only the mails named by
  that confirmed selection, never every scan candidate; no confirmed selection
  → 400 and nothing moves; the request is single-use (consumed as soon as it is
  served to the extension) and a new scan cancels it; a mail is resolved by its
  `Message-Id` only — one that is not found is reported missing, never replaced;
- moves messages via Thunderbird's `messages.delete(..., deletePermanently:
  false)` API, so the account's trash behavior is honored.

The extension should be treated as the preferred execution path for Thunderbird
moves whenever Thunderbird is open. The older MBOX rewrite path remains useful
for full dry-run scans and fallback maintenance, but it still requires closing
Thunderbird before moving candidates.

Build/install artifact:

```powershell
Compress-Archive -Path .\thunderbird-extension\* -DestinationPath .\jobmail-assistant-thunderbird.xpi -Force
```

The generated `.xpi` is ignored by git; commit the extension sources, not the
package.

Progress and cancellation:

- All web scans run through background jobs and return live Vue progress.
- Scan jobs can be cancelled from the UI.
- Regex move actions also run with live progress and can be cancelled between
  mailbox rewrite steps.
- Long Thunderbird scans can use `max-mails = 0` for an unbounded pass, or a
  finite max plus `skip first N mails` to process the mailbox in windows.

Move actions:

- IMAP source: checked mails are moved to the IMAP folder configured by
  `CLEANER_DELETE_FOLDER` (`ToDelete` by default). This is a quarantine folder,
  not the trash.
- Thunderbird MBOX source: checked mails are moved to the local Thunderbird
  `Trash` file for the same account. JobMail first creates a `.mbox` backup in
  `<profile>/jobmail-backups/` outside Thunderbird's `Mail/<account>` folders,
  rewrites the Inbox without the selected messages, appends the messages to
  `Trash`, and removes `.msf` index files so Thunderbird rebuilds them.
  Thunderbird must be closed.
- Regex Thunderbird source: all regex results from the dry-run can be moved to
  the local Thunderbird trash in one action. Safety keywords and the age filter
  still apply.
- Parsed jobs source: already extracted job mails can also be moved to the
  Thunderbird trash from `/cleaner/jobs`; only mails linked to ignored offers or
  offers scored 0-3 are proposed. Offers marked `interesting` or `replied` are
  protected.

Known operational trade-offs:

- Local Thunderbird moves rewrite MBOX files, so Thunderbird must be closed.
- Backups are created before rewriting and are cleaned only by explicit action.
- The cleaner is intentionally conservative around permanent deletion: it moves
  messages to Trash/ToDelete so the user keeps a recovery path.

## Thunderbird

Thunderbird stores INBOX as an MBOX file at:
`%APPDATA%\Thunderbird\Profiles\<id>\Mail\<server>\Inbox` for POP accounts, or
`%APPDATA%\Thunderbird\Profiles\<id>\ImapMail\<server>\INBOX` for IMAP accounts.

Use the repeatable `--mbox` flag for ingestion:

```powershell
python -m jobmail fetch --mbox "C:\Users\Sylvain Ladoire\AppData\Roaming\Thunderbird\Profiles\<id>\Mail\pop.gmail.com\Inbox" --since-days 90
python -m jobmail watch --mbox "C:\Users\Sylvain Ladoire\AppData\Roaming\Thunderbird\Profiles\<id>\Mail\pop.gmail.com\Inbox"
```

For the web cleaner, configure `CLEANER_MBOX_GLOBS` in `.env`.

Operational notes:

- Close Thunderbird before moving local MBOX messages. On Windows/WSL, verify
  with `powershell.exe -NoProfile -Command "Get-Process thunderbird -ErrorAction SilentlyContinue"`.
- Never create backups directly inside Thunderbird `Mail/<account>` folders.
  Extensionless files there are displayed by Thunderbird as mail folders. JobMail
  stores cleaner backups under `<profile>/jobmail-backups/` instead.
- MBOX files can be several GB. Prefer same-volume hardlinks/moves for backups
  and avoid cross-filesystem copies unless explicitly needed.
- Backups are not deleted automatically in the background. The cleaner page
  shows how many JobMail backups exist under `<profile>/jobmail-backups/`, how
  much space they use, and exposes an explicit confirmed cleanup action for
  backups older than `CLEANER_BACKUP_RETENTION_DAYS` days (`7` by default).
- If an interrupted local move leaves `.Inbox.jobmail-tmp-*` files inside
  Thunderbird `Mail/<account>`, the cleaner page shows them and can move them
  out of the profile after explicit confirmation while Thunderbird is closed.

## Tests

```powershell
pytest                                   # also runs node --test tests/js/*.test.mjs when Node is installed
pytest -q tests/test_pipeline_privacy.py  # privacy invariants only
node --test tests/js/*.test.mjs        # Nouveautés client logic (plain JS, no dependency)
cd frontend
npm run build                            # includes vue-tsc typecheck
```

## Layout

```
jobmail/
├── frontend/        # Vue 3 + TypeScript + Vite cleaner island
├── config.py        # pydantic-settings → .env
├── models.py        # dataclasses Offer/Email/Status
├── db.py            # SQLite schema + helpers
├── pipeline.py      # fetch → filter → extract → store
├── mail/            # IMAP + Thunderbird + parser
├── filtering/       # local keyword rules (privacy-first)
├── extraction/      # LLMProvider + mock/local/cloud providers
├── perso/           # Tri perso: local-only classifier, sanitizing, .ics, own cursor and tables
├── web/             # FastAPI + Jinja2 dashboard, Nouveautés (news.py), Plan de travail (plan_public.py)
└── cli.py           # entry-point
```

## Contributors

- [Sylad](https://github.com/Sylad) — project owner, product direction, real-world mailbox workflows.
- [Claude Code](https://claude.com/claude-code) — implementation assistance and iterative coding sessions.
- [OpenAI Codex](https://openai.com/codex) — implementation assistance, frontend hardening, tests, and repository maintenance.

GitHub's automatic Contributors panel is commit-account based; this README keeps
the human/AI collaboration credits explicit even when automated commit attribution
does not expose every assistant as a separate GitHub account.

## Roadmap

- [ ] OpenAI provider (structured outputs)
- [ ] Per-email "why was this kept?" inline matched-keyword viewer
- [ ] CSV / JSON export of offers
- [ ] Notifications Windows (toast) on new high-score offer
- [ ] Crontab via Windows Task Scheduler hint in README

## License

MIT.

---

*Prompts by ChatGPT; built collaboratively with Claude Code and OpenAI Codex.*
