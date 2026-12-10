import base64
import difflib
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path

from fastmcp.exceptions import ToolError

from drive_files import REPARSE, TEXT_LIMIT, ScopedFiles, _io_path


ZIP_SUFFIXES = (".zip", ".whl", ".docx", ".xlsx", ".pptx")
TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")
DEV_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__"})
ARCHIVE_LIMIT = 512 * 1024 * 1024
ARCHIVE_ENTRIES = 10_000
DIFF_LIMIT = 32 * 1024
SQLITE_COUNT_LIMIT = 16 * 1024 * 1024


def _walk_tree(files: ScopedFiles, root: Path, ignored: frozenset[str], *, skip: Path | None = None, ordered: bool = True):
    pending = [root]
    while pending:
        directory = pending.pop()
        files.checked_directory(directory)
        with os.scandir(_io_path(directory)) as entries:
            children = sorted(entries, key=lambda entry: entry.name.casefold()) if ordered else entries
            for entry in children:
                child = Path(entry.path)
                if child == skip or files._is_excluded(child):
                    continue
                info = child.lstat()
                if info.st_file_attributes & REPARSE:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if child.name.casefold() not in ignored:
                        pending.append(child)
                        yield child, True
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    files.checked_info(child)
                    yield child, False


def _digest(files: ScopedFiles, path: Path) -> str:
    with files.open_checked(path) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def compare_files(files: ScopedFiles, left_path: str, right_path: str, context_lines: int, max_files: int = 5000) -> dict:
    if not 0 <= context_lines <= 100:
        raise ToolError("context_lines must be between 0 and 100.")
    left = files.resolve(left_path, allow_root=True)
    right = files.resolve(right_path, allow_root=True)
    left_dir, right_dir = left.is_dir(), right.is_dir()
    if left_dir != right_dir:
        raise ToolError("Choose two files or two directories.")
    if left_dir:
        if max_files < 1:
            raise ToolError("max_files must be positive.")

        def tree(root: Path) -> tuple[dict[str, Path], bool]:
            paths: dict[str, Path] = {}
            with closing(_walk_tree(files, root, DEV_DIRS, ordered=False)) as walker:
                for child, is_directory in walker:
                    if is_directory:
                        continue
                    if len(paths) == max_files:
                        return paths, True
                    paths[child.relative_to(root).as_posix().casefold()] = child
            return paths, False

        ltree, left_truncated = tree(left)
        rtree, right_truncated = tree(right)
        shared = ltree.keys() & rtree.keys()
        modified = [
            ltree[key].relative_to(left).as_posix() for key in sorted(shared)
            if _io_path(ltree[key]).stat().st_size != _io_path(rtree[key]).stat().st_size or _digest(files, ltree[key]) != _digest(files, rtree[key])
        ]
        return {
            "kind": "directory",
            "only_in_left": [] if right_truncated else [ltree[key].relative_to(left).as_posix() for key in sorted(ltree.keys() - rtree.keys())],
            "only_in_right": [] if left_truncated else [rtree[key].relative_to(right).as_posix() for key in sorted(rtree.keys() - ltree.keys())],
            "modified": modified, "identical_count": len(shared) - len(modified),
            "truncated": left_truncated or right_truncated,
        }

    sizes = (_io_path(left).stat().st_size, _io_path(right).stat().st_size)
    hashes = (_digest(files, left), _digest(files, right))
    result = {
        "kind": "file", "identical": hashes[0] == hashes[1],
        "left": {"path": files.display_path(left), "bytes": sizes[0], "sha256": hashes[0]},
        "right": {"path": files.display_path(right), "bytes": sizes[1], "sha256": hashes[1]},
    }
    if max(sizes) > TEXT_LIMIT:
        return {**result, "comparison": "hash", "diff": "", "truncated": False}
    raw_left = files.read_bounded(left, TEXT_LIMIT, "The file changed before comparison.")
    raw_right = files.read_bounded(right, TEXT_LIMIT, "The file changed before comparison.")
    try:
        if b"\0" in raw_left or b"\0" in raw_right:
            return {**result, "comparison": "binary", "diff": "", "truncated": False}
        a, b = raw_left.decode("utf-8-sig"), raw_right.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {**result, "comparison": "binary", "diff": "", "truncated": False}
    diff = bytearray()
    truncated = False
    for line in difflib.unified_diff(a.splitlines(), b.splitlines(), left.name, right.name, n=context_lines, lineterm=""):
        chunk = (line + "\n").encode("utf-8")
        remaining = DIFF_LIMIT - len(diff)
        diff.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated = True
            break
    return {**result, "comparison": "text", "diff": diff.decode("utf-8", errors="ignore"), "truncated": truncated}


