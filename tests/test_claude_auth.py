"""Subscription-token transport and source validation, using synthetic secrets only."""
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.claude_auth import (TOKEN_ENV, SCRUB_ENV, read_subscription_token,
                                    require_subprocess_scrubbing, token_tool_permissions,
                                    denied_tool_names)
from crem_agent.autonomous import validate_subscription_status, _child_environment
from crem_agent.errors import ConfigurationError
from crem_agent.isolated import _run_sandbox_preflight_command, prepare_provider_home

TOKEN = 'sk-ant-oat01-'+'synthetic_'*6


def test_token_file_is_bounded_private_and_never_copied_to_provider_home(tmp_path):
    source = tmp_path/'token'
    source.write_text(TOKEN+'\n')
    source.chmod(0o600)
    assert read_subscription_token(source) == TOKEN
    home = tmp_path/'private'
    prepare_provider_home('claude', home, token_auth=True)
    assert list((home/'.claude').iterdir()) == []
    assert TOKEN not in repr(list(home.rglob('*')))


@pytest.mark.parametrize('case', ['missing','permissions','symlink','hardlink','directory','fifo','api-key','json','oversized'])
def test_invalid_token_source_fails_without_disclosing_contents(tmp_path, case):
    path = tmp_path/'token'
    if case != 'missing':
        if case == 'directory':path.mkdir()
        elif case == 'fifo':os.mkfifo(path)
        else:
            path.write_text(TOKEN)
            path.chmod(0o600)
            if case == 'permissions':path.chmod(0o644)
            elif case == 'symlink':
                path.rename(tmp_path/'original');path.symlink_to(tmp_path/'original')
            elif case == 'hardlink':os.link(path,tmp_path/'other')
            elif case == 'api-key':path.write_text('sk-ant-api03-'+('x'*40))
            elif case == 'json':path.write_text(json.dumps({'token':TOKEN}))
            elif case == 'oversized':path.write_text(TOKEN+'x'*2049)
    with pytest.raises(ConfigurationError) as caught:
        read_subscription_token(path)
    assert TOKEN not in str(caught.value)


def test_explicit_token_status_accepts_oauth_but_not_api_or_saved_credentials():
    status = {'loggedIn':True,'authMethod':'oauth_token','apiProvider':'firstParty','subscriptionType':None}
    validate_subscription_status('claude',0,json.dumps(status),token_auth=True)
    with pytest.raises(ConfigurationError):validate_subscription_status('claude',0,json.dumps(status))
    for key,value in [('authMethod','api_key'),('authMethod','claude.ai'),('apiProvider','thirdParty'),('loggedIn',False)]:
        with pytest.raises(ConfigurationError):validate_subscription_status('claude',0,json.dumps({**status,key:value}),token_auth=True)


def test_token_stays_off_bwrap_argv_and_diagnostics(tmp_path, monkeypatch):
    observed = {}
    def run(command, **kwargs):
        assert TOKEN not in repr(command)
        descriptor = kwargs['pass_fds'][0]
        observed['payload'] = os.read(descriptor,4096)
        return SimpleNamespace(returncode=0,stdout='accidental '+TOKEN)
    monkeypatch.setattr('crem_agent.isolated.subprocess.run',run)
    result = _run_sandbox_preflight_command(['/bwrap','--clearenv','--','/claude'],
                                             'token-test',oauth_token=TOKEN)
    assert TOKEN not in result.stdout
    assert TOKEN.encode() in observed['payload']
    assert SCRUB_ENV.encode() in observed['payload']


def test_default_child_environment_does_not_inherit_ambient_token(tmp_path, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV,TOKEN)
    assert TOKEN_ENV not in _child_environment(tmp_path)


def test_scrub_support_fails_closed_and_handles_chunk_boundaries(tmp_path):
    executable = tmp_path/'cli'
    executable.write_bytes(b'no credential scrubbing')
    with pytest.raises(ConfigurationError):require_subprocess_scrubbing(executable)
    executable.write_bytes(b'x'*(1024*1024-4)+SCRUB_ENV.encode())
    require_subprocess_scrubbing(executable)


@pytest.mark.parametrize('token', ['', 'sk-ant-api03-'+('x'*40), '{"token":"secret"}'])
def test_runner_rejects_non_subscription_tokens_before_launch(tmp_path,monkeypatch,token):
    from crem_agent.autonomous import AutonomousConfig, AutonomousRunner
    monkeypatch.setenv(TOKEN_ENV,token)
    with pytest.raises(ConfigurationError,match='subscription OAuth token'):
        AutonomousRunner(AutonomousConfig(run_id='test-run',agent='claude',model='sonnet'))
    assert TOKEN_ENV not in os.environ


@pytest.mark.parametrize('tools', ['Bash,Read,Write', 'Bash,Read,Write,Edit'])
def test_token_permissions_allow_exactly_the_explicit_surface(tools):
    assert token_tool_permissions(tools) == ['--permission-mode', 'default', '--allowedTools', tools]


@pytest.mark.parametrize('tools', ['default', '', 'Read,Write', 'Bash(*)', 'Bash, *', None])
def test_token_permissions_reject_implicit_or_malformed_surfaces(tools):
    with pytest.raises(ConfigurationError, match='explicit --claude-tools'):
        token_tool_permissions(tools)


def test_permission_report_ignores_inputs_and_unrelated_events():
    report = {'type':'result', 'permission_denials':[
        {'tool_name':'Bash', 'tool_input':{'command':'secret data'}},
        {'tool_name':'Read'}, {'tool_name':'Bash'}, {'tool_name':'unsafe secret!'}, None]}
    assert denied_tool_names(report) == ['Bash','Read']
    assert denied_tool_names({**report, 'type':'assistant'}) == []
    assert denied_tool_names({'type':'result', 'permission_denials':None}) == []
