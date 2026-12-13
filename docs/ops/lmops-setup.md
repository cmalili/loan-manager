# Setting up the `lmops` user (rootless Docker)

Everything in the ops layer (MCP servers, agents, event queue, staging, monitoring) runs as a separate Linux user, `lmops`, with its own rootless Docker daemon. Membership in the `docker` group is equivalent to root, so an agent tricked into a bad deploy could otherwise reach every file and key on the laptop. Under `lmops`, the ops stack can't read your files or reach your normal Docker daemon. See threat T7 in [`design.md`](design.md).

You end up with:

- a user `lmops` with no password, no `sudo` and no `docker` group;
- a rootless Docker daemon that runs as `lmops` and keeps running when you aren't logged in as `lmops`;
- your existing Docker setup unchanged.

Run the commands in your own terminal unless a step says to run them inside the `lmops` shell.

## 0. Check what you have

```bash
. /etc/os-release && echo "$PRETTY_NAME"
dpkg -l docker-ce docker.io 2>/dev/null | awk '/^ii/ {print $2, $3}'
command -v dockerd-rootless-setuptool.sh || echo "setup tool not installed yet"
```

This guide assumes Docker's own packages (`docker-ce`). If the second command lists `docker.io` instead, stop here: the steps differ.

## 1. Install the prerequisites

```bash
sudo apt-get update
sudo apt-get install -y uidmap dbus-user-session systemd-container docker-ce-rootless-extras
```

- `uidmap` provides `newuidmap` and `newgidmap`, which rootless Docker needs.
- `systemd-container` provides `machinectl`, used in step 5.
- `docker-ce-rootless-extras` provides the setup tool. On Ubuntu 24.04-based systems it also ships the AppArmor profile that rootless Docker needs.

On a 24.04-based Pop!_OS, reload AppArmor so the new profile is active:

```bash
sudo systemctl restart apparmor.service
```

## 2. Create the user

```bash
sudo useradd --create-home --shell /bin/bash lmops
id lmops
```

The groups that `id` lists should be only `lmops`. It must never be in `docker` or `sudo`.

Rootless Docker needs at least 65,536 subordinate user and group IDs for the user:

```bash
grep '^lmops:' /etc/subuid /etc/subgid
```

If that prints two lines, continue. If it prints nothing, add a range that doesn't overlap existing ones:

```bash
start=$(cat /etc/subuid /etc/subgid | awk -F: '{ if ($2 + $3 > max) max = $2 + $3 } END { print (max ? max : 100000) }')
sudo usermod --add-subuids "$start-$((start + 65535))" --add-subgids "$start-$((start + 65535))" lmops
grep '^lmops:' /etc/subuid /etc/subgid
```

## 3. Keep `lmops` out of your home folder

```bash
stat -c '%a %n' "$HOME"
```

If the number doesn't end in `0` (for example `755`), other users can read your files. Close that:

```bash
chmod 750 "$HOME"
```

## 4. Let `lmops` services run without a login

```bash
sudo loginctl enable-linger lmops
```

## 5. Open a proper `lmops` session

```bash
sudo machinectl shell lmops@
```

Use this, not `sudo -iu lmops` or `su`. Those don't start the user's systemd session, so `systemctl --user` fails with "Failed to connect to bus". Steps 6 to 8 run inside this shell.

## 6. Install rootless Docker (inside the `lmops` shell)

```bash
dockerd-rootless-setuptool.sh check
dockerd-rootless-setuptool.sh install
```

Don't add `--force`. If the tool aborts saying rootful Docker "is running and accessible", `lmops` can reach your normal Docker daemon, which is the thing this setup prevents. Stop and check `id` again.

## 7. Start it and point the Docker client at it (inside the `lmops` shell)

```bash
systemctl --user enable --now docker
echo 'export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock' >> ~/.bashrc
source ~/.bashrc
```

The setup tool already makes `rootless` the Docker CLI's active context. `DOCKER_HOST` is for the tools added later (Terraform's Docker provider, Python's Docker SDK).

## 8. Verify (inside the `lmops` shell)

```bash
docker info 2>/dev/null | grep -E 'Context:|rootless'
docker run --rm hello-world
DOCKER_HOST=unix:///var/run/docker.sock docker ps
ls /home/YOUR_USER
```

Replace `YOUR_USER` with your own username. Expected results:

1. `Context: rootless`, and `rootless` under security options.
2. The hello-world message.
3. `permission denied`: `lmops` can't use your normal Docker daemon.
4. `Permission denied`: `lmops` can't read your files.

A screenshot of this output is the evidence for build item 1.

## Everyday use

- Open an `lmops` shell: `sudo machinectl shell lmops@`. Leave it with `exit`.
- Later items keep secrets in `~/.config/lm-ops/` inside `lmops`, each file readable only by `lmops` (`chmod 600`).
- `lmops`'s images and containers are separate from yours, so images are pulled again for it.

## Undo

Inside the `lmops` shell:

```bash
dockerd-rootless-setuptool.sh uninstall
rootlesskit rm -rf ~/.local/share/docker
exit
```

Then in your own terminal:

```bash
sudo loginctl disable-linger lmops
sudo loginctl terminate-user lmops
sudo userdel -r lmops
```

## Troubleshooting

- **"Failed to connect to bus"**: you opened the session with `sudo -iu` or `su`. Use `sudo machinectl shell lmops@`.
- **"OCI runtime create failed"** on `docker run`: the user's D-Bus isn't running. Check `dbus-user-session` is installed (step 1), leave the shell, and open it again.
- **AppArmor or user-namespace errors on a 24.04-based system**: make sure `docker-ce-rootless-extras` came from Docker's repository, and restart AppArmor (step 1).
- **The `check` step prints instructions**: follow them, or paste the output into the build notes.

Source: Docker's documentation on [rootless mode](https://docs.docker.com/engine/security/rootless/) and [its troubleshooting page](https://docs.docker.com/engine/security/rootless/troubleshoot/).
