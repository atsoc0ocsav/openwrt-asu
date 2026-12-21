# Podman API service on Alpine, replacing quay.io/podman/stable (Fedora).
FROM docker.io/library/alpine:3.23

RUN apk add --no-cache podman crun netavark aardvark-dns nftables

# Container defaults adapted from quay.io/podman/stable for running Podman inside
# a container: nested containers share this container's cgroup (so its
# limits cap them), cgroupfs instead of systemd, events in a file.
COPY containers.conf /etc/containers/containers.conf.d/20-in-container.conf
