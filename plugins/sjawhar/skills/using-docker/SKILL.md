---
name: using-docker
description: Use when running docker, docker compose, buildx or depot, or when one fails or hangs, a container won't start or an image may be stale. Also use when editing a Dockerfile or compose file, publishing a port with -p, on a registry or auth error, or before you say Docker is unavailable.
---

# Using Docker

## One daemon, many sessions

Every agent on this machine shares one Docker daemon, its cache, and depot's remote build cache.

- Stop or remove only the containers you started in this session. `docker kill` or `docker rm -f` on another session's container destroys its work, and a sweep (`docker ps -q | xargs docker rm`) hits every session. Give each container a `--name`, and remove yours when you finish; `--rm` is safe only on a foreground run.
- Never start a second `dockerd` in the host's network namespace. A `dockerd` started with `--bridge=none` deletes the host's `docker0` bridge at startup, and every other session's containers on the default network lose their network until someone recreates it. Stopping such a daemon does not delete it. For a separate runtime or test daemon, run Docker-in-Docker in a container, which has its own network namespace.
- Never pass `--no-cache`: it throws away a cache every session shares, and later builds miss too, because the layer ids they look for are gone. Force one stage with `--no-cache-filter=<stage>`. Never quote a cold-cache time as the build time.
- Each builder has its own cache, and `docker build`, `docker buildx build` and `depot build` can use different ones: run `docker buildx ls` to see which you are on.
- Never write `~/.docker/config.json`: every session pulls with it, and a bad write breaks them all. `docker login`, `crane auth login` and `docker-credential-*` helpers write it unless you send them elsewhere:

  ```bash
  DOCKER_CONFIG=$(mktemp -d /dev/shm/docker-config.XXXXXX) && export DOCKER_CONFIG && echo "$DOCKER_CONFIG"
  ```

  Then run `docker login <registry> -u x --password-stdin` under `secrets`, as `secrets --help` shows, with the registry token on its stdin, never on the command line. A new shell does not have that `DOCKER_CONFIG`. If each of your commands is a new shell, start each docker command, the login too, with `export DOCKER_CONFIG=<printed path> &&`. The login stays in that directory, which is in memory: after your last docker call that needs it, run `rm -rf <printed path>`, also when a call failed. macOS has no `/dev/shm`: use `mktemp -d` there.

- On `denied` or a scope error, repeat that login with a token whose scope covers the image. If the shared credentials themselves stopped working, send the user the command and its output; do not edit the file.

## Check, never guess

Docker, depot and registry access work on this machine. Before you say one of them is unavailable, quote the output of the command you ran. Before you say the repo has no Docker setup, search it from the root (`fd -HI Dockerfile`, `fd -HI 'compose.*ya?ml'`) and read its CI workflows.

| Before you | Run |
|---|---|
| reuse a container id from an earlier step | `docker ps` (it may have exited or been auto-removed) |
| name an image tag or registry path | `docker images`, `docker manifest inspect` |
| pass `-f <compose file>` or name a service | read that file |
| run a binary in a container | `docker exec <c> which <bin>` |
| describe where or how a build runs | `docker buildx inspect` |
| say Docker or its daemon is missing | `docker version` |
| say a build is or isn't running | read its process (`ps aux \| grep build`) or its log; `docker ps` lists only containers |

## Builds

- Run the build before you report an image change done; tests do not replace it. Rebuild after every source edit that goes into the image.
- A full image build can run for hours, so find its expected time first (CI logs, the repo's docs), start it in the background and keep working. If it runs 30 minutes, tell the user its last log line and keep working while it runs.
- Modal and compose cache an image by its tag string, so a re-pushed `:main` is not pulled again. After you push, refer to the image as `<repo>@sha256:<digest>` (the digest `docker push` prints) wherever you run it.
- Run the project the way the repo does: its make target, compose service or CI step. Hand-roll a `docker run` only when the repo defines none, because an ad-hoc container tests a different environment.

## Containers

- Never pair `-d` with `--rm`: a crash takes the logs with the container. Use `-d`, read `docker logs`, then `docker rm`.
- `docker stop` returns before `--rm` removal finishes, so a reused `--name` collides. Name each container for your own session (`<task>-$$`); `docker rm -f` an old one only if this session started it.
- Start any `docker run` you may interrupt with `--init`: killing the client (`timeout`, Ctrl-C) leaves the container running when its PID 1 is a shell or script with no signal handler. Stop your own with `docker rm -f <name>`.
- Port unreachable: the app must bind `0.0.0.0` in the container, not `127.0.0.1`. Then check `docker port <c>` against your `-p host:container` argument.
- `-p 8080:8080` publishes the port on every address the host has, its public one included, and Docker's rules run before the host firewall, so a `ufw deny` does not close it. Publish to the loopback (`-p 127.0.0.1:8080:8080`) and give your own people and machines the service over the VPN (`tailscale serve`), because they already reach each other there. Publish on a public address only for a named caller outside the organization that cannot join the VPN, and name that caller in the repo's docs.
- Docker Engine before 28.0 lets hosts on the local network reach even a loopback-published port, through 127.0.0.1 and through the container's own address on the Docker bridge network. Check `docker version`. On an older engine, this rule in the `DOCKER-USER` chain, which Docker runs before its own rules, closes only the 127.0.0.1 route: `sudo iptables -I DOCKER-USER -m conntrack --ctorigdst 127.0.0.0/8 -j DROP`. The full fix is to update the engine to 28.0 or later. Update it without asking, then say what changed and how to roll it back: the update restarts the daemon and every session's containers.
- Container fails or answers wrongly: read `docker logs <c>`, then look inside with `docker exec <c> sh -c 'ps; curl -s localhost:<port>'` (no `-it`: an agent session has no TTY) before you propose a cause.
- A container exits at once: read `docker logs <c>` and `docker inspect --format '{{.Config.Cmd}} {{.Config.Entrypoint}}' <img>`. An entrypoint script needs the exec bit, a correct shebang and LF line endings.
- A file is missing in the container: `.dockerignore` excluded it, or the image is stale. Check `.dockerignore`, then rebuild.
- Copy files out of an image with no CMD: `docker create --name <n> <img> true`, `docker cp <n>:<path> <dest>`, `docker rm <n>`. Without the `true`, `docker create` fails with "no command specified".

## Commands that never return

A `docker rm -f` or `docker inspect` still running after a minute: read [references/hangs.md](references/hangs.md) before you retry it or restart the daemon, because both make it worse.

## Dockerfile authoring

Writing or reviewing a Dockerfile: read [references/dockerfile.md](references/dockerfile.md).
