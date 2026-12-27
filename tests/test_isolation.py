"""框架隔离验证（机器化验收）。

两条独立证据：
1. 静态：``src/stellar`` 里只有 ``integrations/qq/`` 包、``gateway.py``、``app.py``、
   ``__main__.py`` 允许 import amiyabot；
2. 运行时：在干净子进程中导入全部核心模块，验证 ``sys.modules`` 中没有 ``amiyabot`` 或 ``PIL``。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
PACKAGE_DIR = SRC_DIR / "stellar"

# 允许 import amiyabot 的框架胶水：``integrations/qq/`` 整个包（适配器）+ 装配层。
# 按「相对路径后缀」匹配：以 ``/`` 结尾的按目录前缀匹配。
FRAMEWORK_FILE_SUFFIXES = (
    "stellar/integrations/qq/",
    "stellar/gateway.py",
    "stellar/app.py",
    "stellar/__main__.py",
)

# 必须能在「没有 amiyabot」的环境里导入的核心模块
CORE_MODULES: list[str] = [
    "stellar",
    "stellar.core.contracts",
    "stellar.core.errors",
    "stellar.core.logging",
    "stellar.config",
    "stellar.plugins",
    "stellar.plugins.context",
    "stellar.plugins.dispatch",
    "stellar.plugins.runtime",
    "stellar.integrations.mcp.resources",
    "stellar.conversation.memory",
    "stellar.conversation.reply",
    "stellar.conversation.payload",
    "stellar.conversation.at",
    "stellar.conversation.trigger",
    "stellar.conversation.ambient",
    "stellar.conversation.ambient_store",
    "stellar.conversation.ambient_watcher",
    "stellar.conversation.chat_channel",
    "stellar.conversation.interaction",
    "stellar.conversation.pipeline",
    "stellar.conversation.pipeline_ambient",
    "stellar.conversation.pipeline_helpers",
    "stellar.conversation.tickets",
    "stellar.agent.tools",
    "stellar.agent.prompt",
    "stellar.agent",
    "stellar.integrations.llm",
    "stellar.integrations.anthropic",
    "stellar.integrations.responses",
    "stellar.integrations.gemini",
    "stellar.integrations.group_tune",
    "stellar.integrations.mcp",
    "stellar.integrations.video",
    "stellar.stickers",
    "stellar.stickers.collect",
    "stellar.stickers.learn",
    "stellar.stickers.model",
    "stellar.stickers.picker",
    "stellar.stickers.service",
    "stellar.stickers.store",
    # 配置控制台是标准库 HTTP + 原生前端：必须在没有 amiyabot 的环境里也能导入
    "stellar.webui",
    "stellar.webui.groups_api",
    "stellar.webui.profiles_api",
    "stellar.webui.schema",
    "stellar.webui.stickers_api",
    "stellar.webui.yamlpatch",
    "stellar.webui.server",
]


def test_only_framework_files_import_amiyabot() -> None:
    """静态守卫：非框架层文件里不允许出现 ``import amiyabot`` / ``from amiyabot``。"""
    violations: list[str] = []
    for path in sorted(PACKAGE_DIR.rglob("*.py")):
        rel = path.relative_to(SRC_DIR).as_posix()
        if any(rel.startswith(suffix) if suffix.endswith("/") else rel == suffix for suffix in FRAMEWORK_FILE_SUFFIXES):
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith(("import amiyabot", "from amiyabot")):
                violations.append(f"{rel}:{lineno}: {stripped}")

    assert violations == [], "以下非框架层文件违反分层红线：\n" + "\n".join(violations)


def test_core_modules_do_not_load_amiyabot_or_pillow() -> None:
    """运行时守卫：核心模块不间接导入框架或 Pillow。"""
    import_lines = "\n".join(f"import {module}" for module in CORE_MODULES)
    script = "\n".join(
        [
            "import sys",
            import_lines,
            "leaked = sorted(name for name in sys.modules if name.split('.', 1)[0] in {'amiyabot', 'PIL'})",
            "print('LEAKED:' + ','.join(leaked))",
        ]
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(SRC_DIR.parent),
        env={**os.environ, "PYTHONPATH": str(SRC_DIR)},
    )

    assert completed.returncode == 0, f"导入核心模块失败：\n{completed.stderr}"
    leaked_line = next(
        (line for line in reversed(completed.stdout.splitlines()) if line.startswith("LEAKED:")),
        None,
    )
    assert leaked_line is not None, f"子进程未输出检测结果：\n{completed.stdout}"
    leaked = [name for name in leaked_line[len("LEAKED:") :].split(",") if name]
    assert leaked == [], f"核心模块导入了框架依赖：{leaked}"


def test_fakes_conform_to_protocols() -> None:
    """假实现必须满足 Protocol（``runtime_checkable``），否则测试会失真。"""
    from stellar.core.contracts import LLMClient, ReplyChannel, ToolProvider, ToolSession
    from tests.conftest import FakeLLMClient, FakeToolProvider, FakeToolSession

    class _Channel:
        async def send(  # 结构匹配即可
            self, ctx: object, text: str, images: object = ()
        ) -> None:
            return None

    assert isinstance(FakeLLMClient(), LLMClient)
    assert isinstance(FakeToolProvider(), ToolProvider)
    assert isinstance(FakeToolSession("s"), ToolSession)
    assert isinstance(_Channel(), ReplyChannel)
