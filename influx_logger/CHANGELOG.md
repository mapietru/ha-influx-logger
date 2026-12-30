# Changelog

## 0.2.0

**Vor dem Update ein Backup der App anlegen.** Zwei eigene Zusatzfelder heißen jetzt anders,
siehe „Datenformat“.

Neu

- Neue, kompakte Oberfläche über das ganze Fenster: Gerät, Raum und Etage in der Liste,
  Gruppieren, Diagramm mit Achsen, Werte der Attribute, aktualisiert sich selbst
- Beim Einschalten lassen sich die Werte übernehmen, die Home Assistant schon gespeichert hat
- „Speichern als“: automatisch, Zahl, Text oder Boolean, je Entität und als Vorgabe
- Texte wie `idle` oder `heat` bekommen zusätzlich eine Zahl, je Entität anpassbar

Datenformat

- Attribute werden genauso geschrieben wie von der InfluxDB-Integration von Home Assistant.
  Der Wechsel geht in beide Richtungen in derselben Datenbank
- Eigene Zusatzfelder heißen `logger_changed_by`, `logger_repeated` und `logger_corrected`.
  Die alten Felder ohne `logger_` bleiben bei bisherigen Werten stehen

Behoben

- Label in Home Assistant umbenannt: Die Aufzeichnung läuft weiter
- Attribut mit falschem Typ: Nur das Attribut fehlt, nicht mehr der ganze Wert
- Schreibt noch jemand in dieselbe Datenbank, werden Lücken trotzdem vollständig gefüllt
- Scheitert das Nachholen aus dem Verlauf, wird es wiederholt
- Springt die Uhr zurück, wird weiter aufgezeichnet
- Zu große Schreibpakete werden geteilt statt verworfen
- Kommt nach `unavailable` derselbe Wert zurück, wird er geschrieben

## 0.1.0

Erste Version für InfluxDB 1.x.

- Aufzeichnen je Entität per Schalter oder Label
- Nur Änderungen, Wiederholung nach Zeit, jeder empfangene Wert, Mindestdifferenz,
  Sperrzeit, Grenzwerte, Runden, Attribute, eigener Name in InfluxDB
- Werte ansehen, korrigieren, löschen und zurückholen
- Puffer im Arbeitsspeicher, auf der Platte nur bei Bedarf
- Lücken aus dem Verlauf von Home Assistant füllen
- Auslöser einer Änderung im Feld `changed_by`
