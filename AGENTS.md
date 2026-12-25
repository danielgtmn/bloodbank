# Bloodbank

Dokumentdatenbank in Blood, angelehnt an Cosmos DB. Experiment, keine produktiven Daten.

- Zuerst `docs/architektur.md` lesen: Entscheidungen, Datenformat, API, bekannte Fallen.
- Blood liegt in `~/.blood/bin` (Version 0.0.23). Vor Befehlen: `export PATH="$HOME/.blood/bin:$PATH"`.
- Sprache nachschlagen mit `blood guide`, `blood guide std`, `blood guide list`.
- Schleife: ändern, `blood test`. Zum Schluss `blood check`, `blood lint`, `blood build`.
- Laufzeit-Traps in einem HTTP-Handler beenden den ganzen Server. Für Anfragedaten nur Operationen
  verwenden, die einen behandelbaren Fehler liefern (`get_view`, `checked_add`, `parse_*`).
