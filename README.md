# SKFACEIT for StandKnife — v0.8

Community matchmaking and result verification platform for StandKnife.

## What is implemented

- Registration, email confirmation and password hashing.
- Server-issued session tokens; account-specific API calls require a valid session.
- Real-player-only matchmaking for 1v1, 2v2 and 5v5 (no rating bots).
- Map intersection: a lobby is created only when all matched players selected at least one common map.
- Ready check and a persistent-in-process match state (`in_game`).
- Lobby chat with one-second polling and safe text rendering.
- End-of-match screenshot upload (PNG/JPG/WEBP, up to 5 MB).
- Optional OCR using Tesseract; if score extraction is ambiguous, the user enters the score manually.
- Both teams must submit the same Team A / Team B score before ELO changes.
- Conflicting scores are marked disputed; no ELO is applied.
- ELO and W/L are updated only for mutually matching results.
- Existing profiles, friends, teams, reports, seasons and leaderboard remain.

## Important StandKnife integration limitation

The project currently has no official/public StandKnife matchmaking, dedicated-server, launch, or trusted match-result API configured. Therefore this build **does not silently claim to start a real StandKnife game**.

The SKFACEIT lobby coordinates the players and records the selected mode/map. Players start or join the actual StandKnife game themselves using the in-game/community method available to them, then return to SKFACEIT and upload the final scoreboard. True one-click game launch and server reservation require a documented, authorized StandKnife integration (server API / protocol / operator credentials).

## Run locally

Requires Python 3.10+.

```bash
python server.py
```

Open http://localhost:3000

For OCR, install the Tesseract OCR system application as well as Python packages:

```bash
pip install -r requirements.txt
```

- Windows: install Tesseract OCR and add its install directory to PATH.
- Debian/Ubuntu: `sudo apt-get install tesseract-ocr`
- macOS: `brew install tesseract`

If Tesseract is unavailable, screenshot upload still works, but the score must be entered manually.

## Deploy on Render

1. Push this folder to a Git repository.
2. Create a Render Web Service.
3. Runtime: Python.
4. Build command: `pip install -r requirements.txt`.
5. Start command: `python server.py`.
6. Set `ADMIN_KEY` to a long random secret.
7. Attach a persistent disk mounted at `skfaceit-online/data` (or migrate to PostgreSQL) so users and uploaded screenshots survive restarts.

`apt.txt` requests the `tesseract-ocr` system package on supported Render build environments. Verify OCR availability at `/api/health` (`ocr: true`).

## Data and production notes

- User and community JSON files are stored under `data/`.
- Screenshot files are stored under `data/match_uploads/`.
- Active queues, lobbies, chat messages and sessions are currently held in process memory. A server restart clears active matches and lobby chat.
- The current two-team screenshot agreement is a useful MVP safeguard, not anti-cheat-grade proof. A malicious group could submit fabricated screenshots. For serious ranked competition, integrate a trusted game server result feed or a staffed admin review workflow.
- JSON file storage is not safe for multi-instance deployment. Use PostgreSQL and transactional writes before scaling horizontally.
- Serve the site over HTTPS in production and configure SMTP for email verification.

## Health check

`GET /api/health` returns service status and whether OCR is available.
