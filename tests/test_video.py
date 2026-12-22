"""B 站视频理解（``integrations/video.py``）测试。

默认离线运行：全部 HTTP 走 ``httpx2.MockTransport``，全部模型调用走 ``FakeLLMClient``。
集成用例（``-m integration``）在显式指定时才连真实 B 站公开接口。
"""

from __future__ import annotations

import ast
import asyncio
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from stellar.agent import Agent, PromptBuilder
from stellar.app import _build_video_llm
from stellar.config import (
    AgentConfig,
    BehaviorConfig,
    BotConfig,
    LLMConfig,
    LLMProfile,
    ProfilesSection,
    Secrets,
    Settings,
    VideoConfig,
)
from stellar.conversation.payload import extract_video_urls, parse_quoted
from stellar.conversation.trigger import (
    TRIGGER_AMBIENT,
    TRIGGER_IGNORE,
    TRIGGER_MENTION,
    build_context,
    classify,
)
from stellar.core.contracts import (
    BUILTIN_TOOL_SERVERS,
    VIDEO_TOOL_SERVER,
    EffortProfile,
    tool_call_scope,
)
from stellar.core.errors import LLMError
from stellar.integrations.composite import CompositeToolProvider
from stellar.integrations.video import (
    UNTRUSTED_HEAD,
    UNTRUSTED_TAIL,
    VideoCache,
    VideoDigestClient,
    VideoRef,
    VideoToolSession,
    direct_video_cache_key,
    estimate_stream_bytes,
    extract_aid_and_part,
    extract_bvid_and_part,
    is_direct_video_url,
    is_valid_bvid,
    normalize_media_url,
    normalize_title,
    parse_card_target,
    parse_qq_card_text,
    sample_sprite_urls,
    validate_host,
)
from tests.conftest import FakeLLMClient, FakeToolProvider, FakeToolSession, text_response

SAMPLE_BV = "BV1xx411c7mD"


def _make_mock_client(routes: dict[str, Any], calls: list[str] | None = None) -> httpx2.AsyncClient:
    """构造不触网的 ``httpx2.AsyncClient``（支持自定义异步处理函数与流式响应）。"""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if calls is not None:
            calls.append(url)
        for prefix, responder in routes.items():
            if url.startswith(prefix):
                out = responder(request)
                if asyncio.iscoroutine(out):
                    out = await out
                return out
        return httpx2.Response(404, json={"code": -404})

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), follow_redirects=False)


def _view_payload(
    *,
    bvid: str = SAMPLE_BV,
    title: str = "演示视频标题够长",
    duration: int = 120,
    author: str = "测试UP",
    pages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "code": 0,
        "data": {
            "bvid": bvid,
            "cid": 1001,
            "title": title,
            "duration": duration,
            "desc": "这是简介",
            "owner": {"name": author},
            "pages": pages or [{"cid": 1001, "part": "P1", "duration": duration}],
        },
    }


# ---------------------------------------------------------------------------
# 1. 纯解析、规整、SSRF 与白名单守卫
# ---------------------------------------------------------------------------


def test_bvid_validation_and_part_extraction() -> None:
    assert is_valid_bvid(SAMPLE_BV) is True
    assert is_valid_bvid("../BV1xx411c7mD") is False
    assert is_valid_bvid("BV123") is False

    assert extract_bvid_and_part(f"https://www.bilibili.com/video/{SAMPLE_BV}?p=3&spm_id=1") == (SAMPLE_BV, 3)
    assert extract_bvid_and_part(f"https://m.bilibili.com/video/{SAMPLE_BV}") == (SAMPLE_BV, 1)
    assert extract_bvid_and_part(f"帮我看下 {SAMPLE_BV}") == (SAMPLE_BV, 1)


def test_title_normalization_and_card_parsing() -> None:
    raw = '<em class="keyword">明日方舟</em>　终末地 前瞻_哔哩哔哩_bilibili'
    assert normalize_title(raw) == "明日方舟 终末地 前瞻"

    source, title = parse_card_target("[卡片·来源：哔哩哔哩] 明日方舟新活动解析")
    assert source == "哔哩哔哩"
    assert title == "明日方舟新活动解析"


def test_host_and_media_url_guards() -> None:
    assert validate_host("https://www.bilibili.com/video/BV1xx411c7mD", exact=frozenset({"www.bilibili.com"}))[0]
    assert not validate_host("https://evil.example.com/video/BV1xx411c7mD", exact=frozenset({"www.bilibili.com"}))[0]
    assert not validate_host("http://127.0.0.1/x.mp4", suffixes=("bilivideo.com",))[0]
    assert not validate_host("http://192.168.1.10/x.mp4", suffixes=("bilivideo.com",))[0]
    assert validate_host("https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/a.mp4", suffixes=("bilivideo.com",))[0]

    assert normalize_media_url("//i0.hdslb.com/bfs/videoshot/1.jpg") == "https://i0.hdslb.com/bfs/videoshot/1.jpg"
    sampled = sample_sprite_urls([f"//i0.hdslb.com/s/{i}.jpg" for i in range(6)], limit=3)
    assert len(sampled) == 3
    assert all(url.startswith("https://i0.hdslb.com/") for url in sampled)