class _BoundedTarInfo(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, buffer, encoding, errors):
        info = super().frombuf(buffer, encoding, errors)
        metadata_types = (
            tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK,
        )
        if info.type in metadata_types and info.size > 1024 * 1024:
            raise tarfile.InvalidHeaderError("TAR metadata exceeds 1 MiB.")
        return info


def _open_archive(path: Path):
    name = path.name.casefold()
    if name.endswith(ZIP_SUFFIXES):
        return zipfile.ZipFile(path)
    if name.endswith(TAR_SUFFIXES):
        return tarfile.open(path, "r:*", tarinfo=_BoundedTarInfo)
    raise ToolError("Use a ZIP, WHL, Office Open XML, or supported TAR archive.")


def archive_member_parts(name: str) -> tuple[str, ...]:
    normalized = name.replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        raise ToolError("Archive member paths must be relative.")
    parts = tuple(part for part in normalized.split("/") if part and part != ".")
    for part in parts:
        ScopedFiles._validate_component(part)
    if len(parts) > 128:
        raise ToolError("The archive member path is nested too deeply.")
    return parts


def zip_member_is_directory(info: zipfile.ZipInfo) -> bool:
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind not in (0, stat.S_IFDIR, stat.S_IFREG) or info.external_attr & REPARSE:
        raise ToolError("Archive links and special files are blocked.")
    return info.is_dir() or kind == stat.S_IFDIR


def inspect_archive(files: ScopedFiles, path: str, pattern: str, max_entries: int) -> dict:
    if max_entries < 1:
        raise ToolError("max_entries must be positive.")
    max_entries = min(max_entries, 1000)
    source = files.file_path(path)
    entries = []
    try:
        with _open_archive(source) as archive:
            is_zip = isinstance(archive, zipfile.ZipFile)
            for member in archive.infolist() if is_zip else archive:
                name = member.filename if is_zip else member.name
                if not fnmatchcase(name.casefold(), pattern.casefold()):
                    continue
                if len(entries) == max_entries:
                    return {"path": files.display_path(source), "entries": entries, "truncated": True}
                if is_zip:
                    timestamp = datetime(*member.date_time).isoformat()
                    if stat.S_IFMT(member.external_attr >> 16) == stat.S_IFLNK or member.external_attr & REPARSE:
                        kind = "link"
                    else:
                        kind = "directory" if member.is_dir() else "file"
                    size, compressed = member.file_size, member.compress_size
                else:
                    timestamp = datetime.fromtimestamp(member.mtime, timezone.utc).isoformat()
                    kind = "directory" if member.isdir() else "file" if member.isfile() else "special"
                    size, compressed = member.size, None
                entries.append({"name": name, "kind": kind, "size": size, "compressed_size": compressed, "modified_at": timestamp})
    except (OSError, ValueError, OverflowError, zipfile.BadZipFile, tarfile.TarError) as exc:
        raise ToolError(f"Could not inspect the archive: {exc}") from None
    return {"path": files.display_path(source), "entries": entries, "truncated": False}


def _create_archive(files: ScopedFiles, destination: Path, source: Path, format: str, exclude_dev_dirs: bool) -> dict:
    if destination.exists():
        raise ToolError("Choose a new archive path.")
    if files._contains_excluded(destination):
        raise ToolError("The archive path contains a protected path.")
    count = 0
    with tempfile.TemporaryDirectory(dir=_io_path(destination.parent), prefix=".mcp-archive-") as temp:
        stage = files.resolve(temp, allow_root=True)
        output = files.resolve_with_parents(str(stage / "output"))
        iterator = (
            _walk_tree(files, source, DEV_DIRS if exclude_dev_dirs else frozenset(), skip=stage)
            if source.is_dir() else [(source, False)]
        )
        zip_format = format == "zip"
        opener = zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) if zip_format else tarfile.open(output, "w:gz")
        with opener as archive:
            for child, is_directory in iterator:
                name = child.relative_to(source).as_posix() if source.is_dir() else child.name
                if zip_format:
                    archive.write(child, name)
                else:
                    archive.add(child, arcname=name, recursive=False)
                count += not is_directory
        _io_path(files.resolve(str(output))).rename(_io_path(files.resolve_with_parents(str(destination))))
    return {"action": "create", "archive_path": files.display_path(destination), "format": format, "files": count}


