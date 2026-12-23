"""Bundles: the Python a job runs, found from its script, frozen at load,
and run on the worker from its store."""

import base64
import json
import os
import time

from pathlib import Path

import pytest

from ungem5.cli.initialize import parse_initialize_args, _process_initialize_args
from ungem5.jobs.bundle import BundleError, discover, pack, unpack
from ungem5.jobs.config_util import find_project_config, project_config
from ungem5.jobs.gem5_work import (
    gem5Experiment,
    gem5Job,
    gem5ProjectConfiguration,
)
from ungem5.jobs.script import compile_objects
from ungem5.schedule.scheduler import CommandError, Scheduler, current_user
from ungem5.schedule.state import StateStore
from ungem5.schedule.userio import LocalIO, resolve_status, workdir
from ungem5.schedule.worker import Worker

from test_scheduler import FakeRoot, make_host, run

ME = current_user()


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def project(tmp_path):
    """A project like SIFT's: a run script in scripts/ that imports from
    scripts/util and, through the root, from components and workloads."""
    root = tmp_path / "project"
    write(root, {
        "scripts/run.py": (
            "import json, os\n"
            "from util.helpers import helper\n"
            "import components.boards.board\n"
            "from components import modifier\n"
            "import gem5.isas\n"
            "import workloads\n"
            "import importlib\n"
            "importlib.import_module('plugins.' + os.environ['X'])\n"
            "SYSROOT = 'workloads/sysroots'\n"
        ),
        "scripts/util/__init__.py": "",
        "scripts/util/helpers.py": "def helper(): pass\n",
        "scripts/unused.py": "",
        "components/__init__.py": "",
        "components/modifier.py": "",
        "components/boards/__init__.py": "",
        "components/boards/board.py": (
            "from .shared import x\n"
            "TABLE = 'table.json'\n"
        ),
        "components/boards/shared.py": "x = 1\n",
        "components/boards/table.json": "{}\n",
        "workloads/__init__.py": "",
        "workloads/sysroots/lib.so": "binary",
        "plugins/extra.py": "",
        # NOTE: Like the gem5 source tree: no __init__.py, so not a package.
        "gem5/isas.py": "",
    })
    return root


def test_discover_follows_imports_like_python(project):
    found = discover(project / "scripts" / "run.py", project)
    assert found.files == [
        "components/__init__.py",
        "components/boards/__init__.py",
        "components/boards/board.py",
        "components/boards/shared.py",
        "components/modifier.py",
        "scripts/run.py",
        "scripts/util/__init__.py",
        "scripts/util/helpers.py",
        "workloads/__init__.py",
    ]
    # NOTE: Literals that name paths are data: by the root, or next to the
    # module that names them.
    assert found.data == ["components/boards/table.json", "workloads/sysroots"]
    assert any("dynamically" in w for w in found.warnings)
    with_extra = discover(
        project / "scripts" / "run.py", project, [project / "plugins" / "extra.py"]
    )
    assert "plugins/extra.py" in with_extra.files
    with pytest.raises(BundleError, match="not under"):
        discover(project.parent / "elsewhere.py", project)


def test_relative_imports_in_a_package_beside_the_script(tmp_path):
    # NOTE: Like SIFT's scripts/mods: Python imports it as `mods`, since
    # scripts/ (no __init__.py) is on the path, so `.update_path` is
    # mods.update_path, not scripts.mods.update_path.
    root = tmp_path / "project"
    write(root, {
        "scripts/run.py": (
            "from mods.core_mods import version\n"
            "import components\n"
        ),
        "scripts/mods/__init__.py": "from .update_path import update_path\n",
        "scripts/mods/update_path.py": "def update_path(): pass\n",
        "scripts/mods/core_mods.py": (
            "from .update_path import update_path\n"
            "from ..elsewhere import nothing\n"
        ),
        "components/__init__.py": "from .board import Board\n",
        "components/board.py": "Board = 1\n",
    })
    found = discover(root / "scripts" / "run.py", root)
    assert found.files == [
        "components/__init__.py",
        "components/board.py",
        "scripts/mods/__init__.py",
        "scripts/mods/core_mods.py",
        "scripts/mods/update_path.py",
        "scripts/run.py",
    ]


