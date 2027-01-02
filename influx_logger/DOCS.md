# Influx Logger

Schreibt ausgewählte Entitäten aus Home Assistant nach InfluxDB 1.x. Alles wird zur
Laufzeit in der App eingestellt, Home Assistant muss dafür nie neu starten.

| Bereich | Inhalt |
| --- | --- |
| **Entitäten** | Was wird aufgezeichnet, Verlauf und Regeln je Entität |
| **Datenpflege** | Aufträge, die gespeicherte Werte ändern, Warteschlange, zurückgehaltene Werte und Protokoll |
| **Status** | Meldungen, Datenbank, wer am meisten schreibt, größte Messreihen |
| **Vorgaben** | Zugang zur Datenbank, Regeln für alle Entitäten, Label |

**Grundregel:** Regeln gelten für neue Werte. Gespeicherte Werte ändern sich nur durch einen
Eingriff oder Auftrag, den du bestätigst, und das lässt sich 30 Tage lang zurücknehmen.

## Erste Schritte

1. App starten und in der Seitenleiste öffnen. Fehlt der Eintrag dort, in den
   App-Details „In Seitenleiste anzeigen“ einschalten.
2. Unter **Vorgaben** Adresse, Datenbank, Benutzer und Passwort eintragen und
   **Prüfen und speichern** drücken. Gespeichert wird nur ein Zugang, der funktioniert.
   Fehlt die Datenbank, bietet die App an, sie anzulegen.
   Das geht nur mit einem Benutzer mit Admin-Rechten, sonst auf dem Datenbankserver:

   ```sql
   CREATE DATABASE "homeassistant_test"
   GRANT ALL ON "homeassistant_test" TO "benutzer"
   ```

3. Unter **Entitäten** die ersten Schalter umlegen.

Zum Ausprobieren am besten eine eigene Test-Datenbank nehmen und die bisherige
InfluxDB-Integration weiterlaufen lassen.

### Umstieg von der InfluxDB-Integration

Die App kann die Datenbank weiterführen, in die Home Assistant bisher geschrieben hat. Voraussetzung
ist dort `measurement_attr: entity_id` und das Tag `friendly_name`, sonst entstehen zwei getrennte
Reihen.

1. Backup der Datenbank anlegen.
2. In der App unter **Vorgaben** diese Datenbank eintragen und die Entitäten einschalten.
3. Beide ein paar Tage parallel laufen lassen. Werte stehen nicht doppelt da, beide schreiben
   denselben Punkt. **Status** weist darauf hin, solange Home Assistant mitschreibt. Ist eine
   Entität in der App ausgeschaltet, steht bei ihr **HA schreibt noch**. Abstellen lässt sich das
   nur in Home Assistant.
4. Die Integration in Home Assistant ausschalten und dort auch den Abschnitt `influxdb:` aus der
   Konfiguration nehmen.
5. Für die Zeit davor bei Bedarf **Zahlen zu Texten** und **Stufen ergänzen** starten.

Solange Home Assistant mitschreibt, bleiben Stufen, Wiederholungen und Zahlen zu Texten erhalten.
Alles, was etwas weglässt oder ändert, wirkt dagegen nicht: kleinste Änderung, höchstens ein Wert,
runden, Grenzen und zurückgehaltene Werte. Home Assistant schreibt diese Werte trotzdem.

## Einschalten

- **Schalter in der App.** Er setzt an der Entität in Home Assistant das Label „Influx“ und
  zeigt ihre Regeln. Aufgezeichnet wird sofort.
- **Label in Home Assistant**, auch für viele Entitäten auf einmal. Die App folgt sofort.
- **Liste einfügen** unter **Vorgaben**, zum Beispiel den Inhalt einer bisherigen
  YAML-Datei.

Entitäten ohne eindeutige ID können kein Label tragen. Für sie merkt sich die App den
Schalter selbst.

Das Label darf in Home Assistant umbenannt werden, die App folgt. Wird es gelöscht, zeigt die
App das unter **Status** an.

### Attribute