def _stage_archive(files: ScopedFiles, archive_path: Path, stage: Path) -> tuple[int, int]:
    seen: set[tuple[str, ...]] = set()
    count = total = 0
    with _open_archive(archive_path) as archive:
        is_zip = isinstance(archive, zipfile.ZipFile)
        for index, member in enumerate(archive.infolist() if is_zip else archive, 1):
            if index > ARCHIVE_ENTRIES:
                raise ToolError("An archive may contain at most 10,000 entries.")
            if is_zip:
                name, size = member.orig_filename, member.file_size
                is_directory = zip_member_is_directory(member)
            else:
                name, size = member.name, member.size
                is_directory = member.isdir()
                if not (is_directory or member.isfile()):
                    raise ToolError("Archive links and special files are blocked.")
            parts = archive_member_parts(name)
            if not parts:
                if is_directory:
                    continue
                raise ToolError("An archive file has an empty member name.")
            key = tuple(part.casefold() for part in parts)
            if key in seen:
                raise ToolError("Archive member paths must be unique on Windows.")
            seen.add(key)
            child = files.resolve_with_parents(str(stage.joinpath(*parts)), create_parents=True)
            if is_directory:
                child.mkdir(exist_ok=True)
                continue
            if size < 0 or total + size > ARCHIVE_LIMIT:
                raise ToolError("An archive may expand to at most 512 MiB.")
            source = archive.open(member) if is_zip else archive.extractfile(member)
            with source as stream, _io_path(child).open("xb") as output:
                remaining = size
                while chunk := stream.read(min(1024 * 1024, remaining + 1)):
                    if len(chunk) > remaining:
                        raise ToolError("An archive member exceeds its declared size.")
                    output.write(chunk)
                    remaining -= len(chunk)
                if remaining:
                    raise ToolError("An archive member ended before its declared size.")
            count += 1
            total += size
    return count, total


def _publish_archive(files: ScopedFiles, stage: Path, destination: Path) -> None:
    if files._contains_excluded(destination):
        raise ToolError("The extraction destination contains a protected path.")
    if not destination.exists():
        stage.rename(files.resolve_with_parents(str(destination)))
        return
    files.checked_directory(destination)
    created_directories = []
    installed_files = []
    try:
        for child, is_directory in _walk_tree(files, stage, frozenset()):
            target = files.resolve_with_parents(str(destination / child.relative_to(stage)))
            if is_directory:
                if target.exists():
                    files.checked_directory(target)
                else:
                    target.mkdir()
                    created_directories.append(target)
            else:
                if target.exists():
                    raise ToolError("Extraction would replace an existing file.")
                _io_path(child).rename(_io_path(target))
                installed_files.append(target)
    except (OSError, ToolError):
        for path in reversed(installed_files):
            files.file_path(str(path)).unlink()
        for path in reversed(created_directories):
            files.resolve(str(path)).rmdir()
        raise


@contextmanager
def _archive_destination(files: ScopedFiles, path: str):
    base, parts = files._select_base_and_parts(path, allow_root=False)
    files.checked_directory(base)
    created = []
    try:
        for part in parts[:-1]:
            base = files.resolve_with_parents(str(base / part))
            if not base.exists():
                base.mkdir()
                created.append(base)
            files.checked_directory(base)
        yield files.resolve_with_parents(str(base / parts[-1]))
    except (OSError, ToolError, ValueError, RuntimeError, zipfile.BadZipFile, tarfile.TarError):
        for directory in reversed(created):
            with suppress(OSError, ToolError):
                files.resolve(str(directory)).rmdir()
        raise


