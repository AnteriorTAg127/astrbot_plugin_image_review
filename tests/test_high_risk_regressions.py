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
# Locate the AstrBot host checkout independently of how deeply this plugin
# directory is nested (normal installation, worktree, or /tmp test symlink).
ASTRBOT_DIR = next(
    (p for p in Path(__file__).resolve().parents if (p / "astrbot" / "__init__.py").is_file()),
    None,
)
assert ASTRBOT_DIR is not None, "Cannot locate AstrBot host checkout"
sys.path.insert(0, str(ASTRBOT_DIR))
sys.path.insert(0, str(PLUGIN_DIR.parent))
sys.path.insert(0, str(PLUGIN_DIR))

from astrbot.core.exceptions import ProviderNotFoundError  # noqa: E402
from astrbot.core.platform.message_type import MessageType  # noqa: E402
from astrbot.core.star.filter.custom_filter import CustomFilter  # noqa: E402
from astrbot.core.star.filter.event_message_type import (  # noqa: E402
    EventMessageTypeFilter,
)

from astrbot_plugin_image_review.censors.censor_base import CensorError  # noqa: E402
from astrbot_plugin_image_review.censors.censor_flow import CensorFlow  # noqa: E402
from astrbot_plugin_image_review.censors.censor_vlai import VLAICensor  # noqa: E402
from astrbot_plugin_image_review.censors.error_policy import (  # noqa: E402
    CENSOR_ERROR,
    CensorErrorPolicy,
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


def _message_event():
    """Minimal event matching main.on_message's pre-censor contract."""
    return types.SimpleNamespace(
        unified_msg_origin="aiocqhttp:group:1",
        get_group_id=lambda: "1",
        get_sender_id=lambda: "2",
        get_sender_name=lambda: "User",
        get_self_id=lambda: "999",
        message_obj=types.SimpleNamespace(raw_message=[]),
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: [],
    )


def _plugin_with_mocks(submit_side_effect, handler=None):
    """Create a bare ImageReviewPlugin with mocked collaborators for on_message tests."""
    import astrbot_plugin_image_review.main as plugin_main

    plugin = object.__new__(plugin_main.ImageReviewPlugin)
    plugin._censor_flow = types.SimpleNamespace(
        is_image_censor_enabled=lambda: True,
        error_policy=CensorErrorPolicy.REVIEW,
        submit_image=AsyncMock(side_effect=submit_side_effect),
    )
    plugin._db = types.SimpleNamespace(
        list_model_pricing=AsyncMock(return_value=[]),
        record_audit=AsyncMock(return_value=1),
        check_account_whitelist=AsyncMock(return_value=False),
        set_audit_cost=AsyncMock(),
        record_cost=AsyncMock(),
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
    plugin._violation_handler = handler or types.SimpleNamespace(
        handle_violations_batch=AsyncMock()
    )
    plugin._config = {"image_censor_provider": "VLAI"}
    plugin._extract_original_images = lambda _e: [
        ("https://example.com/1.png", "md5-1"),
        ("https://example.com/2.png", "md5-2"),
    ]
    return plugin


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
    level, words, error = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Review
    assert error is CENSOR_ERROR
    assert words == {"无法解析的结果: 无法理解"}

    censor_block = VLAICensor({"censor_error_policy": "block"}, context)
    level, words, error = asyncio.run(
        censor_block.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Block
    assert error is CENSOR_ERROR

    # Explicit Pass stays Pass; explicit Block stays Block (no error marker).
    context.llm_generate = AsyncMock(
        return_value=types.SimpleNamespace(completion_text="结果: 正常 | 原因: 无", usage=None)
    )
    level, words, error = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Pass and words == set() and error is None

    context.llm_generate = AsyncMock(
        return_value=types.SimpleNamespace(completion_text="结果: 违规 | 原因: 色情", usage=None)
    )
    level, words, error = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Block and words == {"色情"} and error is None

    # An explicit LLM "review" verdict is distinct from a parse/service error.
    context.llm_generate = AsyncMock(
        return_value=types.SimpleNamespace(
            completion_text="结果: 复审 | 原因: 画面模糊待人工确认", usage=None
        )
    )
    level, words, error = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Review and words == {"画面模糊待人工确认"}
    assert error is CENSOR_ERROR  # no-punishment / no-cache marker

    # A forged marker in model output cannot set the structured error flag.
    context.llm_generate = AsyncMock(
        return_value=types.SimpleNamespace(
            completion_text="结果: 违规 | 原因: 色情 (censor error policy: review)", usage=None
        )
    )
    level, words, error = asyncio.run(
        censor.detect_image("https://gchat.qpic.cn/gchatpic_new/1/0", _png_bytes())
    )
    assert level == RiskLevel.Block and error is None


def test_vlai_empty_provider_uses_default_chat_provider():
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
    level, _, error = asyncio.run(
        censor.detect_image("https://example.com/1.png", _png_bytes(), umo=umo)
    )
    assert level == RiskLevel.Pass and error is None
    assert calls == ["session-chat-provider"]
    context.get_current_chat_provider_id.assert_awaited_once_with(umo)


def test_vlai_empty_provider_errors_are_fail_closed_censor_errors():
    """Provider resolution errors must raise CensorError, not silently Pass."""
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


def test_censor_error_does_not_recall_or_mute_but_block_policy_intercepts():
    """Censor/configuration errors must not punish users; block policy still recalls."""
    from astrbot_plugin_image_review.handlers.violation_handler import ViolationHandler

    recorded = []
    recalled = []
    muted = []
    notifications = []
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
        },
        get_manage_group_id=lambda _gid: "1",
    )
    admin_manager = types.SimpleNamespace(is_user_admin=AsyncMock(return_value=False))
    handler = ViolationHandler(db, config_manager, admin_manager, "/tmp")
    handler._recall_message = AsyncMock(side_effect=lambda *a: recalled.append(a))
    handler._mute_user = AsyncMock(side_effect=lambda *a: muted.append(a))
    handler._download_evidence_image = AsyncMock(return_value=None)
    sent = []
    async def _capture_send(event, manage_group_id, nodes):
        sent.append((manage_group_id, nodes))

    async def _capture_single(*args, **kwargs):
        notifications.append(("single", kwargs))
        await handler._send_forward_nodes(
            args[0],
            "1",
            [
                types.SimpleNamespace(
                    content=[
                        types.SimpleNamespace(
                            text=(
                                "审核异常待复审通知"
                                if kwargs.get("is_censor_error")
                                else "违规图片检测通知"
                            )
                            + " "
                            + handler._build_action_str(
                                kwargs.get("is_admin", False),
                                kwargs.get("auto_recall", True),
                                kwargs.get("auto_mute", True),
                                kwargs.get("mute_duration", 0),
                                kwargs.get("is_censor_error", False),
                            )
                        )
                    ]
                )
            ],
        )

    async def _capture_batch(*args, **kwargs):
        notifications.append(("batch", kwargs))

    handler._send_forward_nodes = AsyncMock(side_effect=_capture_send)
    handler._notify_manage_group = AsyncMock(side_effect=_capture_single)
    handler._notify_manage_group_batch = AsyncMock(side_effect=_capture_batch)
    event = types.SimpleNamespace()

    def _item(md5, reason, level=RiskLevel.Block, is_error=False):
        return {
            "md5_hash": md5,
            "image_url": "https://example.com/1.png",
            "risk_level": level,
            "risk_reason": reason,
            "image_data": None,
            "phash": None,
            "dhash": None,
            "is_censor_error": is_error,
        }

    # Real high-risk hit still recalls, mutes, counts as violation, and notifies.
    asyncio.run(handler.handle_violations_batch(event, "g1", "1", "User", "m1", [_item("h1", "色情")]))
    assert len(recalled) == 1 and len(muted) == 1
    assert recorded[-1]["risk_level"] == RiskLevel.Block
    assert recorded[-1]["update_stats"] is True
    assert notifications[-1][1]["is_censor_error"] is False
    assert "违规图片检测通知" in sent[-1][1][0].content[0].text

    # review-policy censor error: no recall, no mute, no violation count, separate notice.
    recorded.clear(); recalled.clear(); muted.clear(); notifications.clear()
    asyncio.run(
        handler.handle_violations_batch(
            event, "g1", "1", "User", "m2",
            [_item("h2", "图片审核服务异常", level=RiskLevel.Review, is_error=True)],
        )
    )
    assert recalled == [] and muted == []
    assert recorded[-1]["update_stats"] is False
    assert recorded[-1]["record_violation_row"] is False
    assert notifications[-1][1]["is_censor_error"] is True
    assert "审核异常待复审通知" in sent[-1][1][0].content[0].text
    assert "记录待复审" in sent[-1][1][0].content[0].text

    # block-policy censor error: intercepted (recalled), no mute, no violation count.
    recorded.clear(); recalled.clear(); muted.clear(); notifications.clear()
    asyncio.run(
        handler.handle_violations_batch(
            event, "g1", "1", "User", "m3",
            [_item("h3", "图片审核服务异常", level=RiskLevel.Block, is_error=True)],
        )
    )
    assert len(recalled) == 1 and muted == []
    assert recorded[-1]["update_stats"] is False
    assert recorded[-1]["record_violation_row"] is False
    assert notifications[-1][1]["is_censor_error"] is True


def test_blacklist_with_forged_marker_is_still_a_real_violation():
    """Blacklist hits must use the structured flag, never risk_reason substring checks."""
    db = types.SimpleNamespace(
        check_manual_whitelist=AsyncMock(return_value=False),
        check_manual_blacklist=AsyncMock(
            return_value=(RiskLevel.Block, "色情 (censor error policy: review)")
        ),
    )
    flow = CensorFlow({}, db, types.SimpleNamespace())
    level, reason, _md5, _data, is_error = asyncio.run(
        flow.submit_image("https://example.com/1.png", "g1", precalculated_md5="md5-1")
    )
    assert level == RiskLevel.Block
    assert "人工黑名单图片" in reason
    assert is_error is False


def test_main_censor_error_does_not_abort_next_image_or_misattribute_cost():
    """CensorError on the first image must not stop the second or leak audit_id."""
    calls = []
    usages = [("p1", types.SimpleNamespace(input_other=10, input_cached=0, output=5))]

    async def _submit(url, *_a, **_kw):
        calls.append(url)
        if url.endswith("1.png"):
            raise CensorError("未找到可用的默认聊天 LLM 提供商")
        sink = _kw.get("usage_sink")
        if sink:
            for pid, usage in usages:
                sink(pid, usage)
        return (RiskLevel.Block, "色情", "md5-2", None, False)

    plugin = _plugin_with_mocks(_submit)
    plugin._db.list_model_pricing = AsyncMock(
        return_value=[
            {
                "model_id": "p1",
                "currency": "CNY",
                "price_per": 1000000,
                "input_price": 100.0,
                "cached_price": 0.0,
                "output_price": 100.0,
            }
        ]
    )
    asyncio.run(plugin.on_message(_message_event()))
    assert calls == ["https://example.com/1.png", "https://example.com/2.png"]
    # Every image gets an audit row (including the error), and only the second
    # image's usage is attributed to its own audit id.
    assert plugin._db.record_audit.await_count == 2
    assert "图片审核服务异常" in plugin._db.record_audit.await_args_list[0].args[5]
    plugin._db.set_audit_cost.assert_awaited_once_with(1, 0.0015)
    violations = plugin._violation_handler.handle_violations_batch.await_args.args[-1]
    assert len(violations) == 2
    assert violations[0]["is_censor_error"] is True
    assert violations[0]["risk_reason"] == "图片审核服务异常: 未找到可用的默认聊天 LLM 提供商"
    assert violations[1]["is_censor_error"] is False
    assert violations[1]["risk_reason"] == "色情"


def test_main_block_policy_censor_error_intercepts_without_punishing():
    """block policy on structured censor errors reaches the handler for interception."""
    def _submit_error(*_a, **_kw):
        return (RiskLevel.Block, "图片审核服务异常: timeout", "md5-1", None, True)

    plugin = _plugin_with_mocks(_submit_error)
    plugin._censor_flow.error_policy = CensorErrorPolicy.BLOCK
    plugin._extract_original_images = lambda _e: [("https://example.com/1.png", "md5-1")]
    asyncio.run(plugin.on_message(_message_event()))
    violations = plugin._violation_handler.handle_violations_batch.await_args.args[-1]
    assert len(violations) == 1
    assert violations[0]["is_censor_error"] is True
    assert violations[0]["risk_level"] == RiskLevel.Block


def test_gif_batch_parse_failure_is_not_pass():
    censor = GIFCensor({"censor_error_policy": "review"}, None, None)
    level, reason, error = censor._parse_batch_result("unparseable gibberish", 3)
    assert level == RiskLevel.Review
    assert error is CENSOR_ERROR
    assert "解析失败" in reason

    censor_block = GIFCensor({"censor_error_policy": "block"}, None, None)
    level, _, error = censor_block._parse_batch_result("unparseable gibberish", 3)
    assert level == RiskLevel.Block and error is CENSOR_ERROR

    level, reason, error = censor._parse_batch_result("所有帧正常", 3)
    assert level == RiskLevel.Pass and error is None


def test_gif_frame_failures_are_marked_as_censor_errors():
    """Frame parse failure, timeout, and empty frame extraction must not be real hits."""
    censor = GIFCensor({"censor_error_policy": "review"}, None, None)
    level, reason, error = censor._parse_frame_result("unparseable gibberish")
    assert level == RiskLevel.Review and error is CENSOR_ERROR

    level, reason, error = censor._aggregate_results(
        [{"frame": 1, "level": RiskLevel.Review, "reason": "检测超时", "is_censor_error": True}],
        3,
    )
    assert level == RiskLevel.Review and error is CENSOR_ERROR
    assert "检测超时" in reason

    # A real hit mixed with frame errors still resolves to a censor error, not a punishment.
    level, _, error = censor._aggregate_results(
        [
            {"frame": 1, "level": RiskLevel.Block, "reason": "色情"},
            {"frame": 2, "level": RiskLevel.Review, "reason": "检测超时", "is_censor_error": True},
        ],
        3,
    )
    assert level == RiskLevel.Review and error is CENSOR_ERROR

    # Empty frame extraction raises CensorError instead of returning Pass.
    censor.is_animated_image = lambda _data: (True, 3)
    censor._extract_frames = lambda _data, _count: []
    try:
        asyncio.run(censor.detect_animated_image(b"not-a-gif"))
    except CensorError as exc:
        assert "帧提取失败" in str(exc)
    else:
        raise AssertionError("Expected CensorError for empty frame extraction")


def test_schema_defaults_match_code():
    schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["censor_error_policy"]["default"] == "review"
    assert schema["similarity_hamming_threshold"]["default"] == 80
    assert "gchat.qpic.cn" in schema["skip_qq_builtin_emoji"]["hint"]


def _gif_bytes(frame_count: int = 2) -> bytes:
    buffer = io.BytesIO()
    frames = [
        Image.new("RGB", (4, 4), (255, 0, 0) if i % 2 else (0, 0, 255))
        for i in range(frame_count)
    ]
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])
    return buffer.getvalue()


