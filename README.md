# Influx Logger für Home Assistant

Home-Assistant-App (früher „Add-on“), die ausgewählte Entitäten nach InfluxDB 1.x schreibt.
Vorbild ist der InfluxDB-Adapter von ioBroker: Aufzeichnen wird je Entität zur Laufzeit
eingestellt, Werte lassen sich ansehen, korrigieren und löschen. Dazu kommen Aufträge zum
Übernehmen, Verdichten und Bereinigen alter Werte, immer mit Vorschau und Rückgängig.

*Home Assistant app that logs selected entities to InfluxDB 1.x, configurable per entity at
runtime. The user interface is in German.*

## Installation

Voraussetzung ist Home Assistant OS und InfluxDB 1.8 oder neuer aus der Reihe 1.x.

1. **Einstellungen > Apps > App Store**, im Menü oben rechts **Repositories** öffnen.
2. `https://github.com/mapietru/ha-influx-logger` hinzufügen.
3. **Influx Logger** installieren und starten.

Die weitere Einrichtung steht in der [Dokumentation](influx_logger/DOCS.md).

## Entwicklung

```sh
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest
```

**Regel für Tests:** Jede neue Funktion und jeder behobene Fehler bekommt einen eigenen
automatischen Test, der ohne die Änderung fehlschlägt.

Die Tests in `tests/test_live*.py` und `tests/test_ui.py` brauchen ein frisches Home Assistant und eine InfluxDB 1.x,
siehe `tests/conftest.py`, die Klick-Tests dazu `playwright install chromium`. Auf GitHub laufen sie bei jeder Änderung und einmal pro Woche
gegen die aktuelle Version und die Beta von Home Assistant.

| Modul | Aufgabe |
| --- | --- |
| `rules.py` | Aufzeichnungsregeln, ohne Ein- und Ausgabe |
| `service.py` | verbindet alle Teile |
| `ha.py` | WebSocket und REST von Home Assistant |
| `influx_v1.py` | gesamter Zugriff auf InfluxDB 1.x |
| `buffer.py`, `writer.py` | Puffer und Schreiben |
| `care.py` | Aufträge für gespeicherte Werte |
| `jobs.py` | Warteschlange der Aufträge |
| `copies.py` | Kopien von Messreihen |
| `sources.py`, `fill.py`, `condense.py` | Quellen zum Übernehmen, Attribute nachtragen, Verdichten |
| `export.py`, `hours.py` | Stundenwerte für die Statistik von Home Assistant |
| `steps.py` | Stufen für alte Zustände, Ausfälle erkennen |
| `guard.py`, `held.py` | Fehlwerte erkennen und zurückhalten |
| `overview.py` | Stundenwerte für schnelle lange Graphen |
| `stats.py` | Schreibmengen und Größe |
| `sizes.py` | geschätzte Größe je Messreihe |
| `journal.py` | Sicherung vor Eingriffen, Protokoll |
| `web.py`, `static/` | Oberfläche |
