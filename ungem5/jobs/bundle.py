"""The Python a job runs, found from its top-level script and shipped.

`discover` follows a script's imports the way Python would resolve them,
without running anything: it parses the script, maps every `import a.b`
and `from a import b` to a file under the project's search roots (the
script's own directory, then the project root, as gem5 and
`expose_project_dir` set up `sys.path`), and follows those files in turn.
Names that resolve outside the project (the standard library, site
packages, `m5` and `gem5`, which live in the gem5 binary) are left to the
worker. Directories without an `__init__.py` are not packages here, so the
gem5 source tree in a project is never mistaken for code to ship.

What imports can't show is reported, not guessed:
- dynamic imports (`importlib.import_module`, `__import__`) are warnings;
  a job lists what they load in `extra_files`;
- string literals that name an existing path under the root (or next to the
  module that holds them) are data: they stay on the shared filesystem and
  are linked into the job's working directory at the same relative path.

A symlink in the project whose target lies outside it (SIFT's `workloads`,
a link to the PhD repo's `shared/workloads`) counts as part of the project
only if the project lists it in `path_config.local_links` of
`project_config.json`; then its files are bundled and linked through it as
if it were a directory of the project. An unlisted one is a warning, since
nothing reached through it reaches the job.

A `Bundle` keeps the files at their paths relative to the root, so code
that finds the root from `__file__` finds the job's working directory. Its
id is the sha256 of every file's path and content; `pack` makes a tar of
it that is the same bytes for the same files.
"""

import ast
import gzip
import hashlib
import io
import tarfile

from dataclasses import dataclass, field
from pathlib import Path

# NOTE: Bundles travel through the scheduler; past this, warn.
WARN_BYTES = 5 << 20
MAX_BYTES = 50 << 20


class BundleError(Exception):
    """A bundle can't be made; the message is for the user."""


@dataclass
class Bundle:
    root: Path
    # NOTE: Paths relative to the root, sorted.
    files: list[str]
    data: list[str]
    warnings: list[str] = field(default_factory=list)
    id: str = ""

    def spec(self) -> dict:
        """What a job's compiled data says about its bundle."""
        return {
            "id": self.id,
            "root": str(self.root),
            "files": self.files,
            "data": self.data,
        }


def _digest(root: Path, files: list[str]) -> str:
    hasher = hashlib.sha256()
    for name in files:
        content = (root / name).read_bytes()
        hasher.update(name.encode() + b"\0")
        hasher.update(hashlib.sha256(content).digest())
    return hasher.hexdigest()


class _Project:
    """Where a path sits in the project: under its root, or under one of
    the symlinks it lists as local, whose targets count as its own."""

    def __init__(self, root: Path, links: list[Path]) -> None:
        self.root = root
        self._links: list[tuple[Path, Path]] = []
        for link in links:
            link = Path(link) if Path(link).is_absolute() else root / link
            if not link.is_relative_to(root):
                raise BundleError(f"local link {link} is not under {root}")
            self._links.append((link.relative_to(root), link.resolve()))
        # NOTE: Unlisted symlinks out of the project that imports or data
        # went through, as paths relative to the root.
        self.escapes: set[str] = set()

    def relative(self, path: Path) -> Path | None:
        """`path`, absolute, as a path relative to the root, or None if it
        is outside the project."""
        resolved = path.resolve()
        if resolved.is_relative_to(self.root):
            return resolved.relative_to(self.root)
        for name, target in self._links:
            if resolved.is_relative_to(target):
                return name / resolved.relative_to(target)
        return None

    def note_escape(self, path: Path) -> None:
        """Record the unlisted symlink through which `path`, a path in the
        project's tree, leaves the project."""
        if not path.is_relative_to(self.root):
            return
        prefix = self.root
        for part in path.relative_to(self.root).parts:
            prefix = prefix / part
            if prefix.is_symlink() and self.relative(prefix) is None:
                self.escapes.add(str(prefix.relative_to(self.root)))
                return


def local_path(path: Path, root: Path, links: list[Path] = ()) -> str | None:
    """`path` relative to the project `root`, through its local `links`,
    or None if it is outside the project."""
    return _relative_name(_Project(Path(root).resolve(), list(links)), path)


def _relative_name(project: _Project, path: Path) -> str | None:
    relative = project.relative(Path(path).absolute())
    return None if relative is None else str(relative)


class _Finder:
    """Resolves module names against the search roots, as Python's path
    finder would for regular packages and modules."""

    def __init__(self, roots: list[Path], project: _Project) -> None:
        self._roots = roots
        self._project = project

    def module(self, name: str) -> list[tuple[Path, str]] | None:
        """The files importing `name` runs (its packages' `__init__.py`
        and the module itself), each with the module name Python gives
        it, or None if it isn't under a root."""
        parts = name.split(".")
        for base in self._roots:
            found, directory = [], base
            for i, part in enumerate(parts):
                package = directory / part / "__init__.py"
                module = directory / f"{part}.py"
                dotted = ".".join(parts[: i + 1])
                if package.is_file():
                    found.append((package, dotted))
                    directory = directory / part
                elif module.is_file() and i == len(parts) - 1:
                    found.append((module, dotted))
                    break
                else:
                    found = None
                    break
            if not found:
                continue
            if all(self._project.relative(path) is not None for path, _ in found):
                return found
            for path, _ in found:
                self._project.note_escape(path)
        return None


