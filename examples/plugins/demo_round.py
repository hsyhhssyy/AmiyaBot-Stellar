"""接龙示例。用闭包存一局的状态，回合结束时由宿主释放。"""

from stellar.plugins import PluginContext, PluginSpec, PluginTurn

_START = "开始接龙"
_CONFIRM = "准备"
_END = "结束"
_READY = "请发起人回复「准备」。"
_NEXT = "请大家接着报 {number}，回复「结束」可退出。"
_DONE = "接龙成功，你已完成 {count} 次。"
_STOPPED = "接龙结束。"
_EXPIRED = "接龙超时。"


async def apply(ctx: PluginContext) -> None:
    counts = ctx.require("demo.counter")
    timeout = float(ctx.options.get("timeout_s", 30))

    async def expired() -> str:
        return _EXPIRED

    async def begin(turn: PluginTurn) -> str | None:
        if turn.message.channel != "group":
            return None
        expected = 1

        async def advance(current: PluginTurn) -> str | None:
            nonlocal expected
            msg = current.message
            if msg.text == _END:
                return _STOPPED
            if msg.text == str(expected):
                expected += 1
                if expected > 3:
                    player = msg.account_id, msg.user_id
                    await ctx.emit("demo.completed", player)
                    return _DONE.format(count=counts[player])
                current.exclusive(advance, timeout=timeout, on_timeout=expired)
                return _NEXT.format(number=expected)
            current.exclusive(advance, timeout=timeout, on_timeout=expired)
            return None

        async def ready(current: PluginTurn) -> str:
            current.exclusive(advance, timeout=timeout, on_timeout=expired)
            return _NEXT.format(number=expected)

        turn.wait_user(ready, timeout=timeout, match=_CONFIRM, on_timeout=expired)
        return _READY

    ctx.command(_START, begin)


plugin = PluginSpec("demo-round", apply, inject=("demo.counter",))
