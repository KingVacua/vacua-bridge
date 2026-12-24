# Status snapshots

`main` is protected, so a token push cannot update snapshots there. The self-check workflow writes snapshots to the unprotected `status` branch, never to `main`:

- [status/health.json](https://raw.githubusercontent.com/KingVacua/vacua-bridge/status/status/health.json)
- [status/heal.json](https://raw.githubusercontent.com/KingVacua/vacua-bridge/status/status/heal.json)
