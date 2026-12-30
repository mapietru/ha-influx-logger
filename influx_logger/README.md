# Influx Logger

Schreibt ausgewählte Entitäten nach InfluxDB 1.x, je Entität zur Laufzeit einstellbar.

- Einschalten per Schalter oder Label, ohne Neustart
- Nur Änderungen, mit Wiederholung nach Zeit, oder jeder empfangene Wert
- Werte ansehen, korrigieren, löschen und zurückholen
- Puffer bei Ausfall der Datenbank, Lücken werden aus dem HA-Verlauf gefüllt
