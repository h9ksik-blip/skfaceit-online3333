# Changelog

## v0.8 — StandKnife competitive workflow

- Removed rating bots and automatic/random match results.
- Matchmaking now requires the real player count for the selected mode.
- Added real-player ready check and in-game match state.
- Added session tokens for authenticated API requests.
- Added lobby screenshot upload with file validation and optional OCR.
- Added opposing-team score agreement before ELO updates.
- Added disputed-match review through the admin panel.
- Fixed lobby leave variable bug.
- Fixed chat rendering to avoid injecting player text as HTML.
- Updated Render build dependencies and deployment notes.

## v0.9 — StandKnife ID и кастомные аватары
- Добавлено поле для указания и сохранения собственного ID игрока из StandKnife в профиле.
- Добавлена загрузка PNG/JPG/WebP аватаров до 2 МБ с сохранением на сервере.
- Аватар и ID загружаются в профиль после входа.
