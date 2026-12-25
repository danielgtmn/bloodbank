# Architektur und Plan

Stand 2026-12-25. Schritt 1 ist umgesetzt und gemessen. Von Schritt 2 gibt es den
geprüften Raft-Kern, noch ohne Anschluss an die Datenbank. Die Schritte 3 und 4 sind Planung.

## Entscheidungen

- **Sprache Blood**, weil es ein Experiment ist. Für echte Daten war Rust die Empfehlung: Blood hat vor
  1.0 keine Abwärtskompatibilität, der Ownership-Checker hat bekannte Lücken, TLS ist nicht auditiert.
- **Vorbild Cosmos DB.** Partition Key ist von Anfang an Pflicht, weil Verteilung, Transaktionen und
  Parallelität darauf aufbauen.
- **Speicher ist das Blood-Paket `kv`** (LSM, WAL, Snapshots, Transaktionen). `KvDb.get` verlangt
  exklusiven Zugriff (`mut db`), deshalb bekommt jede Partition eine eigene `KvDb`.
- **Vorerst nicht:** Schreiben in mehreren Regionen, Request Units, Kompatibilität mit Cosmos-SDKs.

## Schritte

1. Ein Server, viele Partitionen: Dokumente, Partition Key, automatischer Index, Filter, ETag, HTTP-API.
   Danach gegen MongoDB messen.
2. Drei Server: Raft je Partition, Failover, Konsistenzstufen Strong und Session, simulierte Ausfälle.
   Raft zuerst mit dem Paket `verify` als Modell prüfen. Im Blood-Repo gibt es kein Raft.
3. Partitionen verschieben und teilen, Change Feed.
4. Mehrere Regionen, zuerst nur mit Lesekopien.

TTL gehört zum Zielbild, ist aber nicht Teil von Schritt 1.

## Schritt 1

### Aufbau

| Datei | Inhalt |
|---|---|
| `src/keys.blood` | Schlüsselkodierung, Zuordnung zu Partitionen |
| `src/document.blood`, `src/collection.blood` | Dokumente und Collections prüfen, Felder für Index und Filter finden |
| `src/query.blood` | Abfragen lesen, Zugriffsweg wählen, vergleichen |
| `src/partition.blood` | Eine `KvDb`: Gruppen schreiben, lesen, aufräumen |
| `src/engine.blood` | Alle Partitionen, Collections, Blättern, Wartung |
| `src/api.blood`, `src/main.blood` | HTTP und Programmstart |

### Threads und Schreiben

- Ein Reactor nimmt Anfragen an, ein `http.WorkerPool` beantwortet sie (`BodyPlan.Worker`). Alle Worker teilen
  sich eine `Engine`. `http.serve_sharded_until` ist nicht nötig, solange ein Reactor reicht (siehe Messwerte).
- **Group Commit:** Jede Partition hat eine Warteschlange vor ihrem Mutex. Wer den Mutex bekommt, schreibt alle
  wartenden Änderungen mit einem Sync. Mehr Partitionen allein halfen auf dem Mac kaum (227 auf 522 sichere
  Schreibvorgänge/s mit 64 Clients), weil das Gerät volle Syncs nacheinander ausführt.
- Eine abgelehnte Änderung stört die anderen in der Gruppe nicht. Scheitert das Schreiben selbst, scheitern alle.
- Während eine Partition synchronisiert, warten auch ihre Leser: `KvDb.get` verlangt exklusiven Zugriff.

### Partitionen

- Feste Zahl physischer Partitionen, beim Anlegen des Datenordners festgelegt (Standard 16), je ein Ordner mit
  einer `KvDb`. Eine weitere `KvDb` (`meta`) hält Partitionszahl, Collections und gelöschte Collections.
- Zuordnung über `std.hash.fnv1a` des Partition Keys. Alle Collections teilen sich die Partitionen, getrennt
  durch die Collection-ID im Schlüssel. IDs werden nie wiederverwendet.
- Partition Keys sind Texte. Eine Collection nennt den Pfad dazu, etwa `customer` oder `address.city`.

### Schlüssel in einer Partition

