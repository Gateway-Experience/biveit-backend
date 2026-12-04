# Intentions: what the agents spend on the model, and the daily limits on it.
#
# Metering: every model call goes through our proxy (model_proxy), so that's where it's counted -- each answer's
# usage (read off the stream as it passes through) becomes one ai_usage row: the tokens, the model, who it's
# charged to (the conversation's user and project), and the IP group it's counted against (the IP of the
# conversation's latest user message -- calls come from the project's container, which isn't the user's address).
#
# Limits: a user may spend AI_DAILY_LIMIT_USD_PER_USER a day (UTC), and so may an IP group (an IPv4 address, or an
# IPv6 /64 -- one customer's block) -- the second catches one person rotating accounts. Spend is always summed
# from the rows and priced at read time (AI_MODEL_PRICES), so nothing is stored as a counter and a price change
# applies at once. The model's answers carry token counts only, so a price is picked here: DeepSeek bills double in its
# peak hours, so a call made then is priced at its model's `peak` prices (AI_PEAK_HOURS). Checked twice:
#   - when the user sends a message (check_daily_limits): over either limit, it's refused -- before a turn starts,
#     so a turn is never cut off halfway through editing the site. A turn already going finishes.
#   - on every model call (check_hard_limits): past AI_HARD_LIMIT_FACTOR times a limit, the proxy refuses it -- a
#     backstop for a turn that runs away, which should practically never trigger.
# The limits, the hard-limit factor, the prices and the peak hours are all system config (ConfigName), with the
# constants as defaults.

import ipaddress
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pydash

from src.constants import (
    AGENT_COMPACTION_DROP_SHARE,
    AGENT_CONTEXT_WINDOW_TOKENS,
    AGENT_NEAR_COMPACTION_SHARE,
    AI_DAILY_LIMIT_USD_PER_IP,
    AI_DAILY_LIMIT_USD_PER_USER,
    AI_HARD_LIMIT_FACTOR,
    AI_MODEL_PRICES,
    AI_PEAK_HOURS,
    AI_UNKNOWN_MODEL_PRICE,
    AI_USAGE_HOURLY_MAX_DAYS,
    AiMessageRole,
    ConfigName,
)
from src.repositories import ai_conversations as ai_conversations_repo
from src.repositories import ai_messages as ai_messages_repo
from src.repositories import ai_usage as ai_usage_repo
from src.services import system_config
from src.utils.common import spawn

_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
# Our token fields as Anthropic's usage objects name them.
_USAGE_FIELDS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}


class AiLimitReached(Exception):
    """A daily AI limit is used up. `scope` is which one (user | ip), `resets_at` when it frees up (the next
    00:00 UTC)."""

    def __init__(self, scope: str, resets_at: datetime):
        super().__init__(f"daily AI limit reached ({scope}), resets at {resets_at.isoformat()}")
        self.scope = scope
        self.resets_at = resets_at


def to_ip_group(ip: str | None) -> str | None:
    """[Pure] The group an IP is counted in: an IPv4 address as is, an IPv6 one as its /64 (a customer usually gets
    a whole /64 and can hop around in it). None for nothing, or something that isn't an IP."""
    try:
        address = ipaddress.ip_address(ip or "")
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        # An IPv4 client seen through an IPv6 socket (::ffff:1.2.3.4) is still that IPv4 address.
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network(f"{address}/64", strict=False))
    return str(address)


def read_usage(body: bytes) -> dict | None:
    """[Pure] A model answer's usage -- {model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens}
    -- from its whole body, streamed (server-sent events) or not (one JSON). Streamed, message_start carries the
    model and the input side, and message_delta the final counts, which win. None when there's none (an error,
    a cut-off stream before message_start)."""
    text = body.decode(errors="replace")
    stream_events = [
        event
        for line in text.splitlines()
        if line.startswith("data:")
        for event in [_parse_json(line.removeprefix("data:").strip())]
        if isinstance(event, dict)
    ]
    if stream_events:
        start = pydash.find(stream_events, {"type": "message_start"}) or {}
        deltas = [event.get("usage") or {} for event in stream_events if event.get("type") == "message_delta"]
        model = pydash.get(start, "message.model")
        usage = pydash.assign({}, pydash.get(start, "message.usage") or {}, *deltas)
    else:
        whole = _parse_json(text)
        model = pydash.get(whole, "model")
        usage = pydash.get(whole, "usage") or {}
    if not model or not usage:
        return None
    return {"model": model, **{ours: int(usage.get(theirs) or 0) for ours, theirs in _USAGE_FIELDS.items()}}


