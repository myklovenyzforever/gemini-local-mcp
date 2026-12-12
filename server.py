import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import winreg
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.jwt import JWTVerifier, StaticTokenVerifier
from key_value.aio.stores.filetree import FileTreeStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from pywintypes import error as WindowsJobError

from activity_monitor import ActivityHub, ActivityMonitorMiddleware, run_monitor_server
from connected_app_oauth import ConnectedAppOAuthProxy, GOOGLE_RELAY_HOSTS
from drive_files import FileEditOp, ScopedFiles, validate_scope_roots
from power_jobs import BackgroundJobManager, launch_shell
from power_tools import TOOL_ROUTING_TABLE, register_power_tools
from settings import BASE, check_protected_command, config_port, load_config, public_origin


PRIVATE = BASE / ".private"
PILOT = BASE / "pilot"
MAX_OUTPUT_BYTES = 4 * 1024
MAX_CMD_STDOUT_BYTES = 24 * 1024
MAX_CMD_STDERR_BYTES = 8 * 1024
GOOGLE_CLIENT_REDIRECTS = [
    f"https://{host}/{path}/*"
    for host in sorted(GOOGLE_RELAY_HOSTS)
    for path in ("r", "a")
]


@dataclass(frozen=True)
class ScopeConfig:
    default_root: Path
    all_drives: bool = False
    roots: tuple[Path, ...] = ()
    excluded_paths: tuple[Path, ...] = ()

    def __post_init__(self):
        validate_scope_roots(self.default_root, self.roots or (self.default_root,), self.all_drives, self.excluded_paths)

    @classmethod
    def from_dict(cls, data: dict) -> "ScopeConfig":
        excluded = [_scope_path(item, allow_relative=False) for item in (data.get("excluded_paths") or [])]

        if data.get("mode") == "all_drives" or data.get("all_drives") is True:
            excluded.append(BASE)
            default_root = _scope_path(data.get("default_root", "C:/"), allow_relative=False)
            return cls(default_root=default_root, all_drives=True, excluded_paths=tuple(excluded))

        if "roots" in data:
            raw_roots = data["roots"]
            if not isinstance(raw_roots, list) or not raw_roots:
                raise ValueError("roots must be a non-empty list of paths.")
            candidates = [_scope_path(item) for item in raw_roots]
            resolved = {root: root.resolve(strict=True) for root in candidates if root.is_dir()}
            roots = tuple(resolved.get(root, root) for root in candidates)
            for root in roots:
                if BASE.is_relative_to(root) and BASE != root:
                    excluded.append(BASE)
                elif root.is_relative_to(BASE) and root != PILOT:
                    raise ValueError("Authorized directory must not point inside the MCP credentials directory.")
            default_root = (_scope_path(data["default_root"]) if "default_root" in data
                            else next(iter(resolved.values()), roots[0]))
            if BASE in excluded and default_root.is_relative_to(BASE):
                raise ValueError(
                    "default_root cannot point inside the MCP installation directory when a parent root excludes it; "
                    "configure pilot as the sole root or choose a default_root outside the installation directory."
                )
            return cls(default_root=default_root, roots=roots, excluded_paths=tuple(excluded))

        root = _scope_path(data["root"]).resolve()
        if root.is_relative_to(BASE) and root != PILOT:
            raise ValueError("Authorized directory must not point inside the MCP credentials directory.")
        if BASE.is_relative_to(root) and BASE != root:
            excluded.append(BASE)
        default_root = _scope_path(data["default_root"]) if "default_root" in data else root
        if BASE in excluded and default_root.is_relative_to(BASE):
            raise ValueError(
                "default_root cannot point inside the MCP installation directory when a parent root excludes it; "
                "configure pilot as the sole root or choose a default_root outside the installation directory."
            )
        return cls(default_root=default_root, roots=(root,), excluded_paths=tuple(excluded))


def _scope_path(value: str, *, allow_relative: bool = True) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Scope paths must be non-empty strings.")
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    if re.fullmatch(r"[A-Za-z]:", str(path)):
        path = Path(path.drive + "\\")
    if ".." in path.parts or (path.drive and not re.fullmatch(r"[A-Za-z]:", path.drive)):
        raise ValueError(f"Invalid local scope path: {value}")
    if path.is_absolute():
        return path
    if not allow_relative or path.anchor:
        raise ValueError(f"Scope path must expand to an absolute Windows path: {value}")
    return BASE / path


