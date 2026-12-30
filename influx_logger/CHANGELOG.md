# Changelog

## 0.1.0

Erste Version für InfluxDB 1.x.

- Aufzeichnen je Entität per Schalter oder Label
- Nur Änderungen, Wiederholung nach Zeit, jeder empfangene Wert, Mindestdifferenz,
  Sperrzeit, Grenzwerte, Runden, Attribute, eigener Name in InfluxDB
- Werte ansehen, korrigieren, löschen und zurückholen
- Puffer im Arbeitsspeicher, auf der Platte nur bei Bedarf
- Lücken aus dem Verlauf von Home Assistant füllen
- Auslöser einer Änderung im Feld `changed_by`
