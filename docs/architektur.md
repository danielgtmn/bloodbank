# Architektur und Plan

Stand 2026-12-25. Der Entwurf für Schritt 1 ist noch nicht implementiert oder getestet.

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

## Entwurf für Schritt 1

### Partitionen

- Feste Zahl physischer Partitionen, beim Anlegen des Datenordners festgelegt (Vorschlag: 16), je ein
  Ordner mit einer `KvDb`. Eine weitere `KvDb` hält Metadaten: Partitionszahl und Collections.
- Zuordnung über einen stabilen Hash des Partition Keys (`std.hash.fnv1a`). Alle Collections teilen sich
  die Partitionen, getrennt durch die Collection-ID im Schlüssel. IDs werden nie wiederverwendet.
- Jede Partition hinter einem eigenen `std.sync.Mutex`.
- Partition Keys sind in Schritt 1 nur Strings.

### Schlüssel in einer Partition

| Schlüssel | Wert |
|---|---|
| `c` | Zähler der letzten Änderung (u64) |
| `d` · Collection-ID · Partition Key · Dokument-ID | Zählerstand (u64) · Dokument als JSON |
| `i` · Collection-ID · Pfad · Wert · Partition Key · Dokument-ID | leer |

- Collection-ID als u32 big-endian. Strings so maskieren, dass die Sortierung erhalten bleibt: `00` wird
  zu `00 FF`, Ende ist `00 01`. Schlüssel dürfen höchstens 65.535 Byte lang sein, daher Längen begrenzen.
- Werte mit Typ-Byte: null, false, true, Zahl (f64, sortierbar kodiert, `-0` wird `0`), String (auf 256 Byte
  gekürzt). Der Index liefert nur Kandidaten; jeder Filter wird am Dokument erneut geprüft.
- Pfad vor Partition Key: derselbe Index dient Abfragen mit und ohne Partition Key. Preis: Mit Partition Key
  werden bei häufigen Werten auch fremde Einträge derselben physischen Partition gelesen.
- Dokument, Indexänderungen und Zähler gehen in einem `WriteBatch` atomar auf die Platte.
- Der Zähler ist das ETag. Er steigt nur, auch über Löschen und Neuanlegen hinweg, und kann später die
  Reihenfolge des Change Feeds vorgeben.

### Index

- Alle skalaren Felder, verschachtelt als `a.b`, Array-Elemente unter `tags[]`. Pfade je Collection
  ausschließbar.
- Felder mit `.` oder `[]` im Namen werden gespeichert, aber weder indiziert noch filterbar.
- Doppelte Schlüssel in einem JSON-Objekt ablehnen (400), sonst entstehen doppelte Treffer.

### HTTP-API

Nur `127.0.0.1`, solange es keine Anmeldung gibt.

| Aufruf | Wirkung |
|---|---|
| `GET /health` | Lebenszeichen |
| `POST /collections`, `GET /collections`, `GET`/`DELETE /collections/{c}` | Collections verwalten |
| `POST /collections/{c}/docs` | Anlegen, 409 wenn vorhanden, ID wird bei Bedarf erzeugt |
| `GET`/`PUT`/`DELETE /collections/{c}/docs/{id}?pk=…` | Lesen, Upsert, Löschen |
| `POST /collections/{c}/batch` | Mehrere Änderungen atomar innerhalb eines Partition Keys |
| `POST /collections/{c}/query` | Filtern, sortieren, blättern |

- `If-Match` führt bei veraltetem ETag zu 412, `If-None-Match: *` verhindert Überschreiben.
- Das Dokument trägt beim Lesen `_etag`; beim Schreiben wird ein mitgeschicktes `_etag` ignoriert.
- Abfrage: `{partition_key?, filter: [{path, op, value}], order_by?, limit, continuation?}`, verknüpft mit UND.
  Operatoren: `=`, `!=`, `<`, `<=`, `>`, `>=`, `contains`.
- `continuation` kodiert Partition und zuletzt gelesenen Schlüssel. Mit `order_by` wird im Speicher sortiert,
  mit fester Obergrenze und klarem Fehler darüber.
- Die Antwort nennt genutzten Index und Zahl gelesener Kandidaten, damit Tests die Indexnutzung prüfen können.

### Dauerhaftigkeit

Standard ist `Durability.Stable`. Auf dem Mac kostet das pro Schreibvorgang rund 4 ms. Einstellbar machen
(`stable`, `ordered`, `async`) und Massenimporte über `batch` bündeln.

### Offene Punkte

- **Mehrere Threads:** `http.serve_sharded_until` startet einen Reactor je Thread, erwartet aber einen
  `http.Handler`, keinen `http.App`-Layer. Mit einem einzelnen Reactor laufen Partitionen nicht parallel, und
  jedes sichere Schreiben blockiert alle Anfragen. Beispiel: `pkg/http/reactor_tests.blood`, Zeile 666.
- **Zustand:** `KvDb` und `Mutex` sind linear. Idee: `main` besitzt die Engine, ein Layer erhält sie als
  `view`-Parameter; Partitionen in `Vec.new_linear` mit `push_linear` und `drain_with`.
- **`blob_gc`** läuft nicht automatisch. Werte ab 1 KiB landen in Blob-Dateien, also muss es jemand aufrufen.
- **Collection löschen:** zuerst Metadaten entfernen, dann Daten in Portionen. Nach einem Absturz dazwischen
  den Rest beim Start aufräumen.

### Fertig ist Schritt 1, wenn

- Tests die Schlüsselsortierung, Indexpflege bei Änderung und Löschen, ETag-Konflikte, Blättern ohne Lücken
  oder Doppelte und Abfragen im Vergleich mit einem vollständigen Durchlauf abdecken,
- der echte Server per HTTP von Anfang bis Ende geprüft ist, auch nach einem harten Abbruch (`kill -9`),
- ein Vergleich mit MongoDB bei gleicher Dauerhaftigkeit vorliegt.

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
- `http` begrenzt Anfragen standardmäßig auf 1 MiB, JSON auf 128 Ebenen Tiefe.