Zusätzliche Attribute stehen bei der Entität unter **Attribute mit aufzeichnen**. **Attribute**
über der Liste zeigt sie auch dort, eingerückt unter der Entität und mit eigenem Schalter.
Übliche und technische Attribute wie Einheit oder Geräteklasse sind in der Entität
zusammengefasst.

### Werte von vor dem Einschalten

Home Assistant bewahrt den genauen Verlauf normalerweise 10 Tage auf. Kennt es Werte aus der
Zeit vor dem Einschalten, bietet die App sie zum Übernehmen an. Später geht das bei der Entität
mit **HA-Verlauf übernehmen**. Es gelten dieselben Regeln wie beim Aufzeichnen. Vorhandene Werte
bleiben unverändert. Ältere Werte holt **Daten übernehmen**, siehe „Datenpflege“.

## Regeln

Unter **Vorgaben** stehen die Regeln für alle Entitäten. Jede Entität kann davon abweichen, ihr
eigener Wert ist dann hervorgehoben und lässt sich einzeln zurücksetzen. Änderungen gelten
sofort.

| Regel | Wirkung |
| --- | --- |
| Wann | Bei Änderung ist der Standard. „Jeder Empfang“ schreibt auch gleiche Werte. Dafür fragt die App jede Sekunde nach, wann zuletzt etwas gemeldet wurde. |
| Gleichen Wert wiederholen | Bleibt der Wert so lange gleich, wird er erneut geschrieben. Jeder geschriebene Wert startet die Zeit neu. |
| Kleinste Änderung | Kleinere Änderungen werden übersprungen. Der letzte übersprungene Wert wird vor der nächsten großen Änderung nachgetragen. |
| Höchstens ein Wert | Begrenzt die Datenmenge. Der letzte Wert der Sperrzeit wird danach geschrieben. |
| Stufe statt Schräge | Nach längerer Ruhe wird der alte Wert direkt vor der Änderung noch einmal geschrieben. Standard sind 10 Minuten. Texte und Schalter bekommen die Stufe bei jeder Änderung, außer die Regel ist aus. In der Liste steht an solchen Werten „Stufe“. |
| Zählersprünge zurückhalten | Siehe „Fehlwerte zurückhalten“. |
| Melden, wenn nichts kommt | Siehe „Überwachung“. Standard ist aus. |

Bei `unavailable` und `unknown` wird nichts geschrieben. MQTT-Sensoren melden gleiche
Werte nur mit `force_update: true` an Home Assistant.

## Fehlwerte zurückhalten

Manche Zähler melden nach einem Neustart kurz 0 oder einen falschen Stand. In der Datenbank wird
daraus ein riesiger Verbrauch.

- **Zählersprünge zurückhalten** ist eingeschaltet, gilt aber nur für Entitäten mit
  `state_class: total_increasing`. Fällt der Stand um mehr als 10 %, wartet die App 2 Minuten.
  Bleibt es dabei, zum Beispiel nach einem Zählertausch, wird der Wert mit seiner echten Zeit
  geschrieben. Kommt der alte Stand zurück, war es ein Fehler.
- **Plötzliche 0 zurückhalten** und **Größter Sprung** prüfen genauso, bei jeder Entität. Sie sind
  aus und lassen sich nur je Entität einschalten. Leistung, Spannung oder Sollwerte dürfen auf 0
  fallen, dort bitte aus lassen.
- **Kleinster** und **größter gültiger Wert** verwerfen alles außerhalb sofort.

Zurückgehaltene Werte gehen nicht verloren: Unter **Datenpflege > Zurückgehaltene Werte** lassen
sie sich doch schreiben oder verwerfen. Ohne Entscheidung verfallen sie nach 60 Tagen. Geprüft
wird nur, was in InfluxDB landet, Statistik und Energie-Dashboard von Home Assistant nicht.

## Wie gespeichert wird