def test_packing_is_the_same_bytes_and_unpacking_checks_the_id(project, tmp_path):
    found = discover(project / "scripts" / "run.py", project)
    assert pack(found) == pack(found)
    (project / "components" / "modifier.py").write_text("changed = 1\n")
    changed = discover(project / "scripts" / "run.py", project)
    assert changed.id != found.id
    assert unpack(pack(changed), changed.id, tmp_path / "a") == changed.files
    with pytest.raises(BundleError, match="doesn't match"):
        unpack(pack(changed), found.id, tmp_path / "b")


def test_a_working_directory_merges_data_with_bundled_files(project, tmp_path):
    found = discover(project / "scripts" / "run.py", project)
    store = tmp_path / "store"
    io = LocalIO()
    assert not io.call("has_bundle", str(store), found.id)
    io.call("put_bundle", str(store), found.id, pack(found))
    assert io.call("has_bundle", str(store), found.id)
    # NOTE: All of workloads/ is data, but workloads/__init__.py is code.
    work = Path(workdir(str(store), found.id, str(project), ["workloads"]))
    assert (work / "workloads").is_dir() and not (work / "workloads").is_symlink()
    assert (work / "workloads" / "sysroots").is_symlink()
    assert not (work / "workloads" / "__init__.py").is_symlink()
    assert (work / "scripts" / "run.py").read_text().startswith("import json")
    assert not (work / "scripts" / "unused.py").exists()
    # NOTE: Made once.
    assert workdir(str(store), found.id, str(project), ["workloads"]) == str(work)


def _link_out(project: Path, name: str) -> Path:
    """Move `name` out of the project and leave a symlink to it, as SIFT's
    workloads link to the PhD repo's shared/workloads."""
    target = project.parent / "shared" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    (project / name).rename(target)
    (project / name).symlink_to(Path("..") / "shared" / name)
    return target


def test_a_listed_symlink_out_of_the_project_counts_as_the_project(project):
    script = project / "scripts" / "run.py"
    before = discover(script, project)
    _link_out(project, "workloads")
    found = discover(script, project, links=["workloads"])
    # NOTE: The same bundle as when workloads/ was a directory in it.
    assert (found.files, found.data, found.id) == (
        before.files, before.data, before.id
    )
    assert "workloads/__init__.py" in found.files
    assert not any("symlink" in w for w in found.warnings)
    # NOTE: A link may be given absolute, as the project config gives it.
    absolute = discover(script, project, links=[project / "workloads"])
    assert absolute.files == found.files


def test_an_unlisted_symlink_out_of_the_project_is_a_warning(project):
    _link_out(project, "workloads")
    found = discover(project / "scripts" / "run.py", project)
    assert not any(name.startswith("workloads") for name in found.files)
    assert not any(name.startswith("workloads") for name in found.data)
    (warning,) = [w for w in found.warnings if "symlink" in w]
    assert warning.startswith("workloads is a symlink out of the project")
    assert "local_links" in warning


def test_a_working_directory_links_data_through_a_local_link(project, tmp_path):
    target = _link_out(project, "workloads")
    found = discover(project / "scripts" / "run.py", project, links=["workloads"])
    store = tmp_path / "store"
    io = LocalIO()
    io.call("put_bundle", str(store), found.id, pack(found))
    work = Path(workdir(str(store), found.id, str(project), found.data))
    # NOTE: workloads/__init__.py is bundled; sysroots is linked through
    # the project's own link, so the job reads it at the project's path.
    assert (work / "workloads" / "__init__.py").is_file()
    sysroots = work / "workloads" / "sysroots"
    assert sysroots.is_symlink()
    assert sysroots.readlink() == project / "workloads" / "sysroots"
    assert sysroots.resolve() == (target / "sysroots").resolve()


@pytest.fixture
def runnable(tmp_path):
    """A project whose run script imports a component and reads data, and
    a fake gem5 that runs the script with the system Python."""
    root = tmp_path / "proj"
    write(root, {
        "run.py": (
            "import sys\n"
            "from pathlib import Path\n"
            "from components.value import VALUE\n"
            "out = Path(sys.argv[1])\n"
            "data = Path('inputs/data.txt').read_text().strip()\n"
            "(out / 'result.txt').write_text(f'{VALUE} {data}')\n"
            # NOTE: What record_args writes when the run function returns;
            # gem5Job's watcher fails a run that exits 0 without it.
            "(out / 'simulation_finished').touch()\n"
        ),
        "components/__init__.py": "",
        "components/value.py": "VALUE = 'old'\n",
        "inputs/data.txt": "seen\n",
    })
    gem5 = tmp_path / "gem5.fake"
    gem5.write_text(
        "#!/bin/bash\n"
        "for a; do case $a in --outdir=*) out=${a#--outdir=};; "
        '*) args+=("$a");; esac; done\n'
        'exec python3 "${args[0]}" "$out"\n'
    )
    gem5.chmod(0o755)
    return root, gem5


