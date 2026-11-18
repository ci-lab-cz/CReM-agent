"""Explicit subscription-token loading; never discover tokens from ambient state."""
import os
from pathlib import Path
import re
import stat

from .errors import ConfigurationError

TOKEN_ENV = 'CLAUDE_CODE_OAUTH_TOKEN'
SCRUB_ENV = 'CLAUDE_CODE_SUBPROCESS_ENV_SCRUB'


def validate_subscription_token(token):
    if not isinstance(token, str) or not re.fullmatch(r'sk-ant-oat01-[A-Za-z0-9_-]{16,2000}', token):
        raise ConfigurationError('require a Claude setup-token subscription OAuth token, not an API key or credential JSON')
    return token


def read_subscription_token(path):
    descriptor = None
    try:
        descriptor = os.open(Path(path).expanduser(), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                             | getattr(os, 'O_NONBLOCK', 0))
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ConfigurationError('Claude token file must be a private, user-owned regular file (mode 0600), without links')
        with os.fdopen(descriptor, 'rb') as stream:
            descriptor = None
            value = stream.read(2049)
        if len(value) > 2048:
            raise ValueError()
        return validate_subscription_token(value.decode('ascii').strip())
    except (OSError, ValueError, UnicodeError) as exc:
        raise ConfigurationError('cannot load Claude setup-token file; require one valid subscription OAuth token in a private regular file') from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def token_environment(token):
    return {TOKEN_ENV: token, SCRUB_ENV: '1'} if token else {}


def token_tool_permissions(tools):
    """Scrubbing forces Claude's default permission mode; approve only loaded tools."""
    if (not isinstance(tools, str) or 'Bash' not in tools.split(',')
            or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*', name)
                   for name in tools.split(','))):
        raise ConfigurationError('Claude setup-token authentication requires an explicit --claude-tools list including Bash; default is not supported')
    return ['--permission-mode', 'default', '--allowedTools', tools]


def denied_tool_names(event):
    """Read Claude's terminal permission report, never its potentially secret inputs."""
    if not isinstance(event, dict) or event.get('type') != 'result':
        return []
    denials = event.get('permission_denials')
    if not isinstance(denials, list):
        return []
    return sorted({item['tool_name'] for item in denials
                   if isinstance(item, dict) and isinstance(item.get('tool_name'), str)
                   and re.fullmatch(r'[A-Za-z][A-Za-z0-9]*', item['tool_name'])})


def require_subprocess_scrubbing(executable):
    """Fail closed for CLI builds without the credential-scrubbing switch."""
    marker = SCRUB_ENV.encode()
    try:
        with Path(executable).open('rb') as stream:
            tail = b''
            while chunk := stream.read(1024*1024):
                data = tail + chunk
                if marker in data:
                    return
                tail = data[-len(marker):]
    except OSError as exc:
        raise ConfigurationError('cannot verify Claude subprocess credential scrubbing') from exc
    raise ConfigurationError('Claude CLI lacks subprocess credential scrubbing; update it before using setup-token authentication')