| Speichern als | Felder in InfluxDB |
| --- | --- |
| Standard | Zahl in `value`. Text in `state`, dazu eine Zahl in `value`, wenn es eine gibt. |
| Nur Zahl | nur `value` |
| Nur Text | nur `state` |
| Text und Unix-Zeit | Text in `state`, dazu Millisekunden seit 1970 in `value`. Nur für Entitäten, deren Zustand ein Datum ist |
| Boolean | `value_bool` mit `true` oder `false`, nur für Zustände wie Ein und Aus |

Boolean hat ein eigenes Feld, weil InfluxDB in `value` nur Zahlen annimmt, sobald dort Zahlen
stehen. Mittelwerte sind mit `true` und `false` nicht möglich, für Grafana ist die Zahl
meistens besser.

**Zahl zu jedem Text:** Bekannte Paare wie Ein und Aus oder offen und zu sind wie in Home
Assistant 1 und 0, auch auf Deutsch. Hat eine Entität eine feste Liste von Zuständen, zählt die
App in deren Reihenfolge ab 0. Alle anderen Texte bekommen erst dann eine Zahl, wenn du sie in
der Entität unter **Zahl zu jedem Text** einträgst.

Mehrere Zahlen werden zusammen gespeichert und gelten für neue Werte. Haben vorhandene Werte
noch eine andere Zahl, nennt die App ihre Anzahl und passt sie mit **Anpassen** an. Für ganze
Reihen, auch für Texte, die Home Assistant nicht mehr kennt, gibt es den Auftrag **Zahlen zu
Texten**.

Version 0.2.0 hat manchen Texten unpassende Zahlen gegeben. Unter **Vorgaben** steht dann
**Zahlen zu Texten neu bestimmen** mit alter und neuer Zahl je Entität.

## Verlauf

- **Wert oder Attribut:** Graph, Liste und Korrektur zeigen immer genau eines davon.
- **Zeitraum:** „Alles“ reicht vom ersten bis zum letzten Wert. Die Pfeile blättern um die
  gewählte Zeitspanne, zum Beispiel einen Tag. Mit den Datumsfeldern geht jeder Zeitraum.
- **Bereich markieren:** im Graph mit Maus oder Finger ziehen. Die Liste zeigt dann genau diese
  Werte, zum Hineinzoomen, Korrigieren oder Löschen. Ein Klick markiert die Stelle darunter.
- **Zoomen:** Strg und Mausrad an der Stelle des Zeigers, am Handy mit zwei Fingern.
- **Min und Max** sind anklickbar und springen zu der Stelle. Einzelne Ausreißer bleiben auch
  über Jahre sichtbar.
- **Korrigieren** ändert den Wert und die Attribute eines Zeitpunkts, der Zeitstempel bleibt.
- **Löschen** entfernt den ganzen Zeitpunkt. Ist ein Attribut gewählt, verschwindet nur dieses.

Verlauf, Statistik und Energie-Dashboard in Home Assistant bleiben unberührt.

| Taste | Wirkung |
| --- | --- |
| ← → | Zeitspanne zurück oder vor |
| + − | Zoomen |
| ↑ ↓ | Vorherige oder nächste Entität |
| / | Suchen |
| Esc | Zurück zum vorherigen Zeitraum |

Lange Zeiträume mit vielen Werten merkt sich die App stundenweise (kleinster Wert, größter Wert,
Anzahl). Der erste Aufruf dauert deshalb länger, danach geht es schnell.

### Vergleichen

**Vergleichen** legt eine zweite Reihe in den Graph: eine andere Entität, Messreihe oder
Datenbank auf demselben Server. Darunter stehen Verlauf, Mittel und größte Abweichung. Passt die
zweite Reihe mit einem Faktor oder Offset besser, schlägt die App beide vor und setzt sie auf
Wunsch in **Daten übernehmen** ein. Der Vergleich ändert keine Werte.

## Datenpflege

Jeder Auftrag läuft gleich ab: auswählen, **Vorschau** ansehen, bestätigen. Vorher ändert sich
nichts. Während er läuft, zeichnet die App normal weiter auf. **Abbrechen** stellt alles wieder
her.