def to_cost_usd(totals: list[dict], pricing: dict) -> float:
    """[Pure] What token totals cost (ai_usage_repo's rows: per model and UTC hour of the week, utc_weekday +
    utc_hour), at `pricing` (_get_pricing's shape: {prices, unknown_model_price, peak_hours}). Each model goes at the
    longest price key its name starts with, else at unknown_model_price; within that, at its `peak` prices for a row
    in the peak hours, its plain ones otherwise. A row without its hour is priced off-peak."""
    return sum(
        (row[field] or 0) * price[field.removesuffix("_tokens")] / 1_000_000
        for row in totals
        for model_price in [_find_price(row["model"], pricing["prices"], pricing["unknown_model_price"])]
        for price in [model_price.get("peak", model_price) if _is_peak(row, pricing["peak_hours"]) else model_price]
        for field in _TOKEN_FIELDS
    )


def _is_peak(row: dict, peak_hours: dict) -> bool:
    """[Pure] Whether a row's hour (utc_weekday: ISO, Monday = 1; utc_hour) is a peak one (AI_PEAK_HOURS' shape)."""
    return row.get("utc_weekday") in peak_hours.get("weekdays", []) and row.get("utc_hour") in peak_hours.get(
        "hours", []
    )


async def meter_model_stream(conversation_id: int, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Pass a model answer's chunks straight through, then record its usage (ai_usage) once it's done -- or cut
    off: whatever usage came through is still counted. The recording is spawned, so a closed connection or a db
    hiccup never holds up or breaks the answer."""
    # Kept whole to read the usage at the end: one answer is at most a few MB, and its usage events sit at both
    # ends of it.
    seen: list[bytes] = []
    try:
        async for chunk in chunks:
            seen.append(chunk)  # mutation on purpose: the answer streams through, we keep a copy as it goes
            yield chunk
    finally:
        usage = read_usage(b"".join(seen))
        if usage:
            spawn(record_usage(conversation_id, usage))


async def record_usage(conversation_id: int, usage: dict) -> None:
    """One ai_usage row for a model call made in `conversation_id`, charged to its user and project, counted
    against the IP group of its latest user message. [I/O]"""
    conversation = await ai_conversations_repo.get(conversation_id)
    if conversation is None:
        return
    latest_user_message = await ai_messages_repo.get_latest(conversation_id, AiMessageRole.USER)
    await ai_usage_repo.insert(
        {
            **usage,
            "user_id": conversation["user_id"],
            "project_id": conversation["project_id"],
            "conversation_id": conversation_id,
            "ip_group": to_ip_group(pydash.get(latest_user_message, "meta.client_ip")),
        }
    )


async def check_daily_limits(user_id: int, ip_group: str | None) -> None:
    """Raises AiLimitReached when the user, or their IP group, has used up a daily limit. For the start of a
    turn. [I/O: reads]"""
    await _check_limits(user_id, ip_group, 1)


async def check_hard_limits(conversation_id: int) -> None:
    """Raises AiLimitReached when the conversation's user, or its IP group, is past AI_HARD_LIMIT_FACTOR times a
    daily limit. For every model call: the backstop against a runaway turn. [I/O: reads]"""
    conversation = await ai_conversations_repo.get(conversation_id)
    if conversation is None:
        return
    latest_user_message = await ai_messages_repo.get_latest(conversation_id, AiMessageRole.USER)
    ip_group = to_ip_group(pydash.get(latest_user_message, "meta.client_ip"))
    factor = await _get_number(ConfigName.AI_HARD_LIMIT_FACTOR, AI_HARD_LIMIT_FACTOR)
    await _check_limits(conversation["user_id"], ip_group, factor)


async def _check_limits(user_id: int, ip_group: str | None, factor: float) -> None:
    """Raises AiLimitReached for the first of the user's / the IP group's daily limits (times `factor`) that
    today's spend has reached."""
    day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    pricing = await _get_pricing()
    user_limit = await _get_number(ConfigName.AI_DAILY_LIMIT_USD_PER_USER, AI_DAILY_LIMIT_USD_PER_USER)
    user_spend = to_cost_usd(await ai_usage_repo.find_totals(day_start, user_id=user_id), pricing)
    if user_spend >= user_limit * factor:
        raise AiLimitReached("user", day_start + timedelta(days=1))
    if ip_group is None:
        return
    ip_limit = await _get_number(ConfigName.AI_DAILY_LIMIT_USD_PER_IP, AI_DAILY_LIMIT_USD_PER_IP)
    ip_spend = to_cost_usd(await ai_usage_repo.find_totals(day_start, ip_group=ip_group), pricing)
    if ip_spend >= ip_limit * factor:
        raise AiLimitReached("ip", day_start + timedelta(days=1))


async def get_cost_report(since: datetime, until: datetime) -> dict:
    """What the agents cost in [since, until), from ai_usage at today's prices (system config):
      total_usd
      users      [{user_id, name, cost_usd, project_count}], costliest first
      projects   [{project_id, name, user_id, user_name, cost_usd}], costliest first
    Original purpose: the admin's AI usage page. [I/O: reads]"""
    pricing = await _get_pricing()
    rows = await ai_usage_repo.find_project_totals(since, until)
    projects = [
        {
            "project_id": project_id,
            "name": project_rows[0]["project_name"],
            "user_id": project_rows[0]["user_id"],
            "user_name": _to_user_name(project_rows[0]),
            "cost_usd": to_cost_usd(project_rows, pricing),
        }
        for project_id, project_rows in pydash.group_by(rows, "project_id").items()
    ]
    users = [
        {
            "user_id": user_id,
            "name": user_projects[0]["user_name"],
            "cost_usd": sum(project["cost_usd"] for project in user_projects),
            "project_count": len(user_projects),
        }
        for user_id, user_projects in pydash.group_by(projects, "user_id").items()
    ]
    return {
        "total_usd": sum(project["cost_usd"] for project in projects),
        "users": pydash.sort_by(users, "cost_usd", reverse=True),
        "projects": pydash.sort_by(projects, "cost_usd", reverse=True),
    }


async def get_user_costs() -> dict[int, float]:
    """{user_id: what their agents have cost so far, in USD}, from ai_usage at today's prices; users who never
    spent anything aren't in it. Original purpose: the admin's users page. [I/O: reads]"""
    pricing = await _get_pricing()
    rows = await ai_usage_repo.find_user_totals()
    return {user_id: to_cost_usd(user_rows, pricing) for user_id, user_rows in pydash.group_by(rows, "user_id").items()}


async def get_project_cost_series(project_id: int, since: datetime, until: datetime) -> dict:
    """One project's cost over [since, until), per hour for a range of up to AI_USAGE_HOURLY_MAX_DAYS days, else per
    day (UTC): {bucket: hour | day, points: [{at, cost_usd}]}, every bucket in the range, empty ones at 0.
    Original purpose: the admin's AI usage page, a project's bar chart. [I/O: reads]"""
    bucket = "hour" if until - since <= timedelta(days=AI_USAGE_HOURLY_MAX_DAYS) else "day"
    pricing = await _get_pricing()
    rows = await ai_usage_repo.find_bucket_totals(project_id, since, until, bucket)
    costs = {
        bucket_start: to_cost_usd(bucket_rows, pricing)
        for bucket_start, bucket_rows in pydash.group_by(rows, "bucket_start").items()
    }
    return {
        "bucket": bucket,
        "points": [{"at": at, "cost_usd": costs.get(at, 0.0)} for at in to_bucket_starts(since, until, bucket)],
    }


async def get_conversation_context(conversation_id: int) -> dict:
    """How full a conversation's context is right now and how many times it's been compacted, worked out from its
    calls (to_context_stats): {context_pct (0-100), compactions}.
    Original purpose: the admin's project page. [I/O: reads]"""
    calls = await ai_usage_repo.find(conversation_id)
    stats = to_context_stats(
        [call["input_tokens"] + call["cache_read_tokens"] + call["cache_write_tokens"] for call in calls]
    )
    return {
        "context_pct": round(stats["context_tokens"] / AGENT_CONTEXT_WINDOW_TOKENS * 100, 1),
        "compactions": stats["compactions"],
    }


def to_context_stats(context_sizes: list[int]) -> dict:
    """[Pure] A conversation's current context size and its number of compactions, from the context size of each of
    its calls, oldest first (every call sends the whole context, so that's its input: fresh + cache read + cache
    write): {context_tokens, compactions}.

    It's a guess, as the calls don't say which ones are the main thread's: Claude Code makes side calls (titles,
    subagents) in between, much smaller ones. But only the main thread gets near the window
    (AGENT_NEAR_COMPACTION_SHARE), and between compactions it only grows. So a near-compaction call was followed by
    a compaction when the next near-compaction call is clearly smaller (AGENT_COMPACTION_DROP_SHARE), or, for the
    last one, when any call came after it at all -- had the main thread carried on uncompacted, it'd still be up there.
    Gotcha: a subagent started while the main thread is that full counts as a compaction until the main thread's next
    call. The current size is the biggest call since the last compaction: that's the main thread, the side calls
    being smaller."""
    near_threshold = AGENT_CONTEXT_WINDOW_TOKENS * AGENT_NEAR_COMPACTION_SHARE
    drop_threshold = AGENT_CONTEXT_WINDOW_TOKENS * AGENT_COMPACTION_DROP_SHARE
    near_indexes = [index for index, size in enumerate(context_sizes) if size >= near_threshold]
    # The last call before each compaction.
    compacted_indexes = [
        index
        for position, index in enumerate(near_indexes)
        for next_index in [pydash.get(near_indexes, position + 1)]
        if (
            index < len(context_sizes) - 1
            if next_index is None
            else context_sizes[next_index] < context_sizes[index] - drop_threshold
        )
    ]
    since_last_compaction = context_sizes[compacted_indexes[-1] + 1 :] if compacted_indexes else context_sizes
    return {"context_tokens": max(since_last_compaction, default=0), "compactions": len(compacted_indexes)}


def to_bucket_starts(since: datetime, until: datetime, bucket: str) -> list[datetime]:
    """[Pure] The start of every hour / day (UTC) that overlaps [since, until)."""
    step = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
    first = since.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    first_bucket = first if bucket == "hour" else first.replace(hour=0)
    count = max(0, -(-(until - first_bucket) // step))  # ceiling division: the last, partial bucket counts too
    return [first_bucket + step * index for index in range(count)]


def _to_user_name(row: dict) -> str:
    """[Pure] How a user is shown: their username, else their name, else that they're a guest."""
    full_name = " ".join(pydash.compact([row.get("first_name"), row.get("last_name")]))
    return row.get("username") or full_name or f"guest #{row['user_id']}"


async def _get_pricing() -> dict:
    """{prices, unknown_model_price, peak_hours} -- AI_MODEL_PRICES, AI_UNKNOWN_MODEL_PRICE and AI_PEAK_HOURS as
    system config has them, else the code defaults. What to_cost_usd prices with."""
    return {
        "prices": await system_config.get(ConfigName.AI_MODEL_PRICES, AI_MODEL_PRICES),
        "unknown_model_price": await system_config.get(ConfigName.AI_UNKNOWN_MODEL_PRICE, AI_UNKNOWN_MODEL_PRICE),
        "peak_hours": await system_config.get(ConfigName.AI_PEAK_HOURS, AI_PEAK_HOURS),
    }


async def _get_number(name: ConfigName, default: float) -> float:
    """A number from system config (a limit, the hard-limit factor), or `default` when it's absent or not a number
    -- a typo in the config shouldn't lift the limit or take messages down."""
    try:
        return float(await system_config.get(name, default))
    except (TypeError, ValueError):
        return default


def _find_price(model: str, prices: dict[str, dict], unknown_model_price: dict) -> dict:
    # The longest match, not the first: prices from system config come back from jsonb, which doesn't keep key order.
    matching_keys = [key for key in prices if model.lower().startswith(key)]
    return prices[pydash.max_by(matching_keys, len)] if matching_keys else unknown_model_price


def _parse_json(text: str) -> object:
    try:
        return json.loads(text)
    except ValueError:
        return None
