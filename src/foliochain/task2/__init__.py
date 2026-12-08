"""Task 2 runtime: the demo month as a Postgres seed, the DB check and the plaintext-secret scan.

The runtime itself (``task2/docker-compose.yml``, ``task2/stack.ps1``) needs only Docker on the host; this package
is for developers and CI: it writes the committed seed and checks a running database against the manifest.
"""