def manage_archive(files: ScopedFiles, action: str, archive_path: str, target_path: str, format: str, exclude_dev_dirs: bool) -> dict:
    try:
        with files.lock:
            if action == "create":
                source = files.resolve(target_path, allow_root=True)
                with _archive_destination(files, archive_path) as destination:
                    if destination == source:
                        raise ToolError("Choose an archive path separate from the source.")
                    return _create_archive(files, destination, source, format, exclude_dev_dirs)

            archive = files.file_path(archive_path)
            with _archive_destination(files, target_path) as destination:
                with tempfile.TemporaryDirectory(dir=_io_path(destination.parent), prefix=".mcp-archive-") as temp:
                    stage = files.resolve_with_parents(str(Path(temp) / "contents"))
                    stage.mkdir()
                    count, total = _stage_archive(files, archive, stage)
                    _publish_archive(files, stage, destination)
            return {"action": "extract", "path": files.display_path(destination), "files": count, "bytes": total}
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, tarfile.TarError) as exc:
        if isinstance(exc, ToolError):
            raise
        raise ToolError(f"Could not {action} the archive: {exc}") from None


def find_git() -> str | None:
    command = shutil.which("git")
    if command:
        return command
    return next((
        str(path) for path in (Path("C:/Program Files/Git/cmd/git.exe"), Path("D:/Program Files/Git/cmd/git.exe"))
        if path.is_file()
    ), None)


def _git_root(files: ScopedFiles, path: str) -> tuple[Path, Path]:
    start = files.resolve(path, allow_root=True)
    files.checked_directory(start)
    for directory in (start, *start.parents):
        try:
            directory = files.resolve(str(directory), allow_root=True)
        except ToolError:
            break
        marker = files.resolve(str(directory / ".git"), missing_ok=True)
        if marker.exists():
            files.checked_directory(marker)
            files.check_tree(directory)
            for relative in ("commondir", "config.worktree", "objects/info/alternates", "objects/info/http-alternates"):
                if (marker / relative).exists():
                    raise ToolError("The Git repository references external or shared metadata.")
            return directory, marker
    raise ToolError("Select a Git checkout whose root and metadata are both inside the authorized scope.")