| Schlüssel | Wert |
|---|---|
| `c` | Zähler der letzten Änderung (u64) |
| `d` · Collection-ID · Partition Key · Dokument-ID | Zählerstand (u64) · Dokument als JSON |
| `i` · Collection-ID · Pfad · Wert · Partition Key · Dokument-ID | leer |

- Collection-ID als u32 big-endian. In Texten wird `00` zu `00 FF`, das Ende ist `00 01`.
- Werte mit Typ-Byte: null, false, true, Zahl (f64, sortierbar kodiert, `-0` wird `0`), Text (auf 256 Byte
  gekürzt). Der Index liefert nur Kandidaten, jeder Filter wird am Dokument erneut geprüft.
- Bei `=` mit Partition Key ist der Bereich genau. Bei `<`, `>` usw. mit Partition Key werden auch Schlüssel
  fremder Partition Keys gelesen, aber nicht deren Dokumente.
- Dokument, Indexänderungen und Zähler gehen in einem `WriteBatch` atomar auf die Platte.
- Der Zähler ist das ETag. Er steigt nur, auch über Löschen und Neuanlegen hinweg, und kann später die
  Reihenfolge des Change Feeds vorgeben. Jede Partition zählt für sich.

### Index und Abfragen

- Alle skalaren Felder, verschachtelt als `a.b`, Array-Elemente unter `tags[]`. Pfade je Collection
  ausschließbar, auch ganze Teilbäume. Die Ausnahmen stehen seit dem Anlegen fest.
- Felder mit `.`, `[` oder `]` im Namen werden gespeichert, aber weder indiziert noch filterbar. Pfade über
  512 Byte werden nicht indiziert.
- Zahlen vergleichen als f64: Ganze Zahlen über 2^53 können als gleich gelten. Zahlen außerhalb von f64 werden
  gespeichert, aber nicht gefunden.
- Verglichen wird nur innerhalb einer Art. `!=` verlangt, dass es einen Wert gibt. `!=` und `contains` nutzen
  keinen Index.
- Trifft eine Bereichsabfrage mehrere Elemente eines Arrays, zählt nur der kleinste Indexschlüssel des Dokuments
  im Bereich. So erscheint es einmal, auch über Seiten hinweg.
- `order_by` durchläuft auf jeder Seite alle Kandidaten und behält nur die Seite im Speicher (Grenze 64 MiB).
  Dokumente ohne das Feld stehen vorn. Es zählen die ersten 1.024 Byte eines Textes.
- Seiten sind kein Snapshot: Änderungen zwischen zwei Seiten können sichtbar werden.

### HTTP-API

Ohne Anmeldung, darum standardmäßig nur `127.0.0.1` und nur unter lokalen Hostnamen (Schutz vor DNS-Rebinding).
Inhalte brauchen `Content-Type: application/json`, damit fremde Webseiten im Browser nichts schreiben können.

| Aufruf | Wirkung |
|---|---|
| `GET /health` | Lebenszeichen |
| `POST /collections`, `GET /collections`, `GET`/`DELETE /collections/{c}` | Collections verwalten |
| `POST /collections/{c}/docs` | Anlegen, 409 wenn vorhanden, ID wird bei Bedarf erzeugt |
| `GET`/`PUT`/`DELETE /collections/{c}/docs/{id}?pk=…` | Lesen, Upsert (`pk` optional), Löschen |
| `POST /collections/{c}/batch` | Mehrere Änderungen atomar innerhalb eines Partition Keys |
| `POST /collections/{c}/query` | Filtern, sortieren, blättern |

- Collection: `{name, partition_key, exclude?}`.
- `If-Match` führt bei veraltetem ETag zu 412, `If-None-Match: *` verhindert Überschreiben. Beim Lesen liefert
  `If-None-Match` 304.
- Das Dokument trägt beim Lesen `_etag`; beim Schreiben wird ein mitgeschicktes `_etag` ignoriert.
- Batch: `{partition_key, operations: [{op, document?, id?, if_match?}]}` mit `create`, `upsert`, `replace`,
  `delete`. Ein Fehler nennt in `operation` die gescheiterte Stelle.
