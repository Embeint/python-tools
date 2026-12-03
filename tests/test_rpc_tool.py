import argparse
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest

from infuse_iot.common import InfuseID
from infuse_iot.tools.rpc import SubCommand


def rpc_tool(infuse_id: int, error: BaseException) -> SubCommand:
    @contextmanager
    def connection(*_args):
        raise error
        yield

    tool = SubCommand.__new__(SubCommand)
    tool._args = argparse.Namespace(conn_log=False, conn_timeout=1000)
    tool._missing_subcommand = False
    tool._client = Mock(connection=connection)
    tool._command = Mock()
    tool._id = infuse_id
    return tool


@pytest.mark.parametrize(
    ("infuse_id", "target"),
    [(InfuseID.GATEWAY, "gateway"), (0x0000000001000000, "0000000001000000")],
)
@pytest.mark.parametrize("error", [ConnectionRefusedError("refused"), TimeoutError("timed out")])
def test_connection_failure_exits(infuse_id, target, error):
    with pytest.raises(SystemExit) as e:
        rpc_tool(infuse_id, error).run()
    assert e.value.code == f"Unable to connect to {target}: ({error})"


def test_connection_lost_exits():
    with pytest.raises(SystemExit) as e:
        rpc_tool(InfuseID.GATEWAY, ConnectionAbortedError()).run()
    assert e.value.code == "Connection to gateway lost"


def test_no_response_exits():
    @contextmanager
    def connection(*_args):
        yield 64

    tool = SubCommand.__new__(SubCommand)
    tool._args = argparse.Namespace(conn_log=False, conn_timeout=1000, _rpc_command="reboot")
    tool._missing_subcommand = False
    tool._client = Mock(connection=connection)
    tool._command = Mock(
        RPC_DATA_SEND=False,
        RPC_DATA_SEND_CHUNKED=False,
        RPC_DATA_RECEIVE=False,
        COMMAND_ID=1,
        **{"command_timeout_ms.return_value": 5000, "request_struct.return_value": b""},
    )
    tool._id = InfuseID.GATEWAY

    with patch("infuse_iot.tools.rpc.RpcClient") as client_cls:
        client_cls.return_value.run_standard_cmd.return_value = (None, None)
        with pytest.raises(SystemExit) as e:
            tool.run()
    assert e.value.code == "No response from gateway to 'reboot' after 5 seconds"
    tool._command.handle_response.assert_not_called()
