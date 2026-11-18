import hashlib
import json
import os
import stat
import subprocess
import sys

import pytest

from crem_agent.isolated import _preflight_tool_service
from crem_agent.rpc import RPCError, call
from crem_agent.schema import connect
from crem_agent.session_rpc import SessionRPC, _process_identity


def test_session_forwarder_requires_real_central_capability_and_preserves_retirement(tmp_path):
    with _preflight_tool_service(tmp_path, 'probe-run') as (upstream, nonce, capability, verified):
        with pytest.raises(RPCError, match='authentication'):
            call(upstream, 'probe-run', 'start_iteration', {'observation':nonce})
        with SessionRPC(upstream.parent/'wrong.sock', upstream, 'probe-run', 'wrong-'+'x'*32).serve() as wrong:
            wrong.bind_provider(os.getpid())
            with pytest.raises(RPCError, match='authentication'):
                call(wrong.path, 'probe-run', 'start_iteration', {'observation':nonce})
        assert not verified()
        proxy = SessionRPC(upstream.parent/'client.sock', upstream, 'probe-run', capability)
        with proxy.serve():
            assert stat.S_IMODE(proxy.path.stat().st_mode) == 0o600
            assert stat.S_IMODE(proxy.path.parent.stat().st_mode) == 0o700
            with pytest.raises(RPCError, match='active provider descendant'):
                call(proxy.path, 'probe-run', 'start_iteration', {'observation':nonce})
            proxy.bind_provider(os.getpid())
            result = call(proxy.path, 'probe-run', 'start_iteration', {'observation':nonce})
            assert result == {'preflight_nonce':nonce, 'authenticated_write':True}
            assert verified() and capability not in json.dumps(result)
            database = tmp_path/'state/probe-run/run.sqlite'
            with connect(database) as connection:
                connection.execute("UPDATE agent_provider_sessions SET status='RETIRED', retired_at='now'")
            with pytest.raises(RPCError):
                call(proxy.path, 'probe-run', 'start_iteration', {'observation':nonce})
            new_capability = 'new-generation-capability-'+'x'*32
            with connect(database) as connection:
                connection.execute("""INSERT INTO agent_provider_sessions
                    (session_id,provider,model,status,started_at,session_token_sha256)
                    VALUES('new-session','claude','preflight','ACTIVE','now',?)""",
                    (hashlib.sha256(new_capability.encode()).hexdigest(),))
            with pytest.raises(RPCError):
                call(proxy.path, 'probe-run', 'start_iteration', {'observation':nonce})
            with SessionRPC(upstream.parent/'new.sock', upstream, 'probe-run', new_capability).serve() as newer:
                newer.bind_provider(os.getpid())
                assert call(newer.path, 'probe-run', 'start_iteration', {'observation':nonce}) == result
        assert not proxy.path.exists()


@pytest.mark.parametrize('payload', [
    {'run':'sibling-run', 'tool':'start_iteration', 'params':{'observation':'wrong'}},
    {'run':'probe-run', 'tool':'register_provider_session', 'params':{}},
    {'run':'probe-run', 'tool':'archive_provider_event', 'params':{}},
    {'run':'probe-run', 'tool':'start_iteration', 'params':{'observation':'wrong'}, 'session_token':'override'},
])
def test_forwarder_rejects_other_runs_management_and_caller_capabilities(tmp_path, payload):
    with _preflight_tool_service(tmp_path, 'probe-run') as (upstream, nonce, capability, verified):
        with SessionRPC(upstream.parent/'client.sock', upstream, 'probe-run', capability).serve() as proxy:
            proxy.bind_provider(os.getpid())
            with pytest.raises(RPCError, match='not available'):
                call(proxy.path, payload['run'], payload['tool'], payload['params'],
                     session_token=payload.get('session_token'))
            assert not verified()


def test_same_user_outside_provider_tree_and_reused_pid_cannot_borrow_capability(tmp_path):
    with _preflight_tool_service(tmp_path, 'probe-run') as (upstream, nonce, capability, verified):
        with SessionRPC(upstream.parent/'client.sock', upstream, 'probe-run', capability).serve() as proxy:
            with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']) as provider:
                try:
                    proxy.bind_provider(provider.pid)
                    with pytest.raises(RPCError, match='active provider descendant'):
                        call(proxy.path, 'probe-run', 'start_iteration', {'observation':nonce})
                    # Same PID with a different creation time must also fail closed.
                    proxy._provider = (os.getpid(), _process_identity(os.getpid())[1]+1)
                    with pytest.raises(RPCError, match='active provider descendant'):
                        call(proxy.path, 'probe-run', 'start_iteration', {'observation':nonce})
                    assert not verified()
                finally:
                    provider.terminate()


def test_forwarder_refuses_nonprivate_directory(tmp_path):
    from crem_agent.errors import ConfigurationError
    tmp_path.chmod(0o755)
    with pytest.raises(ConfigurationError, match='private user-owned'):
        with SessionRPC(tmp_path/'socket', tmp_path/'upstream', 'run', 'x'*40).serve():
            pytest.fail('unsafe directory accepted')
