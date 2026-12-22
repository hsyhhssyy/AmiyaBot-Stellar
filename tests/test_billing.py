from datetime import datetime
from decimal import Decimal

import pytest

from stellar.core.billing import (
    BILLING_TZ,
    BillingMeter,
    BillingStore,
    billing_scope,
    json_usage,
    model_price,
    session_scope,
)
from stellar.integrations.billing import BillingToolSession


def test_price_snapshot_and_scope(tmp_path):
    store = BillingStore(tmp_path)
    meter = BillingMeter(store, "deepseek", "secret-example", "https://api.deepseek.com", {
        "billing_cache_hit": 1, "billing_cache_miss": 2, "billing_output": 3,
    })
    with billing_scope("group", "a", "answer"), meter.attempt("deepseek-flash") as call:
        call.finish(usage={"prompt_tokens": 1000, "cache_hit_tokens": 500, "completion_tokens": 100})
    with billing_scope("group", "b", "answer"), meter.attempt("deepseek-flash"):
        pass
    result = store.query(group_by="key_scope")
    assert result["requests"] == 2 and result["unknown"] == 1
    assert Decimal(result["cost"]) == Decimal("0.0018")
    assert Decimal(store.scope_total("group", "a", "", "")) == Decimal("0.0018")
    assert store.scope_total("direct", "a", "", "") == "0"
    assert "secret-example" not in "".join(path.read_text() for path in tmp_path.glob("*.jsonl"))
    assert store.query(group_by="key")["total"] == 1
    assert store.query(group_by="detail")["total"] == 2


def test_group_name_candidates_cover_all_date_range_options(tmp_path):
    store = BillingStore(tmp_path)
    meter = BillingMeter(store, "deepseek", "key", "https://api.deepseek.com", {})
    for channel, channel_id in (("group", "group-a"), ("group", "group-b"), ("direct", "user-a")):
        with billing_scope(channel, channel_id, "answer"), meter.attempt("deepseek-flash"):
            pass

    result = store.query(group_by="day", filters={"channel": "direct"}, limit=1)
    store.close()
    assert result["options"]["channel_id"] == ["group-a", "group-b", "user-a"]
    assert result["group_ids"] == ["group-a", "group-b"]


def test_deepseek_pricing():
    peak = datetime(2026, 12, 3, 10, tzinfo=BILLING_TZ).timestamp()
    offpeak = datetime(2026, 12, 3, 12, tzinfo=BILLING_TZ).timestamp()
    holiday = datetime(2027, 1, 1, 10, tzinfo=BILLING_TZ).timestamp()
    for timestamp, expected in ((peak, "8"), (offpeak, "4"), (holiday, "4")):
        price = model_price("openai", "https://api.deepseek.com/v1", "deepseek-flash", {}, timestamp)
        assert price["output"] == expected
    assert model_price("openai", "https://example.com", "deepseek-flash", {}, peak)["output"] == "0"


def test_json_usage_for_anthropic_and_responses() -> None:
    anth = json_usage(
        {
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 40,
                "cache_creation_input_tokens": 20,
                "output_tokens": 15,
            }
        },
        protocol="anthropic",
    )
    assert anth == {
        "prompt_tokens": 70,
        "cache_hit_tokens": 40,
        "cache_miss_tokens": 30,
        "completion_tokens": 15,
        "total_tokens": 85,
    }

    resp = json_usage(
        {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "input_tokens_details": {"cached_tokens": 25},
                "output_tokens_details": {"reasoning_tokens": 10},
            }
        },
        protocol="responses",
    )
    assert resp == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "cache_hit_tokens": 25,
        "cache_miss_tokens": 75,
        "reasoning_tokens": 10,
    }


@pytest.mark.asyncio
async def test_scoped_query_rejects_other_groups(tmp_path):
    store = BillingStore(tmp_path)
    tool = BillingToolSession(store, lambda: True)
    assert await tool.list_tools() == []
    with billing_scope("group", "a", "answer"):
        assert await tool.list_tools()
        assert (await tool.call("query_expenses", {"group_id": "b"}, timeout_s=1)).is_error
        response = await tool.call("query_expenses", {}, timeout_s=1)
        assert not response.is_error and "¥0" in response.text
    with billing_scope("direct", "a", "answer"):
        assert await tool.list_tools()
    assert session_scope("group:g:user") == ("group", "g")
    assert session_scope("direct:g") == ("direct", "g")
    assert session_scope("direct:unknown") == ("public", "")


def test_manual_prices_and_historical_snapshot(tmp_path):
    store = BillingStore(tmp_path)
    cfg = {"billing_cache_hit": 0, "billing_cache_miss": 10, "billing_output": 20}
    first = BillingMeter(store, "other", "key", "https://example.com", cfg)
    second = BillingMeter(store, "other", "key", "https://example.com", {**cfg, "billing_output": 40})
    with billing_scope("group", "g", "answer"):
        for meter in (first, second):
            with meter.attempt("model") as attempt:
                attempt.finish(usage={"prompt_tokens": 1000, "completion_tokens": 1000})
    rows = store.query(group_by="detail")["items"]
    assert {row["pricing"]["output"] for row in rows} == {"20", "40"}
    assert {Decimal(row["cost"]) for row in rows} == {Decimal("0.03"), Decimal("0.05")}
    assert Decimal(store.scope_total("group", "g", "", "")) == Decimal("0.08")


def test_unpriced_and_truncated_jsonl(tmp_path):
    store = BillingStore(tmp_path)
    meter = BillingMeter(store, "other", "secret", "https://example.com")
    with meter.attempt("m") as call:
        call.finish(usage={"prompt_tokens": 100, "completion_tokens": 10})
    store.flush()
    path = next(tmp_path.glob("*.jsonl"))
    with path.open("a") as stream:
        stream.write('{"broken":')
    with meter.attempt("m") as call:
        call.finish(usage={"prompt_tokens": 100, "completion_tokens": 10})
    result = store.query(group_by="detail")
    assert result["requests"] == 2 and result["unpriced"] == 2
    assert Decimal(result["cost"]) == 0
    store.close()


def test_billing_store_async_writer_flushes_and_closes(tmp_path):
    store = BillingStore(tmp_path)
    meter = BillingMeter(store, "deepseek", "secret", "https://api.deepseek.com")
    for idx in range(5):
        with meter.attempt("deepseek-chat") as call:
            call.finish(usage={"prompt_tokens": 100 + idx, "completion_tokens": 20})
    # rows() 自动 flush 后台写队列
    rows = list(store.rows())
    assert len(rows) == 5
    store.close()
    # close() 后再写入降级直写且仍可查到
    with meter.attempt("deepseek-chat") as call:
        call.finish(usage={"prompt_tokens": 200, "completion_tokens": 10})
    assert len(list(store.rows())) == 6