- Abfrage: `{partition_key?, filter: [{path, op, value}], order_by?: {path, direction}, limit, continuation?}`,
  verknüpft mit UND. Operatoren: `=`, `!=`, `<`, `<=`, `>`, `>=`, `contains`. Weiterlesen, bis `continuation`
  `null` ist; die letzte Seite kann leer sein.
- `stats` nennt den genutzten Index und die Zahl gelesener Schlüssel und Dokumente.
- Fehler: `{error: {code, message, operation?}}`. Nur was `http` selbst abweist, etwa zu große Anfragen, kommt
  als einfacher Text.

Grenzen: Dokument 1 MiB, Anfrage 8 MiB, 1.000 Änderungen je Batch, ID 255 Byte, Partition Key 1.024 Byte,
20.000 indizierte Werte je Dokument, 1.000 Dokumente oder rund 8 MiB je Seite. IDs dürfen `/`, `\`, `?`, `#`,
Steuerzeichen und am Ende Punkt oder Leerzeichen nicht enthalten, weil `http` solche Adressen ablehnt.

### Dauerhaftigkeit

`--durability stable` (Standard) bestätigt nach `fsync`, auf dem Mac `F_FULLFSYNC`. `ordered` nutzt `fdatasync`
oder `F_BARRIERFSYNC`, `async` wartet gar nicht. Änderungen an Collections sind immer `stable`.

### Wartung

Ein eigener Thread schaut jede Sekunde nach:

- Daten gelöschter Collections entfernen, in Portionen von 2.000 Schlüsseln. Der Vermerk in `meta` verschwindet
  erst, wenn alles weg ist; nach einem Absturz geht es beim Start weiter.
- Ab 64 MiB überschriebener großer Dokumente eine Partition zusammenführen und `blob_gc` aufrufen. Währenddessen
  steht die Partition. Der Zähler dafür beginnt nach jedem Start bei null.

### Bekannte Lücken

- Nach einem Schreibfehler der Platte (`Poisoned`, `CommitUnknown`) nimmt die Partition bis zum Neustart keine
  Änderungen an und antwortet mit 503.
- Sortieren nutzt keinen Index, auch wenn es einen passenden gäbe.
- Abfragen ohne Partition Key gehen die Partitionen nacheinander durch.
- Ein Trap beendet den ganzen Server. Es gibt keinen Schutz dagegen außer einem Neustart von außen.

### Tests

- `blood test`: Schlüsselsortierung, Indexpflege, ETags, Batches, Gruppen, Aufräumen, dazu zufällige Abfragen über
  alle Seiten im Vergleich mit einem vollständigen Durchlauf.
- `python3 tests/e2e.py ./bbank`: der gebaute Server über HTTP, dreimal `kill -9` mitten im Schreiben. Alles
  Bestätigte muss danach da sein, und der Index muss passen. Einen Stromausfall prüft das nicht.
- `bench/run.sh`: Vergleich mit MongoDB in Containern.

## Vergleich mit MongoDB

MongoDB 8.3.18, beide im Container unter Linux arm64 (Docker auf Apple M4 Max), nacheinander, je 8 CPUs und 4 GB.
Geschrieben wird mit Bestätigung nach dem Sync: `stable` und `{w: 1, j: true}`. 100.000 Dokumente zu etwa 350 Byte,
1.000 Partition Keys. Vorgänge je Sekunde als Median (kleinster–größter Lauf); 3 Läufe, Ändern und Anlegen 9.