def _detect_user_shell_folder(value_name: str, fallback: Path) -> str:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw, _ = winreg.QueryValueEx(key, value_name)
            expanded = os.path.expandvars(str(raw))
            if expanded and os.path.isdir(expanded):
                return str(Path(expanded))
    except OSError:
        pass
    return str(fallback)


def build_server_instructions(scope: ScopeConfig) -> str:
    if scope.all_drives:
        desktop = _detect_user_shell_folder("Desktop", Path.home() / "Desktop")
        documents = _detect_user_shell_folder("Personal", Path.home() / "Documents")
        scope_desc = (
            "You have dynamic access to all mounted local Windows drives, including newly attached drives, "
            f"with default working drive `{scope.default_root}`. "
            "Call `list_directory()` with an empty path to discover all currently mounted drives. "
            "If the default root is offline, use an explicit path on a mounted drive. "
            f"User convenience paths on this PC: Desktop is `{desktop}`, Documents is `{documents}`. "
            "Protected system/credential paths (such as `C:\\Windows`, `Program Files`, `.ssh`, browser `User Data`, "
            "and the MCP runtime directory `GeminiLocalMcp`) are blocked by design."
        )
    elif len(scope.roots) > 1:
        listed = ", ".join(f"`{r}`" for r in scope.roots)
        scope_desc = (
            f"You have access to multiple local Windows roots ({listed}), with default root `{scope.default_root}`. "
            "Call `list_directory()` with an empty path to list all roots."
        )
    else:
        scope_desc = (
            f"You are operating on the user's local Windows drive rooted at `{scope.default_root}`. "
            "All file tools accept either absolute paths inside that root or paths relative to it."
        )

    return (
        f"{scope_desc}\nAntigravity local workflows. Track multi-step work with task_progress.\n"
        f"{TOOL_ROUTING_TABLE}\n"
        "Use view_image with crop_box for image details, http_fetch/http_download for public resources, "
        "background_job_control/background_job_status for long commands, and memory_read/memory_write for notes."
    )


def configured_scope() -> ScopeConfig:
    config_file = BASE / "file-scope.json"
    if not config_file.is_file():
        return ScopeConfig(default_root=PILOT, all_drives=False, roots=(PILOT,), excluded_paths=())
    return ScopeConfig.from_dict(json.loads(config_file.read_text(encoding="utf-8-sig")))


def configured_root() -> Path:
    return configured_scope().default_root


def scoped_files(scope: ScopeConfig) -> ScopedFiles:
    excluded = [*scope.excluded_paths, PRIVATE]
    if scope.all_drives or any(BASE.is_relative_to(path) for path in (scope.roots or (scope.default_root,))):
        excluded.append(BASE)
    return ScopedFiles(scope.default_root, all_drives=scope.all_drives,
                       roots=list(scope.roots) or None, excluded_paths=excluded)


@dataclass
class _CommandOutput:
    limit: int
    data: bytearray = field(default_factory=bytearray)
    truncated: bool = False

    def drain(self, stream: BinaryIO) -> None:
        with stream:
            while chunk := stream.read1(8192):
                remaining = self.limit - len(self.data)
                if remaining:
                    self.data.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    self.truncated = True


