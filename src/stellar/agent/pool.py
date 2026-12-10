"""按群选择 Agent：一个默认副本 + 每个模型配置一个运行副本。

为什么是「Agent 副本」而不是「每次换 LLM 参数」：一轮运行里模型客户端、``llm_cfg``
（超时/重试/思考档位）与提示词是一起用的，拆开传会把状态散到四处。副本共享同一个
工具提供方、并发闸门与记忆，只有模型账号不同，装配成本可以忽略。

一个群可以绑多套（兜底链）：前面的模型调用失败，调用方按 :meth:`chain_for_group`
的顺序换下一档。默认模型永远排在链尾——它不依赖任何配置项，是最后一道网。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from stellar.agent.agent import Agent


@dataclass(frozen=True)
class AgentRoute:
    """一次运行选中的模型配置与 Agent。"""

    # 模型配置 id；空串表示默认（未绑定或私聊）
    profile: str
    # 显示名，日志用
    name: str
    agent: Agent


def _as_chain(value: Any) -> tuple[str, ...]:
    """把 ``"p1"`` / ``["p1", "p2"]`` 统一成有序元组（旧配置是单值）。"""
    if isinstance(value, str):
        text = value.strip()
        return (text,) if text else ()
    if not isinstance(value, Sequence):
        return ()
    return tuple(str(item).strip() for item in value if str(item).strip())


class AgentPool:
    """把「群 → 模型配置链 → Agent」解析集中在一处。

    绑定只对群聊生效：私聊与频道没有群号，硬套一个群号只会误伤。
    绑定指向不存在的模型配置时跳过——启动期校验会拦住，运行期仍要兜底。

    ``active`` 是「生效组合」解析出的对话模型：未绑定群用它，但默认模型
    （顶层 ``llm``）永远排在链尾，所以它只是首选，不是唯一。
    """

    def __init__(
        self,
        default: Agent,
        agents: Mapping[str, Agent] | None = None,
        bindings: Mapping[str, Any] | None = None,
        names: Mapping[str, str] | None = None,
        roles: Mapping[str, str] | None = None,
        active: str = "",
    ) -> None:
        self.default = default
        self.agents = dict(agents or {})
        self.bindings: dict[str, tuple[str, ...]] = {
            str(group).strip(): _as_chain(chain)
            for group, chain in (bindings or {}).items()
            if str(group).strip()
        }
        self.names = dict(names or {})
        # 未绑定群的对话模型：空串表示「直接用默认」，不必多一条查找路径
        self.active = str(active or "").strip()
        # 角色 → 预设 id。空值不登记：没配就是「用默认」，不需要多一条查找路径
        self.roles: dict[str, str] = {
            str(role).strip(): str(profile).strip()
            for role, profile in (roles or {}).items()
            if str(role).strip() and str(profile).strip()
        }

    @property
    def default_route(self) -> AgentRoute:
        return AgentRoute("", self.names.get("", "默认"), self.default)

    def _route_of(self, profile: str) -> AgentRoute | None:
        """按 id 取路由；空 id 就是默认，找不到的那套返回 ``None``（跳过）。"""
        if not profile:
            return self.default_route
        agent = self.agents.get(profile)
        if agent is None:
            return None
        return AgentRoute(profile, self.names.get(profile, profile), agent)

    def chain_for_group(self, group_id: str) -> list[AgentRoute]:
        """群的候选链：配置顺序在前，默认模型兜底在最后（不重复）。"""
        chain = self.bindings.get((group_id or "").strip(), ())
        if not chain and self.active:
            chain = (self.active,)
        routes: list[AgentRoute] = []
        for profile in chain:
            route = self._route_of(profile)
            if route is None or any(item.profile == route.profile for item in routes):
                continue
            routes.append(route)
        if not routes or routes[-1].profile:
            routes.append(self.default_route)
        return routes

    def for_group(self, group_id: str) -> AgentRoute:
        """群的首选路由；未绑定或绑定失效时就是默认。"""
        return self.chain_for_group(group_id)[0]

    def resolve(self, channel: str, channel_id: str) -> AgentRoute:
        """按渠道解析：只有群聊看绑定，私聊与频道一律用默认。"""
        if channel != "group":
            return self.default_route
        return self.for_group(channel_id)

    def for_role(self, role: str) -> AgentRoute:
        """角色对应的路由；没配或配的套不存在时退回默认。

        角色是进程级的（预筛、表情打标、风格学习），不按群区分——它们不面对用户，
        一个进程里跑同一套就够。
        """
        route = self._route_of(self.roles.get(role, ""))
        return route or self.default_route

    def all_agents(self) -> list[Agent]:
        """全部副本（含默认），用于资源释放。"""
        return [self.default, *self.agents.values()]


__all__ = ["AgentPool", "AgentRoute"]
