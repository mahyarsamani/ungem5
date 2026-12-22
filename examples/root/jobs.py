"""Root test: a worker run by root, and a scheduler run by you.

See docs/root-smoke-test.md. Load this in the console of a scheduler whose
worker runs as root on this machine:

    <host>> load examples/root/jobs.py

Two plain shell jobs cover what only a root worker does:
- `unit` checks that the job runs as you, in a systemd unit of its own
  inside ungem5-<you>.slice;
- `grow` uses 2.6G with 200M reserved on a host that offers 3G, so the
  scheduler can't grant it 25% more and freezes it through its cgroup.

examples/root/hog.py, loaded later, tests a partition's slice cap. Outputs
go under $UNGEM5_ROOT_OUT, by default ~/.cache/ungem5/roottest/<host>.
The worker listens on $UNGEM5_ROOT_PORT (9100) and is reached at
$UNGEM5_ROOT_DOMAIN (this machine's name, which its certificate carries).
"""

import os
import platform

from pathlib import Path

from ungem5.jobs.resources import Resources
from ungem5.jobs.work import Experiment, Job
from ungem5.schedule.host import Host

NAME = platform.node()
OUT = Path(
    os.environ.get("UNGEM5_ROOT_OUT")
    or Path.home() / ".cache" / "ungem5" / "roottest" / NAME
)
PORT = int(os.environ.get("UNGEM5_ROOT_PORT", "9100"))
DOMAIN = os.environ.get("UNGEM5_ROOT_DOMAIN", NAME)

# NOTE: 3G for jobs, so `grow` outgrows the host, not the machine.
hosts = [Host(NAME, platform.machine(), DOMAIN, 4, "3G", PORT)]
roottest = Experiment("roottest", OUT)


class Sampled(Job):
    # NOTE: Measure memory every 5 s, not every 2 minutes, so the
    # scheduler sees `grow` outgrow its reservation at once.
    memory_interval = 5
    on_memory_exceed = "pause"


def job(name, command, resources=None):
    # NOTE: A job runs in `cwd`, not in its outdir, so name files by
    # absolute path.
    outdir = OUT / name
    item = Sampled(
        "roottest",
        OUT,
        f"OUTDIR={outdir}; {command}",
        name,
        outdir,
        resources,
        name,
        aux_files=(("result", outdir / "result.txt"),),
    )
    roottest.register_job(item)
    return item


def allocate(size: str, then: str) -> str:
    """Python that holds `size` of touched memory, then runs `then`."""
    return (
        f"python3 -c 'import os; x = bytearray({size}); "
        f'print(len(x), flush=True); os.system("{then}")\''
        " > $OUTDIR/result.txt"
    )


unit = job(
    "unit",
    "id -un > $OUTDIR/result.txt; cat /proc/self/cgroup >> $OUTDIR/result.txt",
)
grow = job("grow", allocate("2600 << 20", "sleep 60"), Resources(1, "200M"))