def test_gif_real_frames_are_encoded_and_submitted():
    """Real PIL frames must survive _process_frame and reach the LLM."""
    prompts = []

    async def _llm_generate(*args, **kwargs):
        prompts.append(kwargs.get("contexts") or args[-1])
        return types.SimpleNamespace(completion_text="结果: 正常 | 原因: 无", usage=None)

    context = types.SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="vl"),
        llm_generate=_llm_generate,
    )
    censor = GIFCensor(
        {"censor_error_policy": "review", "detection_mode": "separate"},
        context,
        None,
    )
    frames = censor._extract_frames(_gif_bytes(2), 2)
    assert len(frames) == 2
    assert all(b64 and mime.startswith("data:image/") and ";base64" in mime for b64, mime in frames)

    level, reason, error = asyncio.run(censor.detect_animated_image(_gif_bytes(2)))
    assert level == RiskLevel.Pass and error is None
    assert len(prompts) == 2

    level, reason, error = asyncio.run(censor.detect_animated_image(_png_bytes()))
    assert level == RiskLevel.Pass and error is None and reason == "非动图"


def test_on_message_early_returns_do_not_raise():
    """finally must not reference uninitialized variables on early-return paths."""
    import astrbot_plugin_image_review.main as plugin_main

    plugin = object.__new__(plugin_main.ImageReviewPlugin)
    plugin._censor_flow = types.SimpleNamespace(
        is_image_censor_enabled=lambda: True,
        submit_image=AsyncMock(),
    )
    plugin._db = types.SimpleNamespace(
        check_account_whitelist=AsyncMock(return_value=False),
    )
    plugin._admin_manager = types.SimpleNamespace(
        get_last_admin_time=lambda _gid: 0,
        is_user_admin_cached=AsyncMock(return_value=False),
    )
    plugin._config_manager = types.SimpleNamespace(
        is_group_enabled=lambda _gid: True,
        get_group_config=lambda _gid: {},
        should_enable_censor=lambda *_a: (True, ""),
    )
    plugin._config = {"skip_qq_builtin_emoji": True, "enable_account_whitelist": True}
    plugin._violation_handler = types.SimpleNamespace(
        handle_violations_batch=AsyncMock()
    )
    plugin._extract_original_images = lambda _e: None

    def _event(group="1", user="2", bot="999", messages=None):
        return types.SimpleNamespace(
            get_group_id=lambda: group,
            get_sender_id=lambda: user,
            get_sender_name=lambda: "User",
            get_self_id=lambda: bot,
            message_obj=types.SimpleNamespace(raw_message=[]),
            get_messages=lambda: messages or [],
        )

    cases = [
        _event(group=None),  # non-group
        _event(user="999"),  # bot itself
        _event(),  # no images
    ]
    plugin._config_manager.is_group_enabled = lambda _gid: False
    cases.append(_event())  # group disabled
    plugin._config_manager.is_group_enabled = lambda _gid: True
    plugin._config_manager.should_enable_censor = lambda *_a: (False, "no admin")
    cases.append(_event())  # censor not needed
    plugin._config_manager.should_enable_censor = lambda *_a: (True, "")
    plugin._db.check_account_whitelist = AsyncMock(return_value=True)
    cases.append(_event())  # account whitelist

    for ev in cases:
        asyncio.run(plugin.on_message(ev))
    plugin._violation_handler.handle_violations_batch.assert_not_awaited()
    plugin._censor_flow.submit_image.assert_not_awaited()


