# Influx Logger für Home Assistant

Home-Assistant-App (früher „Add-on“), die ausgewählte Entitäten nach InfluxDB 1.x schreibt.
Vorbild ist der InfluxDB-Adapter von ioBroker: Aufzeichnen wird je Entität zur Laufzeit
eingestellt, Werte lassen sich ansehen, korrigieren und löschen.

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

Die Tests in `tests/test_live.py` brauchen ein frisches Home Assistant und eine InfluxDB 1.x,
siehe `tests/conftest.py`. Auf GitHub laufen sie bei jeder Änderung und einmal pro Woche
gegen die aktuelle Version von Home Assistant.

| Modul | Aufgabe |
| --- | --- |
| `rules.py` | Aufzeichnungsregeln, ohne Ein- und Ausgabe |
| `service.py` | verbindet alle Teile |
| `ha.py` | WebSocket und REST von Home Assistant |
| `influx_v1.py` | gesamter Zugriff auf InfluxDB 1.x |
| `buffer.py`, `writer.py` | Puffer und Schreiben |
| `journal.py` | Sicherung vor Eingriffen |
| `web.py`, `static/` | Oberfläche |