def test_a_worker_runs_the_bundle_it_was_given(runnable, tmp_path, monkeypatch):
    root, gem5 = runnable
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    experiment = gem5Experiment("e", root, gem5, tmp_path / "out")
    job = gem5Job(experiment, None, root / "run.py", "inputs/data.txt")
    spec = job.bundle_spec()
    # NOTE: The argument that names a project path is data too.
    assert spec["data"] == ["inputs/data.txt"]
    assert job.run_spec().script == "run.py" and job.run_spec().cwd is None
    assert job.features()["bundle"] == spec["id"]
    packed = pack(job.bundle())
    # NOTE: Edited after load: the job must run what was loaded.
    (root / "components" / "value.py").write_text("VALUE = 'new'\n")

    worker = Worker(store=tmp_path / "store")
    assert not worker.exposed_has_bundle(ME, spec["id"])
    worker.exposed_put_bundle(ME, spec["id"], packed)
    worker.exposed_launch_job(
        job.id(), ME, str(job.cwd()), job.command(), str(job.outdir()),
        tuple((label, str(path)) for label, path in job.files()),
        tuple((content, str(path)) for _, content, path in job.dumps()),
        (spec["id"], spec["root"], tuple(spec["data"])),
    )
    deadline = time.time() + 15
    while resolve_status(job.outdir())[0] in ("running", "missing"):
        assert time.time() < deadline
        time.sleep(0.05)
    assert resolve_status(job.outdir())[0] == "exited", (
        job.outdir() / "stderr"
    ).read_text()
    assert (job.outdir() / "result.txt").read_text() == "old seen"
    recorded = json.loads((job.outdir() / ".job" / "resources.json").read_text())
    assert recorded["id"] == spec["id"]
    # NOTE: The store is per host, under the user.
    assert (tmp_path / "store" / os.uname().nodename / ME / "blobs").is_dir()

    # NOTE: The outdir's index, and reading any file in it.
    deadline = time.time() + 5
    while json.loads(worker.exposed_job_index(ME, str(job.outdir()))) is None:
        assert time.time() < deadline
        time.sleep(0.05)
    index = json.loads(worker.exposed_job_index(ME, str(job.outdir())))
    assert index["files"]["result.txt"][0] == len("old seen")
    assert worker.exposed_read_file(
        ME, str(job.outdir()), "result.txt", 0, 100
    ) == b"old seen"
    with pytest.raises(PermissionError):
        worker.exposed_read_file(ME, str(job.outdir()), "../proj/run.py", 0, 9)


def test_the_scheduler_ships_each_bundle_once(runnable, tmp_path):
    root, gem5 = runnable
    experiment = gem5Experiment("e", root, gem5, tmp_path / "out")
    for i in range(2):
        experiment.register_job(gem5Job(experiment, None, root / "run.py", i))
    store = StateStore("test")
    scheduler = Scheduler("test", polling_secs=0, store=store)
    fake = FakeRoot()
    host = make_host(fake, capacity=4)
    scheduler._add_host(host)
    assert host.connect()
    compiled = compile_objects("s.py", "", [], [experiment], [host])
    (bundle_id,) = compiled["blobs"]

    forged = dict(compiled, blobs={bundle_id: base64.b64encode(b"x").decode()})
    with pytest.raises(CommandError, match=bundle_id[:12]):
        run(scheduler, "load", compiled=forged)

    run(scheduler, "load", compiled=compiled)
    scheduler._tick()
    assert list(fake.bundles) == [bundle_id]
    assert [b[0] for b in fake.launched_bundles] == [bundle_id, bundle_id]
    for job in scheduler._jobs.values():
        fake.status[str(job.outdir())] = "exited"
    scheduler._tick()
    # NOTE: Kept beside the state, not in it: the state names it only.
    scheduler._persist(force=True)
    assert compiled["blobs"][bundle_id] not in store.path().read_text()
    assert (store.directory() / "blobs" / f"{bundle_id}.tar.gz").is_file()

    # NOTE: After a restart, a host that lost it gets it from the file.
    resumed = Scheduler("test", polling_secs=0, store=store)
    other = FakeRoot()
    host2 = make_host(other, capacity=4)
    resumed._add_host(host2)
    assert host2.connect()
    resumed.resume(store.load())
    run(resumed, "reset", jobs=[j.id() for j in experiment.jobs()])
    resumed._tick()
    assert list(other.bundles) == [bundle_id]


