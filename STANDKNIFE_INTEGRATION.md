# StandKnife integration requirements

This build manages the SKFACEIT competition lifecycle, but it does not control the StandKnife client or its game servers.

To implement true one-click match launch and trusted automatic results, the project owner/operator must provide an authorized integration contract with at least one of:

1. A documented API to reserve/create a private match and return a room/server address or join code.
2. A documented deep-link / URI scheme supported by the StandKnife client for joining a specific room.
3. A trusted server-side match-result webhook or API with match ID, roster, map, score, and preferably per-player statistics.
4. API credentials and permission to use those endpoints.

Do not reverse-engineer private client protocols, bypass game protections, or ask players for their StandKnife passwords. The SKFACEIT account must remain separate from the game account unless the game operator provides an official OAuth-style flow.

Until an authorized API exists, the safe workflow is:
- SKFACEIT creates a lobby and confirms the roster/map.
- Players use the in-game or community-approved process to start the game.
- Each team submits a final scoreboard screenshot.
- OCR proposes the score where possible.
- Both teams must agree on the same score; otherwise the admin resolves the dispute.