| Arbeitslast | Clients | Bloodbank | MongoDB, alle Felder indiziert | MongoDB, nur nötige Indizes |
|---|---|---|---|---|
| Laden (Dokumente/s, 100er-Batches) | 16 | 329.245 (306.839–348.123) | 194.783 (188.212–194.888) | 296.939 (281.247–392.602) |
| Ein Dokument lesen | 1 | 19.245 (17.982–19.442), p99 0,1 ms | 33.198 (32.807–34.303), p99 < 0,1 ms | 34.214 (33.541–35.283), p99 < 0,1 ms |
| Ein Dokument lesen | 64 | 140.236 (138.015–147.206), p99 1,0 ms | 174.448 (171.907–190.253), p99 2,4 ms | 174.200 (170.733–177.802), p99 2,2 ms |
| `=` ohne Partition Key, 20 Treffer | 1 | 4.961 (4.446–5.109), p99 0,3 ms | 15.955 (15.499–16.174), p99 0,1 ms | 16.797 (15.524–17.602), p99 0,1 ms |
| `=` ohne Partition Key, 20 Treffer | 64 | 55.343 (52.754–58.776), p99 3,6 ms | 99.148 (96.706–105.829), p99 4,0 ms | 95.487 (95.259–97.881), p99 4,3 ms |
| Bereich im Partition Key, 20 Treffer | 1 | 8.849 (8.461–9.256), p99 0,2 ms | 15.925 (12.638–16.385), p99 0,1 ms | 17.333 (13.734–18.271), p99 0,1 ms |
| Bereich im Partition Key, 20 Treffer | 64 | 89.935 (88.698–91.449), p99 1,8 ms | 99.706 (99.434–102.386), p99 3,9 ms | 98.663 (87.951–98.779), p99 4,2 ms |
| Ändern | 1 | 2.079 (793–2.261), p99 0,9 ms | 1.925 (465–2.154), p99 1,1 ms | 1.936 (450–2.175), p99 1,0 ms |
| Ändern | 64 | 20.180 (14.951–21.780), p99 6,6 ms | 39.824 (11.428–46.476), p99 3,5 ms | 42.847 (13.404–49.375), p99 3,0 ms |
| Anlegen | 1 | 1.795 (358–1.925), p99 0,9 ms | 1.674 (468–2.144), p99 1,0 ms | 2.014 (362–2.187), p99 0,9 ms |
| Anlegen | 64 | 15.631 (7.095–16.909), p99 8,7 ms | 38.026 (15.847–45.187), p99 3,9 ms | 44.790 (11.820–48.580), p99 3,1 ms |

- **MongoDB ist meist schneller.** Bei 64 Clients liest es 1,2-mal so schnell und führt Abfragen 1,1- bis 1,8-mal so
  schnell aus. Beim Schreiben schafft es etwa das Doppelte bis Dreifache. Mit einem Client sind Lesen und Abfragen
  1,7- bis 3,4-mal so schnell, das Schreiben ist gleichauf, weil dort der Sync die Zeit bestimmt.
- **Bloodbank ist nur beim Laden schneller**, und nur gegen MongoDB mit Index auf allen Feldern.
- Vermutete Gründe, nicht im Einzelnen nachgemessen: HTTP und JSON statt eines binären Protokolls, Prüfen jedes
  Treffers am JSON, und beim Schreiben 16 getrennte Logs mit je eigenem Sync statt eines gemeinsamen.
- **Einschränkungen:** Der Sync in der Docker-VM schwankt stark und reicht womöglich nicht bis zur Platte; das gilt für
  beide. Alle Daten passen in den Speicher. x86-64 und echte Server sind nicht gemessen.
- Der Client zählt Antworten nur. In einem ersten Lauf hatte die Speicherbereinigung des Go-Clients MongoDB so
  gebremst, dass Bloodbank bei Abfragen fälschlich vorn lag.

**Aufräumen unter Last** (Mac, eine Partition, `async`): Beim Überschreiben von rund 4 GB in 25 s belegte der Ordner
höchstens 221 MB und danach 20 MB, so viel wie die lebenden Daten. Gleichzeitiges Lesen: p50 0,2 ms, p99 79 ms,
höchstens 250 ms.
## Schritt 2: Raft-Kern

`src/raft/raft.blood` enthält Wahl, Replikation und bestätigtes Lesen als reine Logik ohne Uhr, Netz und Platte.
`src/raft/pace.blood` macht aus gleichmäßigen Takten Wahlen und Lebenszeichen. **Der Server benutzt beides noch
nicht**, darum meldet `blood lint` die Funktionen als `unwired_export`.

- Der Aufrufer muss `term`, `voted_for` und `log` dauerhaft speichern, **bevor** er `outbox` versendet.
- Ein neuer Leader schreibt sofort einen leeren Eintrag. Erst wenn der feststeht, stehen auch ältere fest und Lesen
  ist erlaubt.
