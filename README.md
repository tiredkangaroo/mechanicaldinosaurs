# mechanical dinosaurs!

mechanical dinosaurs manages my infra! this project is split up into a few components.

# hi reviewer!!

#### video demo

it's [here](https://bucket.mechanicaldinosaurs.net/md%20demo.mov)!

#### web demo + account

you can also check out the demo [here](https://mechanicaldinosaurs.net). to sign in, set the username to the program you're reviewing for (lowercase), and the password to "demo1234".

if you want to test out the vm display output with the demo, the demo has a tcp tunnel located at proxy.mechanicaldinosaurs.net. use `cloudflared access tcp --hostname proxy.mechanicaldinosaurs.net --url localhost:3831` and use localhost:3831 as the VNC/SPICE server. you can't access it directly because the proxy tunnel wraps the underlying tcp connection in websockets.

# components of mechanical dinosaurs

there's a few components of this project that each manage different things.

## daemon

this daemon is intended to run on linux machines. here's what it does:

- provides info about the machine (see what it provides [here](https://github.com/tiredkangaroo/mechanicaldinosaurs/blob/3fd2d6fc3f704e7758d4dc93d2eb240584d91a5c/server/server.go#L13-L38))
- provides info on a machine's ports and the services running on those ports
- provides info on vms; allows creation, updating, deletion and state mgmt of vms. also proxies VM display output.
- keeps the vms' shared folders and serves them to the vms
- lists the machine's systemd services; allows creation, editing, deletion and starting/stopping of them, and shows their logs
- provides info on what cloudflare tunnels are set up to run locally
- records which hosts the machine's services and containers exchange traffic with, for the network log

it provides this info by running a server in the background and collecting this information on demand (except for cpu usage and network traffic, which it watches all the time).

## console

the UI for the whole thing. you can manage multiple machines from the console. you can:

- view a machine, it's stats and the virtual machines running on it
- see how much CPU, memory and storage your machines and deployments used over the last hour, up to the last 30 days (needs the automation engine)
- quick launch a vm with ubuntu, debian, fedora or windows already set up and your files in it
- make & manage virtual machines, see and use their display in the browser, and share files with them
- make, edit & manage a machine's [systemd services](#services)
- make & manage kubernutes deployments
- view a machine's ports, the services related to the ports (deployments, native processes, etc.) and the cloudflare tunnel ingress to these ports (if any)
- see who your machines, services and deployments connect to and who connects to them, in the [network log](#network-log) (needs the automation engine)
- set up and manage automations from the automation engine

## automation-engine

optional! does automations and records resource usage. the console must be able to reach the automation engine, and the automation engine must be able to reach the console (`CONSOLE_URL`) and the daemons.

an automation is: **when** (a trigger) → **only if** (conditions, optional) → **then** (actions, in order), plus a cooldown.

- triggers: a schedule (once, every so often, cron), a deployment's status changing, its CPU/memory use crossing a threshold, its health check failing or recovering, pods restarting/OOM-killed/crash-looping, rollouts starting/completing/failing, deployments being created or deleted, a machine going offline/online, a machine metric crossing a threshold, a machine rebooting, a VM's status changing, a webhook URL being called, another automation finishing, or by hand.
- conditions: compare any value (the event, any deployment, machine or VM, the time) or only run within a time window.
- actions: email, slack, webhook, wait, turn another automation on/off, scale a deployment (set/increase/decrease within min and max), change its CPU/memory requests and limits, restart/stop/start it, roll it back to the previous image, set an environment variable, and start/stop/restart a VM.

the engine polls the console for deployment state every 20 seconds and the daemons every 30 seconds, and turns changes into events. deployment and VM actions are carried out by the console, so they're in the audit log. every automation keeps its last 50 runs, and you can run it by hand or do a dry run from its page. see `frontend/API.md` for the full format.

the engine also records resource usage in the background, from the same polls: CPU and memory of every deployment, and CPU, temperature, memory and storage of every machine. it's saved to the database once a minute. the averages per minute are kept for a week, and averages and peaks per hour for 30 days. the charts on the deployment and machine pages show it. nothing is recorded while the engine isn't running, and a machine that's offline (or a cluster without metrics-server) shows up as a gap. when you upgrade to a version with this, run `python manage.py migrate` first, then restart the console and then the engine.

it also collects the [network log](#network-log) from the daemons.

after upgrading from the old automation format, run `python manage.py migrate` (it converts existing automations) and then restart the automation engine.

## proxy

optional! if the following things are true, this is needed:

- a machine, that is running a VM, has the daemon component running.
- you intend to see the VM's display output.
- you cannot directly connect to the machine's daemon. it's on a private network that you can't access all of the time.
- you do not intend to expose the machine's daemon to a public network.

the VM proxy is a raw TCP proxy. it will sit on the same network as the machines and can be made available on public networks (either via port forwarding or cloudflare tunnels). it allows you to access the VM display output, even when you're not able to connect to the machine directly.

the console's in-browser VM display and shells go through it too, as websockets.

## honorable mention: dev-test-proxy

proxies HTTP port 8000 as HTTPS port 8080 given a local server.crt and server.key file are available. this is just bc i was too lazy to figure out nginx. this isn't a real component lol.

## honorable mention pt. 2: runner

standalone golang file that runs the console, automation engine, and vm proxy all in one go for production.

# setup!

## console & database

- run a postgres instance somewhere. the postgres server needs to be accessible to the console, automation engine (opt), and proxy (opt).

- set the environment variables. see .env.example

- get the k3s-config.yaml and copy it over to the frontend folder.

- create a superuser using python manage.py createsuperuser

- run the console using python manage.py startproject (when working directory is frontend/console)

## machine

### virtualization

1. make sure virtualization is enabled and install libvirt and set things up running the following commands:

```bash
sudo apt-get install libvirt-dev libvirt-clients
sudo virsh net-define /etc/libvirt/qemu/networks/default.xml
sudo virsh net-start default
sudo virsh net-autostart default
```

2. make sure cgroups is enabled (this is disabled by default on raspberry pis!!!). [here's](https://docs.k3s.io/installation/requirements?os=pi#cgroups) some information.

### quick launch

"Quick launch" on the overview makes a vm that is already set up: pick a system, an architecture and your files (from your computer, or URLs), and you end up on the vm's display, logged in, with the files in its downloads folder. the vm downloads URLs itself, so those files never touch the daemon's machine. files from your computer are kept in `launches` in the daemon's data folder until the vm has them. they're never run there.

- linux: ubuntu 26.04 and 24.04, debian 13 and 12, fedora 45, on x86-64 and arm64, with or without a desktop (xfce). made from the official cloud images.
- windows: windows 11 enterprise, server 2025 and server 2022, on x86-64 only. these are microsoft's free evaluation editions, whose license you have to accept: they work for 90 days (windows 11) or 180 days (server) from when they were installed.
- the architecture has to be that of one of your machines. vms aren't emulated.
- the user is `md`. it's logged in from the start, is an administrator (`sudo` doesn't ask for a password) and has no password, so nobody can log in over the network with one.

the first launch of a system on a machine is slow, because the daemon has to download it, and for windows and linux desktops also has to install it once, in a temporary vm called `prepare-…`. that takes about 10 minutes for a desktop and about an hour for windows. later launches start from the result.

it's kept in `images` in the daemon's data folder and takes a few GB per system (10 to 20 for windows). vms keep using the image they were launched from, so don't delete those files. images are made anew after 60 days (45 for windows), and old ones are removed once no vm uses them.

vms report how far they are to the daemon on port 6338, like for shared folders below, so the same firewall rule is needed.

### shared folders

each vm can have a shared folder. set it up on the vm's page (or with the API), then run the command it shows once inside the vm. the vm gets it as a network drive: `/mnt/shared` on linux, a drive letter on windows. you can add and manage files from the console, the [API](frontend/API.md#vm-shared-folders) and inside the vm.

the files are kept in `shared_folders` in the daemon's data folder, with a size limit. the daemon only ever stores them: it never runs them, and they're saved without execute permission.

the vm connects to the daemon's machine on port 6338, on libvirt's default network. if that machine has a firewall, let the vms in. for example, with ufw:

```bash
sudo ufw allow in on virbr0 to any port 6338 proto tcp
```

if your vms use another network, set `SHARED_FOLDERS_HOST` to the machine's address on it. the traffic isn't encrypted, so keep it on a network that only your vms are on.

### network log

the network log (network → network log, only for superusers) shows which domains and IPs each machine exchanges traffic with: the time, port, protocol, direction, how much, and which deployment or systemd service it was. it's kept for 7 days.

it's not a proxy: the daemon has the linux kernel count traffic (with eBPF), and traffic goes on as usual if the daemon stops. domains come from DNS replies and from the server name that TLS connections start with. for what comes in through a cloudflare tunnel, the daemon also reads which hostname was requested and the visitor's IP (the `Host` and `Cf-Connecting-Ip` headers) from the requests that `cloudflared` passes on. nothing else from the traffic is kept.

it needs linux 5.8 or newer with cgroup v2 (the default on current distros), and the daemon has to run as root. otherwise the page says why there is nothing from that machine, and the rest of the daemon works as usual. to upgrade, run `python manage.py migrate` first, then restart the console and the engine, and then update the daemons.

good to know:

- equal connections opened in the same minute share a row. a connection that is open for over an hour gets another row for each hour after that, marked "ongoing".
- traffic within a machine, the cluster or your local network (192.168.x.x, 10.x.x.x, and so on) is hidden unless you turn on "show internal traffic". a public IPv6 address of another device on your network counts as the internet.
- "filter" takes any number of conditions, and each can have several values (3 deployments, 2 machines). they're in the page's address, so you can bookmark or share a filtered view.
- some connections only have an IP, for example if the app uses encrypted DNS and encrypted server names, or no domain at all.
- visitors that come through a cloudflare tunnel show up with their own IP, the hostname they requested and the deployment or service that got the request.
- if a tunnel's route uses https (or isn't for a website), requests can't be read. then the log shows the hostnames whose routes go there, from your cloudflare settings, without the visitor's IP. the machine has to be linked to its tunnel only if several machines have routes to the same local address.
- if a route goes to an ingress controller like traefik, that is the deployment you see, not the one behind it.
- traffic of VMs isn't in it, and neither are attempts to connect to this machine that are blocked.

### services

a machine's page has a "manage services" button, only for superusers: whoever can write a service can run anything on the machine as root, and unit files often have secrets in them. the daemon has to run as root to change services.

- files are only written to `/etc/systemd/system`. if you edit a service that came with a package, your version is saved there and used instead of the original. "undo all changes" goes back to the original.
- if systemd can't use a file, nothing is saved.
- the daemon's own service can be edited and restarted, but not stopped, disabled or deleted, because the console would lose the machine.

### k3s

if this machine will also serve as the k3s control node:

```bash
curl -sfL https://get.k3s.io | sh -
```

if it will not, then set that machine up first. grab the k3s token from `/var/lib/rancher/k3s/server/node-token` from that machine. then, on this machine, run:

```bash
curl -sfL https://get.k3s.io | K3S_URL=https://<control machine ip>:6443 K3S_TOKEN=<token> sh -
```

### run the daemon

download the latest binary [here](https://github.com/tiredkangaroo/mechanicaldinosaurs/releases/tag/latest) for the right architecture.

set up a systemd service to run the daemon:

```yaml
[Unit]
Description=mechanical dinosaurs daemon
After=network.target

[Service]
ExecStart=/path/to/daemon/binary
Restart=always
Environment=KEY1=VALUE1 # see environment variables for the daemon in .env.example in this repo
Environment=KEY2=VALUE2

[Install]
WantedBy=multi-user.target
```

you might want to consider adding User and Group settings to run it as a non-root user and add give that user perms to the libvirt group with `sudo usermod -aG libvirt your_username`. you also need to make sure the libvirt user can access the data folder with rwx.

write this (you will need root!) to `/etc/systemd/system/md.service`

use systemctl to enable the service
`sudo systemctl enable md.service --now`

## automation engine

download the latest binary [here](https://github.com/tiredkangaroo/mechanicaldinosaurs/releases/tag/latest) for the right architecture.

set up a systemd service to run the daemon:

```yaml
[Unit]
Description=md automation engine
After=network.target

[Service]
ExecStart=/path/to/automation_engine/binary
Restart=always
Environment=KEY1=VALUE1 # see environment variables for the daemon in .env.example in this repo
Environment=KEY2=VALUE2

[Install]
WantedBy=multi-user.target
```

write this (you will need root!) to `/etc/systemd/system/md-automation-engine.service`

use systemctl to enable the service
`sudo systemctl enable md-automation-engine.service --now`

## proxy

download the latest binary [here](https://github.com/tiredkangaroo/mechanicaldinosaurs/releases/tag/latest) for the right architecture.

set up a systemd service to run the daemon:

```yaml
[Unit]
Description=proxy
After=network.target

[Service]
ExecStart=/path/to/proxy/binary
Restart=always
Environment=KEY1=VALUE1 # see environment variables for the daemon in .env.example in this repo
Environment=KEY2=VALUE2

[Install]
WantedBy=multi-user.target
```

write this (you will need root!) to `/etc/systemd/system/md-proxy.service`

use systemctl to enable the service
`sudo systemctl enable md-proxy.service --now`

### vm displays and shells in the browser

if the console is on https, browsers only allow encrypted connections from it. give the proxy a wss:// address: for example, add a public hostname to your cloudflare tunnel with the type **HTTP** (not TCP) and the URL `localhost:3831`, then set `PROXY_WEBSOCKET_URL=wss://<that hostname>` for the console. the TCP hostname for VNC/SPICE clients is separate and keeps working.

vms with SPICE graphics get a second display for the browser the next time they start. if one is running already, stop it and start it again.

# ai declaration

here's the specific things i used ai for:

- [this function](https://github.com/tiredkangaroo/mechanicaldinosaurs/blob/44c93dbfbb2b4cec2b226f7a7be1e4d5780d08e6/daemon/server.go#L36)
- [most of this file](https://github.com/tiredkangaroo/mechanicaldinosaurs/blob/44c93dbfbb2b4cec2b226f7a7be1e4d5780d08e6/frontend/console/templates/automation_detail.html) (mainly structure)
- [color styling](https://github.com/tiredkangaroo/mechanicaldinosaurs/blob/44c93dbfbb2b4cec2b226f7a7be1e4d5780d08e6/frontend/console/templates/index.html#L280)
- [a lot of this file](https://github.com/tiredkangaroo/mechanicaldinosaurs/blob/44c93dbfbb2b4cec2b226f7a7be1e4d5780d08e6/frontend/console/templates/tunnels.html)
- [nearly the entirety of the runner](https://github.com/tiredkangaroo/mechanicaldinosaurs/blob/b6c788a78060de4a603eb4769cfe2d4b38803244/runner.go)

i also used it for fixing perm issues on my machines, however, that's not part of my code. all ai usage in the code was marked with a comment. everything else was made by me :p