def create_server(
    auth,
    root: Path | ScopeConfig = PILOT,
    *,
    activity_hub: ActivityHub | None = None,
    storage_dir: Path | None = None,
    jobs: BackgroundJobManager | None = None,
) -> FastMCP:
    scope = root if isinstance(root, ScopeConfig) else ScopeConfig(default_root=root, all_drives=False, roots=(root,))
    mw = [ActivityMonitorMiddleware(activity_hub)] if activity_hub is not None else None

    @asynccontextmanager
    async def lifespan(_server: FastMCP):
        if activity_hub is not None:
            loop = asyncio.get_running_loop()
            if hasattr(activity_hub, "bind_loop"):
                activity_hub.bind_loop(loop)
            activity_hub.attach_job_manager(runtime.jobs, loop)
        try:
            yield
        finally:
            await asyncio.to_thread(runtime.shutdown, include_jobs=(jobs is None))

    mcp = FastMCP("Windows local MCP", instructions=build_server_instructions(scope), auth=auth, middleware=mw, lifespan=lifespan)
    files = scoped_files(scope)
    file_scope = files
    for tool in (
        files.list_directory,
        files.directory_tree,
        files.search_names,
        files.search_text,
        files.file_info,
        files.file_outline,
        files.read_text,
        files.read_files_batch,
        files.read_file_chunk,
    ):
        mcp.tool(tool, annotations={"readOnlyHint": True, "openWorldHint": False})

    for tool in (files.create_directory, files.copy_path):
        mcp.tool(tool, annotations={"destructiveHint": False, "openWorldHint": False})

    @mcp.tool(annotations={"destructiveHint": True, "openWorldHint": False})
    def apply_edits(
        files: list[FileEditOp], dry_run: bool = False,
        verify_commands: list[dict] | None = None,
        verify_shell: Literal["powershell", "cmd"] = "powershell",
        verify_timeout_sec: int = 60,
        rollback_on_verify_failure: bool = False,
    ) -> dict:
        """Atomically edit or create up to 15 files, optionally verify and roll back on failure."""
        return file_scope.apply_edits(
            files, dry_run, verify_commands, verify_shell,
            verify_timeout_sec, rollback_on_verify_failure,
        )

    for tool in (
        files.edit_text,
        files.write_text,
        files.write_file_chunk,
        files.move_path,
        files.recycle_path,
    ):
        mcp.tool(tool, annotations={"destructiveHint": True, "openWorldHint": False})

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
    def run_local_task(
        task: Literal["python_version", "python_syntax", "file_sha256"], path: str | None = None
    ) -> dict:
        """Run a preset read-only Windows command. python_version takes no path. python_syntax checks a .py file. file_sha256 hashes a file on an authorized drive."""
        arguments = [sys.executable, "-I", "-S", "-X", "utf8"]
        target = None
        if task == "python_version":
            if path is not None:
                raise ToolError("python_version does not take a path.")
            arguments.append("--version")
        else:
            if path is None:
                raise ToolError("This task needs a file path.")
            target = files.file_path(path)
            if task == "python_syntax":
                if target.suffix.lower() != ".py":
                    raise ToolError("python_syntax needs a .py file.")
                if target.stat().st_size > 10 * 1024 * 1024:
                    raise ToolError("The syntax checker accepts Python files up to 10 MiB.")
                script = ("import sys\nsource = sys.stdin.buffer.read(10 * 1024 * 1024 + 1)\n"
                          "if len(source) > 10 * 1024 * 1024: sys.exit('File exceeds 10 MiB')\n"
                          "compile(source, '<file>', 'exec')\nprint('Syntax OK')")
            else:
                script = "import hashlib, sys; print(hashlib.file_digest(sys.stdin.buffer, 'sha256').hexdigest())"
            arguments.extend(["-c", script])

        try:
            with (files.open_checked(target) if target else nullcontext(subprocess.DEVNULL)) as stream:
                result = subprocess.run(
                    arguments,
                    stdin=stream,
                    capture_output=True,
                    cwd=BASE,
                    env={"SystemRoot": os.environ["SystemRoot"]},
                    timeout=60,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        except subprocess.TimeoutExpired:
            raise ToolError("The local command timed out after 60 seconds.") from None
        return {
            "exit_code": result.returncode,
            "stdout": result.stdout[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace").strip(),
            "stderr": result.stderr[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace").strip(),
        }

    @mcp.tool(annotations={"destructiveHint": True, "openWorldHint": True})
    def run_command(
        command: str,
        cwd: str = "",
        timeout_sec: int = 60,
        shell: Literal["powershell", "cmd"] = "powershell",
    ) -> dict:
        """Run a local Windows PowerShell or cmd command inside an authorized directory, using the configured default root when cwd is omitted. Use for running scripts, tests, git, npm, python, or diagnostics."""
        if not command or not command.strip():
            raise ToolError("Provide a non-empty command.")
        check_protected_command(command)
        if not 1 <= timeout_sec <= 180:
            raise ToolError("Use timeout_sec between 1 and 180 seconds.")

        work_dir = files.resolve(cwd, allow_root=True)
        files.checked_directory(work_dir)

        started = time.monotonic()
        deadline = started + timeout_sec
        try:
            proc, job_handle = launch_shell(command, work_dir, shell)
        except (OSError, WindowsJobError) as exc:
            raise ToolError(f"Could not start the Windows command: {exc}") from None
        stdout = _CommandOutput(MAX_CMD_STDOUT_BYTES)
        stderr = _CommandOutput(MAX_CMD_STDERR_BYTES)
        readers = []
        timed_out = False
        try:
            for output, stream in ((stdout, proc.stdout), (stderr, proc.stderr)):
                reader = threading.Thread(target=output.drain, args=(stream,), daemon=True)
                reader.start()
                readers.append(reader)
            exit_code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            for reader in readers:
                reader.join(max(0, deadline - time.monotonic()))
            if any(reader.is_alive() for reader in readers):
                timed_out = True
                exit_code = -1
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = -1
        finally:
            # Closing the job terminates descendants that still own inherited pipe handles.
            job_handle.Close()
            cleanup_deadline = time.monotonic() + 5
            proc.wait(timeout=max(0, cleanup_deadline - time.monotonic()))
            for reader in readers:
                reader.join(max(0, cleanup_deadline - time.monotonic()))
            if any(reader.is_alive() for reader in readers):
                raise ToolError("The Windows command's output pipes did not close.")

        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "exit_code": exit_code,
            "cwd": str(work_dir),
            "duration_ms": duration_ms,
            "timed_out": timed_out,
            "stdout": stdout.data.decode("utf-8", errors="replace").strip(),
            "stderr": stderr.data.decode("utf-8", errors="replace").strip(),
            "stdout_truncated": stdout.truncated,
            "stderr_truncated": stderr.truncated,
        }

    runtime = register_power_tools(mcp, files, storage_dir=storage_dir, jobs=jobs)
    mcp._power_runtime = runtime
    if activity_hub is not None:
        activity_hub.attach_files(files)
        if hasattr(activity_hub, "attach_runtime"):
            activity_hub.attach_runtime(runtime)

    return mcp


class OwnerTokenVerifier(JWTVerifier):
    def __init__(self, *, owner_subject: str, **kwargs):
        super().__init__(**kwargs)
        self.owner_subject = owner_subject

    async def verify_token(self, token: str):
        access = await super().verify_token(token)
        if access and access.claims.get("sub") == self.owner_subject:
            return access
        return None


def production_auth(public_url: str, *, identity_port: int | None = None) -> ConnectedAppOAuthProxy:
    public_url = public_origin(public_url)
    if identity_port is None:
        identity_port = config_port(load_config(), "identity_port")

    try:
        client = json.loads((PRIVATE / "identity-client.json").read_text(encoding="utf-8"))
        client_id = client["client_id"]
        client_secret = client["client_secret"]
        owner_subject = client["owner_subject"]
    except (OSError, KeyError, ValueError, TypeError):
        raise ValueError("Set up the local identity realm before starting the MCP service.") from None
    if client.get("redirect_uri") != f"{public_url}/auth/callback":
        raise ValueError("The public URL must match the redirect URI in the local identity realm.")

    gemini_client_id = None
    gemini_credentials = PRIVATE / "gemini-oauth-client.txt"
    if gemini_credentials.is_file():
        with gemini_credentials.open(encoding="utf-8-sig") as file:
            label, _, candidate = file.readline().strip().partition(": ")
        if label != "Client ID":
            raise ValueError("The local Gemini credentials file is missing its Client ID.")
        gemini_client_id = str(uuid.UUID(candidate))

    key_file = PRIVATE / "storage.key"
    try:
        with key_file.open("xb") as file:
            file.write(Fernet.generate_key())
    except FileExistsError:
        pass
    key = key_file.read_bytes()
    storage = FernetEncryptionWrapper(
        key_value=FileTreeStore(data_directory=PRIVATE / "oauth-state"),
        fernet=Fernet(key),
    )
    issuer = f"{public_url}/identity/realms/gemini"
    local_protocol = f"http://127.0.0.1:{identity_port}/identity/realms/gemini/protocol/openid-connect"
    return ConnectedAppOAuthProxy(
        gemini_client_id=gemini_client_id,
        upstream_authorization_endpoint=f"{issuer}/protocol/openid-connect/auth",
        upstream_token_endpoint=f"{local_protocol}/token",
        upstream_revocation_endpoint=f"{local_protocol}/revoke",
        upstream_client_id=client_id,
        upstream_client_secret=client_secret,
        token_verifier=OwnerTokenVerifier(
            owner_subject=owner_subject,
            issuer=issuer,
            audience=client_id,
            jwks_uri=f"{local_protocol}/certs",
            required_scopes=["openid"],
        ),
        base_url=public_url,
        allowed_client_redirect_uris=GOOGLE_CLIENT_REDIRECTS,
        forward_resource=False,
        client_storage=storage,
        jwt_signing_key=hashlib.sha256(b"gemini-local-mcp signing key " + key).digest(),
        fastmcp_access_token_expiry_seconds=900,
        fallback_refresh_token_expiry_seconds=7 * 24 * 60 * 60,
        enable_cimd=False,
    )


def _load_hud_token() -> str:
    token_path = PRIVATE / "hud.token"
    if not token_path.exists():
        PRIVATE.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=PRIVATE, prefix=".hud-token-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(secrets.token_urlsafe(24) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            try:
                temporary.rename(token_path)
            except FileExistsError:
                pass  # Another process published its token first.
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    token = token_path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,}", token):
        raise ValueError("The HUD token in the private runtime directory is invalid.")
    return token


def main() -> None:
    parser = argparse.ArgumentParser()
    choices = parser.add_mutually_exclusive_group()
    choices.add_argument("--public-url", help="HTTPS origin for the Gemini OAuth flow (defaults to config.json)")
    choices.add_argument("--local-test", action="store_true", help="Loopback test on port 17659")
    choices.add_argument("--print-scope", action="store_true", help="Print the effective file scope for doctor")
    parser.add_argument("--monitor-port", type=int, default=None, help="Loopback port for live activity HUD")
    args = parser.parse_args()
    if args.print_scope:
        print(json.dumps(scoped_files(configured_scope()).effective_scope()))
        return
    if args.local_test:
        token = os.environ.get("GEMINI_MCP_PILOT_TEST_TOKEN")
        if not token or len(token) < 32:
            parser.error("Set GEMINI_MCP_PILOT_TEST_TOKEN to a random token of at least 32 characters.")
        auth = StaticTokenVerifier({token: {"client_id": "loopback-test", "scopes": []}})
        port = 17659
        monitor_port = args.monitor_port
        scope = ScopeConfig(default_root=PILOT, all_drives=False, roots=(PILOT,))
        hosts = ["127.0.0.1:17659", "localhost:17659"]
        hub = ActivityHub()
    else:
        try:
            config = load_config()
            origin = public_origin(args.public_url if args.public_url is not None else config.get("public_url"))
            port = config_port(config, "mcp_port")
            identity_port = config_port(config, "identity_port")
            monitor_port = config_port(config, "monitor_port") if args.monitor_port is None else args.monitor_port
            scope = configured_scope()
            auth = production_auth(origin, identity_port=identity_port)
            hud_token = _load_hud_token()
        except (ValueError, OSError, KeyError, TypeError) as error:
            parser.error(str(error))
        hosts = [urlsplit(origin).hostname, f"127.0.0.1:{port}", f"localhost:{port}"]
        hub = ActivityHub(
            storage_path=PRIVATE / "activity-history.json",
            gemini_client_id=auth.gemini_client_id,
            hud_token=hud_token,
        )

    async def serve() -> None:
        jobs = BackgroundJobManager()
        try:
            app_server = create_server(
                auth, scope, activity_hub=hub, storage_dir=None if args.local_test else PRIVATE, jobs=jobs,
            )
            app_server._power_runtime.browser.policy.ports.add(port)
            async with (run_monitor_server(hub, monitor_port) if monitor_port else nullcontext()):
                await app_server.run_http_async(
                    host="127.0.0.1",
                    port=port,
                    path="/mcp",
                    json_response=True,
                    stateless_http=True,
                    allowed_hosts=hosts,
                    uvicorn_config={"access_log": False, "proxy_headers": False},
                    show_banner=False,
                )
        finally:
            try:
                await asyncio.to_thread(jobs.shutdown)
            finally:
                await hub.flush_pending()

    try:
        asyncio.run(serve())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    main()
