"""群聊图片代理：把 QQ 图床的图取回来，再以同源响应交给控制台页面。

为什么需要它：群消息里的图是 QQ 的 CDN 链接，带防盗链（浏览器直连常见 403），
而且原生链接常是 ``http://``——控制台线上走 https，浏览器会按混合内容直接拦掉。
服务端带上合适的 Referer / UA 取一次，页面只认同源地址，这两个问题一起消掉。

边界（这是唯一一个「页面让服务端去取任意 URL」的入口）：

- **只允许 QQ 图床域名**，不做开放代理；
- **不跟随跳转**：3xx 一律当失败，避免被引到别的主机；
- 只接受 ``image/*``、限制 :data:`MAX_BYTES`、带超时；
- 失败只记 host 与错误类型，不把带签名的完整 URL 写进日志。
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus

from stellar.core.logging import get_logger

_log = get_logger(stage="webui")

# 群消息图片实际出现的域：gchat.qpic.cn、multimedia.nt.qq.com.cn 等
ALLOWED_SUFFIXES = ("qpic.cn", "qq.com", "qq.com.cn", "gtimg.cn")
MAX_BYTES = 8 * 1024 * 1024
TIMEOUT_S = 6.0
# 有些图床按 Referer 判断来源；伪装成 QQ 网页端比空 Referer 更容易过
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止跳转：代理只认初始 URL 的主机，跳走就不再属于白名单。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _allowed(host: str) -> bool:
    """主机是否属于 QQ 图床（按后缀匹配，允许子域）。"""
    name = (host or "").lower().rstrip(".")
    return any(name == suffix or name.endswith("." + suffix) for suffix in ALLOWED_SUFFIXES)


def fetch_image(raw: str) -> tuple[int, bytes, str]:
    """取一张图，返回 ``(状态码, 字节, Content-Type)``；失败时字节为空。

    任何异常都翻译成状态码，不向上抛——控制台展示失败不该变成 500。
    """
    text = (raw or "").strip()
    if not text:
        return HTTPStatus.BAD_REQUEST, b"", ""
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return HTTPStatus.BAD_REQUEST, b"", ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return HTTPStatus.BAD_REQUEST, b"", ""
    if parsed.username or parsed.password:
        return HTTPStatus.BAD_REQUEST, b"", ""
    if not _allowed(parsed.hostname):
        return HTTPStatus.FORBIDDEN, b"", ""
    if parsed.port not in (None, 80, 443):
        return HTTPStatus.FORBIDDEN, b"", ""

    request = urllib.request.Request(
        text,
        headers={
            "User-Agent": _UA,
            "Referer": "https://q.qq.com/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        },
    )
    try:
        with _opener.open(request, timeout=TIMEOUT_S) as response:
            mime = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if not mime.startswith("image/"):
                return HTTPStatus.UNSUPPORTED_MEDIA_TYPE, b"", ""
            size = response.headers.get("Content-Length")
            if size and str(size).isdigit() and int(size) > MAX_BYTES:
                return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, b"", ""
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        _log.debug(f"chat image http error host={parsed.hostname} status={exc.code}")
        return HTTPStatus.BAD_GATEWAY, b"", ""
    except Exception as exc:  # 展层失败一律降级
        _log.debug(f"chat image failed host={parsed.hostname} err={type(exc).__name__}: {exc}")
        return HTTPStatus.BAD_GATEWAY, b"", ""
    if len(body) > MAX_BYTES:
        return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, b"", ""
    if not body:
        return HTTPStatus.BAD_GATEWAY, b"", ""
    return HTTPStatus.OK, body, mime


__all__ = ["ALLOWED_SUFFIXES", "MAX_BYTES", "fetch_image"]