- `Raft.read` ist die Grundlage für die Stufe Strong: Eine Mehrheit bestätigt, dass der Leader noch Leader ist.
- Nachrichten gelten als wohlgeformt. Absender, Nummern und Größen muss der Netzteil beim Einlesen prüfen, sonst
  kann eine kaputte Nachricht einen Trap auslösen.

### Geprüft

Model Checker und Simulation treiben den echten Code an, nicht ein zweites Modell.

- **Vollständig** für drei Server, alle Reihenfolgen und Verluste von Nachrichten: zwei Wahlen mit einer Änderung,
  einem Absturz oder einem Lesevorgang, dazu eine Wahl mit Änderung und Lesen oder Absturz. Zusammen rund 2 Millionen
  Lagen. Größere Fälle sind nicht bewiesen.
- **Zufällig** mit drei und fünf Servern: Verlust, Dopplung, Vertauschung, Netztrennung, Abstürze, Protokolle in
  kleinen Portionen. Danach heilt das Netz, und alle müssen denselben Stand erreichen.
- **Zusagen:** höchstens ein Leader je Amtszeit, Feststehendes ändert sich nie, neue Leader kennen es, Protokolle
  widersprechen sich nicht, Lesen sieht nie einen veralteten Stand.
- `python3 tests/mutants.py` baut 20 Fehler ein, 13 davon in Raft, und verlangt, dass die Tests jeden finden.

### Fehlt noch für Schritt 2

1. Protokoll je Partition in der `KvDb` speichern und feststehende Einträge anwenden. ETags müssen auf allen
   Servern gleich ausfallen.
2. Protokoll kürzen und zurückgefallenen Servern einen Snapshot schicken.
3. Verbindung zwischen den Servern, Weiterleitung an den Leader, Verhalten beim Failover.
4. Stufen Strong und Session in der HTTP-API.
5. Ausfälle mit echten Prozessen testen und messen.

Bewusst später: Wechsel der Mitglieder und Pre-Vote. Ohne Pre-Vote kann ein Server, der nach einer Trennung
zurückkommt, einmal eine unnötige Wahl auslösen.

## Messwerte `kv`

Apple M4 Max, 200.000 Einträge à 256 Byte, ein Thread, 3 Läufe, ohne Netzwerk.

| Operation | pro Sekunde |
|---|---|
| Schreiben in 1.000er-Batches, `Async` | 784.000 bis 843.000 |
| Zufälliges Lesen | ca. 85.000 |
| Scan | ca. 7,3 Mio. |
| Einzeln schreiben, `Stable` | ca. 243 |

## Fallen

- `blood build --target linux-x64` scheitert auf dem Mac am Apple-Linker. In einem Container
  (`debian:trixie-slim`, `clang`, `lld`) baut und läuft es für Linux arm64. x86-64 ist ungetestet.
- `defer kv.KvDb.close_quiet(move db)` einmal setzen. Zusätzliches `close(move db)` am Ende lehnt der
  Ownership-Checker als `use_after_move` ab.
- `blood pkg add kv --caps Fs` trägt die Abhängigkeit ein. `blood pkg add http` gibt weitere `Dep`- und
  `Grant`-Zeilen aus, die in `package.blood` gehören.
- `std.Map` ist nicht gegen gezielte Hash-Kollisionen geschützt. Für Schlüssel aus Anfragen `std.SecureMap`.
- Eine `linear struct` ist in Blood nicht `Shareable`. Damit Worker sie teilen können, muss sie in einem `Mutex` in
  einer gewöhnlichen `struct` liegen. Eine Layer nimmt sie als einfachen Parameter (`engine: Engine`), nicht als
  `view` oder `Shared`.
- `http` lehnt `%2F`, Steuerzeichen und Punkte am Ende eines Pfadteils mit einem nackten 400 ab.
- `ab -k` (HTTP/1.0) lief gegen den Server von `http` ins Zeitlimit. Ursache ungeklärt, HTTP/1.1-Clients gehen.
- In einem frischen Container vor `blood build` einmal `blood pkg fetch` aufrufen.
- `http` begrenzt Anfragen standardmäßig auf 1 MiB, JSON auf 128 Ebenen Tiefe.
