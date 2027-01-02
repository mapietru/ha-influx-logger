# Changelog

## 0.8.0

**Vor dem Update ein Backup der App anlegen.** Einstellungen und gespeicherte Werte bleiben, wie
sie sind. Kein Auftrag startet von selbst.

Neu

- In HA-Statistik schreiben: Ältere Werte aus InfluxDB kommen als Stundenwerte in die
  Langzeitstatistik von Home Assistant, für Energie-Dashboard und Statistik-Karten. Zähler laufen
  ohne Sprung weiter, auch nach einem Zählertausch. Gefüllt wird nur die Zeit vor der ersten
  Statistik, mit Vorschau und Rückgängig. Nötig ist ein Backup von Home Assistant
- Aufgaben zeigen den Fortschritt in Werten, dazu Monat, Entität und Laufzeit, und ob der Auftrag
  gerade auf InfluxDB oder Home Assistant wartet
- „HA schreibt noch“ bei Entitäten, die in der App ausgeschaltet sind und trotzdem weiter Werte
  bekommen

Geändert

- Messreihen löschen: Reihen, die noch Werte bekommen, gelten nicht mehr als unbenutzt

Behoben

- Handy: Ein schon begonnener Auftrag ließ sich aus der Liste nicht wieder öffnen

## 0.7.0

**Vor dem Update ein Backup der App anlegen.** Einstellungen und gespeicherte Werte bleiben, wie
sie sind. Kein Auftrag startet von selbst.

Neu

- Stufen ergänzen: Alte Zustände wie Ventile, Schalter oder Betriebsarten bekommen vor jeder
  Änderung den alten Wert noch einmal, damit Grafana keine Schrägen zeichnet. Auf Wunsch auch
  wiederholte Werte. Messwerte und Zähler sind ausgenommen, Ausfälle von Home Assistant bleiben leer
- Hinweis unter „Status“ und bei der Entität, wenn Home Assistant selbst noch in dieselbe Datenbank
  schreibt, und welche Regeln deshalb nicht wirken
- Anleitung zum Umstieg von der InfluxDB-Integration

Behoben

- Daten übernehmen mit Lücken: Endete die Quelle mitten in einer Lücke, blieb diese leer
- Vorschau beim Verdichten: Der erste Ausschnitt war je nach Uhrzeit viel kürzer als gewählt

## 0.6.1

**Vor dem Update ein Backup der App anlegen.** Einstellungen und gespeicherte Werte bleiben, wie
sie sind. Kein Auftrag startet von selbst.

Neu

- Attribute nachtragen: Wird ein Attribut später eingeschaltet, lässt es sich in schon gespeicherte
  Werte ergänzen, aus dem HA-Verlauf oder einer anderen Datenbank. Vorhandenes wird nie
  überschrieben
- Vorschau beim Verdichten: Der Ausschnitt lässt sich verschieben, zoomen und per Datum wählen. Er
  beginnt dort, wo sich viel tut, und zeigt auch Min und Max

Behoben

- „HA-Verlauf übernehmen“ meldete immer, dass es keine weiteren Werte gibt, auch wenn welche
  angeboten wurden

## 0.6.0

**Vor dem Update ein Backup der App anlegen.** Einstellungen und gespeicherte Werte bleiben, wie
sie sind. Kein Auftrag startet von selbst.

Neu

- Aufgaben: Aufträge stellen sich an, statt abgelehnt zu werden. Die Liste zeigt, was läuft, was
  wartet und was die letzten 30 Aufträge ergeben haben, auch das nächtliche Verdichten
- Messreihe kopieren: zum gefahrlosen Ausprobieren. Alle Aufträge, der Verlauf und der Vergleich
  mit dem Original gehen auch mit der Kopie
- Größte Messreihen unter „Status“, mit direktem Weg zum Verdichten oder Löschen
- Verdichten auf 5 und 10 Sekunden

Geändert

- Verdichten auf kurze Abstände: Bei sehr vielen Werten ist die Zahl in der Vorschau geschätzt

Behoben

- Beim Verdichten zählte ein Wert, der genau mit dem Beginn eines Abschnitts endete, noch bei
  `logger_min` und `logger_max` dieses Abschnitts mit
- Lud die Seite im Hintergrund nach, galt ein offenes Auswahlmenü für Vorleseprogramme als zu
- Ein Klick auf „Abbrechen“ genau beim Aktualisieren der Anzeige konnte ins Leere gehen

## 0.5.0

**Vor dem Update ein Backup der App anlegen.** Einstellungen und gespeicherte Werte bleiben, wie
sie sind. Kein Auftrag startet von selbst.

Neu

- Vergleichen: zweite Entität, Messreihe oder Datenbank im selben Graph, mit Abweichung und
  Vorschlag für Faktor und Offset
- Gleiche Werte entfernen: zweite Art in „Alte Werte verdichten“, auch für Texte und Schalter,
  einmal oder jede Nacht