| Auftrag | Zweck |
| --- | --- |
| Daten übernehmen | Werte aus einer anderen Messreihe, Datenbank (InfluxDB 1.x), CSV-Datei, dem Verlauf oder der Statistik von Home Assistant |
| Alte Werte verdichten | Mittelwerte bilden oder gleiche Werte entfernen, einmal oder künftig jede Nacht |
| Zahlen zu Texten | Allen gespeicherten Texten einer Reihe eine Zahl geben, auch einem Datum |
| Stufen ergänzen | Alte Zustände ohne schräge Linien: der alte Zustand kommt vor jeder Änderung noch einmal dazu |
| In HA-Statistik schreiben | Ältere Stundenwerte für Energie-Dashboard und Statistik-Karten in Home Assistant |
| Ausreißer suchen | Unmögliche Werte finden und entfernen: zu klein, zu groß, kurze Sprünge, gefallene Zähler |
| Zeitraum ändern | Alle Werte einer Zeit löschen, auf einen Wert setzen oder umrechnen |
| Messreihe kopieren | Zum gefahrlosen Ausprobieren, das Original bleibt |
| Messreihen löschen | Komplett aus der Datenbank entfernen, auch solche, die nicht mehr aufgezeichnet werden |

Das **Protokoll** zeigt jeden Eingriff und nimmt ihn auf Wunsch zurück. Die Sicherungen liegen
30 Tage im Datenordner der App, aber nicht in Backups von Home Assistant. Ist der Platz knapp, beginnt der Auftrag nicht oder bricht ab und
stellt alles wieder her. Beim Löschen von Messreihen lässt sich die Sicherung abwählen, dann gibt
es kein Zurück.

### Aufgaben

Aufträge laufen nacheinander. Läuft schon einer, stellt sich der nächste an. **Aufgaben** ganz oben
in der Datenpflege zeigt, was läuft, was wartet und was die letzten Aufträge ergeben haben, auch
das nächtliche Verdichten.

- **Streichen** nimmt einen wartenden Auftrag heraus, **Abbrechen** beendet den laufenden.
- Der laufende Auftrag zeigt, wie viele Werte er durch hat, bei welchem Monat und welcher Entität er
  ist und wie lange er schon läuft. Ist InfluxDB oder Home Assistant kurz weg, wartet er und macht
  dann weiter.
- Jeder Auftrag schaut beim Start noch einmal nach, was dann in der Datenbank steht. Schlägt einer
  fehl, laufen die anderen weiter.
- Wird die App beendet, starten wartende Aufträge danach nicht von selbst. Sie stehen als nicht
  erledigt in der Liste.

### Daten übernehmen

- **Nur die Zeit davor** ist der Standard und fasst vorhandene Werte nicht an. Alternativ füllt
  die App auch Lücken ab 3 Stunden, oder die Quelle ersetzt das Ziel.
- **Faktor** und **Offset** gleichen Einheiten an: neu = alt × Faktor + Offset, zum Beispiel
  Faktor 0,001 von Wh nach kWh. Überschneiden sich beide Reihen, vergleicht die App sie und schlägt
  den Faktor vor.
- **CSV:** Trennzeichen, Datum und Dezimalkomma werden erkannt. Eine Spalte enthält die Zeit, eine
  den Wert.
- **HA-Statistik** hat einen Wert je Stunde, dafür reicht sie oft Jahre zurück.
- Übernommene Werte tragen das Tag `source` mit `import-…`.

### Attribute nachtragen

Ein Attribut, das du später einschaltest, fehlt in den Werten davor. Die App bietet dann an, es aus
Home Assistant zu ergänzen. Später geht das bei der Entität unter **Attribute nachtragen**.

- **HA-Verlauf** reicht so weit zurück, wie Home Assistant Einzelwerte aufhebt, üblich sind
  10 Tage.
- Für ältere Werte eine andere Messreihe oder Datenbank wählen und bei „Was gilt“ **Nur fehlende
  Attribute ergänzen**. Die Felder müssen dort so heißen wie hier, bei der InfluxDB-Integration
  von Home Assistant ist das so.
