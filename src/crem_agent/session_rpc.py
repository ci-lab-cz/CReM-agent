"""Run-local capability forwarding for provider children with scrubbed environments."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import socketserver
import stat
import struct
import threading

from .errors import AgentSessionAuthenticationError, AgentToolError, ConfigurationError
from .rpc import encode_message, recv_message
from .server import BOUNDARY_TOOLS
from .tool_api import ALLOWED_TOOLS, RUNNER_MANAGED_TOOLS


def _process_identity(pid):
    # comm may contain spaces and parentheses; fields after its final ')' are fixed.
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return int(fields[1]), int(fields[19])  # parent PID, start time (clock ticks)


class SessionRPC:
    """Inject one capability only for descendants of one specific provider process.

    The socket path is public. SO_PEERCRED and kernel ancestry, rather than that
    path or a caller-supplied session ID, establish which provider may use it.
    Upstream authorization still checks retirement and capability rotation.
    """

    def __init__(self, path, upstream, run_id, capability):
        self.path = Path(path)
        self.upstream = str(upstream)
        self.run_id = run_id
        self._capability = capability
        self._provider = None

    def bind_provider(self, pid):
        if self._provider is not None:
            raise ConfigurationError('session RPC provider is already bound')
        try:
            self._provider = (pid, _process_identity(pid)[1])
        except (OSError, ValueError, IndexError) as exc:
            raise ConfigurationError('cannot establish provider process identity') from exc

    def _authorized_peer(self, stream):
        if self._provider is None:
            return False
        pid, uid, _ = struct.unpack('3i', stream.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        if uid != os.geteuid():
            return False
        visited = set()
        try:
            for _ in range(128):
                if pid <= 0 or pid in visited:
                    return False
                visited.add(pid)
                parent, started = _process_identity(pid)
                if pid == self._provider[0]:
                    return started == self._provider[1]
                pid = parent
        except (OSError, ValueError, IndexError):
            return False
        return False

    def _forward(self, stream):
        if not self._authorized_peer(stream):
            raise AgentSessionAuthenticationError('caller is not an active provider descendant')
        stream.settimeout(5)
        request = recv_message(stream)
        if (not isinstance(request, dict) or set(request) - {'run_id', 'tool', 'params'}
                or request.get('run_id') != self.run_id
                or request.get('tool') not in (ALLOWED_TOOLS | BOUNDARY_TOOLS) - RUNNER_MANAGED_TOOLS
                or not isinstance(request.get('params', {}), dict)):
            raise AgentSessionAuthenticationError('request is not available on this provider channel')
        request['session_token'] = self._capability
        # Preserve the complete authoritative envelope, including warnings/errors.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
            upstream.connect(self.upstream)
            upstream.sendall(encode_message(request))
            upstream.shutdown(socket.SHUT_WR)
            return recv_message(upstream)

    @contextmanager
    def serve(self):
        parent = self.path.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077):
            raise ConfigurationError('session RPC requires a private user-owned directory (0700)')
        if self.path.exists() or self.path.is_symlink():
            raise ConfigurationError('session RPC socket path already exists')
        owner = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                try:
                    response = owner._forward(self.request)
                except AgentToolError as exc:
                    response = {'ok': False, 'error': getattr(exc, 'error_code', type(exc).__name__),
                                'message': str(exc)}
                except Exception:
                    response = {'ok': False, 'error': 'SessionRPCUnavailable',
                                'message': 'provider session channel failed; no unauthenticated fallback is allowed'}
                try:
                    self.request.sendall(encode_message(response))
                except OSError:
                    pass

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        server = Server(str(self.path), Handler)
        os.chmod(self.path, 0o600)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
        thread.start()
        try:
            yield self
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            self.path.unlink(missing_ok=True)
