# Security

Please do not open a public issue for a vulnerability. [Report it privately](https://github.com/danielgtmn/bloodbank/security/advisories/new)
instead. Only you and the maintainer can see the report.

Say which version you used, how to reproduce the problem and what an attacker gains. One person looks after this project
in their spare time, so there is no promised response time.

Only the latest release gets fixes. Bloodbank is an experiment and has never run in production.

These limits are known and need no report:

- Traffic is not encrypted, neither between servers nor to clients. The same goes for data on disk and backups.
- There is one key for everything, no users and no roles. Without `BLOODBANK_KEY` there is no login at all, and the server
  only accepts connections from its own machine.

A way around the key, or a request that takes a server down, is worth a report.