- Jeder gespeicherte Wert bekommt das Attribut, das zu seiner Zeit galt. Vorhandenes wird nie
  überschrieben. War ein Attribut damals nicht bekannt, bleibt es leer.
- Neue Zeitpunkte entstehen nicht. Hat sich zwischen zwei Werten nur das Attribut geändert, ist
  das erst ab dem nächsten Wert zu sehen.

### Alte Werte verdichten

**Mittelwert:** zum Beispiel Werte, die älter als ein Jahr sind, auf 5 Minuten zusammenfassen.
Oder ein Sensor sendet viel zu oft, dann ab einem Tag auf 5 Sekunden bis eine Stunde.

- Aus Messwerten wird der nach Dauer gewichtete Mittelwert. Kleinster und größter Wert bleiben als
  `logger_min` und `logger_max` am selben Punkt erhalten. Zähler behalten ihren letzten Stand.
- Texte und Schalter bleiben unverändert.
- Die **Vorschau** beginnt an einer Stelle der letzten Tage, an der sich viel tut. Mit den Pfeilen,
  der Länge oder dem Datum siehst du jeden anderen Ausschnitt, mit der Maus oder zwei Fingern
  zoomst du hinein. Die helle Fläche reicht vom kleinsten bis zum größten Wert.

**Gleiche Werte entfernen:** Von gleichen Werten hintereinander bleiben der erste und der letzte,
aus 000000111111 wird 0011. Das geht auch mit Texten und Schaltern, kein Wert wird verändert.

- **Mindestens ein Wert alle** lässt auch dazwischen Werte stehen, zum Beispiel alle 10 Minuten.
  So entstehen in Grafana keine Lücken. Echte Pausen bleiben, wie sie sind.
- Bei sehr vielen Werten ist die Zahl in der Vorschau aus Stichproben geschätzt.

Für beide gilt:

- **Künftig automatisch** macht daraus eine Regel. Sie läuft nachts zwischen 2 und 5 Uhr. Ohne
  diesen Schalter bleibt es bei dem einen Mal.
- Nach 30 Tagen ist die Sicherung weg, die Einzelwerte lassen sich dann nicht mehr herstellen.

Der höchste Wert je Tag, auch über verdichtete Zeiten hinweg, zum Beispiel in Grafana:

```sql
SELECT max("value"), max("logger_max") FROM "sensor.beispiel" WHERE $timeFilter GROUP BY time(1d)
```

### Stufen ergänzen

Die InfluxDB-Integration von Home Assistant schreibt nur Änderungen. Grafana verbindet die Punkte,
und aus Ventil zu, Ventil auf wird eine Schräge über Stunden. Der Auftrag ergänzt den alten Zustand
1 ms vor jeder Änderung, so wie es die App beim Aufzeichnen macht.

- Das geht nur mit **festen Zuständen**: Texte, Schalter und Zahlen ohne Einheit mit höchstens 20
  verschiedenen ganzen Werten. Messwerte und Zähler lehnt die App ab, zwischen zwei Messwerten wird
  nichts erfunden.
- Ohne gewählte Entität gilt er für alle aufgezeichneten mit festen Zuständen.
- **Gleichen Wert wiederholen** schreibt den Zustand zusätzlich alle 5 bis 60 Minuten. Nötig ist
  das nur, wenn Grafana in jedem Zeitraum einen Punkt finden soll. Alle 10 Minuten sind rund 52.000
  Werte pro Jahr und Entität.
- **Ausfälle bleiben leer:** Stand über 30 Minuten lang kein einziger Wert in der Datenbank, war
  Home Assistant aus. Dort wird nichts ergänzt. War nur das eine Gerät nicht erreichbar, steht das
  in alten Daten nirgends, dann gilt der letzte Zustand bis zur nächsten Änderung.
- Ergänzte Werte tragen `logger_repeated`. Vorhandene bleiben, wie sie sind, und ein zweiter Lauf
  ergänzt nichts doppelt.
