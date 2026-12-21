# OpenWrt ASU on prem

A Docker Compose stack that runs your own [OpenWrt Attended Sysupgrade (ASU)](https://github.com/openwrt/asu) server on any Docker host, so routers build their upgrade images locally instead of waiting in the queue of the public `sysupgrade.openwrt.org`. It follows [Dariusz Więckiewicz's write-up](https://dariusz.wieckiewicz.org/en/building-your-own-asu-openwrt/) but needs no Podman install, no rootless socket and no linger setup on the host: a Podman service runs as one more container.

**Status:** the stack starts, serves the API with CORS headers, queues builds and runs ASU-shaped build containers with internet egress and no route to Redis (tested 2026-12-21 on an arm64 Docker VM). A full firmware build needs an x86_64 host, because OpenWrt publishes the ImageBuilder images for amd64 only; that end-to-end build is not yet tested.

## Contents

- [The solution](#the-solution)
    - [Architecture](#architecture)
    - [Services](#services)
    - [Why a Podman container](#why-a-podman-container)
    - [CORS wrapper](#cors-wrapper)
    - [Security notes](#security-notes)
    - [Differences from the article](#differences-from-the-article)
- [The project](#the-project)
    - [Repository layout](#repository-layout)
    - [Requirements](#requirements)
    - [Deploying](#deploying)
    - [Pointing a router at it](#pointing-a-router-at-it)
    - [Operating it](#operating-it)
    - [Traps worth knowing](#traps-worth-knowing)

## The solution

### Architecture

<p align="center"><img src="docs/images/architecture.png" alt="The router calls the ASU server on port 8000. The server queues the job in Redis, the worker takes it and asks the Podman service, over a shared socket volume, to run an ImageBuilder container on the separate build network. That container pulls the image and packages from OpenWrt upstream. The worker writes the firmware to the asu-public volume, which the server serves to the router." width="680"></p>

Green services share the `backend` network, purple ones the `build` network, and the dashed line is a shared volume rather than a network path. Source: [docs/diagrams/architecture.drawio](docs/diagrams/architecture.drawio).

| Step | What happens |
|---|---|
| ① | LuCI or `owut` on the router sends a build request to the server on port 8000 and later downloads the image from `/store/`. |
| ② | The server validates the request, answers from the cache when the same image was built before, and otherwise queues a job in Redis. |
| ③ | The worker takes the job from Redis. |
| ④ | The worker calls the Podman API through the socket in the `podman-socket` volume. |
| ⑤ | Podman starts an ImageBuilder container for the target and version, with all capabilities dropped. |
| ⑥ | The ImageBuilder image comes from `ghcr.io/openwrt/imagebuilder`; the packages come from `downloads.openwrt.org`. |
| ⑦ | The worker copies the finished firmware into the `asu-public` volume, which the server serves. |

### Services

| Service | Image | Role |
|---|---|---|
| `redis` | `redis/redis-stack-server:7.4.0-v8` | Job queue and build cache. Not published. |
| `server` | `openwrt/asu` (pinned digest) | API and web UI, started through `cors_wrapper.py`. The only published port. |
| `worker` | `openwrt/asu` (pinned digest) | `rqworker` that runs the builds. Scale with `--scale worker=N`. |
| `podman` | `quay.io/podman/stable:v6.2.1` | Privileged Podman API service. Creates the `asu-build` network on start and keeps the ImageBuilder images in the `podman-storage` volume. |

Settings live in [asu.toml](asu.toml), read by both ASU services; the full list is in upstream's [config.py](https://github.com/openwrt/asu/blob/main/asu/config.py). Environment variables override it.

### Why a Podman container

The ASU worker talks to the Podman (libpod) API, not the Docker API, so mounting `/var/run/docker.sock` fails with `podman.errors.exceptions.NotFound: 404`. Upstream's answer is a rootless Podman socket on the host, which is what the article ends up with after the "pasta networking is only supported for rootless mode" error. That error probably came from the older worker the article used; the current one attaches builds to a bridge network called `asu-build`, which works with rootful Podman.

Running Podman as a container keeps the whole stack inside Compose: nothing to install on the host, no user ID baked into a socket path, and it works on hosts where you cannot add packages (NAS appliances, Docker-only VMs). The price is a privileged container, see [Security notes](#security-notes).

The worker looks for the socket only at `./podman.sock` or `/var/podman.sock`, and a volume cannot be mounted on a file path, so its command links `/var/podman.sock` to the socket in the shared volume.

### CORS wrapper

The LuCI Attended Sysupgrade page runs in the browser on the router's own address and calls the ASU server from there, which makes every call cross-origin. ASU sends no CORS headers, so the browser blocks the replies, including the 301 redirects for paths without a trailing slash. [cors_wrapper.py](cors_wrapper.py) imports the ASU app, adds FastAPI's `CORSMiddleware` (any origin, no credentials) and is what the server runs. `owut` on the command line does not need it.

### Security notes

- **Published port.** Only the server is published, on `127.0.0.1:8000` by default. Set `ASU_BIND` in `.env` to the host's LAN address so routers on that LAN can reach it. The ASU API has no authentication by design (the public server is anonymous too), so anyone who can reach the port can queue builds and download images. Keep it on a trusted LAN and do not port-forward it.
- **Privileged Podman.** The `podman` container runs privileged, which is root-equivalent on the host. It shares no network with Redis, the server or the worker, only the socket volume. Anything that can write to that socket can start containers, and only the worker mounts it.
- **Build containers** run with all capabilities dropped, `no-new-privileges`, a tmpfs work directory and the `asu-build` network. They reach the internet through the `build` network, and Docker's isolation between bridge networks keeps them away from Redis (checked on a finch VM: TCP to Redis fails, TCP to `downloads.openwrt.org:443` succeeds).
- **Redis** has no password and is only on the `backend` network.
- **Hardening option:** to avoid the privileged container, run Podman rootless on the host as upstream does, drop the `podman` service, and mount `/run/user/<uid>/podman/podman.sock` into the worker at `/var/podman.sock`. Create the `asu-build` network in that Podman too.

### Differences from the article

| Article | Here | Why |
|---|---|---|
| Three `docker run` commands and a manual network | One `compose.yaml` | Repeatable, versioned, one command to start or update. |
| Podman installed on the host, rootless socket, linger, UID 1000 in the path | `podman` service in the stack | No host setup and no UID assumption. |
| `CONTAINER_SOCKET_PATH` variable | Socket linked to `/var/podman.sock` | Current ASU ignores that variable and only checks the two fixed paths. |
| `PUBLIC_PATH=/app/public` | `/public` | Upstream default; server and worker share it through the `asu-public` volume. |
| `openwrt/asu:latest` | Pinned digest | `latest` is the only tag, so pinning keeps a working stack from changing under you. |
| Port 8123 on all interfaces | `127.0.0.1:8000`, configurable | Private by default; 8123 also clashes with Home Assistant. |
| `allow_credentials=True` in the CORS wrapper | `False` | ASU uses no cookies, and credentials with a wildcard origin is the risky combination. |

## The project

### Repository layout

| Path | What it is |
|---|---|
| `compose.yaml` | The stack. |
| `asu.toml` | ASU settings for server and worker. |
| `cors_wrapper.py` | Adds CORS headers to the ASU app. |
| `.env.example` | Bind address and port; copy to `.env`. |
| `docs/diagrams/architecture.drawio` | Editable source of the diagram. |
| `docs/images/architecture.png` | Rendered diagram. |

### Requirements

- An x86_64 Linux host with Docker Engine and the Compose plugin (ImageBuilder images exist only for amd64).
- 2 CPU cores and 4 GB RAM (upstream recommends 4 cores); a build takes a few minutes.
- Disk: every target and version you build pulls its own ImageBuilder image of a few hundred MB into the `podman-storage` volume. Upstream recommends 50 GB, 200 GB for many targets.
- Outbound HTTPS to `ghcr.io` and `downloads.openwrt.org`.

### Deploying

```sh
git clone git@github.com:atsoc0ocsav/openwrt-asu.git
cd openwrt-asu

# set ASU_BIND to the host's LAN address, e.g. 192.168.1.12
cp .env.example .env
nano .env

docker compose pull
docker compose up -d

# all four services should be running, podman and redis healthy
docker compose ps

# should print JSON with "latest" and "branches"
curl -s http://192.168.1.12:8000/json/v1/overview.json
```

The web UI at `http://<host>:8000/` looks like the public server's.

### Pointing a router at it

In LuCI: System, Attended Sysupgrade, Configuration tab, set Server Address to `http://<host>:8000` (base URL only, no `/api` path), Save & Apply, then Overview and Search for firmware upgrade.

On the router's shell, which also covers `owut`:

```sh
# current server
uci get attendedsysupgrade.server.url

uci set attendedsysupgrade.server.url='http://192.168.1.12:8000'
uci commit attendedsysupgrade

# check the router can reach the server and sees an upgrade
owut check --verbose
```

### Operating it

```sh
# follow a build
docker compose logs -f worker

# two builds in parallel
docker compose up -d --scale worker=2

# update after changing the pinned images in compose.yaml
docker compose pull
docker compose up -d

# free disk taken by old ImageBuilder images
docker compose exec podman podman image prune -a
```

### Traps worth knowing

- **A failed build stays cached for an hour** (`build_failure_ttl`). After fixing the cause, LuCI still shows the old error; on the router run `rm -rf /tmp/owut* /tmp/attended*` (or reboot), and on the server lower `build_failure_ttl` or change the package list to get a new request hash.
- **`curl -I` returns 405.** The API answers GET only, so a HEAD request (`curl -I`) gets `405 Method Not Allowed`. That still proves the router reaches the server; use plain `curl` or `wget -qO-` for a real check.
- **arm64 hosts** (Apple Silicon, Raspberry Pi) start the stack, but every build fails with `no image found in image index for architecture "arm64"`. Running the `podman` service under amd64 emulation does not help: `crun` fails with "Failed to re-execute libcrun via memory file descriptor".
- **First build per target is slower**, because it pulls the ImageBuilder image; `job_timeout` is raised to 30 minutes for that reason.
- **SNAPSHOT is enabled** like on the public server. Routers on a release stay on releases unless someone requests a SNAPSHOT build.
