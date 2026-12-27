"""通过已安装的命令行入口验证 MCP 握手、工具发现及中文返回值。"""

import asyncio
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters

from mtga_coach import APP_NAME, __version__


async def main() -> None:
    """启动独立 stdio 子进程，隔离用户日志与存档，协议异常时以非零状态退出。"""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        log = root / "Player.log"
        log.touch()
        params = StdioServerParameters(
            command="mtga-coach-mcp",
            env={
                "USERPROFILE": temp,
                "HOME": temp,
                "MTGA_INSTALL_DIR": temp,
                "MTGA_LOG_PATH": str(log),
            },
        )
        async with Client(params) as client:
            assert client.server_info.title == APP_NAME
            assert client.server_info.version == __version__
            tools = {tool.name for tool in (await client.list_tools()).tools}
            prompts = {item.name for item in (await client.list_prompts()).prompts}
            assert {
                "get_sideboard_brief",
                "validate_sideboard_plan",
                "get_match_review",
                "set_matchup_hypothesis",
            } <= tools
            assert {"get_coach_status", "push_and_wait", "load_replay_log"} <= tools
            assert {"start_live_coach", "start_draft_coach", "review_match_replay"} <= prompts
            draft = await client.get_prompt(
                "start_draft_coach", {"expansion": "abc", "event_format": "QuickDraft"}
            )
            assert draft.messages[0].content.text.count("event_format='QuickDraft'") == 3
            assert "ABC" in draft.messages[0].content.text
            status = await client.call_tool("get_coach_status", {})
            assert not status.is_error and "实时监听" in status.content[0].text
            assert APP_NAME in status.content[0].text
            print(f"MCP 握手成功，发现 {len(tools)} 个工具和 {len(prompts)} 个提示词。")


if __name__ == "__main__":
    asyncio.run(main())
