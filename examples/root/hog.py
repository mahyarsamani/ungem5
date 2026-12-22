"""Root test, step 5: a job that pushes past its owner's slice cap.

Load it after giving yourself a 1G partition on the host
(docs/root-smoke-test.md): the scheduler places `hog` within the share,
caps ungem5-<you>.slice at the share plus 10% once it launches, and `hog`
waits 10 s, then takes 1.5G, so the kernel, not the scheduler, stops it.
"""

from ungem5.jobs.resources import Resources
from ungem5.jobs.work import Experiment

from jobs import OUT, Sampled, allocate, hosts  # noqa: F401  (the host)

hogtest = Experiment("hogtest", OUT)
outdir = OUT / "hog"
hogtest.register_job(
    Sampled(
        "hogtest",
        OUT,
        f"OUTDIR={outdir}; sleep 10; "
        + allocate("1536 << 20", "sleep 30"),
        "hog",
        outdir,
        Resources(1, "200M"),
        "hog",
        aux_files=(("result", outdir / "result.txt"),),
    )
)