# ---------------------------------------------------------------------------
# 2. 卡片与链接定位、非 B 站/短标题/多命中/SSRF 跳转拦截
# ---------------------------------------------------------------------------


async def test_card_routing_and_search_ambiguity(tmp_path: Path) -> None:
    llm = FakeLLMClient([])
    search_hits = {"results": []}

    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/wbi/search/type": lambda _req: httpx2.Response(
                200, json={"code": 0, "data": {"result": search_hits["results"]}}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "c"))

    # 非哔哩哔哩卡片 → 提示只支持 B 站
    res_other = await client.digest("[卡片·来源：小红书] 这是一个标题足够长的卡片")
    assert res_other.is_error is False
    assert "哔哩哔哩" in res_other.text

    # 卡片标题过短 → 不搜索直接要链接
    res_short = await client.digest("[卡片·来源：哔哩哔哩] 短标题")
    assert res_short.is_error is False
    assert "贴个 b23.tv 或 BV 号" in res_short.text

    # 搜索只命中部分包含关系，不精确相等 → 要链接
    search_hits["results"] = [{"bvid": SAMPLE_BV, "title": "完全不同的标题包含明日方舟"}]
    res_partial = await client.digest("[卡片·来源：哔哩哔哩] 明日方舟测试标题够长")
    assert "贴个 b23.tv 或 BV 号" in res_partial.text

    # 多条完全相等的标题 → 放弃猜测，直接要链接
    search_hits["results"] = [
        {"bvid": SAMPLE_BV, "title": '<em class="keyword">降噪耳机</em>推荐评测'},
        {"bvid": "BV1yy411c7mD", "title": "降噪耳机推荐评测"},
    ]
    res_dup = await client.digest("[卡片·来源：哔哩哔哩] 降噪耳机推荐评测")
    assert "贴个 b23.tv 或 BV 号" in res_dup.text
    assert llm.call_count == 0


async def test_b23_redirect_ssrf_blocked_and_valid_followed(tmp_path: Path) -> None:
    llm = FakeLLMClient([text_response("视频总结内容")])
    http = _make_mock_client(
        {
            "https://b23.tv/evil": lambda _req: httpx2.Response(302, headers={"Location": "http://127.0.0.1:8080/BV1xx411c7mD"}),
            "https://b23.tv/good": lambda _req: httpx2.Response(
                302, headers={"Location": f"https://www.bilibili.com/video/{SAMPLE_BV}?p=2"}
            ),
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(
                200,
                json=_view_payload(
                    pages=[
                        {"cid": 1001, "part": "P1", "duration": 60},
                        {"cid": 2002, "part": "P2", "duration": 90},
                    ]
                ),
            ),
            "https://api.bilibili.com/x/player/playurl": lambda req: httpx2.Response(
                200,
                json={
                    "code": 0,
                    "data": {"durl": [{"url": "https://upos.bilivideo.com/p2.mp4", "size": 128}]},
                },
            )
            if "cid=2002" in str(req.url)
            else httpx2.Response(404),
            "https://upos.bilivideo.com/p2.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4bytes", headers={"content-type": "video/mp4"}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "c"))

    blocked = await client.digest("https://b23.tv/evil")
    assert blocked.is_error is True
    assert "白名单" in blocked.text

    ok = await client.digest("https://b23.tv/good")
    assert ok.is_error is False
    assert "第 2 / 2 P" in ok.text
    assert UNTRUSTED_HEAD in ok.text
    assert UNTRUSTED_TAIL in ok.text
    assert llm.efforts_seen == [EffortProfile(reasoning_effort="low")]


async def test_search_exact_match_adds_origin_note(tmp_path: Path) -> None:
    llm = FakeLLMClient([text_response("核心总结")])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/wbi/search/type": lambda _req: httpx2.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "result": [
                            {"bvid": SAMPLE_BV, "title": '<em class="keyword">明日方舟</em>周年前瞻总结'},
                        ]
                    },
                },
            ),
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(200, json=_view_payload()),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": 64}]}},
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4", headers={"content-type": "video/mp4"}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "c"))
    res = await client.digest("[卡片·来源：哔哩哔哩] 明日方舟周年前瞻总结")
    assert res.is_error is False
    assert "标题精确检索" in res.text
    assert "可能命中" in res.text