- Texte ohne Zahl zeichnet Grafana nicht. Die Vorschau weist darauf hin, dann hilft **Zahlen zu
  Texten**, vorher oder nachher.

### In HA-Statistik schreiben

Home Assistant hebt Einzelwerte nur etwa 10 Tage auf, seine Statistik mit einem Wert je Stunde
dagegen für immer. Sie beginnt aber erst mit dem Tag, an dem es die Entität gab. Der Auftrag füllt
die Zeit davor mit den Werten aus InfluxDB. Danach reichen Energie-Dashboard und Statistik-Karten
genauso weit zurück.

- **Backup:** Ohne Backup von Home Assistant mit Datenbank geht es nicht. Eines aus den letzten
  24 Stunden erkennt die App selbst, sonst bestätigst du es.
- **Welche Entitäten:** nur Zahlen, zu denen Home Assistant schon eine Statistik führt, also mit
  `state_class`. Texte, Schalter und Richtungen in Grad gehen nicht.
- **Was sich ändert:** Nur Stunden vor der ersten Statistik kommen dazu. Der Verbrauch je Stunde,
  Tag und Monat, den Home Assistant schon kennt, bleibt. Einzige Ausnahme ist seine allererste
  Stunde: Sie war unvollständig und bekommt ihren ganzen Verbrauch.
- **Messwerte** bekommen Mittelwert nach Zeit, Min und Max. Pausen ab 3 Stunden bleiben leer.
- **Zähler** bekommen Stand und Summe. Beginnt ein Zähler neu, etwa nach einem Tausch oder jeden Tag
  um Mitternacht, läuft die Summe ohne Sprung weiter. Weil die Jahre davor mitzählen, wird die Summe
  insgesamt höher. Kurze falsche Werte wie eine 0 werden
  ausgelassen. Beides steht in der Vorschau.
- **Größter Zuwachs je Stunde:** Hat ein neuer Zähler einen höheren Stand als der alte, sieht das wie
  ein riesiger Verbrauch aus. Die Vorschau weist darauf hin, und mit dieser Grenze zählt er nicht mit.
- **Vergleich:** Die App prüft an den Stunden, die beide kennen, ob die Werte und die Einheit
  passen. Wh und kWh rechnet sie um. Passt es nicht, schreibt sie nichts.
- **Platz:** rund 8.800 Zeilen je Entität und Jahr, und zwar für immer. Also nur, was du im Dashboard
  brauchst.

Die App benutzt dafür die Befehle von Home Assistant und greift nicht selbst auf dessen Datenbank
zu. Rückgängig löscht die Stunden wieder und stellt die Summen zurück, 30 Tage lang. Danach hilft
nur das Backup.

### Messreihe kopieren

Kopiert eine Messreihe mit allen Feldern und Tags unter einem neuen Namen in dieselbe Datenbank,
ganz oder nur die letzten Tage. Ein typischer Test:

1. Messreihe kopieren.
2. Die Kopie verdichten, umrechnen oder von Ausreißern befreien.
3. Auf der Seite der Kopie **Mit Original vergleichen**.
4. Passt es, denselben Auftrag mit dem Original starten. **Kopie löschen** räumt auf.

Kopien stehen unter **Entitäten** in einer eigenen Gruppe. In sie wird nichts Neues geschrieben, und
Regeln haben sie keine. Sie brauchen in InfluxDB so viel Platz wie das Original.

### Messreihen löschen

Hier stehen Reihen, die nicht aufgezeichnet werden. Bekommt eine davon in den letzten 24 Stunden noch
Werte, etwa von Home Assistant selbst, steht sie nur in der Suche, denn sie ist nicht unbenutzt.
Reihen anderer Programme lassen sich mit
**Behalten** schützen. Sie gelten dann nicht mehr als unbenutzt und lassen sich erst nach
**Freigeben** löschen.

## Status und Überwachung