def _write_project_config(root: Path, local_links: list[str]) -> None:
    config = gem5ProjectConfiguration(
        "p", root, root / "gem5", root / "bin", root / "out", None,
        local_links, "ARM", "CHI", "fast", 64,
    )
    (root / "project_config.json").write_text(
        json.dumps(config.to_dict(), default=str)
    )


def test_a_worker_runs_code_reached_through_a_local_link(
    runnable, tmp_path, monkeypatch
):
    root, gem5 = runnable
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    _link_out(root, "components")
    _write_project_config(root, ["components"])
    experiment = gem5Experiment("e", root, gem5, tmp_path / "out")
    assert experiment.local_links() == [root / "components"]
    job = gem5Job(experiment, None, root / "run.py", "inputs/data.txt")
    assert "components/value.py" in job.bundle().files
    spec = job.bundle_spec()

    worker = Worker(store=tmp_path / "store")
    worker.exposed_put_bundle(ME, spec["id"], pack(job.bundle()))
    worker.exposed_launch_job(
        job.id(), ME, str(job.cwd()), job.command(), str(job.outdir()),
        tuple((label, str(path)) for label, path in job.files()),
        tuple((content, str(path)) for _, content, path in job.dumps()),
        (spec["id"], spec["root"], tuple(spec["data"])),
    )
    deadline = time.time() + 15
    while resolve_status(job.outdir())[0] in ("running", "missing"):
        assert time.time() < deadline
        time.sleep(0.05)
    assert resolve_status(job.outdir())[0] == "exited", (
        job.outdir() / "stderr"
    ).read_text()
    assert (job.outdir() / "result.txt").read_text() == "old seen"


def test_project_config_looks_from_where_it_is_called(
    runnable, tmp_path, monkeypatch
):
    root, _ = runnable
    _write_project_config(root, [])
    (root / "scripts").mkdir()
    # NOTE: The current directory when called, not when imported.
    monkeypatch.chdir(root / "scripts")
    assert project_config().name() == "p"
    assert project_config(root / "components").name() == "p"
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="project_config.json"):
        project_config()


def test_initialize_records_local_links(tmp_path, capsys):
    project, gem5 = tmp_path / "project", tmp_path / "gem5"
    write(gem5, {"SConstruct": ""})
    args = [
        "p", str(project), str(gem5), str(tmp_path / "bin"),
        str(tmp_path / "out"), "ARM", "CHI", "fast",
    ]

    def initialize(*extra):
        assert _process_initialize_args(
            *parse_initialize_args([*args, *extra])
        ) == 0
        return find_project_config(project).path_config().local_links()

    assert initialize() == []
    capsys.readouterr()
    # NOTE: Run again on the project it made, as an existing project would
    # to add its links; what is there stays, with warnings.
    # NOTE: Relative to the project or absolute; kept absolute either way.
    links = f"workloads,{project / 'data' / 'big'}"
    assert initialize("--local_links", links) == [
        project.resolve() / "workloads", project.resolve() / "data" / "big"
    ]
    assert "`decorators.py` already exists" in capsys.readouterr().err
    saved = json.loads((project / "project_config.json").read_text())
    assert saved["path_config"]["local_links"] == [
        str(project.resolve() / "workloads"),
        str(project.resolve() / "data" / "big"),
    ]
    for outside in ("../elsewhere", str(tmp_path / "elsewhere"), "."):
        with pytest.raises(ValueError, match="not a path inside the project"):
            initialize("--local_links", outside)


def test_a_project_config_without_local_links_names_the_key(runnable, tmp_path):
    root, gem5 = runnable
    _write_project_config(root, [])
    config = json.loads((root / "project_config.json").read_text())
    del config["path_config"]["local_links"]
    (root / "project_config.json").write_text(json.dumps(config))
    experiment = gem5Experiment("e", root, gem5, tmp_path / "out")
    with pytest.raises(RuntimeError, match="local_links"):
        gem5Job(experiment, None, root / "run.py")
