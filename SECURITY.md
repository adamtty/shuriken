# Security policy

## Reporting a vulnerability

Please report security issues **privately** through GitHub:
[**Report a vulnerability**](https://github.com/adamtty/shuriken/security/advisories/new).
Don't open a public issue for them.

Include what you found, how to reproduce it, and what an attacker could do with it. You'll get a
reply within a week. Once it's fixed, you'll be credited in the advisory unless you'd rather not be.

## Supported versions

Only the latest commit on `main` is supported; there are no release branches.

## Scope

In scope: the proxy (`shuriken.py`), the menu bar app, `install.sh` and the build, especially
anything that lets a web page or another local process get past the public port's gate, reach a
back-end's own API (such as oMLX's load and unload endpoints) or its API key, use the app's
Documents permission, or redirect the app's file writes. See [Security](README.md#security) for the
protections already in place.

Out of scope: vulnerabilities in the back-ends themselves ([ds4](https://github.com/antirez/ds4),
[oMLX](https://github.com/jundot/omlx), LM Studio, Ollama and so on; report those upstream), local
processes using the endpoint when no `api_key` is set (that's the documented default), and attacks
that need an attacker who can already write to your home folder.