async def test_real_qq_card_text_with_preview_and_source_logo(tmp_path: Path) -> None:
    """真实群聊 QQ 小程序卡片自带 preview / source_logo 外链，不能被误判为非法入口 URL。"""
    real_card = (
        "[卡片消息] 小程序\n"
        "摘要: [QQ小程序]为什么我不建议P5轻易使用降噪耳机\n"
        "preview: https://qq.ugcimg.cn/v1/lh69jjja8j7u3tjcbf7kf158rtrpse0ef757ann92cts2sf/e9vf2tsqr6j29hl2kodb3vahlc\n"
        "source: 哔哩哔哩\n"
        "source_logo: https://open.gtimg.cn/open/app_icon/00/95/17/76/100951776_100_m.png?t=1796867958\n"
        "title: 为什么我不建议P5轻易使用降噪耳机"
    )
    parsed = parse_qq_card_text(real_card)
    assert parsed == {
        "source": "哔哩哔哩",
        "title": "为什么我不建议P5轻易使用降噪耳机",
        "jump_url": "",
    }

    llm = FakeLLMClient([text_response("核心总结")])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/wbi/search/type": lambda _req: httpx2.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "result": [
                            {"bvid": SAMPLE_BV, "title": '<em class="keyword">为什么我不建议P5轻易使用降噪耳机</em>'},
                        ]
                    },
                },
            ),
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(
                200, json=_view_payload(title="为什么我不建议P5轻易使用降噪耳机")
            ),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": 64}]}},
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4", headers={"content-type": "video/mp4"}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "qqcard"))
    res = await client.digest(real_card)
    assert res.is_error is False
    assert "核心总结" in res.text


async def test_search_v_voucher_and_jump_url_card_routing(tmp_path: Path) -> None:
    llm = FakeLLMClient([text_response("B站图文跳转总结")])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/wbi/search/type": lambda _req: httpx2.Response(
                200, json={"code": 0, "data": {"v_voucher": "voucher_xxx"}}
            ),
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(200, json=_view_payload()),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": 64}]}},
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4", headers={"content-type": "video/mp4"}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "voucher"))

    voucher = await client.digest("[卡片·来源：哔哩哔哩] 为什么我不建议P5轻易使用降噪耳机")
    assert voucher.is_error is True
    assert "风控" in voucher.text

    music_card = (
        "[卡片消息] 图文H5\n"
        "摘要: [分享]あの夏に咲け\n"
        "jump_url: https://y.music.163.com/m/song?id=487527981\n"
        "tag: 网易云音乐\n"
        "title: あの夏に咲け"
    )
    non_bili = await client.digest(music_card)
    assert non_bili.is_error is False
    assert "只支持解析 B 站" in non_bili.text

    ssrf_card = (
        "[卡片消息] 图文H5\n"
        "jump_url: http://127.0.0.1:9000/secret\n"
        "tag: 哔哩哔哩\n"
        "title: 测试本地跳转"
    )
    ssrf = await client.digest(ssrf_card)
    assert ssrf.is_error is True
    assert "白名单" in ssrf.text

    bili_jump_card = (
        "[卡片消息] 图文H5\n"
        f"jump_url: https://www.bilibili.com/video/{SAMPLE_BV}\n"
        "tag: 哔哩哔哩\n"
        "title: 测试图文卡片直跳"
    )
    ok_jump = await client.digest(bili_jump_card)
    assert ok_jump.is_error is False
    assert "B站图文跳转总结" in ok_jump.text


def test_quoted_real_qq_card_strips_noisy_urls_before_truncation() -> None:
    long_title = "《赛博朋克:边缘配送》" + "这是一段非常长的测试视频标题用来验证不会被preview和source_logo挤掉"
    long_preview = "https://qq.ugcimg.cn/v1/" + "a" * 220
    long_logo = "https://open.gtimg.cn/open/app_icon/00/95/17/76/" + "b" * 80
    card_content = (
        "[卡片消息] 小程序\n"
        f"摘要: [QQ小程序]{long_title}\n"
        f"preview: {long_preview}\n"
        "source: 哔哩哔哩\n"
        f"source_logo: {long_logo}\n"
        f"title: {long_title}"
    )
    data = SimpleNamespace(
        message={
            "content": "省流",
            "msg_elements": [{"message_type": 103, "content": card_content}],
        },
        image=[],
    )
    quoted_text, _, _, _ = parse_quoted(data)
    assert "source: 哔哩哔哩" in quoted_text
    assert f"title: {long_title}" in quoted_text
    assert "preview:" not in quoted_text
    assert "source_logo:" not in quoted_text


