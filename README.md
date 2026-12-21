# OpenWrt ASU on prem

A Docker Compose stack that runs your own [OpenWrt Attended Sysupgrade (ASU)](https://github.com/openwrt/asu) server on any Docker host, so routers build their upgrade images locally instead of waiting in the queue of the public `sysupgrade.openwrt.org`. It follows [Dariusz Więckiewicz's write-up](https://dariusz.wieckiewicz.org/en/building-your-own-asu-openwrt/) but needs no Podman install, no rootless socket and no linger setup on the host: a Podman service runs as one more container. Routers reach it over HTTPS on port 443 with your certificate, and every container has CPU, memory and process limits.

**Status:** working. On 2026-12-21 it built a 157-package OpenWrt 25.12.7 `ath79-generic` image end to end (8 min 45 s) in an unprivileged Proxmox VE 9.3 LXC container with Docker 29.10 and Compose 5.8, serving it over HTTPS; the CPU, memory and PID limits all applied there. Earlier checks on an arm64 VM covered CORS, the HTTP forward and the build network's isolation from Redis.

## Contents

- [The solution](#the-solution)
    - [Architecture](#architecture)
    - [Services](#services)
    - [Images](#images)
    - [Why a Podman container](#why-a-podman-container)
    - [CORS wrapper](#cors-wrapper)
    - [HTTPS](#https)
    - [Resource limits](#resource-limits)
    - [Security notes](#security-notes)
    - [Differences from the article](#differences-from-the-article)
- [The project](#the-project)
    - [Repository layout](#repository-layout)
    - [Requirements](#requirements)
    - [Proxmox LXC host](#proxmox-lxc-host)
    - [Deploying](#deploying)
    - [Pointing a router at it](#pointing-a-router-at-it)
    - [Operating it](#operating-it)
        - [Building on demand](#building-on-demand)
    - [Traps worth knowing](#traps-worth-knowing)
- [Licence](#licence)
    - [Third-party software](#third-party-software)

## The solution

### Architecture

<p align="center"><img src="docs/images/architecture.png" alt="The router calls nginx over HTTPS on port 443, which forwards to the ASU server on port 8000. The server queues the job in Redis, the worker takes it and asks the Podman service, over a shared socket volume, to run an ImageBuilder container on the separate build network. That container pulls the image and packages from OpenWrt upstream. The worker writes the firmware to the asu-public volume, which the server serves to the router." width="680"></p>

Green services share the `backend` network, purple ones the `build` network, and the dashed line is a shared volume rather than a network path. Source: [docs/diagrams/architecture.drawio](docs/diagrams/architecture.drawio).

| Step | What happens |
|---|---|
| ① | LuCI or `owut` on the router sends a build request over HTTPS to nginx, which terminates TLS and forwards it to the server on port 8000. The router later downloads the image from `/store/` the same way. |
| ② | The server validates the request, answers from the cache when the same image was built before, and otherwise queues a job in Redis. |
| ③ | The worker takes the job from Redis. |
| ④ | The worker calls the Podman API through the socket in the `podman-socket` volume. |
| ⑤ | Podman starts an ImageBuilder container for the target and version, with all capabilities dropped. |
| ⑥ | The ImageBuilder image comes from `ghcr.io/openwrt/imagebuilder`; the packages come from `downloads.openwrt.org`. |
| ⑦ | The worker copies the finished firmware into the `asu-public` volume, which the server serves. |

### Services

| Service | Image | Role |
|---|---|---|
| `proxy` | `nginx:1.30.9-alpine-slim` | HTTPS on port 443 with the certificate in `certs/`, and port 80 forwarding to it. The only published ports. |
| `redis` | `redis:8.12.2-alpine` | Job queue and build cache. Not published. |
| `server` | `openwrt/asu` (pinned digest) | API and web UI, started through `cors_wrapper.py`. Not published; only the proxy reaches it. |
| `worker` | `openwrt/asu` (pinned digest) | `rqworker` that runs the builds. Scale with `--scale worker=N`. |
| `podman` | `openwrt-asu/podman:local`, built from [images/podman](images/podman/Dockerfile) | Privileged Podman API service. Creates the `asu-build` network on start and keeps the ImageBuilder images in the `podman-storage` volume. |

### Images

Every image except ASU's own is Alpine-based. The Podman image is built locally on the first `docker compose up`, because no Alpine version is published:

| Image | Replaces | Size (uncompressed) | How it is built |
|---|---|---|---|
| `openwrt-asu/podman:local` | `quay.io/podman/stable:v6.2.1` (Fedora) | 99 MB instead of 715 MB | Alpine's `podman`, `crun`, `netavark` and `nftables` packages, with the in-container settings `quay.io/podman/stable` uses ([containers.conf](images/podman/containers.conf)). Alpine 3.23 ships Podman 5.7.0 rather than 6.2.1; ASU only needs the libpod API. |
| `redis:8.12.2-alpine` | `redis/redis-stack-server:7.4.0-v8` (Ubuntu) | 136 MB instead of 479 MB | Official image. Redis 8 bundles the modules that redis-stack added, TimeSeries included, which ASU's optional stats page uses. |
| `nginx:1.30.9-alpine-slim` | | 21 MB | Official image. |

ASU stays on upstream's `openwrt/asu` image (Debian `python:3.14-slim`, 326 MB). An Alpine build of it was tried: the same pinned commit and `uv.lock` on `python:3.14-alpine` installs cleanly from wheels and comes to 199 MB, but the server then used about 234 MiB of anonymous memory against 202 MiB on Debian, measured the same way (35 s after start, amd64 under emulation on an arm64 VM, so treat the absolute numbers as high). With two ASU processes that is about 65 MiB more RAM to save 127 MB of disk, next to ImageBuilder images of several GB, so it was not worth it.

Measured idle memory of the Alpine images: Podman 24 MiB (after running a nested container), Redis 7 MiB (redis-stack-server: 5.5 MiB), nginx 4 MiB.

Settings live in [asu.toml](asu.toml), read by both ASU services; the full list is in upstream's [config.py](https://github.com/openwrt/asu/blob/main/asu/config.py). Environment variables override it.

### Why a Podman container

The ASU worker talks to the Podman (libpod) API, not the Docker API, so mounting `/var/run/docker.sock` fails with `podman.errors.exceptions.NotFound: 404`. Upstream's answer is a rootless Podman socket on the host, which is what the article ends up with after the "pasta networking is only supported for rootless mode" error. That error probably came from the older worker the article used; the current one attaches builds to a bridge network called `asu-build`, which works with rootful Podman.

Running Podman as a container keeps the whole stack inside Compose: nothing to install on the host, no user ID baked into a socket path, and it works on hosts where you cannot add packages (NAS appliances, Docker-only VMs). The price is a privileged container, see [Security notes](#security-notes).

The worker looks for the socket only at `./podman.sock` or `/var/podman.sock`, and a volume cannot be mounted on a file path, so its command links `/var/podman.sock` to the socket in the shared volume.

### CORS wrapper

The LuCI Attended Sysupgrade page runs in the browser on the router's own address and calls the ASU server from there, which makes every call cross-origin. ASU sends no CORS headers, so the browser blocks the replies, including the 301 redirects for paths without a trailing slash. [cors_wrapper.py](cors_wrapper.py) imports the ASU app, adds FastAPI's `CORSMiddleware` (any origin, no credentials) and is what the server runs. `owut` on the command line does not need it.

### HTTPS

[nginx](https://nginx.org/) (the `alpine-slim` image, one worker process) listens on port 443, serves the certificate in `certs/` ([nginx.conf](nginx.conf)) and forwards plain HTTP to the server over the `backend` network.

Port 80 answers every request with a `308 Permanent Redirect` to the same path on `https://` ([nginx-http-redirect.conf.template](nginx-http-redirect.conf.template)). 308 rather than 301 keeps the method and body, so a build `POST` sent to `http://` arrives at HTTPS as a `POST`. The redirect names the HTTPS port explicitly (`https://<hostname>:443/...`), taken from `ASU_HTTPS_PORT`, so it stays right when you move HTTPS to another port. Point routers at `https://` anyway: the forward is for people typing the address in a browser. It passes `Host` and `X-Forwarded-Proto`, and the server runs uvicorn with `--proxy-headers`, so the redirects it issues for a missing trailing slash point at `https://<hostname>/...` and not at an internal `http://` address. Proxy buffering is off, so firmware downloads stream through instead of being spooled to disk. It idles at about 4 MiB.

nginx looks up the server's address once, at start. Compose restarts it whenever the server container is recreated (`depends_on` with `restart: true`), so it never keeps a stale address.

nginx was chosen over Caddy because Caddy's main advantage, automatic certificates, cannot work here: a LAN-only host cannot pass Let's Encrypt's HTTP challenge. Measured idle on the same VM, nginx used 5.6 MiB and a 21 MB image against Caddy's 11.1 MiB and 64 MB.

Any certificate the clients trust works. Two cases:

- **Publicly trusted** (for example a Let's Encrypt certificate for a name in a public domain, obtained with a DNS challenge elsewhere): browsers and routers trust it with no extra step.
- **Private CA** (for example the firewall's internal CA): the browser that opens LuCI needs the CA in its trust store, and so does every router, because `owut` and `uclient-fetch` only trust the files matching `/etc/ssl/certs/*.crt`. See [Pointing a router at it](#pointing-a-router-at-it).

Either way, the hostname in the certificate must resolve to this host from the routers, typically through a host override in the LAN's DNS resolver.

### Resource limits

Each service has a CPU, memory and process (PID) limit under `deploy.resources.limits`, with defaults overridable in `.env`:

| Service | CPUs | Memory | PIDs | Notes |
|---|---|---|---|---|
| `podman` | 2 | 2G | 4096 | Holds every build container, so this caps all builds together. |
| `worker` | 1 | 512M | 256 | Only drives builds. |
| `server` | 1 | 512M | 256 | |
| `redis` | 0.5 | 256M | 128 | Redis itself stops at `maxmemory 200mb` with `noeviction`, so it refuses writes instead of evicting queued jobs or being OOM-killed. |
| `proxy` | 0.25 | 32M | 64 | nginx idles at about 4 MiB. |

The Podman daemon itself uses well under 100 MB. The `podman` limit is headroom for the build it runs: ImageBuilder installing packages into a root filesystem of a few tens of MB, `mksquashfs`, and the tmpfs directory holding the output images. 2G for one build is an estimate, not a measurement; read the real peak with `docker stats` during the first build and adjust. Page cache from pulling the large ImageBuilder images also counts against the limit, but the kernel reclaims it instead of killing the build. Limits are ceilings, not reservations, so a generous one costs nothing while idle.

The build containers that Podman starts sit in a child cgroup of the `podman` container (checked: the nested container's cgroup is a descendant of the one with the limit), so they cannot exceed its limits. This relies on cgroup v2 with Docker's default private cgroup namespace; on a cgroup v1 host a privileged container sees the host's hierarchy, and that guarantee no longer holds. When you run more than one worker, raise `PODMAN_CPUS` and `PODMAN_MEMORY` by about 1 CPU and 1 to 2G per extra worker.

### Security notes

- **Published ports.** Only the nginx proxy is published, on `127.0.0.1:443` and `127.0.0.1:80` (forward only) by default. Set `ASU_BIND` in `.env` to the host's LAN address so routers on that LAN can reach it. The ASU API has no authentication by design (the public server is anonymous too), so anyone who can reach the port can queue builds and download images. Keep it on a trusted LAN and do not port-forward it.
- **Privileged Podman.** The `podman` container runs privileged, which is root-equivalent on the host. It shares no network with Redis, the server or the worker, only the socket volume. Anything that can write to that socket can start containers, and only the worker mounts it.
- **Build containers** run with all capabilities dropped, `no-new-privileges`, a tmpfs work directory and the `asu-build` network. They reach the internet through the `build` network, and Docker's isolation between bridge networks keeps them away from Redis (checked on a finch VM: TCP to Redis fails, TCP to `downloads.openwrt.org:443` succeeds).
- **TLS private key** lives in `certs/key.pem`, gitignored and mounted read-only into the proxy only.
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
| Plain HTTP on port 8123, all interfaces | HTTPS on `127.0.0.1:443` through nginx, configurable | Encrypted, private by default; 8123 also clashes with Home Assistant. |
| No limits | CPU, memory and PID limits per service | A runaway build cannot take the host down. |
| `allow_credentials=True` in the CORS wrapper | `False` | ASU uses no cookies, and credentials with a wildcard origin is the risky combination. |

## The project

### Repository layout

| Path | What it is |
|---|---|
| `compose.yaml` | The stack. |
| `nginx.conf` | HTTPS front end. |
| `nginx-http-redirect.conf.template` | Port 80 forward to HTTPS, rendered by the nginx image at start. |
| `images/podman/` | Dockerfile and `containers.conf` for the Alpine Podman image. |
| `certs/` | Your `cert.pem` and `key.pem` (gitignored). |
| `asu.toml` | ASU settings for server and worker. |
| `cors_wrapper.py` | Adds CORS headers to the ASU app. |
| `.env.example` | Hostname, bind address, port and resource limits; copy to `.env`. |
| `docs/diagrams/architecture.drawio` | Editable source of the diagram. |
| `docs/images/architecture.png` | Rendered diagram. |

### Requirements

- An x86_64 Linux host with Docker Engine and the Compose plugin (ImageBuilder images exist only for amd64).
- 2 CPU cores and 3 GB RAM (upstream recommends 4 cores and 4 GB for a busier server); a build takes a few minutes.
- Disk: every target and version you build pulls its own ImageBuilder image into the `podman-storage` volume, and they are large: for 25.12.7, `x86-64` is 454 MB compressed, `ramips-mt7621` 1505 MB and `mediatek-filogic` 1898 MB, several GB each once extracted. An upgrade to the next release pulls a new one and keeps the old until you prune. The stack's own images add about 580 MB. Upstream recommends 50 GB, 200 GB for many targets; 32 GB is enough for two or three router targets if you prune after each release. If you prune after every build session (see [Building on demand](#building-on-demand)), only one image is ever stored and 8 GB is enough for a single target: an 8 GB container measured 73% full with the 2.19 GB `ath79-generic` image in place.
- Outbound HTTPS to `ghcr.io` and `downloads.openwrt.org`.
- Ports 443 and 80 free on the chosen address (TrueNAS, for one, serves its own UI there; set `ASU_HTTPS_PORT` and `ASU_HTTP_PORT`, or bind another address).
- A certificate for the server's hostname and a DNS record pointing that name at the host.

### Proxmox LXC host

The stack runs in an unprivileged LXC container with Docker. Proxmox's own guidance prefers a VM for Docker, and this stack nests one level deeper than usual (privileged Podman inside Docker inside LXC). It works: the build in the status line ran in such a container on Proxmox VE 9.3, with 2 cores, 2 GB of RAM and an 8 GB disk. A VM remains the fallback if a future Proxmox or kernel update breaks the nesting.

Create the container on the Proxmox host. `nesting=1` lets Docker run inside it. `keyctl=1` is often recommended for Docker in an unprivileged container, though the tested container ran with `nesting=1` alone. Replace the ID, storage, bridge and VLAN with yours:

```sh
# Debian 13 template
pveam update
pveam available --section system | grep debian-13
pveam download local debian-13-standard_13.1-2_amd64.tar.zst

pct create 110 local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst --hostname asu --unprivileged 1 --features nesting=1,keyctl=1 --cores 2 --memory 3072 --swap 512 --rootfs local-lvm:32 --net0 name=eth0,bridge=vmbr0,ip=dhcp,tag=<vlan> --onboot 1
pct start 110
pct enter 110
```

Take the template file name from the `pveam available` output; the one above is an example. 3 GB of RAM covers the services plus one build with room to spare (the limits above add up to about 3.4 GB, but they are ceilings, and the services idle far below them). On LVM-thin storage the 32 GB disk is allocated as it fills, so check the pool has that much free (`lvs`), because a full thin pool makes every guest on it read-only.

Inside the container, install Docker from Docker's own repository ([docs](https://docs.docker.com/engine/install/debian/)):

```sh
apt update
apt install -y ca-certificates curl git
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc

tee /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: $(. /etc/os-release && echo "$VERSION_CODENAME")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF

apt update
apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# both should print a version
docker version
docker compose version
```

Then follow [Deploying](#deploying), and run the nested-container check in it before pointing a router at the server.

If the `podman` container fails to start builds with a mount or permission error, the LXC's AppArmor profile is the likely cause. The options are, in order of preference: run the stack in a VM; or set `lxc.apparmor.profile: unconfined` in `/etc/pve/lxc/<id>.conf` and restart the container, which removes AppArmor's protection of the Proxmox host from this container.

### Deploying

```sh
git clone https://github.com/atsoc0ocsav/openwrt-asu.git
cd openwrt-asu

# set ASU_BIND to the host's LAN address, e.g. 192.168.1.12
cp .env.example .env
nano .env

# certificate (full chain) and key for the server's hostname
cp /path/to/fullchain.pem certs/cert.pem
cp /path/to/privkey.pem certs/key.pem
chmod 600 certs/key.pem

# pulls asu, redis and nginx, builds the podman image
docker compose up -d --build

# all five services should be running, podman, redis and server healthy
docker compose ps

# should print JSON with "latest" and "branches"
curl -s https://asu.example.lan/json/v1/overview.json

# should print a 308 with a Location on https://
curl -sI http://asu.example.lan/

# nested-container check: the build path works if this prints JSON
docker compose exec podman podman run --rm --network asu-build docker.io/library/alpine:3 wget -qO- https://downloads.openwrt.org/.versions.json
```

The web UI at `https://<hostname>/` looks like the public server's.

### Pointing a router at it

In LuCI: System, Attended Sysupgrade, Configuration tab, set Server Address to `https://<hostname>` (base URL only, no `/api` path), Save & Apply, then Overview and Search for firmware upgrade.

On the router's shell, which also covers `owut`:

```sh
# current server
uci get attendedsysupgrade.server.url

uci set attendedsysupgrade.server.url='https://asu.example.lan'
uci commit attendedsysupgrade

# check the router can reach the server and sees an upgrade
owut check --verbose
```

With a private CA, install it on each router first (copy it over with `scp`), and keep it across upgrades:

```sh
# owut and uclient-fetch load every /etc/ssl/certs/*.crt
cp /tmp/my-ca.pem /etc/ssl/certs/my-ca.crt

# keep it when sysupgrade runs with "keep settings"
echo /etc/ssl/certs/my-ca.crt >> /etc/sysupgrade.conf
```

### Operating it

```sh
# follow a build
docker compose logs -f worker

# two builds in parallel
docker compose up -d --scale worker=2

# update from this repository (.env and certs/ are not tracked, so they stay)
git pull
docker compose build --pull
docker compose pull
docker compose up -d

# after renewing the certificate in certs/
docker compose exec proxy nginx -s reload

# free disk taken by old ImageBuilder images
docker compose exec podman podman image prune -a
```

#### Building on demand

If you upgrade a few routers now and then, the server does not need to run in between. Start the host, build, free the ImageBuilder image and shut the host down again. The containers come back by themselves when Docker starts (`restart: unless-stopped`), so there is nothing to run in the stack after a boot.

```sh
# on the Proxmox host
pct start <id>

# in the container: wait until podman, redis and server show healthy
cd openwrt-asu
docker compose ps

# run the upgrade from LuCI or owut on each router, then free the ImageBuilder image
docker compose exec podman podman image prune -a

# back on the Proxmox host
pct shutdown <id>
```

`podman image prune -a` removes every image no container is using, so it only runs between builds. The price is that each build downloads its ImageBuilder image again. A measured build for one `ath79-generic` device took 8 min 45 s on a 2-core LXC container: 1 min 50 s to pull the 2.19 GB image, the rest to build a 157-package image. Routers of the same target share one image, so several devices of one model cost one download per session. Finished firmware stays in the `asu-public` volume and is small (about 10 MB per image).

### Traps worth knowing

- **A failed build stays cached for an hour** (`build_failure_ttl`). After fixing the cause, LuCI still shows the old error; on the router run `rm -rf /tmp/owut* /tmp/attended*` (or reboot), and on the server lower `build_failure_ttl` or change the package list to get a new request hash.
- **`curl -I` returns 405.** The API answers GET only, so a HEAD request (`curl -I`) gets `405 Method Not Allowed`. That still proves the router reaches the server; use plain `curl` or `wget -qO-` for a real check.
- **arm64 hosts** (Apple Silicon, Raspberry Pi) start the stack, but every build fails with `no image found in image index for architecture "arm64"`. Running the `podman` service under amd64 emulation does not help: `crun` fails with "Failed to re-execute libcrun via memory file descriptor".
- **Use the hostname, not the IP.** The certificate names the host, so `https://192.168.1.12/` fails certificate verification on the router and in the browser.
- **A certificate swap needs a reload.** nginx reads `certs/` at start, so run `docker compose exec proxy nginx -s reload` after renewing.
- **PID limits sit under `deploy.resources.limits.pids`**, not `pids_limit`: finch's Compose (nerdctl) rejected `pids_limit` next to a `deploy` block ("can't set distinct values"), and nerdctl also ignores the `pids` value. Docker Compose applies it (checked with `docker inspect --format '{{.HostConfig.PidsLimit}}'`).
- **First build per target is slower**, because it pulls the ImageBuilder image; `job_timeout` is raised to 30 minutes for that reason.
- **SNAPSHOT is enabled** like on the public server. Routers on a release stay on releases unless someone requests a SNAPSHOT build.

## Licence

This work is licensed under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) (full text in [LICENSE](LICENSE), summary in [NOTICE](NOTICE)). It is source-available, not OSI open source.

- **Allowed:** use, copy, modify and share it for non-commercial purposes, including running it for your own network.
- **Required:** credit the author, and release adaptations under the same licence.
- **Not allowed without written permission:** commercial use, such as selling it or offering it as a paid service.

### Third-party software

The repository holds no third-party code. The container images it pulls keep their own licences: [openwrt/asu](https://github.com/openwrt/asu) (GPL-2.0), [nginx](https://github.com/nginx/nginx) (BSD-2-Clause), [Podman](https://github.com/containers/podman) (Apache-2.0), [Alpine Linux](https://alpinelinux.org/) packages (their own licences), [Redis](https://redis.io/legal/licenses/) (RSALv2, SSPLv1 or AGPLv3) and the [OpenWrt ImageBuilder](https://github.com/openwrt/docker) images. `cors_wrapper.py` follows the approach in [Dariusz Więckiewicz's article](https://dariusz.wieckiewicz.org/en/building-your-own-asu-openwrt/). This project is independent of the OpenWrt project.
