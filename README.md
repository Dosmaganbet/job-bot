# Doskhan's Jobs: AI job-search bot for Telegram

A Telegram bot that reads dozens of job channels in Kazakhstan, picks the vacancies that fit each user
and sends only those. An AI model scores every vacancy against the user's profile, warns about scams
and helps to apply.

Running 24/7 on Oracle Cloud (Always Free) since December 2026. Built for my own internship search
and used by friends.

![Search, vacancy list, vacancy card and New Year mode](docs/img/screens.png)

Rendered from the bot's real messages with sample data (company names are made up).

## What it does

- **Search in one message**: write or say "Student, looking for a SOC internship in Astana or remote, from 200k",
  or pick a profession, city, experience and salary with buttons. No keyword syntax needed.
- **Vacancy feed**: new, best and recent vacancies in one list, with a card for each and one-tap contact.
- **Rental mode**: time-limited invites, expiry reminders and optional Telegram Stars payments (off by default).
- **New Year mode**: festive look, daily gift and prediction, personal year results. Per user or for everyone.
- **Reads 35+ Telegram job channels** and remote-job sites (RSS), including vacancies posted as images (OCR).
- **Filters by keywords** picked automatically (with Russian and Kazakh word forms) and then by **AI fit score 0-10** against
  a profile written in plain words, e.g. "3rd-year cybersecurity student, looking for a SOC internship in Astana".
- **Scam warnings**: unrealistic pay, prepayment, "work in your phone" and similar patterns.
- **Duplicate detection**: the same vacancy reposted in several channels arrives once, even if slightly edited.
- **Help with applying**: reply drafts (also in English), interview prep with likely questions and simple
  answers, "Applied" tracking with a follow-up after 6 days and an application funnel.
- **Applying for the owner** (bot owner only, test mode by default): finds vacancies scored 8+, writes a short letter from
  the owner's facts, attaches a PDF CV and sends it to the employer in Telegram or by e-mail from the owner's Gmail. Daily
  batch approved with one tap, or an optional autopilot (off by default) that replies as soon as a vacancy is posted: at once
  with a full report, or after 5 or 30 minutes with a cancel button. Strict limits (5 messages and 10 letters a day, one
  person once in 60 days, working hours only), instant stop on any Telegram restriction.
- **Digests**: quiet hours at night, morning top-5, weekly report with the most requested skills and
  median salary, resume tips based on real vacancies.
- **Admin tools**: invite codes, source management, suggestions of new channels found in vacancy posts,
  stats, weekly database backups.

## Stack

| Part | Technology |
|---|---|
| Bot | Python 3.12, aiogram 3 |
| Channel reader | Telethon (user session); `reader.py` only reads |
| Applications | Telegram: same session, separate module `messenger.py`. E-mail: `mailer.py`, Gmail over SMTP with the standard `smtplib`, send only |
| AI | Groq and Google Gemini via an OpenAI-compatible API, with fallback and rate limiting |
| Storage | SQLite (aiosqlite, WAL) |
| Deploy | Docker Compose on Oracle Cloud VM, one-click update from Windows |
| Monitoring | healthchecks.io heartbeat, admin alerts in Telegram |
| Tests | pytest, 480+ tests with a fake Telegram and a fake Gmail (real SMTP dialogue), including a robot that presses every button |

## How it works

```
Telegram channels ──► Reader (Telethon) ──► dedup + keyword filter ──► AI analysis and scoring
RSS job sites   ──┘                                                        │
                                                                           ▼
                         User ◄── Bot (aiogram) ◄── send queue ◄── per-user decision
```

1. The reader receives new posts from source channels; image posts go through OCR.
2. Exact and near duplicates are dropped (shingle similarity).
3. Keyword lists (search / exclude / required) select candidates for each user.
4. One AI call per vacancy extracts title, level, salary, contact, skills, scam flags and scores it
   for every matching profile; results are cached.
5. Vacancies below the user's score threshold are dropped; the rest are sent with action buttons.

If AI is unavailable, the bot keeps working on keywords only.

## Security and privacy

- Secrets live only in `.env` on the server; nothing secret is in this repository.
- The reader session is never copied anywhere; the reader takes only the chosen source channels and ignores
  private chats, including employers' answers.
- The bot writes from the owner's account only in the "Applications" section, only for the owner (`ADMIN_ID`), and in test
  mode everything goes to the owner's own Saved Messages and mailbox. The recipient's @username or e-mail must be literally
  present in the vacancy text; the letter is checked by code for made-up skills, links, codes and requests injected by the vacancy.
- E-mail is optional and send-only: the bot has no code to read the mailbox. One recipient per letter, no copies, header injection is
  blocked, TLS certificate is verified. The Gmail app password lives only in `.env`, is never stored in the database and is masked
  in logs, errors and messages.
- The CV is stored in `data/cv/` on the server and never gets into git, the Docker image or database backups.
- Tokens and phone numbers are masked in logs.

## Run it yourself

Step-by-step guide (in Russian): [docs/setup.md](docs/setup.md).
AI keys and monitoring: [docs/ai-and-monitoring.md](docs/ai-and-monitoring.md).
Server on Oracle Cloud: [docs/server-oracle.md](docs/server-oracle.md).
Technical decisions: [docs/decisions.md](docs/decisions.md).

```bash
pip install -r requirements-dev.txt
python -m pytest -q          # tests
python main.py --test        # filter test mode without Telegram
```

---

## Коротко по-русски

Telegram-бот, который читает больше 35 каналов с вакансиями в Казахстане и сайты удалённой работы и
присылает каждому только подходящее. AI оценивает каждую вакансию по профилю от 0 до 10, предупреждает
о мошенничестве, пишет черновик отклика и готовит к собеседованию. За владельца бот ещё и сам отправляет отклики
с резюме в Telegram и на почту (по умолчанию в тестовом режиме). Работает круглосуточно на бесплатном сервере Oracle Cloud. Полная инструкция: [docs/setup.md](docs/setup.md).

Author: Doskhan Dosmaganbet, cybersecurity student at Astana IT University.
