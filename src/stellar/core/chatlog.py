"""群聊聊天记录：按群保留最近收到的用户消息与机器人回复。

控制台「群聊管理 → 聊天记录」读这里，渲染成一个聊天窗口。三条约束与
:mod:`stellar.core.journal` 同源：

1. **标准库 only**：core 层不牵第三方依赖，否则离线测试作废；
2. **旁路**：``append`` 吞掉全部异常、落盘走后台线程，记录坏掉不能影响收发；
3. **结构只有一处**：:meth:`ChatLog.append` 定义一条消息的全部字段，
   接口与前端都按这份形状读。

只放**展示用的字段**：正文按 :data:`TEXT_LIMIT` 截断，图片 URL 压成短串。
它服务的是「人想看一眼这个群在聊什么」，不是群记忆的替代品——归纳结果在
``conversation/groupkb.py``。
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from stellar.core.journal import clip, short_urls
from stellar.core.logging import get_logger

_log = get_logger(stage="chatlog")

# 单条消息的正文上限：一段完整回答可能上千字，记录不是归档，够看清内容即可
TEXT_LIMIT = 2_000
NAME_LIMIT = 64
# 被引用消息的正文：QQ 里只铺两行，存多了也没地方显示
QUOTE_LIMIT = 200
# 一条消息最多留几个被 @ 的人：连 @ 十几个的场景极少，截断比存全表更划算
AT_LIMIT = 6
# 合并转发（「群聊的聊天记录」）在聊天窗口里是一张卡片 + 一个弹窗：
# 卡片只铺前几行，弹窗要能看完整一段，所以条数放宽但仍有上限
FORWARD_LIMIT = 20
FORWARD_TEXT_LIMIT = 600
FORWARD_IMAGES = 4
# 一条消息最多留几张图：群里连发十几张截图时，全都塞进页面只会把窗口撑爆
IMAGE_LIMIT = 6

ROLE_USER = "user"
ROLE_BOT = "bot"

# 取不到昵称时的兜底显示名（前端直接展示，不再二次判断）
NAME_FALLBACK_USER = "某人"
NAME_FALLBACK_BOT = "机器人"


def _quoted_of(quoted: dict[str, Any] | None) -> dict[str, Any] | None:
    """把一条被引用消息压成展示用的四元组；没有内容就返回 ``None``。

    只留发信人、正文前 200 字、图片张数与引用类型（单条消息 / 聊天记录）：
    聊天窗口要复刻 QQ 那个小方块，不需要把整段被引用内容搬一遍。
    """
    if not isinstance(quoted, dict):
        return None
    sender = clip(str(quoted.get("sender") or ""), NAME_LIMIT)
    body = clip(str(quoted.get("text") or ""), QUOTE_LIMIT)
    raw_images = quoted.get("images")
    images = max(0, int(raw_images)) if isinstance(raw_images, int | float) else 0
    if not sender and not body.strip() and not images:
        return None
    return {
        "sender": sender,
        "text": body,
        "images": images,
        "kind": clip(str(quoted.get("kind") or ""), 16),
    }


def _forward_of(items: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """把合并转发的条目压到可落盘的形状；不是列表就当没有。"""
    out: list[dict[str, Any]] = []
    for item in list(items or [])[:FORWARD_LIMIT]:
        if not isinstance(item, dict):
            continue
        name = clip(str(item.get("name") or ""), NAME_LIMIT)
        body = clip(str(item.get("text") or ""), FORWARD_TEXT_LIMIT)
        images = short_urls([str(url) for url in item.get("images") or [] if url], FORWARD_IMAGES)
        if not name and not body.strip() and not images:
            continue
        out.append({"name": name, "text": body, "images": images})
    return out


class ChatLog:
    """最近的群聊消息（按群一个环形缓冲 + 可选 JSONL 归档）。

    Args:
        capacity: 每个群在内存里保留多少条；``0`` 表示整体关闭记录。
        path: JSONL 归档路径；``None`` 表示不落盘（重启即丢）。
        max_bytes: 单个归档文件的上限，超过就轮转成 ``<name>.1``。
        backups: 保留几个轮转文件。
    """

    def __init__(
        self,
        capacity: int = 300,
        path: str | os.PathLike[str] | None = None,
        *,
        max_bytes: int = 8 * 1024 * 1024,
        backups: int = 1,
        forward_parser: Callable[[str], list[dict[str, Any]]] | None = None,
        forward_cleaner: Callable[[Any], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.capacity = max(0, int(capacity))
        self.path = Path(path).expanduser() if path else None
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self.backups = max(0, int(backups))
        self._items: dict[str, deque[dict[str, Any]]] = {}
        # 群 → 收到它的账号 id：控制台按账号切换群聊列表时用来分组
        self._accounts: dict[str, str] = {}
        self._seq = 0
        self._lock = threading.Lock()
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._writer: threading.Thread | None = None
        self._file_ok = True
        # 解析器由装配根注入（core 不认识平台正文格式）：启动时把旧归档里的
        # 合并转发原文就地转成条目，升级后不必等旧消息轮转掉才正常显示
        self._forward_parser = forward_parser
        # 去重规则同样由装配根注入：平台偶尔把整段转发写两遍，4 条会显示成 8 条
        self._forward_cleaner = forward_cleaner

        if self.capacity and self.path is not None:
            self._load_tail()

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """是否记录（``webui.chat_capacity=0`` 时整体关闭）。"""
        return self.capacity > 0

    def count(self, group: str) -> int:
        """该群内存里有多少条。"""
        with self._lock:
            bucket = self._items.get(group)
            return len(bucket) if bucket else 0

    def groups(self, account: str | None = None) -> list[str]:
        """当前有记录的群（启动时会从归档里恢复）；给了账号只返回该账号下的群。"""
        with self._lock:
            if account is None:
                return list(self._items)
            owner = str(account or "").strip()
            return [group for group in self._items if self._accounts.get(group, "") == owner]

    def account_of(self, group: str) -> str:
        """这个群是在哪个账号下收到的；未知返回空串。"""
        with self._lock:
            return self._accounts.get(str(group or "").strip(), "")

    def history(
        self,
        group: str,
        *,
        limit: int = 80,
        before: int = 0,
        after: int = 0,
        account: str = "",
    ) -> tuple[list[dict[str, Any]], bool]:
        """取一页消息（旧→新），返回 ``(本页, 是否还有更早的)``。

        Args:
            before: 只取 ``seq`` 小于它的消息——向前翻页的游标。
            after: 只取 ``seq`` 大于它的消息——增量刷新用，不再判断 ``has_more``。
        """
        if not self.enabled or not group:
            return [], False
        if account:
            owner = self.account_of(group)
            if owner and owner != account:
                return [], False
        size = max(1, min(500, int(limit)))
        items = self._snapshot(group)
        if after:
            fresh = [item for item in items if int(item.get("seq") or 0) > after]
            return fresh[:size], False
        older = [item for item in items if not before or int(item.get("seq") or 0) < before]
        return older[-size:], len(older) > size

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    def append(
        self,
        group: str,
        role: str,
        *,
        text: str = "",
        name: str = "",
        user_id: str = "",
        images: Sequence[str] = (),
        voice: bool = False,
        sticker: bool = False,
        record: str = "",
        at: Sequence[str] = (),
        at_bot: str = "",
        quoted: dict[str, Any] | None = None,
        admin: bool = False,
        forward: Sequence[dict[str, Any]] | None = None,
        account_id: str = "",
        account_name: str = "",
    ) -> dict[str, Any] | None:
        """记一条消息；关闭记录、群为空或没有任何内容时返回 ``None``。

        ``record`` 是这次发言对应的回复记录 id（机器人消息才有）：控制台按它
        打开抽屉里的链路详情。记录关闭时为空，气泡也就不该可点。

        ``at`` / ``quoted`` / ``admin`` 是「文字以外的元素」：QQ 的正文里 @ 标记
        与被引用块是独立字段，不发出来的话，聊天窗口只剩一句裸话。
        ``at_bot`` 是「@ 了机器人自己」时的显示名——平台把机器人从 mentions 里
        排除了（``at`` 永远不含它），不单独给一个字段，聊天窗口就看不到 @我。
        ``forward`` 是合并转发拆出来的条目（谁说了什么、几张图）：聊天窗口把它画成
        卡片，点开是一个只读的聊天弹窗，而不是把序列化正文原样铺在气泡里。

        内部异常一律降级为「这条不记」：调用方在收发消息的路径上，记录不能反过来
        把一条正常消息打断。
        """
        if not self.enabled or not group:
            return None
        try:
            body = clip(text or "", TEXT_LIMIT)
            shots = short_urls([str(url) for url in images if url], IMAGE_LIMIT)
            forwards = self._clean_forward(_forward_of(forward))
            bot_at = clip(str(at_bot or "").strip(), NAME_LIMIT)
            # 只 @ 机器人不说话也是一条消息：正文为空，但 @ 本身就是内容
            if not body.strip() and not shots and not voice and not sticker and not forwards and not bot_at:
                return None
            return self._append(
                group,
                role,
                body=body,
                name=name,
                user_id=user_id,
                images=shots,
                voice=voice,
                sticker=sticker,
                record=record,
                at=[clip(str(item).strip(), NAME_LIMIT) for item in at if str(item).strip()][:AT_LIMIT],
                at_bot=bot_at,
                quoted=_quoted_of(quoted),
                admin=admin,
                forward=forwards,
                account_id=account_id,
                account_name=account_name,
            )
        except Exception as exc:  # 记录是旁路
            _log.debug(f"chat append skipped err={type(exc).__name__}: {exc}")
            return None

    def clear(self, group: str) -> int:
        """清空某个群的记录（归档文件不动，旧行随轮转自然淘汰）。返回清掉的条数。"""
        with self._lock:
            bucket = self._items.pop(group, None)
            return len(bucket) if bucket else 0

    def close(self) -> None:
        """等待后台写盘线程收尾（重复调用安全）。"""
        thread = self._writer
        if thread is None:
            return
        self._queue.put(None)
        thread.join(timeout=2.0)
        self._writer = None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _append(
        self,
        group: str,
        role: str,
        *,
        body: str,
        name: str,
        user_id: str,
        images: list[str],
        voice: bool,
        sticker: bool,
        record: str,
        at: list[str],
        at_bot: str,
        quoted: dict[str, Any] | None,
        admin: bool,
        forward: list[dict[str, Any]],
        account_id: str = "",
        account_name: str = "",
    ) -> dict[str, Any]:
        is_bot = role == ROLE_BOT
        account = clip((account_id or "").strip(), NAME_LIMIT)
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": round(time.time(), 3),
                "group": group,
                "account_id": account,
                "account_name": clip((account_name or "").strip(), NAME_LIMIT),
                "role": ROLE_BOT if is_bot else ROLE_USER,
                "user_id": clip(user_id or "", NAME_LIMIT),
                "name": clip((name or "").strip(), NAME_LIMIT)
                or (NAME_FALLBACK_BOT if is_bot else NAME_FALLBACK_USER),
                "text": body,
                "images": images,
                "voice": bool(voice),
                "sticker": bool(sticker),
                "record": clip(record or "", NAME_LIMIT),
                "at": at,
                "at_bot": at_bot,
                "quoted": quoted,
                "admin": bool(admin),
                "forward": forward,
            }
            bucket = self._items.get(group)
            if bucket is None:
                bucket = deque(maxlen=max(1, self.capacity))
                self._items[group] = bucket
            if account:
                self._accounts[group] = account
            bucket.append(entry)
        self._persist(entry)
        return entry

    def _clean_forward(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按注入的规则去重；没有规则或规则报错时原样返回（展示不能因此变空）。"""
        if self._forward_cleaner is None or not items:
            return items
        try:
            return self._forward_cleaner(items)
        except Exception as exc:
            _log.debug(f"forward clean skipped err={type(exc).__name__}: {exc}")
            return items

    def _migrate_forward(self, item: dict[str, Any]) -> None:
        """旧归档里的合并转发是原文：有解析器就就地拆成条目（只改内存，不重写文件）。"""
        if item.get("forward") or self._forward_parser is None:
            return
        try:
            parsed = self._forward_parser(str(item.get("text") or ""))
        except Exception as exc:  # 迁移失败保持原文，不影响其余记录
            _log.debug(f"forward migrate skipped err={type(exc).__name__}: {exc}")
            return
        if parsed:
            item["forward"] = parsed
            item["text"] = ""

    def _snapshot(self, group: str) -> list[dict[str, Any]]:
        with self._lock:
            bucket = self._items.get(group)
            return list(bucket) if bucket else []

    def _persist(self, entry: dict[str, Any]) -> None:
        if self.path is None:
            return
        try:
            line = json.dumps(entry, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as exc:
            _log.debug(f"chat serialise failed err={type(exc).__name__}: {exc}")
            return
        if self._writer is None:
            self._writer = threading.Thread(target=self._write_loop, name="stellar-chatlog", daemon=True)
            self._writer.start()
        self._queue.put(line + "\n")

    def _write_loop(self) -> None:
        """后台串行写：一条消息一次 append，不阻塞事件循环。"""
        while True:
            line = self._queue.get()
            if line is None:
                return
            self._write_line(line)

    def _write_line(self, line: str) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed()
            with self.path.open("a", encoding="utf-8") as fp:
                fp.write(line)
        except OSError as exc:
            # 只在第一次失败时告警：磁盘满 / 只读挂载会持续失败，刷日志没有意义
            if self._file_ok:
                self._file_ok = False
                _log.warning(f"chat file write failed path={self.path} err={exc}, messages stay in memory")
        except Exception as exc:
            if self._file_ok:
                self._file_ok = False
                _log.warning(f"chat file write failed path={self.path} err={type(exc).__name__}: {exc}")

    def _rotate_if_needed(self) -> None:
        if self.path is None or self.backups <= 0:
            return
        try:
            if not self.path.exists() or self.path.stat().st_size < self.max_bytes:
                return
        except OSError:
            return
        for index in range(self.backups, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            if index == self.backups and source.exists():
                source.unlink(missing_ok=True)
            elif source.exists():
                target = self.path.with_name(f"{self.path.name}.{index + 1}")
                source.replace(target)
        try:
            self.path.replace(self.path.with_name(f"{self.path.name}.1"))
        except OSError as exc:
            _log.debug(f"chat rotate failed err={type(exc).__name__}: {exc}")

    def _load_tail(self) -> None:
        """启动时把归档读回内存：重启后仍能看到上一次运行的聊天记录。"""
        if self.path is None or not self.path.is_file():
            return
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            _log.warning(f"chat file read failed path={self.path} err={exc}")
            return
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except ValueError:
                continue  # 断电留下的半行：跳过，不影响其余消息
            if not isinstance(item, dict):
                continue
            group = str(item.get("group") or "")
            role = item.get("role")
            if not group or role not in (ROLE_USER, ROLE_BOT):
                continue
            seq = item.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                continue
            bucket = self._items.get(group)
            if bucket is None:
                bucket = deque(maxlen=max(1, self.capacity))
                self._items[group] = bucket
            item.setdefault("record", "")
            item.setdefault("at", [])
            item.setdefault("at_bot", "")
            item.setdefault("quoted", None)
            item.setdefault("admin", False)
            item.setdefault("forward", [])
            item.setdefault("account_id", "")
            item.setdefault("account_name", "")
            account = str(item.get("account_id") or "").strip()
            if account:
                self._accounts[group] = account
            self._migrate_forward(item)
            # 旧记录可能存了平台写两遍的条目：迁移时就地合并，不必等它轮转掉
            item["forward"] = self._clean_forward(item["forward"])
            bucket.append(item)
            self._seq = max(self._seq, seq)
        total = sum(len(bucket) for bucket in self._items.values())
        _log.info(f"chat log loaded messages={total} groups={len(self._items)} path={self.path}")


__all__ = [
    "IMAGE_LIMIT",
    "NAME_FALLBACK_BOT",
    "NAME_FALLBACK_USER",
    "NAME_LIMIT",
    "ROLE_BOT",
    "ROLE_USER",
    "TEXT_LIMIT",
    "ChatLog",
]
