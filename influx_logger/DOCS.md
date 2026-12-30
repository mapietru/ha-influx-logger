# Influx Logger

Schreibt ausgewählte Entitäten aus Home Assistant nach InfluxDB 1.x. Alles wird zur
Laufzeit in der App eingestellt, Home Assistant muss dafür nie neu starten.

## Erste Schritte

1. App starten und in der Seitenleiste öffnen. Fehlt der Eintrag dort, in den
   App-Details „In Seitenleiste anzeigen“ einschalten.
2. Unter **Vorgaben** Adresse, Datenbank, Benutzer und Passwort eintragen und
   **Zugriff prüfen** drücken. Fehlt die Datenbank, bietet die App an, sie anzulegen.
   Das geht nur mit einem Benutzer mit Admin-Rechten, sonst auf dem Datenbankserver:

   ```sql
   CREATE DATABASE "homeassistant_test"
   GRANT ALL ON "homeassistant_test" TO "benutzer"
   ```

3. **Speichern** und unter **Entitäten** die ersten Schalter umlegen.

Zum Ausprobieren am besten eine eigene Test-Datenbank nehmen und die bisherige
InfluxDB-Integration weiterlaufen lassen.

## Einschalten

- **Schalter in der App.** Er setzt an der Entität in Home Assistant das Label „Influx“.
- **Label in Home Assistant**, auch für viele Entitäten auf einmal. Die App folgt sofort.
- **Liste einfügen** unter **Vorgaben**, zum Beispiel den Inhalt einer bisherigen
  YAML-Datei.

Entitäten ohne eindeutige ID können kein Label tragen. Für sie merkt sich die App den
Schalter selbst.

Das Label darf in Home Assistant umbenannt werden, die App folgt. Wird es gelöscht, zeigt die
App das unter **Status** an.

### Werte von vor dem Einschalten

Home Assistant bewahrt den genauen Verlauf normalerweise 10 Tage auf. Kennt es Werte aus der
Zeit vor dem Einschalten, bietet die App sie zum Übernehmen an. Später geht das in den
**Einstellungen** der Entität mit **Werte aus dem HA-Verlauf übernehmen**. Es gelten dieselben
Regeln wie beim Aufzeichnen. Vorhandene Werte bleiben unverändert.

## Wann geschrieben wird

| Einstellung | Wirkung |
| --- | --- |
| Nur Änderungen | Jede Änderung sofort. Das ist der Standard. |
| Sonst wiederholen nach | Bleibt der Wert so lange gleich, wird er erneut geschrieben. Jede Änderung startet die Zeit neu. |
| Mindestdifferenz | Kleinere Änderungen werden übersprungen. Der letzte übersprungene Wert wird vor der nächsten großen Änderung nachgetragen. |
| Höchstens ein Wert alle | Begrenzt die Datenmenge. Der letzte Wert der Sperrzeit wird danach geschrieben. |
| Jeder empfangene Wert | Auch gleiche Werte. Dafür fragt die App jede Sekunde nach, wann zuletzt etwas gemeldet wurde. |
| Stufe statt Schräge | Nach längerer Ruhe wird der alte Wert direkt vor der Änderung noch einmal geschrieben. Standard sind 10 Minuten. |

Ein leeres Feld bei einer Entität übernimmt die Vorgabe, eine 0 schaltet sie ab.

Bei `unavailable` und `unknown` wird nichts geschrieben. MQTT-Sensoren melden gleiche
Werte nur mit `force_update: true` an Home Assistant.

## Wie gespeichert wird

| Speichern als | Felder in InfluxDB |
| --- | --- |
| Automatisch | Zahl in `value`. Text in `state`, dazu eine Zahl in `value`, wenn es eine gibt. |
| Nur Zahl | nur `value` |
| Nur Text | nur `state` |
| Boolean | `value_bool` mit `true` oder `false`, nur für Zustände wie Ein und Aus |