def _imports(
    tree: ast.AST, path: Path, root: Path, module: str | None
) -> tuple[list[str], list[str]]:
    """(module names this file imports, warnings). A `from a import b`
    yields both `a` and `a.b`, since `b` may be a submodule. `module` is
    the name Python imports the file as, which places its relative
    imports: `mods` for scripts/mods/__init__.py found beside the run
    script, not `scripts.mods`. Without one (the run script itself, an
    extra file), the file's path from the root stands in for it."""
    names, warnings = [], []
    if module is None:
        parts = path.relative_to(root).with_suffix("").parts
        module = ".".join(parts[:-1] if path.name == "__init__.py" else parts)
    # NOTE: A package's own name is its package; a module's is its parent.
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".") if package else []
                base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
                prefix = ".".join(base + ([node.module] if node.module else []))
            else:
                prefix = node.module or ""
            if prefix:
                names.append(prefix)
            names += [
                f"{prefix}.{alias.name}" if prefix else alias.name
                for alias in node.names
                if alias.name != "*"
            ]
        elif isinstance(node, ast.Call):
            func = node.func
            called = (
                func.attr if isinstance(func, ast.Attribute)
                else func.id if isinstance(func, ast.Name) else ""
            )
            if called in ("import_module", "__import__"):
                warnings.append(
                    f"{path.relative_to(root)}:{node.lineno} imports "
                    "dynamically; list what it loads in extra_files"
                )
    return names, warnings


def _data(tree: ast.AST, path: Path, project: _Project) -> list[str]:
    """String literals naming an existing path in the project, relative to
    the root or to this file's directory, as paths relative to the root."""
    root = project.root
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        text = node.value
        if not text or "\n" in text or len(text) > 400:
            continue
        # NOTE: "." and "./" are separators and prefixes far more often
        # than paths; never take them for the directory they'd name.
        if all(part in (".", "..") for part in Path(text).parts) or text.strip(
            "./"
        ) == "":
            continue
        if "/" not in text and "." not in text:
            continue
        for base in (Path(), root, path.parent):
            candidate = Path(text) if Path(text).is_absolute() else base / text
            try:
                if base == Path() and not candidate.is_absolute():
                    continue
                if not candidate.exists():
                    continue
                relative = project.relative(candidate)
            except (OSError, ValueError):
                continue
            if relative is None:
                project.note_escape(candidate)
            elif relative != Path():
                found.append(str(relative))
                break
    return found


def discover(
    script: Path,
    root: Path,
    extra_files: list[Path] = (),
    links: list[Path] = (),
) -> Bundle:
    """The bundle of `script`: it, every project file its imports reach,
    `extra_files`, and the data paths they name. `links` are the
    project's local links (`path_config.local_links`), absolute or
    relative to `root`."""
    project = _Project(Path(root).resolve(), list(links))
    root = project.root

    def in_project(path: Path) -> Path:
        """`path` as the project sees it: under the root, through a local
        link if that is where it lies."""
        name = _relative_name(project, path)
        if name is None:
            raise BundleError(f"{path} is not under the project {root}")
        return root / name

    script = in_project(script)
    finder = _Finder([script.parent, root], project)
    files: set[str] = set()
    data: set[str] = set()
    warnings: list[str] = []
    # NOTE: (path, the module name it is imported as, or None if unknown).
    pending: list[tuple[Path, str | None]] = [
        (script, None),
        *((in_project(path), None) for path in extra_files),
    ]
    while pending:
        path, dotted = pending.pop()
        name = str(path.relative_to(root))
        if name in files:
            continue
        if not path.is_file():
            raise BundleError(f"{path} does not exist")
        files.add(name)
        if path.suffix != ".py":
            continue
        try:
            tree = ast.parse(path.read_bytes(), filename=str(path))
        except SyntaxError as e:
            raise BundleError(f"{path}: {e}") from None
        names, found = _imports(tree, path, root, dotted)
        warnings += found
        for module in names:
            pending += [
                (in_project(p), imported)
                for p, imported in finder.module(module) or []
            ]
        data.update(_data(tree, path, project))
    warnings += [
        f"{link} is a symlink out of the project, so nothing reached through "
        "it is bundled or linked; list it in path_config.local_links of "
        "project_config.json if jobs need it"
        for link in sorted(project.escapes)
    ]
    relative = sorted(files)
    # NOTE: A data path that is a bundled file is code, not data, and one
    # inside another data path comes with it.
    data -= set(relative)
    data = {
        path for path in data
        if not any(Path(path).is_relative_to(other) and path != other
                   for other in data)
    }
    size = sum((root / name).stat().st_size for name in relative)
    if size > MAX_BYTES:
        raise BundleError(
            f"the bundle of {script.name} is {size >> 20} MB, over "
            f"{MAX_BYTES >> 20} MB; is data being imported?"
        )
    if size > WARN_BYTES:
        warnings.append(f"the bundle of {script.name} is {size >> 20} MB")
    bundle = Bundle(root, relative, sorted(data), warnings)
    bundle.id = _digest(root, relative)
    return bundle


def pack(bundle: Bundle) -> bytes:
    """The bundle's files as a gzipped tar, the same bytes for the same
    files: sorted, with no times, owners or other metadata."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in bundle.files:
            content = (bundle.root / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
    return gzip.compress(raw.getvalue(), mtime=0)


def unpack(data: bytes, bundle_id: str, target: Path) -> list[str]:
    """Extract a packed bundle into `target` and check it is `bundle_id`.
    Returns the files' relative paths."""
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(data))) as tar:
        names = sorted(member.name for member in tar.getmembers())
        tar.extractall(target, filter="data")
    if _digest(target, names) != bundle_id:
        raise BundleError(f"bundle {bundle_id[:12]} doesn't match its id")
    return names