**Status** zeigt oben, ob alles geschrieben wird, und darunter Meldungen mit einem Knopf zur
passenden Stelle. Es folgen Größe, Zuwachs und Aufbewahrung der Datenbank und die Entitäten, die
am meisten schreiben. Löscht InfluxDB alte Werte von selbst, steht das dort in Rot. Der Zuwachs
braucht ein paar Tage, weil die App die Größe einmal am Tag notiert.

**Größte Messreihen** zeigt, wer am meisten Platz belegt, mit einem direkten Weg zum Verdichten oder
Löschen. InfluxDB 1.x nennt nur die Größe der ganzen Datenbank. Die App zählt deshalb die Werte
jeder Messreihe und verteilt die Größe danach. Das ist eine Schätzung, die Reihenfolge stimmt aber
in der Regel. Gezählt wird im Hintergrund, wenn du die Seite öffnest und die letzte Zählung älter
als ein Tag ist. Frei wird der Platz erst, wenn InfluxDB seine Dateien neu ordnet, das kann Stunden
dauern.

**Melden, wenn nichts kommt** meldet eine Entität, die länger als eingestellt nichts mehr
geschickt hat. Am besten nur bei Entitäten einschalten, die regelmäßig senden.

Für eigene Meldungen gibt es in Home Assistant zwei Entitäten:

- `binary_sensor.influx_logger_problem` ist an, sobald etwas zu melden ist. Attribute:
  `messages`, `silent_entities` und `held_values`.
- `sensor.influx_logger_last_write` zeigt den letzten Schreibvorgang, sein Attribut `connected`
  die Verbindung zur Datenbank. Er wird alle fünf Minuten und bei jedem Wechsel aktualisiert.

```yaml
alias: Influx Logger meldet ein Problem
triggers:
  - trigger: state
    entity_id: binary_sensor.influx_logger_problem
    to: "on"
    for: "00:05:00"
actions:
  - action: notify.mobile_app_beispiel
    data:
      title: Influx Logger
      message: "{{ state_attr('binary_sensor.influx_logger_problem', 'messages') | join('\n') }}"
```

Steht die App selbst still, werden beide Entitäten nicht mehr aktualisiert. Dafür in den
App-Details **Watchdog** einschalten.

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

## Datenformat

Wie bei der InfluxDB-Integration von Home Assistant mit `measurement_attr: entity_id` und
den `tags_attributes` `friendly_name` und `device_name`:

- **Measurement:** Entitäts-ID oder der Name aus „Name in InfluxDB“
- **Tags:** `domain`, `entity_id`, `friendly_name`, `device_name`
- **Felder:** `value`, `state` und `value_bool`, siehe „Wie gespeichert wird“
- **Attribute:** Zahlen unter ihrem Namen, Texte mit `_str` am Ende
- **Zusätzliche Felder, nur wenn zutreffend:**
  - `logger_repeated` bei Wiederholungen und Stufen
  - `logger_changed_by` mit Automation, Skript oder Benutzer
  - `logger_corrected` nach einer Korrektur
  - `logger_min` und `logger_max` nach dem Verdichten
- **Zusätzliches Tag:** `source` bei übernommenen Werten

**Zurück zur Integration von Home Assistant:** Entitäten dort eintragen und die App beenden.
Mit den Einstellungen oben schreibt sie in dieselben Reihen weiter. Nicht fortgesetzt werden
`value_bool`, Zahlen zu Texten und Entitäten mit eigenem „Name in InfluxDB“.

## Direktlink

Jede Entität hat in der App eine feste Adresse, sie steht unten auf ihrer Seite.
Als Tipp-Aktion einer Dashboard-Karte:

```yaml
tap_action:
  action: navigate
  navigation_path: /app/local_influx_logger/sensor.beispiel
```

## Datenschutz

Die Zugangsdaten liegen nur im Datenordner der App. Sie sind damit auch in Backups von Home
Assistant enthalten. Nicht enthalten sind die Sicherungen des Protokolls und der Zwischenspeicher
der Graphen. Nach dem Einspielen eines Backups lassen sich ältere Eingriffe deshalb nicht mehr
rückgängig machen. Die App verbindet sich nur mit Home Assistant und der eingetragenen
Datenbank.