# ---------------------------------------------------------------------------
# 3. 三档选档（视频 / 音频 / 抽帧）、边界与流式限额中断
# ---------------------------------------------------------------------------


async def test_tier_selection_boundaries_and_streaming_abort(tmp_path: Path) -> None:
    cfg = VideoConfig(max_duration_s=100, inline_max_bytes=100_000, audio_max_bytes=100_000)
    assert estimate_stream_bytes(64_000, 60) == 480_000

    # 1) durl.size 刚好等于 inline_max_bytes → 视频档；超 1 字节 → 退回音频档
    llm = FakeLLMClient([text_response("视频档回答"), text_response("音频档回答")])
    durl_size = {"value": 100_000}
    audio_bw = {"value": 4_000}  # 4000 bps * 100s / 8 = 50000B <= 100000B
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(
                200, json=_view_payload(duration=100)
            ),
            "https://api.bilibili.com/x/player/playurl": lambda req: (
                httpx2.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": durl_size["value"]}]},
                    },
                )
                if req.url.params.get("fnval") == "1"
                else httpx2.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "dash": {
                                "audio": [
                                    {"bandwidth": 128000, "baseUrl": "https://upos.bilivideo.com/hi.m4a"},
                                    {"bandwidth": audio_bw["value"], "baseUrl": "https://upos.bilivideo.com/lo.m4a"},
                                ]
                            }
                        },
                    },
                )
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"a" * 100_000, headers={"content-type": "video/mp4"}
            ),
            "https://upos.bilivideo.com/lo.m4a": lambda _req: httpx2.Response(
                200, content=b"b" * 200, headers={"content-type": "audio/mp4"}
            ),
        }
    )
    cache = VideoCache(tmp_path / "cache1")
    client = VideoDigestClient(cfg, lambda: llm, http_client=http, cache=cache)

    r_video = await client.digest(SAMPLE_BV)
    assert "视频理解" in r_video.text
    assert llm.messages_seen[0][0].images[0].startswith("data:video/mp4;base64,")

    # 换新 BV，把 durl.size 设为 100_001（超 1 字节）→ 退回最低码率音频档
    durl_size["value"] = 100_001
    r_audio = await client.digest("BV1zz411c7mD")
    assert "音频理解" in r_audio.text
    assert llm.messages_seen[1][0].images[0].startswith("data:audio/mp4;base64,")


async def test_audio_over_limit_falls_back_to_sprite_frames(tmp_path: Path) -> None:
    # 时长超 max_duration_s 且音频预估超 audio_max_bytes → 退回雪碧图抽帧档
    cfg = VideoConfig(max_duration_s=100, inline_max_bytes=100_000, audio_max_bytes=100_000)
    llm = FakeLLMClient([text_response("抽帧概览")])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(
                200, json=_view_payload(duration=3600)
            ),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={
                    "code": 0,
                    "data": {"dash": {"audio": [{"bandwidth": 64000, "baseUrl": "https://upos.bilivideo.com/a.m4a"}]}},
                },
            ),
            "https://api.bilibili.com/x/player/videoshot": lambda _req: httpx2.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "img_x_len": 10,
                        "img_y_len": 10,
                        "index": [5, 25, 45, 65],
                        "image": [f"//i0.hdslb.com/shot/{i}.jpg" for i in range(5)],
                    },
                },
            ),
            "https://i0.hdslb.com/shot/": lambda _req: httpx2.Response(
                200, content=b"jpgdata", headers={"content-type": "image/jpeg"}
            ),
        }
    )
    client = VideoDigestClient(cfg, lambda: llm, http_client=http, cache=VideoCache(tmp_path / "cache2"))
    res = await client.digest(SAMPLE_BV)
    assert res.is_error is False
    assert "抽帧概览" in res.text
    msg = llm.messages_seen[0][0]
    assert len(msg.images) == 3  # 最多 3 张雪碧图
    assert "10 列 × 10 行" in msg.content
    assert "[5, 25, 45, 65]" in msg.content