def test_censor_flow_exposes_error_policy():
    flow = CensorFlow({"censor_error_policy": "block"}, None, None)
    assert flow.error_policy == CensorErrorPolicy.BLOCK


def test_explicit_review_end_to_end_does_not_punish_or_blacklist():
    """Explicit Review verdict must not mute, count violations, or poison cache."""
    from astrbot_plugin_image_review.handlers.violation_handler import ViolationHandler

    recorded = []
    recalled = []
    muted = []
    db = types.SimpleNamespace(
        check_manual_whitelist=AsyncMock(return_value=False),
        check_manual_blacklist=AsyncMock(return_value=None),
        check_whitelist=AsyncMock(return_value=False),
        check_blacklist=AsyncMock(return_value=None),
        add_to_whitelist=AsyncMock(),
        add_to_blacklist=AsyncMock(),
        add_image_hash=AsyncMock(),
        get_user_violation_count=AsyncMock(return_value=0),
        record_violation=AsyncMock(side_effect=lambda **kw: recorded.append(kw)),
    )
    context = types.SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="vl-provider"),
        llm_generate=AsyncMock(
            return_value=types.SimpleNamespace(
                completion_text="结果: 复审 | 原因: 画面模糊待人工确认", usage=None
            )
        ),
    )
    vlai = VLAICensor({"provider_id": "", "censor_error_policy": "review"}, context)
    flow = CensorFlow(
        {"disable_auto_whitelist": False, "disable_auto_blacklist": False}, db, context
    )
    flow._image_censor = vlai
    import astrbot_plugin_image_review.censors.censor_flow as flow_mod

    flow_mod.download_image = AsyncMock(return_value=_png_bytes())
    config_manager = types.SimpleNamespace(
        get_group_config=lambda _gid: {
            "auto_recall": True,
            "auto_mute": True,
            "first_mute_duration": 600,
            "mute_multiplier": 2,
            "max_mute_duration": 2419200,
        },
        get_manage_group_id=lambda _gid: "1",
    )
    admin_manager = types.SimpleNamespace(is_user_admin=AsyncMock(return_value=False))
    handler = ViolationHandler(db, config_manager, admin_manager, "/tmp")
    handler._recall_message = AsyncMock(side_effect=lambda *a: recalled.append(a))
    handler._mute_user = AsyncMock(side_effect=lambda *a: muted.append(a))
    handler._download_evidence_image = AsyncMock(return_value=None)
    handler._send_forward_nodes = AsyncMock()

    event = types.SimpleNamespace()
    for _ in range(2):  # second upload of the same image must not escalate to Block
        level, reason, _md5, _data, is_error = asyncio.run(
            flow.submit_image(
                "https://example.com/1.png", "g1", precalculated_md5="md5-1"
            )
        )
        assert level == RiskLevel.Review and is_error is True
        asyncio.run(
            handler.handle_violations_batch(
                event,
                "g1",
                "1",
                "User",
                "m1",
                [
                    {
                        "md5_hash": "md5-1",
                        "image_url": "https://example.com/1.png",
                        "risk_level": level,
                        "risk_reason": reason,
                        "image_data": None,
                        "phash": None,
                        "dhash": None,
                        "is_censor_error": is_error,
                    }
                ],
            )
        )

    assert recalled == [] and muted == []
    assert recorded == [] or all(
        r["update_stats"] is False and r["record_violation_row"] is False
        for r in recorded
    )
    db.add_to_whitelist.assert_not_awaited()
    db.add_to_blacklist.assert_not_awaited()
    db.add_image_hash.assert_not_awaited()