- Zahlen zu Texten: neuer Auftrag für eine ganze Reihe, mit Vorschau und Rückgängig
- Datum als Unix-Zeit speichern, auf Wunsch auch nachträglich
- Graph: 24 h, Zoom mit Strg und Mausrad oder zwei Fingern, Tasten zum Blättern, Zoomen und
  Wechseln der Entität. Min und Max springen zu der Stelle
- Auswahl mit Suche, in allen Aufträgen gleich
- Verdichten auf 15 und 30 Sekunden, gleichen Wert nach 1 und 5 Minuten wiederholen
- „Stufe statt Schräge“ auch je Entität einstellbar
- Messreihen anderer Programme mit „Behalten“ vor dem Löschen schützen
- Link zu den Details der Entität in Home Assistant

Geändert

- Lange Zeiträume mit vielen Millionen Werten erscheinen viel schneller, Ausreißer bleiben sichtbar
- „Faktor“ und „Offset“ statt „Malnehmen mit“ und „Danach dazuzählen“
- Texte und Schalter bekommen bei jeder Änderung eine Stufe, also einen Punkt mehr. Wer das nicht
  möchte, stellt „Stufe statt Schräge“ auf „aus“
- Sicherungen des Protokolls sind nicht mehr in Backups von Home Assistant enthalten
- Der Filter „Neu“ ist entfallen

Behoben

- „Stufe statt Schräge“ und „Gleichen Wert wiederholen“ wirken jetzt auch bei „Jeder Empfang“
- Nach langen Pausen zeichnet der Graph eine Stufe statt einer Schräge
- Zwei Regeln schnell nacheinander geändert: Die erste Änderung konnte verloren gehen
- Halb eingetippte Texte unter „Zahl zu jedem Text“ konnten beim Neuzeichnen verschwinden

## 0.4.0

**Vor dem Update ein Backup der App anlegen.** Einstellungen und gespeicherte Werte bleiben, wie
sie sind. Nach dem Update ändert sich nichts davon von selbst.

Neu

- Neue Oberfläche mit vier Bereichen: Entitäten, Datenpflege, Status, Vorgaben. Verlauf und
  Regeln einer Entität stehen auf einer Seite, die Liste zeigt kleine Verlaufskurven
- Datenpflege: Jeder Auftrag hat eine Vorschau und lässt sich 30 Tage lang rückgängig machen
  - Daten übernehmen aus einer anderen Messreihe oder Datenbank, CSV-Datei oder HA-Statistik
  - Alte Werte verdichten, einmal oder künftig jede Nacht, mit kleinstem und größtem Wert
  - Ausreißer suchen, Zeitraum löschen, setzen oder umrechnen, ganze Messreihen löschen
- Zählersprünge werden geprüft und zurückgehalten, eingeschaltet für `total_increasing`. Je
  Entität zusätzlich „Plötzliche 0“ und „Größter Sprung“
- Überwachung: „Melden, wenn nichts kommt“ je Entität und
  `binary_sensor.influx_logger_problem` für eigene Meldungen
- Status: wer am meisten schreibt, Werte je Stunde

Geändert

- Die Größe der Datenbank braucht keine besonderen Rechte mehr
- Lange Zeiträume werden viel schneller gelesen
- Technische Attribute sind zusammengefasst

Datenformat

- Neue Felder `logger_min` und `logger_max` nur an verdichteten Werten, das Tag `source` nur an
  übernommenen Werten

## 0.3.0

**Vor dem Update ein Backup der App anlegen.** Das Datenformat bleibt gleich.

Neu

- Verlauf: Wert oder Attribut wählen, Graph, Liste und Korrektur beziehen sich darauf
- Bereich im Graph markieren, die Liste zeigt genau diese Werte
- Zeiträume von „Letzte Stunde“ bis „Alles“, Blättern um die gewählte Zeitspanne
- Attribute lassen sich korrigieren und einzeln löschen
- Liste: Etage und Raum vorn, Breiten nach Inhalt, verschiebbare Trennlinie, einklappbare
  Gruppen, zusätzliche Attribute zum Aufklappen und Aufzeichnen
- Einschalten öffnet die Einstellungen der Entität
- Status: Aufbewahrung, Größe, Zuwachs, älteste und neueste Werte, geschriebene Werte am Tag

Geändert

- Eine Zahl bekommen von selbst nur bekannte Paare, jetzt auch deutsche, und Entitäten mit
  fester Liste. Andere Texte erst, wenn eine Zahl eingetragen wird
- Zahlen werden zusammen gespeichert, vorhandene Werte lassen sich anpassen
- Zahlen aus 0.2.0 bleiben. Unter „Vorgaben“ lassen sie sich mit Vorschau neu bestimmen
- Datenbank: ein Knopf „Prüfen und speichern“, ein fehlerhafter Zugang wird nicht gespeichert

Behoben

- Der Graph zeigt immer den gespeicherten Text, auch wenn sich dessen Zahl geändert hat
- „An“ und „Aus“ bekommen 1 und 0 statt fortlaufender Zahlen
- Abgeschnittene Texte in Auswahlfeldern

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