async def test_streaming_aborts_over_limit_without_truncating(tmp_path: Path) -> None:
    cfg = VideoConfig(max_duration_s=600, inline_max_bytes=100_000, audio_max_bytes=100_000)
    llm = FakeLLMClient([])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(
                200, json=_view_payload(duration=30)
            ),
            "https://api.bilibili.com/x/player/playurl": lambda req: (
                httpx2.Response(
                    200,
                    json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/big.mp4", "size": 0}]}},
                )
                if req.url.params.get("fnval") == "1"
                else httpx2.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"dash": {"audio": [{"bandwidth": 16, "baseUrl": "https://upos.bilivideo.com/big.m4a"}]}},
                    },
                )
            ),
            # 没有 content-length，但实际流式返回超过 100_000 字节
            "https://upos.bilivideo.com/big": lambda _req: httpx2.Response(
                200, content=b"x" * 120_000, headers={"content-type": "video/mp4"}
            ),
            "https://api.bilibili.com/x/player/videoshot": lambda _req: httpx2.Response(
                200, json={"code": 0, "data": {"image": []}}
            ),
        }
    )
    client = VideoDigestClient(cfg, lambda: llm, http_client=http, cache=VideoCache(tmp_path / "cache3"))
    res = await client.digest(SAMPLE_BV)
    assert res.is_error is False
    assert "仅能提供元数据" in res.text
    assert llm.call_count == 0


async def test_restricted_playurl_returns_metadata_only(tmp_path: Path) -> None:
    llm = FakeLLMClient([])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(
                200, json=_view_payload(title="充电专属视频", duration=180)
            ),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200, json={"code": -10403, "message": "大会员专享"}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "cache4"))
    res = await client.digest(SAMPLE_BV)
    assert res.is_error is False
    assert "充电专属视频" in res.text
    assert "仅能提供以上元数据" in res.text
    assert llm.call_count == 0


# ---------------------------------------------------------------------------
# 4. 缓存分槽、LRU、并发 single-flight 与 ContextVar 隔离
# ---------------------------------------------------------------------------


async def test_cache_slots_lru_and_single_flight(tmp_path: Path) -> None:
    cache_dir = tmp_path / "vcache"
    cache = VideoCache(cache_dir)
    ref = VideoRef(SAMPLE_BV, 1, 1, 1001, "标题", 60, "UP", "", "link")

    # 音频槽不能冒充 visual 需求
    cache.put(SAMPLE_BV, 1, "audio", "audio-summary", ref=ref, ttl_s=3600, max_entries=2)
    assert cache.get(SAMPLE_BV, 1, "summary", ttl_s=3600) == "audio-summary"
    assert cache.get(SAMPLE_BV, 1, "visual", ttl_s=3600) is None

    # LRU 淘汰最久未命中条目
    p1 = cache_dir / f"{SAMPLE_BV}.json"
    os.utime(p1, (1000, 1000))
    ref2 = VideoRef("BV1ab411c7mD", 1, 1, 1002, "标题2", 60, "UP", "", "link")
    cache.put("BV1ab411c7mD", 1, "video", "v2", ref=ref2, ttl_s=3600, max_entries=2)
    os.utime(cache_dir / "BV1ab411c7mD.json", (2000, 2000))
    ref3 = VideoRef("BV1cd411c7mD", 1, 1, 1003, "标题3", 60, "UP", "", "link")
    cache.put("BV1cd411c7mD", 1, "video", "v3", ref=ref3, ttl_s=3600, max_entries=2)
    assert not p1.exists()
    assert (cache_dir / "BV1cd411c7mD.json").exists()

    # 并发 single-flight：同一 BV 同时请求两次，只跑一次下载与模型调用
    llm_calls = 0

    class _SlowLLM(FakeLLMClient):
        async def complete(self, messages, tools, *, timeout_s, effort=None):
            nonlocal llm_calls
            llm_calls += 1
            await asyncio.sleep(0.05)
            return text_response("并发一次完成")

    http_calls: list[str] = []
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(200, json=_view_payload()),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": 32}]}},
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4", headers={"content-type": "video/mp4"}
            ),
        },
        calls=http_calls,
    )
    client = VideoDigestClient(VideoConfig(), lambda: _SlowLLM(), http_client=http, cache=VideoCache(tmp_path / "sf"))
    r1, r2 = await asyncio.gather(client.digest(SAMPLE_BV), client.digest(SAMPLE_BV))
    assert r1.text == r2.text
    assert llm_calls == 1


async def test_session_turn_cap_isolated_across_concurrent_runs(tmp_path: Path) -> None:
    llm = FakeLLMClient([text_response("任务A"), text_response("任务B")])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(200, json=_view_payload()),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": 32}]}},
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4", headers={"content-type": "video/mp4"}
            ),
        }
    )
    client = VideoDigestClient(
        VideoConfig(max_per_turn=1),
        lambda: llm,
        http_client=http,
        cache=VideoCache(tmp_path / "turn"),
    )
    session = VideoToolSession(VideoConfig(max_per_turn=1), lambda: llm, client=client)

    async def one_turn(group_id: str, bvid: str) -> tuple[Any, Any]:
        with tool_call_scope("group", group_id, user_id="u1"):
            session.begin_run()
            first = await session.call("video_digest", {"target": bvid}, timeout_s=10)
            second = await session.call("video_digest", {"target": bvid}, timeout_s=10)
            return first, second

    (a1, a2), (b1, b2) = await asyncio.gather(one_turn("g1", SAMPLE_BV), one_turn("g2", "BV1zz411c7mD"))
    assert not a1.is_error and a2.is_error
    assert not b1.is_error and b2.is_error


