# Root test of the ungem5 worker on one host

The first run of the paths only a worker run by root takes: a job launched as its owner through `systemd-run`, frozen and thawed through its cgroup, run again with more memory, and held to its owner's slice cap.
Until now these paths have run only against a fake `systemd-run` in the tests (`tests/test_lab.py`, `tests/test_enforce.py`).
The lab scheduler on liberty is not part of this test: a scheduler run by you, in your own namespace, drives one root worker.
Run it on a host with nothing of ours running (palisade, as in `docs/palisade-smoke-test.md`); the commands below say `palisade`.

## What changes on the host, and how to undo it

| Change | Undo |
|---|---|
| `/opt/ungem5/venv` (root's venv) | `sudo rm -r /opt/ungem5` |
| `/etc/ungem5/config.toml` and `/etc/ungem5/pki/` | `sudo rm -r /etc/ungem5` |
| `/var/lib/ungem5` (the root worker's bundle store; this test ships no bundle) | `sudo rm -rf /var/lib/ungem5` |
| systemd units `ungem5-msamani-*` and the slice `ungem5-msamani.slice` | units collect themselves when their job ends; `sudo systemctl stop ungem5-msamani.slice` ends any left |
| the slice's `MemoryMax`, set at runtime | `partition palisade msamani --clear` in the console, or `sudo systemctl set-property --runtime ungem5-msamani.slice MemoryMax=infinity`; it is gone at reboot anyway |
| your scheduler's state `~/.local/state/ungem5/palisade/roottest/` | `helper schedule --name roottest --fresh` archives it |
| outputs in `~/.cache/ungem5/roottest/palisade/` | `rm -r ~/.cache/ungem5/roottest` |

## 1. The same ungem5 for root and for you

Build a wheel as yourself, from the commit under test, and install it into root's venv; installing a wheel runs no code from your tree as root.

```bash
cd ~/darchr/phd
python3 -m venv ~/darchr/experiment-test/venv-ungem5     # once; the palisade test's venv
source ~/darchr/experiment-test/venv-ungem5/bin/activate
pip install -e "tools/ungem5[dev,stats,model]"           # your console and scheduler
pip wheel --no-deps -w /tmp/ungem5-wheel tools/ungem5

sudo python3 -m venv /opt/ungem5/venv
sudo /opt/ungem5/venv/bin/pip install /tmp/ungem5-wheel/ungem5-*.whl
/opt/ungem5/venv/bin/helper --help | head -1              # usage: helper <command> [args]
```

For the lab, `deploy/README.md` installs from a pushed commit instead.

## 2. Settings and certificates (as root)

```bash
sudo mkdir -p /etc/ungem5/pki
sudo cp tools/ungem5/deploy/config.toml /etc/ungem5/config.toml
sudo cp ~/.config/ungem5/pki/{ca.crt,palisade.crt,palisade.key} /etc/ungem5/pki/
sudo chown -R root:root /etc/ungem5 && sudo chmod 600 /etc/ungem5/pki/palisade.key
```

The config lets members of group 1024023017 run jobs and makes the worker listen on 9100.
`palisade.crt` is the one the palisade test issued (`helper certs issue worker palisade --san palisade.idav.ucdavis.edu`).
Check whether the host has swap (`swapon --show`): with swap, step 5's job may be pushed to swap instead of being killed.

## 3. The worker (as root, tmux window 1)

```bash
sudo env UNGEM5_PKI_DIR=/etc/ungem5/pki /opt/ungem5/venv/bin/helper work --name palisade
```

Expected: `Worker listening on 0.0.0.0:9100 (mutual TLS)`; without `allow_gids` in the config it refuses to start, since root launches jobs only for that group.
It runs in the foreground so its log is in front of you; the lab runs the same command from `deploy/ungem5-worker.service`.

## 4. Launch, freeze and thaw, retry (as you, tmux window 2)

```bash
source ~/darchr/experiment-test/venv-ungem5/bin/activate
cd ~/darchr/phd
helper schedule --name roottest --dashboard-port 9201
```

```
roottest> load tools/ungem5/examples/root/jobs.py
roottest> jobs --full
```

Expected: `added host palisade`, two jobs; the host goes `up`, `unit` exits 0 within seconds.

**Launch as the owner, in a unit.**
`cat ~/.cache/ungem5/roottest/palisade/unit/result.txt` shows your user name, then a cgroup line ending in `/ungem5.slice/ungem5-msamani.slice/ungem5-msamani-<12 hex>.service`.
While a job runs, `systemctl list-units 'ungem5-msamani-*'` lists its unit.

**Freeze through the cgroup.**
About 5 s after `grow` starts it uses 2.6G of its 200M reservation; the host offers 3G and 25% more would need 3.25G, so the scheduler pauses it.
Expected event: `Paused job grow: it uses 2.5G of the <R> reserved, and palisade has no room for more. ...`, where `<R>` is the scheduler's estimate from your 200M guess (about 240M), and `jobs` shows `grow` as `paused`.
Check the kernel's view:

```bash
cat /sys/fs/cgroup/ungem5.slice/ungem5-msamani.slice/ungem5-msamani-*.service/cgroup.freeze   # 1
grep frozen /sys/fs/cgroup/ungem5.slice/ungem5-msamani.slice/ungem5-msamani-*.service/cgroup.events  # frozen 1
```

```
roottest> resume grow
```

Expected: `grow: resumed`; `cgroup.freeze` reads 0, the job keeps its 2.6G as its reservation and exits 0 about a minute later.

**Run again with more memory.**

```
roottest> retry grow --memory 2.8G
roottest> memory grow
```

Expected: `grow: queued again with at least 2.8G`; it runs with 2.8G reserved, is not paused, and exits 0.

## 5. A partition's slice cap

```
roottest> partition palisade msamani --memory 1G
roottest> load tools/ungem5/examples/root/hog.py
```

Expected: `palisade: msamani gets any number of core(s) and 1.0G, and may borrow 10% more from idle partitions`, then `hog` launches within the share.
Once it has launched, the slice is capped at the share plus 10%:

```bash
systemctl show -p MemoryMax ungem5-msamani.slice     # about 1.1G (1181116006 bytes, rounded to a page)
```

Ten seconds after it starts, `hog` takes 1.5G, past the cap, and the kernel's OOM killer acts before the scheduler's next sample.
`sudo journalctl -k | tail` shows the kill in `ungem5-msamani.slice`.
What `hog` ends as depends on systemd, and this test is how we learn which:
- `killed`, "ended without an exit record (e.g. SIGKILL)", if systemd stops the whole unit after the OOM kill (its default `OOMPolicy=stop`), runner included;
- `failed` with return code 137, if only the Python process dies and the runner records the exit.
Note which one you see; it decides whether an OOM-killed job needs a clearer message.
On a host with swap it may instead slow down in swap; then `cat /sys/fs/cgroup/ungem5.slice/ungem5-msamani.slice/memory.swap.current` is above 0, and `signal kill hog -y` ends it.

```
roottest> partition palisade msamani --clear
```

Expected: `palisade: msamani has no partition`, and `MemoryMax` reads `infinity` again.

## 6. Clean up

```
roottest> stop --kill-jobs
```

Ctrl-C the worker in window 1, then undo what the table at the top lists.

## Not covered here

- The lab scheduler (one for everyone, uid authentication over its socket, admins, other users' namespaces): `deploy/README.md`, on liberty.
- The worker as a systemd unit (`deploy/ungem5-worker.service`), and its restart while jobs run.
- A bundle shipped to a root worker's store under `/var/lib/ungem5`.
- A second user, so a partition with `*` and borrowing between users.