Boolean hat ein eigenes Feld, weil InfluxDB in `value` nur Zahlen annimmt, sobald dort Zahlen
stehen. Mittelwerte sind mit `true` und `false` nicht möglich, für Grafana ist die Zahl
meistens besser.

**Zahl zu jedem Text:** Ein und Aus, offen und zu und ähnliche Paare sind wie in Home
Assistant 1 und 0. Hat eine Entität eine feste Liste von Zuständen, zählt die App in deren
Reihenfolge ab 0, sonst vergibt sie neue Zahlen ab 2. In den Einstellungen der Entität lassen
sich die Zahlen ändern, das gilt für neue Werte. Zeitstempel und Entitäten mit sehr vielen
verschiedenen Texten werden nur als Text gespeichert.

## Werte ansehen, korrigieren und löschen

Unter **Verlauf** Zeitraum wählen. Korrigieren ändert nur den Wert, der Zeitstempel bleibt.
Vor jedem Eingriff sichert die App die alten Werte, 30 Tage lang lassen sie sich unter
**Letzte Eingriffe** zurückholen. Verlauf, Statistik und Energie-Dashboard in Home
Assistant bleiben unberührt.

## Wenn etwas ausfällt

- **InfluxDB nicht erreichbar:** Werte bleiben im Arbeitsspeicher (bis 100.000) und werden
  später mit dem richtigen Zeitstempel nachgetragen. Auf die Platte geht der Puffer nur,
  wenn er voll ist oder die App währenddessen beendet wird.
- **App oder Verbindung zu Home Assistant war weg:** Die App holt die Änderungen aus dem
  Verlauf von Home Assistant nach, höchstens 10 Tage und nur für Entitäten, die dort
  gespeichert werden. Klappt das nicht sofort, versucht sie es weiter.
- **Quelle fällt aus**, zum Beispiel KNX oder der MQTT-Broker: Home Assistant meldet dann
  `unavailable`, und die App schreibt nichts. Der erste Wert danach wird immer geschrieben,
  auch wenn er gleich geblieben ist. Behält eine Entität trotz Ausfall ihren alten Wert,
  kann die App den Ausfall nicht erkennen.

Der Sensor `sensor.influx_logger_last_write` zeigt den letzten Schreibvorgang, sein
Attribut `connected` die Verbindung zur Datenbank. Er wird alle fünf Minuten und bei
jedem Wechsel der Verbindung aktualisiert.

## Datenformat

Wie bei der InfluxDB-Integration von Home Assistant mit `measurement_attr: entity_id` und
den `tags_attributes` `friendly_name` und `device_name`:

- **Measurement:** Entitäts-ID oder der Name aus „Name in InfluxDB“
- **Tags:** `domain`, `entity_id`, `friendly_name`, `device_name`
- **Felder:** `value`, `state` und `value_bool`, siehe „Wie gespeichert wird“
- **Attribute:** Zahlen unter ihrem Namen, Texte mit `_str` am Ende
- **Zusätzliche Felder, nur wenn zutreffend:**
  - `logger_repeated` bei Wiederholungen
  - `logger_changed_by` mit Automation, Skript oder Benutzer
  - `logger_corrected` nach einer Korrektur

**Zurück zur Integration von Home Assistant:** Entitäten dort eintragen und die App beenden.
Mit den Einstellungen oben schreibt sie in dieselben Reihen weiter. Nicht fortgesetzt werden
`value_bool`, Zahlen zu eigenen Texten und Entitäten mit eigenem „Name in InfluxDB“.

## Direktlink

Jede Entität hat in der App eine feste Adresse, sie steht unten in ihren Einstellungen.
Als Tipp-Aktion einer Dashboard-Karte:

```yaml
tap_action:
  action: navigate
  navigation_path: /app/local_influx_logger/sensor.beispiel
```

## Datenschutz

Die Zugangsdaten liegen nur im Datenordner der App. Sie sind damit auch in Backups von Home
Assistant enthalten. Die App verbindet sich nur mit Home Assistant und der eingetragenen
Datenbank.
