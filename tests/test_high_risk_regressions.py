"""Regression tests for H1 (group image reachability) and H2 (fail-closed censor errors)."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

from PIL import Image

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ASTRBOT_DIR = PLUGIN_DIR.parents[2]
sys.path.insert(0, str(ASTRBOT_DIR))
sys.path.insert(0, str(PLUGIN_DIR.parent))
sys.path.insert(0, str(PLUGIN_DIR))

from astrbot.core.platform.message_type import MessageType  # noqa: E402
from astrbot.core.exceptions import ProviderNotFoundError  # noqa: E402
from astrbot.core.star.filter.custom_filter import CustomFilter  # noqa: E402
from astrbot.core.star.filter.event_message_type import (  # noqa: E402
    EventMessageTypeFilter,
)

from astrbot_plugin_image_review.censors.censor_flow import CensorFlow  # noqa: E402
from astrbot_plugin_image_review.censors.censor_vlai import VLAICensor  # noqa: E402
from astrbot_plugin_image_review.censors.error_policy import (  # noqa: E402
    CensorErrorPolicy,
    is_censor_error_reason,
    resolve_error_policy,
)
from astrbot_plugin_image_review.censors.gif_censor import GIFCensor  # noqa: E402
from astrbot_plugin_image_review.database import RiskLevel  # noqa: E402
from astrbot_plugin_image_review.utils.image_utils import ImageUtils  # noqa: E402


def _png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _event(message_type=MessageType.GROUP_MESSAGE):
    return types.SimpleNamespace(get_message_type=lambda: message_type)


def test_qq_emoji_matching_does_not_skip_normal_group_images():
    assert ImageUtils.is_qq_builtin_emoji("https://gxh.vip.qq.com/qqface/1.gif")
    assert ImageUtils.is_qq_builtin_emoji("https://p.qpic.cn/qqface/0/1.gif")
    assert ImageUtils.is_qq_builtin_emoji("https://imgcache.qq.com/face/1.gif")

    assert not ImageUtils.is_qq_builtin_emoji(
        "https://gchat.qpic.cn/gchatpic_new/1234/0?term=2"
    )
    assert not ImageUtils.is_qq_builtin_emoji(
        "http://gchat.qpic.cn/gchatpic_new/1234/0"
    )
    assert not ImageUtils.is_qq_builtin_emoji("https://example.com/qpic.cn/image.jpg")
    assert not ImageUtils.is_qq_builtin_emoji("")


def test_on_message_wakes_only_for_group_events():
    import astrbot_plugin_image_review.main as plugin_main
    from astrbot.core.star.register.star_handler import star_handlers_registry

    entries = [
        md
        for md in star_handlers_registry
        if md.handler_name == "on_message"
        and md.handler is plugin_main.ImageReviewPlugin.on_message
    ]
    assert len(entries) == 1
    filters = entries[0].event_filters
    assert any(isinstance(f, plugin_main.GroupMessageFilter) for f in filters)
    assert any(isinstance(f, EventMessageTypeFilter) for f in filters)

    # WakingCheckStage ANDs all event_filters; passing sets is_wake=True.
    group_ok = all(f.filter(_event(MessageType.GROUP_MESSAGE), None) for f in filters)
    assert group_ok
    assert not all(
        f.filter(_event(MessageType.FRIEND_MESSAGE), None) for f in filters
    )
    assert not all(f.filter(_event(None), None) for f in filters)


def test_error_policy_defaults_and_config():
    assert resolve_error_policy({}) == CensorErrorPolicy.REVIEW
    assert resolve_error_policy({"censor_error_policy": "block"}) == CensorErrorPolicy.BLOCK
    assert resolve_error_policy({"vlai": {"censor_error_policy": "block"}}) == CensorErrorPolicy.BLOCK
    assert resolve_error_policy({"censor_error_policy": "invalid"}) == CensorErrorPolicy.REVIEW


def test_vlai_review_and_parse_failure_are_not_pass():
    context = types.SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="default-vl"),
        llm_generate=AsyncMock(
            return_value=types.SimpleNamespace(completion_text="无法理解", usage=None)
        ),
    )
    censor = VLAICensor({"provider_id": "", "censor_error_policy": "review"}, context)
    level, words = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Review
    assert any("censor error policy" in w for w in words)

    censor_block = VLAICensor({"censor_error_policy": "block"}, context)
    level, words = asyncio.run(
        censor_block.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Block
    assert any("censor error policy" in w for w in words)

    # Explicit Pass stays Pass; explicit Block stays Block.
    context.llm_generate = AsyncMock(
        return_value=types.SimpleNamespace(completion_text="结果: 正常 | 原因: 无", usage=None)
    )
    level, words = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Pass and words == set()

    context.llm_generate = AsyncMock(
        return_value=types.SimpleNamespace(completion_text="结果: 违规 | 原因: 色情", usage=None)
    )
    level, words = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Block and words == {"色情"}


def test_vlai_empty_provider_uses_default_multimodal():
    calls = []

    async def _llm_generate(chat_provider_id, contexts):
        calls.append(chat_provider_id)
        return types.SimpleNamespace(completion_text="结果: 正常 | 原因: 无", usage=None)

    context = types.SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="session-chat-provider"),
        llm_generate=_llm_generate,
    )
    censor = VLAICensor({"provider_id": ""}, context)
    umo = "aiocqhttp:group:123"
    level, _ = asyncio.run(
        censor.detect_image("https://example.com/1.png", _png_bytes(), umo=umo)
    )
    assert level == RiskLevel.Pass
    assert calls == ["session-chat-provider"]
    context.get_current_chat_provider_id.assert_awaited_once_with(umo)


def test_vlai_empty_provider_errors_are_fail_closed_censor_errors():
    """Provider resolution errors must raise CensorError, not silently Pass."""
    from astrbot_plugin_image_review.censors.censor_base import CensorError

    for err in (
        ProviderNotFoundError("Provider not found"),
        RuntimeError("boom"),
    ):
        context = types.SimpleNamespace(
            get_current_chat_provider_id=AsyncMock(side_effect=err),
            llm_generate=AsyncMock(),
        )
        censor = VLAICensor({"provider_id": ""}, context)
        try:
            asyncio.run(
                censor.detect_image("https://example.com/1.png", _png_bytes())
            )
        except CensorError as exc:
            assert "默认聊天 LLM 提供商" in str(exc)
        else:
            raise AssertionError("Expected CensorError")
        context.llm_generate.assert_not_awaited()

    # Empty provider ID returned by the host is also a CensorError.
    context = types.SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value=""),
        llm_generate=AsyncMock(),
    )
    censor = VLAICensor({"provider_id": ""}, context)
    try:
        asyncio.run(censor.detect_image("https://example.com/1.png", _png_bytes()))
    except CensorError:
        pass
    else:
        raise AssertionError("Expected CensorError")
    context.llm_generate.assert_not_awaited()


def test_censor_error_reason_marker_distinguishes_errors_from_real_hits():
    assert is_censor_error_reason("无法理解 (censor error policy: review)")
    assert is_censor_error_reason(
        "图片审核服务异常: timeout (censor error policy: block)"
    )
    assert not is_censor_error_reason("色情")
    assert not is_censor_error_reason("无法解析的结果: gibberish")
    assert not is_censor_error_reason("动图违规: 暴力")


def test_censor_error_policy_does_not_recall_or_mute():
    """Censor/configuration errors must not trigger punitive recall/mute."""
    from astrbot_plugin_image_review.handlers.violation_handler import ViolationHandler

    recorded = []
    recalled = []
    muted = []
    db = types.SimpleNamespace(
        get_user_violation_count=AsyncMock(return_value=0),
        record_violation=AsyncMock(side_effect=lambda **kw: recorded.append(kw)),
    )
    config_manager = types.SimpleNamespace(
        get_group_config=lambda _gid: {
            "auto_recall": True,
            "auto_mute": True,
            "first_mute_duration": 600,
            "mute_multiplier": 2,
            "max_mute_duration": 2419200,
        }
    )
    admin_manager = types.SimpleNamespace(is_user_admin=AsyncMock(return_value=False))
    handler = ViolationHandler(db, config_manager, admin_manager, "/tmp")
    handler._recall_message = AsyncMock(side_effect=lambda *a: recalled.append(a))
    handler._mute_user = AsyncMock(side_effect=lambda *a: muted.append(a))
    handler._download_evidence_image = AsyncMock(return_value=None)
    event = types.SimpleNamespace()

    # Real high-risk hit still recalls and mutes.
    asyncio.run(
        handler.handle_violations_batch(
            event,
            "g1",
            "u1",
            "User",
            "m1",
            [
                {
                    "md5_hash": "h1",
                    "image_url": "https://example.com/1.png",
                    "risk_level": RiskLevel.Block,
                    "risk_reason": "色情",
                    "image_data": None,
                    "phash": None,
                    "dhash": None,
                }
            ],
        )
    )
    assert len(recalled) == 1 and len(muted) == 1
    assert recorded[-1]["risk_level"] == RiskLevel.Block

    # Censor error even at Block policy must not punish the user.
    recalled.clear()
    muted.clear()
    asyncio.run(
        handler.handle_violations_batch(
            event,
            "g1",
            "u1",
            "User",
            "m2",
            [
                {
                    "md5_hash": "h2",
                    "image_url": "https://example.com/2.png",
                    "risk_level": RiskLevel.Block,
                    "risk_reason": "图片审核服务异常: 无可用提供商 (censor error policy: block)",
                    "image_data": None,
                    "phash": None,
                    "dhash": None,
                }
            ],
        )
    )
    assert recalled == [] and muted == []


def test_main_skips_punishment_for_censor_error_results():
    """main.on_message must not enqueue punitive violations for censor errors."""
    import astrbot_plugin_image_review.main as plugin_main

    seen = []
    handler = types.SimpleNamespace(
        handle_violations_batch=AsyncMock(
            side_effect=lambda *a: seen.append(a)
        )
    )
    plugin = object.__new__(plugin_main.ImageReviewPlugin)
    plugin._censor_flow = types.SimpleNamespace(
        is_image_censor_enabled=lambda: True,
        submit_image=AsyncMock(
            return_value=(
                RiskLevel.Block,
                "图片审核服务异常: 无可用提供商 (censor error policy: block)",
                "md5-1",
                None,
            )
        ),
    )
    plugin._db = types.SimpleNamespace(
        list_model_pricing=AsyncMock(return_value=[]),
        record_audit=AsyncMock(return_value=1),
        check_account_whitelist=AsyncMock(return_value=False),
    )
    plugin._admin_manager = types.SimpleNamespace(
        is_user_admin=AsyncMock(return_value=False),
        get_last_admin_time=lambda _gid: 0,
    )
    plugin._config_manager = types.SimpleNamespace(
        is_group_enabled=lambda _gid: True,
        get_group_config=lambda _gid: {},
        should_enable_censor=lambda *_a: (True, ""),
    )
    plugin._notify_manage_group = AsyncMock()
    plugin._notify_manage_group_batch = AsyncMock()
    plugin._violation_handler = handler
    plugin._config = {"image_censor_provider": "VLAI"}

    event = types.SimpleNamespace(
        unified_msg_origin="aiocqhttp:group:1",
        get_group_id=lambda: "1",
        get_sender_id=lambda: "2",
        get_sender_name=lambda: "User",
        get_self_id=lambda: "999",
        message_obj=types.SimpleNamespace(raw_message=[]),
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: [],
    )
    plugin._extract_original_images = lambda _e: [("https://example.com/1.png", "md5-1")]

    asyncio.run(plugin.on_message(event))
    assert seen == []
    plugin._db.record_audit.assert_awaited_once()

    # A genuine Block result still reaches the violation handler.
    plugin._censor_flow.submit_image = AsyncMock(
        return_value=(RiskLevel.Block, "色情", "md5-1", None)
    )
    asyncio.run(plugin.on_message(event))
    assert len(seen) == 1
    assert seen[0][-1][0]["risk_reason"] == "色情"


def test_gif_batch_parse_failure_is_not_pass():
    censor = GIFCensor({"censor_error_policy": "review"}, None, None)
    level, reason = censor._parse_batch_result("unparseable gibberish", 3)
    assert level == RiskLevel.Review
    assert "censor error policy" in reason

    censor_block = GIFCensor({"censor_error_policy": "block"}, None, None)
    level, reason = censor_block._parse_batch_result("unparseable gibberish", 3)
    assert level == RiskLevel.Block

    level, reason = censor._parse_batch_result("所有帧正常", 3)
    assert level == RiskLevel.Pass


def test_schema_defaults_match_code():
    schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["censor_error_policy"]["default"] == "review"
    assert schema["similarity_hamming_threshold"]["default"] == 80
    assert "gchat.qpic.cn" in schema["skip_qq_builtin_emoji"]["hint"]


def test_censor_flow_exposes_error_policy():
    flow = CensorFlow({"censor_error_policy": "block"}, None, None)
    assert flow.error_policy == CensorErrorPolicy.BLOCK


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
