"""仅在当前进程计数的服务，展示依赖与事件。"""

from collections import Counter

from stellar.plugins import PluginContext, PluginSpec

Player = tuple[str, str]


async def apply(ctx: PluginContext) -> None:
    counts: Counter[Player] = Counter()

    async def score(player: Player) -> None:
        counts[player] += 1

    ctx.on("demo.completed", score)
    ctx.provide("demo.counter", counts)


plugin = PluginSpec("demo-counter", apply)
