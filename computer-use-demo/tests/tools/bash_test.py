import pytest

from computer_use_demo.tools.bash import BashTool20241022, BashTool20250124, ToolError


@pytest.fixture(params=[BashTool20241022, BashTool20250124])
def bash_tool(request):
    return request.param()


@pytest.mark.asyncio
async def test_bash_tool_restart(bash_tool):
    result = await bash_tool(restart=True)
    assert result.system == "tool has been restarted."

    # Verify the tool can be used after restart
    result = await bash_tool(command="echo 'Hello after restart'")
    assert "Hello after restart" in result.output


@pytest.mark.asyncio
async def test_bash_session_stop_waits_for_exit(bash_tool):
    await bash_tool(command="echo started")
    session = bash_tool._session

    await session.stop()

    # stop() must not return until the shell process has actually exited.
    assert session._process.returncode is not None


@pytest.mark.asyncio
async def test_bash_session_stop_kills_shell_that_ignores_terminate(bash_tool):
    await bash_tool(command="trap '' TERM; echo ready")
    session = bash_tool._session
    session._stop_timeout = 0.2

    await session.stop()

    assert session._process.returncode is not None


@pytest.mark.asyncio
async def test_bash_tool_run_command(bash_tool):
    result = await bash_tool(command="echo 'Hello, World!'")
    assert result.output.strip() == "Hello, World!"
    assert result.error == ""


@pytest.mark.asyncio
async def test_bash_tool_no_command(bash_tool):
    with pytest.raises(ToolError, match="no command provided."):
        await bash_tool()


@pytest.mark.asyncio
async def test_bash_tool_session_creation(bash_tool):
    result = await bash_tool(command="echo 'Session created'")
    assert bash_tool._session is not None
    assert "Session created" in result.output


@pytest.mark.asyncio
async def test_bash_tool_session_reuse(bash_tool):
    result1 = await bash_tool(command="echo 'First command'")
    result2 = await bash_tool(command="echo 'Second command'")

    assert "First command" in result1.output
    assert "Second command" in result2.output


@pytest.mark.asyncio
async def test_bash_tool_session_error(bash_tool):
    result = await bash_tool(command="invalid_command_that_does_not_exist")
    assert "command not found" in result.error


@pytest.mark.asyncio
async def test_bash_tool_non_zero_exit(bash_tool):
    result = await bash_tool(command="bash -c 'exit 1'")
    assert result.error.strip() == ""
    assert result.output.strip() == ""


@pytest.mark.asyncio
async def test_bash_tool_timeout(bash_tool):
    await bash_tool(command="echo 'Hello, World!'")
    bash_tool._session._timeout = 0.1  # Set a very short timeout for testing
    with pytest.raises(
        ToolError,
        match="timed out: bash has not returned in 0.1 seconds and must be restarted",
    ):
        await bash_tool(command="sleep 1")