# ---------------------------------------------------------------------------
# 5. QQ 卡片提取、工具注册表、kb_ok 与解耦守卫
# ---------------------------------------------------------------------------


def test_standalone_and_quoted_card_extraction() -> None:
    standalone = SimpleNamespace(
        text="",
        is_at=False,
        is_direct=False,
        is_self=False,
        guild_id="",
        channel_id="g1",
        user_id="u1",
        nickname="博士",
        image=[],
        message={"content": "", "ark_data": {"source": "哔哩哔哩", "fields": {"title": "明日方舟新干员测评"}}},
    )
    trig = classify(standalone, BotConfig(), None)
    assert trig == TRIGGER_IGNORE  # 未开旁听时进不来
    from stellar.config import AmbientConfig

    trig_ambient = classify(standalone, BotConfig(), AmbientConfig(enabled=True))
    assert trig_ambient == TRIGGER_AMBIENT
    ctx = build_context(standalone, BotConfig(), trig_ambient)
    assert ctx is not None
    assert ctx.text == "[卡片·来源：哔哩哔哩] 明日方舟新干员测评"

    quoted_card = SimpleNamespace(
        text="这视频讲啥的",
        is_at=True,
        is_direct=False,
        is_self=False,
        guild_id="",
        channel_id="g1",
        user_id="u1",
        nickname="博士",
        image=[],
        message={
            "content": "这视频讲啥的",
            "msg_elements": [
                {
                    "message_type": 103,
                    "author": {"username": "群友"},
                    "ark_data": {"meta": {"detail_1": {"title": "哔哩哔哩", "desc": "集成战略攻略"}}},
                }
            ],
        },
    )
    ctx_q = build_context(quoted_card, BotConfig(), TRIGGER_MENTION)
    assert ctx_q is not None
    assert "[卡片·来源：哔哩哔哩] 集成战略攻略" in ctx_q.quoted_text


async def test_disabled_session_and_builtin_kb_ok_guard() -> None:
    llm = FakeLLMClient([text_response("ok")])
    disabled = VideoToolSession(VideoConfig(enabled=False), lambda: llm)
    assert await disabled.list_tools() == []

    # 仅有 video 内置工具、没有外部 MCP 时，kb_ok 必须仍为 False
    assert VIDEO_TOOL_SERVER in BUILTIN_TOOL_SERVERS
    enabled = VideoToolSession(VideoConfig(enabled=True), lambda: llm)
    provider = CompositeToolProvider(FakeToolProvider([FakeToolSession("amiya", [])]), [enabled])
    agent = Agent(
        llm=llm,
        provider=provider,
        prompt=PromptBuilder(BehaviorConfig(), None),
        cfg=AgentConfig(),
        llm_cfg=LLMConfig(),
    )
    result = await agent.run(session_key="group:g1:u1", user_text="你好", history=[])
    assert result.kb_ok is False


