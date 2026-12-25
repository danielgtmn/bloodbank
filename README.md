# Bloodbank

Eine Dokumentdatenbank in [Blood](https://github.com/anomalyco/blood), angelehnt an Azure Cosmos DB.

> **Experiment.** Blood ist pre-alpha. Keine produktiven Daten darin speichern.

Ein Server mit vielen Partitionen: Dokumente mit Pflicht-Partition-Key, automatischer Index, Filter mit
Sortierung und Blättern, ETags, atomare Batches, HTTP-API. Entwurf, Grenzen und Messwerte stehen in
[docs/architektur.md](docs/architektur.md).

## Ausprobieren

Braucht Blood 0.0.23 und Clang.

```sh
blood build -o ./bbank
./bbank --data data        # http://127.0.0.1:7070, Optionen mit --help
```

```sh
json='Content-Type: application/json'
curl localhost:7070/collections -H "$json" -d '{"name":"orders","partition_key":"customer"}'
curl localhost:7070/collections/orders/docs -H "$json" -d '{"id":"1","customer":"ada","total":42}'
curl 'localhost:7070/collections/orders/docs/1?pk=ada'
curl localhost:7070/collections/orders/query -H "$json" -d '{"filter":[{"path":"total","op":">","value":10}]}'
```

## Prüfen

```sh
blood test
python3 tests/e2e.py ./bbank   # HTTP von Anfang bis Ende, mit kill -9
python3 tests/mutants.py       # baut Fehler ein, die Tests müssen sie finden
bench/run.sh                   # Vergleich mit MongoDB, braucht Docker und Go
```