def git_status_diff(files: ScopedFiles, repo_path: str, include_diff: bool, staged: bool, target_path: str | None, log_count: int) -> dict:
    executable = find_git()
    if not executable:
        raise ToolError("Git for Windows was not found on PATH.")
    root, git_dir = _git_root(files, repo_path)
    local_config_path = files.resolve(str(git_dir / "config"), missing_ok=True)
    if local_config_path.exists():
        with files.file_path(str(local_config_path)).open("rb") as stream:
            config_bytes = stream.read(1024 * 1024 + 1)
        # Reject includes before Git can load configuration during repository setup.
        config_bytes = re.sub(rb"\\\r?\n", b"", config_bytes).removeprefix(b"\xef\xbb\xbf")
        if len(config_bytes) > 1024 * 1024 or re.search(
            rb"(?im)^[ \t]*\[[ \t]*(?:include(?:if)?|filter)(?=[ \t.\]])", config_bytes
        ):
            raise ToolError("Git configuration that loads external files or filters is blocked.")
    target_args = []
    if target_path is not None:
        requested = Path(target_path)
        target = files.resolve(str(requested if requested.anchor else root / requested), allow_root=True, missing_ok=True)
        if not target.is_relative_to(root) or target.is_relative_to(git_dir):
            raise ToolError("The Git target must be a working-tree path inside this repository.")
        target_args = ["--", target.relative_to(root).as_posix()]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0",
               GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", LC_ALL="C")
    prefix = [
        executable, "--no-pager", "--literal-pathspecs", f"--git-dir={git_dir}", f"--work-tree={root}",
        "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
        "-c", f"core.attributesFile={os.devnull}", "-c", f"core.excludesFile={os.devnull}",
    ]

    def run(arguments: list[str], *, limit: int = DIFF_LIMIT, allow_error: bool = False) -> tuple[str, bool]:
        output = bytearray()
        truncated = False
        with subprocess.Popen(prefix + arguments, cwd=root, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as process:
            def collect():
                nonlocal truncated
                while chunk := process.stdout.read1(8192):
                    left = limit - len(output)
                    output.extend(chunk[:left])
                    truncated = truncated or len(chunk) > left

            reader = threading.Thread(target=collect, daemon=True)
            reader.start()
            try:
                code = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                raise ToolError("Git did not complete within 10 seconds.") from None
            finally:
                reader.join(timeout=2)
        text = output.decode("utf-8", errors="replace")
        if code:
            if allow_error:
                return "", False
            raise ToolError(f"Git {arguments[0]} failed: {text.strip()[:512]}")
        return text, truncated

    local_config, partial = run(["config", "--local", "--no-includes", "--null", "--list"])
    blocked = ("include.", "includeif.", "filter.", "core.attributesfile", "core.excludesfile", "extensions.worktreeconfig")
    if partial or any(line.split("\n", 1)[0].casefold().startswith(blocked) for line in local_config.split("\0")):
        raise ToolError("Git configuration that loads external files or filters is blocked.")

    status, status_truncated = run(["status", "--porcelain=v1", "-b", "--ignore-submodules=all", *target_args])
    log, _ = run(["log", "-n", str(min(max(log_count, 0), 50)), "--no-show-signature", "--format=%h %as %s"], allow_error=True)
    diff_args = ["diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all"]
    if staged:
        diff_args.append("--cached")
    diff_stat, _ = run([*diff_args, "--stat", *target_args])
    diff, diff_truncated = run([*diff_args, *target_args]) if include_diff else ("", False)
    return {
        "repo_path": files.display_path(root), "status": status, "log": log, "stat": diff_stat, "diff": diff,
        "staged": staged, "truncated": status_truncated or diff_truncated,
    }


def _sqlite_authorizer(action: int, first: str | None, second: str | None, *_ignored) -> int:
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (second or "").casefold() != "load_extension":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        name = (first or "").casefold()
        if name in {"table_info", "table_xinfo", "index_list", "index_info", "foreign_key_list"}:
            return sqlite3.SQLITE_OK
        if name in {"query_only", "database_list"} and second is None:
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _sqlite_schema(connection: sqlite3.Connection, *, count_rows: bool) -> list[dict]:
    objects = connection.execute("SELECT name, type FROM sqlite_schema WHERE type IN ('table','view') ORDER BY name")
    result = []
    for name, kind in objects:
        identifier = '"' + name.replace('"', '""') + '"'
        try:
            columns = [
                dict(zip(("cid", "name", "type", "notnull", "default", "primary_key", "hidden"), column))
                for column in connection.execute(f"PRAGMA table_xinfo({identifier})")
            ]
        except sqlite3.Error:
            columns = []
        count = None
        if count_rows and kind == "table":
            with suppress(sqlite3.Error):
                count = connection.execute(f"SELECT COUNT(*) FROM main.{identifier}").fetchone()[0]
        result.append({"name": name, "type": kind, "columns": columns, "row_count": count})
    return result


def _sqlite_value(value):
    return {"base64": base64.b64encode(value).decode("ascii")} if isinstance(value, bytes) else value


def query_sqlite(files: ScopedFiles, db_path: str, sql: str | None, params: list | None, max_rows: int) -> dict:
    if max_rows < 1:
        raise ToolError("max_rows must be positive.")
    max_rows = min(max_rows, 500)
    database = files.file_path(db_path)
    companions = [files.resolve(str(database) + name, missing_ok=True) for name in ("-wal", "-shm", "-journal")]
    uri = database.as_uri() + "?mode=ro"
    with files.open_checked(database) as stream:
        header = stream.read(20)
    if header[18:20] == b"\x02\x02" and not all(path.is_file() for path in companions[:2]):
        # Opening an idle WAL database must not create the missing WAL or shared-memory file.
        uri += "&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.set_authorizer(_sqlite_authorizer)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * 1024 * 1024)
            deadline = time.monotonic() + 5
            connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
            if sql is None or not sql.strip():
                size = database.stat().st_size
                with suppress(FileNotFoundError):
                    size += companions[0].stat().st_size  # WAL can hold most of the data.
                return {
                    "db_path": files.display_path(database),
                    "tables": _sqlite_schema(connection, count_rows=size <= SQLITE_COUNT_LIMIT),
                }

            cursor = connection.execute(sql, params or ())
            if cursor.description is None:
                raise ToolError("Provide one read-only SQL statement that returns rows.")
            columns = [column[0] for column in cursor.description]
            rows = []
            remaining = 512 * 1024
            for row in cursor:
                remaining -= sum(len(value) * 4 if isinstance(value, (str, bytes)) else 24 for value in row)
                if len(rows) >= max_rows or remaining < 0:
                    return {"columns": columns, "rows": rows, "truncated": True}
                rows.append([_sqlite_value(value) for value in row])
            return {"columns": columns, "rows": rows, "truncated": False}
    except (sqlite3.Error, OverflowError) as exc:
        raise ToolError(f"SQLite read-only query failed: {exc}") from None