def test_admin_censor_error_does_not_write_violation_records():
    """Admin censor errors must not insert violation_records either."""
    from astrbot_plugin_image_review.handlers.violation_handler import ViolationHandler

    recorded = []
    db = types.SimpleNamespace(
        record_violation=AsyncMock(side_effect=lambda **kw: recorded.append(kw)),
    )
    config_manager = types.SimpleNamespace(
        get_group_config=lambda _gid: {"auto_recall": True, "auto_mute": True}
    )
    admin_manager = types.SimpleNamespace(is_user_admin=AsyncMock(return_value=True))
    handler = ViolationHandler(db, config_manager, admin_manager, "/tmp")
    handler._download_evidence_image = AsyncMock(return_value=None)
    asyncio.run(
        handler.handle_violations_batch(
            types.SimpleNamespace(),
            "g1",
            "1",
            "Admin",
            "m1",
            [
                {
                    "md5_hash": "h1",
                    "image_url": "https://example.com/1.png",
                    "risk_level": RiskLevel.Block,
                    "risk_reason": "图片审核服务异常",
                    "image_data": None,
                    "phash": None,
                    "dhash": None,
                    "is_censor_error": True,
                }
            ],
        )
    )
    assert len(recorded) == 1
    assert recorded[0]["record_violation_row"] is False
    assert recorded[0]["update_stats"] is False


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