async def test_decoupling_guard_on_llm_error_and_imports(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # 1) 注入任何媒体都抛 LLMError 的假客户端：只调用 1 次、不重试不降档、记 1 条 warning、返回 is_error=True
    llm = FakeLLMClient([LLMError("400 unsupported media")])
    http = _make_mock_client(
        {
            "https://api.bilibili.com/x/web-interface/view": lambda _req: httpx2.Response(200, json=_view_payload()),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": 32}]}},
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4", headers={"content-type": "video/mp4"}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "err"))
    session = VideoToolSession(VideoConfig(), lambda: llm, client=client)

    with caplog.at_level(logging.WARNING, logger="stellar"), tool_call_scope("group", "g1", user_id="u1"):
        res = await session.call("video_digest", {"target": SAMPLE_BV}, timeout_s=15)

    assert res.is_error is True
    assert "不能理解" in res.text
    assert llm.call_count == 1
    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert len(warnings) == 1

    # 2) AST import 守卫：video.py 严禁 import 具体客户端/Agent/框架
    src = Path(__file__).resolve().parents[1] / "src" / "stellar" / "integrations" / "video.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    forbidden = ("stellar.integrations.llm", "stellar.integrations.gemini", "stellar.agent", "amiyabot", "PIL")
    assert not any(mod == bad or mod.startswith(f"{bad}.") for mod in imported for bad in forbidden)


def test_video_config_has_no_model_fields_and_warns_timeout(caplog: pytest.LogCaptureFixture) -> None:
    from stellar.config.loader import check_group_behavior

    fields = set(VideoConfig.model_fields)
    assert "profile" in fields
    assert not (fields & {"model", "api_key", "vision_model", "provider"})

    with caplog.at_level(logging.WARNING, logger="stellar"):
        bad = check_group_behavior(
            BehaviorConfig(agent=AgentConfig(total_timeout_s=30), video=VideoConfig(enabled=True, timeout_s=60)),
            quiet=False,
        )
    assert bad == []
    assert any("video.timeout_s" in rec.message for rec in caplog.records)


async def test_bili2233_multi_hop_av_link_and_trailing_tag_match(tmp_path: Path) -> None:
    assert extract_aid_and_part("https://www.bilibili.com/video/av170001?p=2") == (170001, 2)
    assert normalize_title(
        "《赛博朋克:边缘配送》小子，你太依赖使俺胃舒坦了【AI整活放映厅】",
        strip_trailing_tag=True,
    ) == "《赛博朋克:边缘配送》小子,你太依赖使俺胃舒坦了"

    llm = FakeLLMClient([text_response("av号总结"), text_response("活动标签总结")])
    http = _make_mock_client(
        {
            "https://bili2233.cn/hop1": lambda _req: httpx2.Response(
                302, headers={"Location": "https://b23.tv/hop2"}
            ),
            "https://b23.tv/hop2": lambda _req: httpx2.Response(
                302, headers={"Location": "https://www.bilibili.com/video/av170001?p=2"}
            ),
            "https://b23.tv/badhop": lambda _req: httpx2.Response(
                302, headers={"Location": "https://bili2233.cn/badhop2"}
            ),
            "https://bili2233.cn/badhop2": lambda _req: httpx2.Response(
                302, headers={"Location": "http://127.0.0.1:8080/evil"}
            ),
            "https://api.bilibili.com/x/web-interface/wbi/search/type": lambda _req: httpx2.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "result": [
                            {
                                "bvid": SAMPLE_BV,
                                "title": (
                                    '《<em class="keyword">赛博朋克</em>:边缘配送》'
                                    "小子，你太依赖使俺胃舒坦了【AI整活放映厅】"
                                ),
                            }
                        ]
                    },
                },
            ),
            "https://api.bilibili.com/x/web-interface/view": lambda req: httpx2.Response(
                200,
                json=_view_payload(
                    bvid=SAMPLE_BV,
                    pages=[
                        {"cid": 1001, "part": "P1", "duration": 60},
                        {"cid": 2002, "part": "P2", "duration": 80},
                    ],
                ),
            ),
            "https://api.bilibili.com/x/player/playurl": lambda _req: httpx2.Response(
                200,
                json={"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/v.mp4", "size": 64}]}},
            ),
            "https://upos.bilivideo.com/v.mp4": lambda _req: httpx2.Response(
                200, content=b"mp4", headers={"content-type": "video/mp4"}
            ),
        }
    )
    client = VideoDigestClient(VideoConfig(), lambda: llm, http_client=http, cache=VideoCache(tmp_path / "m"))

    res_av = await client.digest("https://bili2233.cn/hop1")
    assert res_av.is_error is False
    assert "第 2 / 2 P" in res_av.text
    assert "av号总结" in res_av.text

    res_bad = await client.digest("https://b23.tv/badhop")
    assert res_bad.is_error is True
    assert "白名单" in res_bad.text

    res_tag = await client.digest(
        "[卡片消息] 小程序\nsource: 哔哩哔哩\ntitle: 《赛博朋克:边缘配送》小子，你太依赖使俺胃舒坦了"
    )
    assert res_tag.is_error is False
    assert "活动标签总结" in res_tag.text


def test_qq_direct_and_quoted_video_extraction() -> None:
    qq_vurl = "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=EhQ1234567890&rkey=xyz"
    assert is_direct_video_url(qq_vurl) is True
    assert direct_video_cache_key(qq_vurl).startswith("qq_")

    standalone = SimpleNamespace(
        text="",
        video=qq_vurl,
        is_at=False,
        is_direct=False,
        is_self=False,
        guild_id="",
        channel_id="g1",
        user_id="u1",
        nickname="群友",
        image=[],
        message={"content": "", "attachments": [{"content_type": "video/mp4", "url": qq_vurl}]},
    )
    assert extract_video_urls(standalone) == [qq_vurl]
    from stellar.config import AmbientConfig

    trig = classify(standalone, BotConfig(), AmbientConfig(enabled=True))
    assert trig == TRIGGER_AMBIENT
    ctx = build_context(standalone, BotConfig(), trig)
    assert ctx is not None
    assert f"[视频附件] {qq_vurl}" in ctx.text

    quoted = SimpleNamespace(
        message={
            "content": "省流",
            "msg_elements": [
                {
                    "message_type": 103,
                    "content": "甲" * 300,
                    "attachments": [{"content_type": "video/mp4", "url": qq_vurl}],
                }
            ],
        },
        image=[],
    )
    qtext, qimages, _, _ = parse_quoted(quoted)
    assert qimages == []
    assert f"[视频附件] {qq_vurl}" in qtext


