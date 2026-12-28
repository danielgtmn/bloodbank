# Decisions

* [Blood as the language](blood-as-the-language.md) - The project is an experiment with Blood, not a database for production.
* [Replicate commands, not effects](replicate-commands.md) - The log contains requests that every server executes on its own.
* [Partitions are hash ranges](hash-ranges.md) - Ranges of hashes can be split without moving other data.
* [Blank servers do not vote](blank-servers-do-not-vote.md) - A server without data no longer knows what it once confirmed.
