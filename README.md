<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.png">
  <img alt="Shuriken logo: a pinwheel of triangles" src="docs/logo-light.png" width="96">
</picture>

# Shuriken

**One menu bar icon and one OpenAI endpoint for every local model on your Mac, whatever serves it.**<br>
Ask for a model by name, and Shuriken finds the server that has it, makes room in RAM and forwards the request.

[![CI](https://github.com/adamtty/shuriken/actions/workflows/ci.yml/badge.svg)](https://github.com/adamtty/shuriken/actions/workflows/ci.yml)
[![CodeQL](https://github.com/adamtty/shuriken/actions/workflows/codeql.yml/badge.svg)](https://github.com/adamtty/shuriken/actions/workflows/codeql.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/adamtty/shuriken/badge)](https://scorecard.dev/viewer/?uri=github.com/adamtty/shuriken)
[![macOS 14+](https://img.shields.io/badge/macOS-14%2B-black?logo=apple)](#requirements)
[![Apple Silicon](https://img.shields.io/badge/Apple%20Silicon-arm64-555)](#requirements)
[![Swift](https://img.shields.io/badge/Swift-AppKit-F05138?logo=swift&logoColor=white)](menubar/Shuriken.swift)
[![Python](https://img.shields.io/badge/Python-stdlib%20only-3776AB?logo=python&logoColor=white)](shuriken.py)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/menu-dark.svg">
  <img alt="The Shuriken menu: RAM in use, the current model, each back-end's models with their state and size, and the controls" src="docs/menu-light.svg" width="560">
</picture>

</div>

---

## Why

Running local models on a Mac usually means several servers: [oMLX](https://github.com/jundot/omlx)
for MLX models, [ds4](https://github.com/antirez/ds4) for DeepSeek, maybe LM Studio or Ollama too.
Each has its own port, its own model list and its own idea of when to free memory, and two big
models loaded at once won't fit in RAM.

Shuriken puts one endpoint, `http://127.0.0.1:8030/v1`, in front of all of them:

- 🎯 **Routes by model name.** Clients send their usual `"model"`; Shuriken forwards the request to whichever back-end has it. Point every app at one URL and pick models from inside the app.
- ⭐ **A "current model" alias.** Ask for model `shuriken` and you get the one ticked under *Current* in the menu, so you can switch every client to another model from the menu bar.
- 🧠 **Makes room in RAM.** Before a model loads, Shuriken unloads other back-ends' models if the two wouldn't fit together (80% of RAM).
- 💤 **Unloads idle models.** A model nobody has used for 15 minutes is unloaded. A streamed reply in progress counts as use. *Keep Loaded* pins one.
- ⏱️ **Measures every reply.** Time to first token, tokens and tokens per second, under each loaded model and in *Recent Requests*.
- 🔌 **Takes any OpenAI-compatible server.** LM Studio, Ollama, llama-server, vLLM, another Mac on your network or a cloud API: add it from the menu and its models join the list.
- 📡 **Streaming untouched.** Replies are piped straight through, so SSE streams, `/v1/chat/completions`, `/v1/responses` and Anthropic-style `/v1/messages` all work.

## How it works

```mermaid
flowchart LR
    C["Your clients<br/>(chat apps, agents, curl)"] -->|":8030"| P["shuriken.py<br/>routes by model"]
    M["Shuriken.app<br/>menu bar"] -->|"control API :8031<br/>(X-Token)"| P
    M -. "runs as child" .-> P
    P -->|"load / unload<br/>through its API"| O["oMLX"]
    P -->|"starts on demand,<br/>stops when idle"| D["ds4-server<br/>:8032"]
    P -->|"forward only"| X["LM Studio, Ollama,<br/>another Mac, …"]
```

Each kind of back-end offers the same few things (list models, get one ready, unload, restart,
where to forward), so the routing, memory and idle rules never care what's behind a model:

| Type | What Shuriken does |
| --- | --- |
| `omlx` | Talks to an oMLX server that's already running. Loads and unloads its models through oMLX's API, using the key from `~/.omlx/settings.json`. |
| `ds4` | Starts `ds4-server` on the first request for one of its models, swaps the gguf when a different one is asked for, and stops it when idle. Models bigger than ~80% of RAM get `--ssd-streaming`. |
| `openai` | Lists the server's models and forwards requests. The server manages its own memory, so Shuriken never loads or unloads anything there. |

The menu bar app runs the proxy as its own child process. launchd jobs can't read `~/Documents`,
where ds4 and its models often live, but a child process inherits the app's Documents permission.

## Requirements

- An Apple Silicon Mac on macOS 14 or later
- Xcode Command Line Tools (`xcode-select --install`), for `swiftc` and `/usr/bin/python3`
- At least one back-end: [oMLX](https://github.com/jundot/omlx), a built [ds4](https://github.com/antirez/ds4) checkout with models in `ds4/gguf/`, or any OpenAI-compatible server

## Install

```sh
git clone https://github.com/adamtty/shuriken.git
cd shuriken
./install.sh
```

This builds `~/Applications/Shuriken.app`, signs it ad hoc with the hardened runtime, and registers
a LaunchAgent so it starts at login. If your ds4 checkout is under `~/Documents`, macOS asks for
access to your Documents folder the first time. Click **Allow**.

If your ds4 checkout isn't at `~/Documents/code-work/ds4`:

```sh
DS4_DIR=~/src/ds4 ./install.sh
```

Re-run `./install.sh` after changing any source file, including `shuriken.py`: the proxy is
compiled into the app (see [Security](#security)). Each rebuild looks like a new app to macOS, so
it asks for Documents access again.

### Uninstall

```sh
./install.sh uninstall     # stops and removes the app and its LaunchAgent
rm -rf ~/.local/share/shuriken    # optional: settings, token and log
```

Quitting Shuriken stops ds4-server if Shuriken started it. oMLX and any added servers keep running.

## Use it

Point any OpenAI- or Anthropic-compatible client at `http://127.0.0.1:8030/v1` and name a model:

```sh
curl http://127.0.0.1:8030/v1/models

curl http://127.0.0.1:8030/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "shuriken", "messages": [{"role": "user", "content": "Hi!"}]}'
```

`shuriken` is the current-model alias; any model id from `/v1/models` works too. *Copy Endpoint*
and *Copy Model ID* in the menu put them on the clipboard.

### The menu

| You see | It means |
| --- | --- |
| Icon bright | At least one model is loaded |
| Icon dimmed | Nothing loaded; models load on their next request |
| Icon spinning | A model is loading or unloading |
| Icon with `⚠︎` | A back-end isn't answering and nothing is loaded. Open the menu for the reason |
| Icon with `✕` | The proxy isn't answering. The app restarts it with backoff |
| `●` / `◐` / `○` | Loaded / loading or unloading / not loaded |
| `◇` | On a server that manages its own models |
| `★` / `📌` | The current model / kept loaded |

Each model's submenu has *Load Now* or *Unload*, *Keep Loaded*, *Make Current* and *Copy Model ID*.
*Back-ends* restarts a back-end, adds an OpenAI-compatible server, or removes one you added.

### Adding a server

**Back-ends ▸ Add OpenAI-Compatible Server…** asks for a name, a URL (`http://127.0.0.1:1234/v1`,
`http://other-mac.local:8080/v1`, `https://host/api/v1`), an optional API key, and optionally the
model ids to show. Shuriken checks the server answers with a model list before adding it, and
refreshes that list every 30 seconds.

### Browser extensions

Shuriken refuses requests from web pages (see [Security](#security)). That includes browser
extensions, which send an `Origin` such as `chrome-extension://…` or `moz-extension://…`. To let a
specific extension in, add its origin to `allowed_origins` in `settings.json`. A refused request's
error message, also written to the log, names the exact origin to copy.

## Configuration

Settings live in `~/.local/share/shuriken/settings.json`. The menu writes most of them for you.
**Quit Shuriken before editing the file**, since it rewrites the file while running.

| Key | Default | What it does |
| --- | --- | --- |
| `backends` | oMLX on `:8129`, ds4 | The back-ends, in order. The first one wins when two offer the same model id |
| `idle_min` | `15` | Minutes without traffic before a model is unloaded |
| `pinned` | `[]` | Model ids never unloaded when idle (*Keep Loaded*) |
| `current` | first model | The model the alias answers with (*Make Current*) |
| `current_alias` | `"shuriken"` | The model name that means "the current model" |
| `names` | `{}` | Menu labels, e.g. `{"qwen3-30b-a3b-mlx": "Qwen3 30B A3B"}` |
| `route_contains` | `{}` | Catch-alls for clients that send their own names: `{"deepseek": "<model id>"}` sends any name containing "deepseek" there |
| `api_key` | unset | When set, every request on `:8030` needs it as `Authorization: Bearer …` or `x-api-key` |
| `allowed_origins` | `[]` | Browser origins let through, e.g. `"moz-extension://<id>"` |

Back-end entries:

```json
"backends": [
  {"name": "oMLX", "type": "omlx", "url": "http://127.0.0.1:8129", "launchd_label": "com.example.omlx"},
  {"name": "ds4", "type": "ds4", "aliases": {"DeepSeek-V4-Flash-Q2_K.gguf": "deepseek-v4-flash"},
   "models": {"DeepSeek-V4-Flash-Q2_K.gguf": {"ctx": 65536, "args": ["--mtp"]}}},
  {"name": "LM Studio", "type": "openai", "url": "http://127.0.0.1:1234/v1", "api_key": "", "only": []}
]
```

- `omlx`: `launchd_label` is the LaunchAgent that runs oMLX, used by *Back-ends ▸ Restart*; leave it empty if you start oMLX another way. `api_key` overrides the key read from oMLX's settings.
- `ds4`: `aliases` gives gguf files friendlier model ids; `models` sets per-file `ctx` and extra `args`. Without an override, resident models get a 100K context and SSD-streamed ones 32K.
- `openai`: `only` limits which of the server's models are listed.

Don't use oMLX or ds4? Delete its entry from `backends`. Only servers added from the menu can be
removed from the menu.

### Control API

The menu talks to the proxy on `127.0.0.1:8031`. Every request needs the `X-Token` header from
`~/.local/share/shuriken/token` (mode `600`, regenerated at each start).

| Method | Path | Body |
| --- | --- | --- |
| `GET` | `/status` | — |
| `POST` | `/load`, `/unload` | `{"model": id}` |
| `POST` | `/restart` | `{"backend": name}` |
| `POST` | `/settings` | `{"idle_min": int, "current": id, "pin": {"model": id, "on": bool}}` |
| `POST` | `/backends/add` | `{"name", "url", "api_key", "only"}` |
| `POST` | `/backends/remove` | `{"name": name}` |

## Files

| Path | What |
| --- | --- |
| [`shuriken.py`](shuriken.py) | The proxy and control API. Python standard library only, embedded into the app at build time |
| [`menubar/Shuriken.swift`](menubar/Shuriken.swift) | The AppKit menu bar item |
| [`menubar/build.sh`](menubar/build.sh) | Compiles the app with `swiftc` (no Xcode project), embedding the proxy and the ds4 path |
| [`menubar/make-icon.swift`](menubar/make-icon.swift) | Makes the menu bar template image and the app icon from [`assets/logo-source.png`](assets/logo-source.png) |
| [`install.sh`](install.sh) | Build, sign, install and uninstall |
| `~/.local/share/shuriken/proxy.log` | The proxy and ds4-server log (*Open Log* in the menu) |

## Security

The proxy can make a model of up to ~100 GB load, it holds your back-ends' API keys, and the app
may hold macOS permission to read your Documents folder, so all of it is locked down:

- **Web pages can't reach your models.** `:8030` only serves `POST /v1/…` and `GET /v1/models`,
  requires a loopback `Host` header (against DNS rebinding), and refuses browser requests from
  other origins using `Origin` and `Sec-Fetch-Site`, unless you list the origin in
  `allowed_origins`. Anything else is refused before a back-end is touched. Set `api_key` to
  require a key from every client as well.
- **Nothing gets past the gate to a back-end.** Request heads with control characters (a bare CR
  or LF that could smuggle a header or a second request) are refused. After a request's body,
  nothing else the client sends is forwarded, so a pipelined request can't reach a back-end's own
  API, such as oMLX's load and unload endpoints. The client's `Authorization` and `x-api-key` are
  dropped, and the back-end's own key, if it has one, is sent instead. It never goes back to the client.
- **Nothing editable runs with the app's permission.** The proxy's source is compiled into the
  signed app binary and handed to `/usr/bin/python3 -I` over a pipe. The ds4 path is compiled in
  too, the proxy gets a clean environment, and the app uses the hardened runtime, which ignores
  `DYLD_*` variables. Changing the binary invalidates its signature, and macOS then withdraws the
  Documents permission.
- **State files can't be redirected.** `~/.local/share/shuriken` must be a real directory you own
  and is kept at mode `700`. Files are written through a directory handle using fresh
  `O_EXCL | O_NOFOLLOW` temp files and an atomic rename, so a planted symlink can't redirect a write.
- **The control API checks the token first.** It authenticates on the request head before reading
  a body, caps bodies at 64 KB, and times out slow clients.
- **Remote servers are checked.** `https` back-ends get full certificate checks against the
  Mac's system roots.

Things that stay up to you:

- **With no `api_key`, any program on your Mac can use the endpoint.** That's the usual trade-off
  for a local model server; set `api_key` if you don't want it.
- **An `http://` server on another machine gets its API key in the clear.** Use `https` for
  anything that isn't on loopback or a network you trust.
- **Keep your ds4 checkout somewhere other apps can't write to,** such as under `~/Documents`
  (the default). The proxy runs `ds4-server` from that folder.

The repository is protected too:

- **Every commit on `main` is signed.** A ruleset rejects unsigned commits, force-pushes and
  deleting the branch, and outside changes must pass CI.
- **Code scanning:** CodeQL (Python, Swift and the workflows), `ruff`'s security rules, `zizmor`
  for the GitHub Actions workflows, and a weekly [OpenSSF Scorecard](https://scorecard.dev/viewer/?uri=github.com/adamtty/shuriken).
- **Fuzzing:** Hypothesis property tests and [Atheris](https://github.com/google/atheris)
  coverage-guided fuzzing of the request handling (see [Development](#development)).
- **Supply chain:** actions are pinned to commit SHAs, CI runs on StepSecurity Harden-Runner,
  test dependencies are pinned with hashes, and Renovate waits 3 days before proposing a new
  release, except for security fixes.
- **Secrets:** secret scanning with push protection.

Found a problem? See [SECURITY.md](SECURITY.md) to report it privately.

## Development

```sh
python3 -m unittest discover -s tests -v   # unit and end-to-end tests
```

The end-to-end tests start the real proxy on spare ports (18030–18039) with a throwaway `HOME`, using
[`tests/fake-omlx-server`](tests/fake-omlx-server) and [`tests/fake-ds4-server`](tests/fake-ds4-server)
as back-ends, so they don't touch a running install.

[`tests/test_fuzz.py`](tests/test_fuzz.py) fuzzes the request handling with
[Hypothesis](https://hypothesis.readthedocs.io/): the header parser, the public port's gate, model
lookup, and a live proxy that must never load a model for a refused request. CI also runs Atheris
on the raw request handling ([`tests/fuzz_http.py`](tests/fuzz_http.py); Linux x86-64 only). The
Hypothesis tests need Python 3.11+:

```sh
python3.14 -m venv .venv && .venv/bin/pip install --require-hashes -r tests/requirements-fuzz.txt
cd tests && HYPOTHESIS_PROFILE=ci ../.venv/bin/python -m unittest -v test_fuzz
```

CI runs all of it on macOS and Linux, along with the Swift build, `shellcheck` and `ruff`, on
[StepSecurity Harden-Runner](https://github.com/step-security/harden-runner).

## Troubleshooting

- **A back-end shows `⚠︎ … isn't answering`**: that server isn't running or is on another port. Start it, or fix its `url` in `settings.json`.
- **"not enough free RAM"**: something outside Shuriken is holding memory. Free it, or use *Load Now* to load anyway.
- **"another ds4 is running"**: a `ds4` process (such as `ds4-agent`) holds ds4's lock. Quit it and try again.
- **Port 8030 already in use**: stop whatever holds it (`lsof -nP -iTCP:8030`). The app restarts the proxy on its own.
- **Shuriken seems down right after a rebuild**: macOS is waiting for you to allow Documents access again. Look for the prompt.
- **A browser extension gets 403 "cross-origin browser requests aren't allowed"**: add the origin named in the error to `allowed_origins` (see [Browser extensions](#browser-extensions)).

## Credits

Built for [oMLX](https://github.com/jundot/omlx) and [ds4](https://github.com/antirez/ds4) by
Salvatore Sanfilippo and the ds4 authors. It grew out of
[ds4-menu](https://github.com/adamtty/ds4-menu), a menu bar app for ds4 alone.

## License

[MIT](LICENSE)