async def test_direct_qq_video_digest_cache_and_limits(tmp_path: Path) -> None:
    qq_vurl = "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=EhQabc&rkey=1"
    qq_big = "https://njc-download.ftn.qq.com/ftn_handler/abc?fileid=big"
    seen_referer: list[str] = []

    def _qq_ok(req: httpx2.Request) -> httpx2.Response:
        seen_referer.append(req.headers.get("referer", ""))
        return httpx2.Response(200, content=b"mp4data", headers={"content-type": "video/mp4"})

    llm = FakeLLMClient([text_response("直发视频讲了一件事")])
    http = _make_mock_client(
        {
            "https://multimedia.nt.qq.com.cn/download": _qq_ok,
            "https://njc-download.ftn.qq.com/ftn_handler": lambda _req: httpx2.Response(
                200, content=b"x" * 150_000, headers={"content-type": "video/mp4"}
            ),
        }
    )
    cfg = VideoConfig(inline_max_bytes=100_000)
    client = VideoDigestClient(cfg, lambda: llm, http_client=http, cache=VideoCache(tmp_path / "qqv"))

    res1 = await client.digest(f"[视频附件] {qq_vurl}")
    assert res1.is_error is False
    assert "直发视频讲了一件事" in res1.text
    assert seen_referer == [""]  # QQ 下载不带 B 站 Referer

    # 缓存命中不重下不重调
    res2 = await client.digest(qq_vurl)
    assert res2.text == res1.text
    assert llm.call_count == 1

    # 超大直发视频返回可读提示
    res_big = await client.digest(qq_big)
    assert res_big.is_error is False
    assert "超过大小上限" in res_big.text

    # 非白名单直链拒绝
    res_evil = await client.digest("https://evil.example.com/a.mp4")
    assert res_evil.is_error is True
    assert "白名单" in res_evil.text


async def test_build_video_llm_profile_selection() -> None:
    base = Settings(
        secrets=Secrets(qq_appid="1", qq_client_secret="sec"),
        behavior=BehaviorConfig(
            llm=LLMConfig(api_key="k1", model="deepseek-flash"),
            video=VideoConfig(profile=""),
        ),
        profiles=ProfilesSection(
            items=[
                LLMProfile(
                    id="p3",
                    name="AstraFlow",
                    llm=LLMConfig(provider="gemini", api_key="k2", model="gemini-3.8-flash"),
                )
            ]
        ),
    )
    assert _build_video_llm(base) is None

    with_profile = Settings(
        secrets=base.secrets,
        behavior=BehaviorConfig(llm=base.behavior.llm, video=VideoConfig(profile="p3")),
        profiles=base.profiles,
    )
    client = _build_video_llm(with_profile)
    assert client is not None
    assert client.model == "gemini-3.8-flash"
    await client.aclose()

    missing = Settings(
        secrets=base.secrets,
        behavior=BehaviorConfig(llm=base.behavior.llm, video=VideoConfig(profile="ghost")),
        profiles=base.profiles,
    )
    assert _build_video_llm(missing) is None


@pytest.mark.integration
async def test_bilibili_live_smoke() -> None:
    """真实联网冒烟：验证四个公开接口可达且关键字段非空。"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.bilibili.com",
    }
    async with httpx2.AsyncClient(headers=headers, timeout=15.0) as http:
        view = (await http.get("https://api.bilibili.com/x/web-interface/view", params={"bvid": SAMPLE_BV})).json()
        assert view["code"] == 0 and view["data"]["cid"]
        cid = view["data"]["cid"]
        play = (
            await http.get(
                "https://api.bilibili.com/x/player/playurl",
                params={"bvid": SAMPLE_BV, "cid": cid, "qn": 32, "fnval": 1, "platform": "html5"},
            )
        ).json()
        assert play["code"] == 0 and play["data"]["durl"]
        shot = (
            await http.get(
                "https://api.bilibili.com/x/player/videoshot",
                params={"bvid": SAMPLE_BV, "cid": cid, "index": 1},
            )
        ).json()
        assert shot["code"] == 0
        search = (
            await http.get(
                "https://api.bilibili.com/x/web-interface/wbi/search/type",
                params={"search_type": "video", "keyword": "明日方舟"},
            )
        ).json()
        assert search["code"] in (0, -412)
