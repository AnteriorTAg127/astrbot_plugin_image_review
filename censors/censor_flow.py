"""
图片审核流程管理模块
整合MD5检测、黑白名单、API审核、动图检测、违规处理等完整流程
"""

import asyncio
from typing import Any

from astrbot.api import logger
from astrbot.core.utils.media_utils import MediaResolver

from ..database import DatabaseManager, RiskLevel
from ..utils import ImageUtils
from .censor_aliyun import AliyunCensor
from .censor_base import CensorBase, CensorError
from .censor_vlai import VLAICensor
from .error_policy import CENSOR_ERROR, CensorErrorPolicy, resolve_error_policy
from .gif_censor import GIFCensor


def _validate_image_content(data: bytes) -> bool:
    """
    验证数据是否为有效的图片格式

    Args:
        data: 图片字节数据

    Returns:
        是否为有效的图片
    """
    if len(data) < 8:
        return False

    # 检查常见图片格式的魔数
    image_signatures = {
        b"\xff\xd8\xff": "JPEG",  # JPEG
        b"\x89PNG\r\n\x1a\n": "PNG",  # PNG
        b"GIF87a": "GIF",  # GIF87a
        b"GIF89a": "GIF",  # GIF89a
        b"RIFF": "WEBP",  # WEBP (RIFF....WEBP)
        b"BM": "BMP",  # BMP
    }

    for signature, fmt in image_signatures.items():
        if data.startswith(signature):
            # 对于 WEBP 需要额外检查
            if fmt == "WEBP" and len(data) >= 12:
                if data[8:12] == b"WEBP":
                    return True
            elif fmt != "WEBP":
                return True
    return False


async def download_image(url: str, max_size_mb: int = 10) -> bytes:
    """
    获取图片字节数据

    使用 AstrBot 的 MediaResolver 统一处理多种来源：
    HTTP(S) URL、本地文件路径、file:// URI、base64://、data URI。
    兼容 v4.26.x PreProcessStage 物化后 comp.url 为本地路径的情况。

    Args:
        url: 图片URL或本地路径
        max_size_mb: 最大允许的图片大小（MB），默认10MB

    Returns:
        图片的原始字节数据

    Raises:
        CensorError: 获取失败或图片过大或格式无效
    """
    max_size_bytes = max_size_mb * 1024 * 1024

    try:
        data = await MediaResolver(url, media_type="image").to_bytes()
    except Exception as e:
        raise CensorError(f"图片获取失败: {e}")

    if len(data) > max_size_bytes:
        raise CensorError(
            f"图片过大: {len(data) / 1024 / 1024:.2f}MB，超过限制 {max_size_mb}MB"
        )

    # 验证内容是否为有效图片（在线程池中执行以避免阻塞事件循环，设置5秒超时）
    is_valid = await asyncio.wait_for(
        asyncio.to_thread(_validate_image_content, data), timeout=5.0
    )
    if not is_valid:
        raise CensorError("获取的内容不是有效的图片格式")

    return data


class CensorFlow:
    """内容审核流程管理器"""

    def __init__(
        self, config: dict[str, Any], db_manager: DatabaseManager, context: Any = None
    ):
        """
        初始化审核流程管理器

        Args:
            config: 插件配置
            db_manager: 数据库管理器
            context: AstrBot 上下文对象（VLAI 审核器需要）
        """
        self._config = config
        self._db = db_manager
        self._context = context
        self._image_censor: CensorBase | None = None
        self._gif_censor: GIFCensor | None = None

        # 缓存配置 - 使用全局默认值，实际值从群配置中获取
        self._base_expire_hours = 2
        self._max_expire_days = 14
        self._error_policy = resolve_error_policy(config)

    async def __aenter__(self):
        """异步上下文管理器入口"""
        await self.initialize()
        return self

    async def initialize(self):
        """初始化审核流程管理器"""
        import logging

        logger = logging.getLogger(__name__)
        logger.debug("开始初始化审核流程管理器")
        await self._init_censors()
        logger.debug("审核流程管理器初始化完成")

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """异步上下文管理器出口"""
        await self.close()

    async def _init_censors(self):
        """初始化审核器"""
        image_provider = self._config.get("image_censor_provider", "Aliyun")
        logger.debug(f"初始化审核器，提供商: {image_provider}")
        if image_provider == "Aliyun":
            aliyun_config = self._config.get("aliyun", {})
            if aliyun_config.get("key_id") and aliyun_config.get("key_secret"):
                logger.debug("阿里云配置完整，开始初始化阿里云审核器")
                self._image_censor = AliyunCensor(aliyun_config)
                await self._image_censor.initialize()
                logger.debug("阿里云审核器初始化完成")
            else:
                logger.debug("阿里云配置不完整，跳过初始化")
        elif image_provider == "VLAI":
            vlai_config = self._config.get("vlai", {})
            if self._context:
                logger.debug("开始初始化 VLAI 审核器")
                self._image_censor = VLAICensor(vlai_config, self._context)
                await self._image_censor.initialize()
                logger.debug("VLAI 审核器初始化完成")
            else:
                logger.error("VLAI 审核器需要 AstrBot 上下文对象，但未提供")
        else:
            logger.debug(f"未知的审核提供商: {image_provider}")

        # 初始化动图检测器（如果启用且使用VLAI提供商）
        if (
            self._config.get("enable_gif_enhanced_detection", False)
            and self._context
            and self._config.get("image_censor_provider") == "VLAI"
        ):
            logger.debug("开始初始化动图增强检测器（VLAI提供商）")
            gif_config = self._config.get("gif_enhanced", {})
            logger.debug(f"动图检测配置: {gif_config}")
            self._gif_censor = GIFCensor(gif_config, self._context, self._image_censor)
            logger.debug("动图增强检测器初始化完成")
        elif self._config.get("enable_gif_enhanced_detection", False):
            logger.debug("动图增强检测已启用，但当前审核提供商不是VLAI，跳过初始化")

    async def close(self):
        """关闭资源"""
        import logging

        logger = logging.getLogger(__name__)
        logger.debug("开始关闭审核流程管理器资源")
        if self._image_censor:
            logger.debug("关闭审核器")
            await self._image_censor.close()
            logger.debug("审核器已关闭")
        # MediaResolver 自管临时文件，无需额外关闭下载会话

    async def submit_image(
        self,
        image_url: str,
        group_id: str,
        precalculated_md5: str | None = None,
        base_expire_hours: int | None = None,
        max_expire_days: int | None = None,
        usage_sink=None,
        umo: str | None = None,
    ) -> tuple[RiskLevel, str, str | None, bytes | None, bool]:
        """
        提交图片进行审核

        Args:
            image_url: 图片URL
            group_id: 群ID
            precalculated_md5: 预计算的图片MD5（可选，如果提供则跳过下载和MD5计算）
            base_expire_hours: 基础缓存过期时间（小时），覆盖全局默认值
            max_expire_days: 最大缓存周期（天），覆盖全局默认值
            usage_sink: 可选用量收集回调（见 CensorBase.detect_image）
            umo: unified_msg_origin，用于解析当前会话默认 LLM 提供商

        Returns:
            (风险等级, 风险原因, 图片MD5, 下载的图片数据, 是否审核服务/配置异常)
        """
        import logging

        logger = logging.getLogger(__name__)

        # 使用传入的缓存配置或全局默认值
        expire_hours = (
            base_expire_hours
            if base_expire_hours is not None
            else self._base_expire_hours
        )
        expire_days = (
            max_expire_days if max_expire_days is not None else self._max_expire_days
        )

        # 用于保存下载的图片数据，供后续动图检测使用
        downloaded_image_data: bytes | None = None

        # 用于保存图片哈希值（相似图片匹配使用）
        phash: str | None = None
        dhash: str | None = None
        is_censor_error = False

        try:
            logger.debug(f"开始审核图片，URL: {image_url}, 群: {group_id}")
            # 如果提供了预计算的MD5，直接使用
            if precalculated_md5:
                md5_hash = precalculated_md5
                logger.debug(f"使用预计算的MD5: {md5_hash}")
            else:
                # 下载图片
                logger.debug("下载图片")
                downloaded_image_data = await download_image(image_url)
                logger.debug(f"图片下载完成，大小: {len(downloaded_image_data)}字节")
                md5_hash = DatabaseManager.calculate_md5(downloaded_image_data)
                logger.debug(f"计算MD5完成: {md5_hash}")

            # 1. 检查人工白名单（最高优先级，全局条目或本群条目命中即放行）
            logger.debug("检查人工白名单")
            if await self._db.check_manual_whitelist(md5_hash, group_id):
                logger.debug(f"图片在人工白名单中，MD5: {md5_hash}")
                return (
                    RiskLevel.Pass,
                    "人工白名单图片",
                    md5_hash,
                    downloaded_image_data,
                    False,
                )

            # 2. 检查人工黑名单（最高优先级，群级条目优先于全局条目）
            logger.debug("检查人工黑名单")
            manual_blacklist_result = await self._db.check_manual_blacklist(
                md5_hash, group_id
            )
            if manual_blacklist_result:
                risk_level, risk_reason = manual_blacklist_result
                logger.debug(
                    f"图片在人工黑名单中，风险等级: {risk_level.name}, 原因: {risk_reason}"
                )
                return (
                    risk_level,
                    f"人工黑名单图片: {risk_reason}",
                    md5_hash,
                    downloaded_image_data,
                    False,
                )

            # 3. 检查自动白名单（如果未关闭）
            disable_auto_whitelist = self._config.get("disable_auto_whitelist", False)
            if not disable_auto_whitelist:
                logger.debug("检查自动白名单")
                if await self._db.check_whitelist(md5_hash, expire_hours, expire_days):
                    logger.debug(f"图片在自动白名单中，MD5: {md5_hash}")
                    return (
                        RiskLevel.Pass,
                        "白名单图片",
                        md5_hash,
                        downloaded_image_data,
                        False,
                    )
            else:
                logger.debug("自动白名单已禁用，跳过检查")

            # 4. 检查自动黑名单（如果未关闭）
            disable_auto_blacklist = self._config.get("disable_auto_blacklist", False)
            if not disable_auto_blacklist:
                logger.debug("检查自动黑名单")
                blacklist_result = await self._db.check_blacklist(
                    md5_hash, expire_hours, expire_days
                )
                if blacklist_result:
                    risk_level, risk_reason = blacklist_result
                    logger.debug(
                        f"图片在黑名单中，风险等级: {risk_level.name}, 原因: {risk_reason}"
                    )
                    return (
                        risk_level,
                        f"黑名单图片: {risk_reason}",
                        md5_hash,
                        downloaded_image_data,
                        False,
                    )
            else:
                logger.debug("自动黑名单已禁用，跳过检查")

            # 5. 相似图片匹配（如果启用）
            enable_similarity = self._config.get("enable_similarity_match", False)
            if enable_similarity:
                logger.debug("开始相似图片匹配检查")
                # 确保有图片数据用于计算哈希
                if downloaded_image_data is None:
                    logger.debug("需要下载图片进行相似度计算")
                    downloaded_image_data = await download_image(image_url)

                # 计算图片哈希值（在线程池中执行以避免阻塞事件循环）
                phash, dhash = await asyncio.to_thread(
                    ImageUtils.calculate_image_hashes, downloaded_image_data
                )
                logger.debug(f"图片哈希计算完成，phash: {phash}, dhash: {dhash}")

                if phash or dhash:
                    # 获取配置的哈希算法和阈值
                    hash_algorithm = self._config.get(
                        "similarity_hash_algorithm", "phash"
                    )
                    hamming_threshold = self._config.get(
                        "similarity_hamming_threshold", 80
                    )

                    # 选择要使用的哈希值
                    target_hash = (
                        phash if hash_algorithm == "phash" and phash else dhash
                    )

                    if target_hash:
                        # 查找相似图片
                        similar_images = await self._db.find_similar_images(
                            target_hash, hash_algorithm, hamming_threshold
                        )

                        if similar_images:
                            # 找到相似图片，取汉明距离最小的
                            best_match = similar_images[0]
                            match_md5, distance, match_risk_level, match_risk_reason = (
                                best_match
                            )

                            if match_risk_level is not None:
                                # 相似图片在黑名单中
                                logger.info(
                                    f"找到相似黑名单图片，MD5: {match_md5}, "
                                    f"汉明距离: {distance}, 风险等级: {match_risk_level.name}"
                                )
                                await self._db.update_hash_hit_count(match_md5)
                                return (
                                    match_risk_level,
                                    f"相似违规图片(汉明距离:{distance}): {match_risk_reason or ''}",
                                    md5_hash,
                                    downloaded_image_data,
                                    False,
                                )
                            else:
                                # 相似图片在白名单中
                                logger.info(
                                    f"找到相似白名单图片，MD5: {match_md5}, "
                                    f"汉明距离: {distance}"
                                )
                                await self._db.update_hash_hit_count(match_md5)
                                return (
                                    RiskLevel.Pass,
                                    f"相似白名单图片(汉明距离:{distance})",
                                    md5_hash,
                                    downloaded_image_data,
                                    False,
                                )

            # 6. 调用API审核
            if not self._image_censor:
                logger.debug("未配置审核器，直接通过")
                return (
                    RiskLevel.Pass,
                    "未配置审核器",
                    md5_hash,
                    downloaded_image_data,
                    False,
                )

            # 确保有图片数据用于检测
            if downloaded_image_data is None:
                logger.debug("需要下载图片进行检测")
                downloaded_image_data = await download_image(image_url)

            # 检测是否为动图（在线程池中执行以避免阻塞事件循环）
            is_animated, frame_count = await asyncio.to_thread(
                GIFCensor.is_animated_image, downloaded_image_data
            )
            logger.debug(f"图片检测: 是否为动图={is_animated}, 帧数={frame_count}")

            # 普通静图检测（始终执行，确保 risk_level 一定有值）
            logger.debug("使用普通静图检测")
            image_input = image_url
            try:
                (
                    risk_level,
                    risk_words,
                    detect_error,
                ) = await self._image_censor.detect_image(
                    image_input, downloaded_image_data, usage_sink, umo=umo
                )
                is_censor_error = detect_error is CENSOR_ERROR
            except CensorError as e:
                # 非公网 URL（如本地路径）且审核器需要公网 URL（如 Aliyun 2.0 baselineCheck
                # 不支持 base64）时，detect_image 会抛 CensorError。
                # 降级为跳过 + 警告，避免整条消息报错；不写入黑白名单/哈希。
                if not image_input.startswith("http"):
                    logger.warning(
                        f"图片无法通过 API 审核（非公网 URL，可能为本地路径），跳过: {e}"
                    )
                    return (
                        RiskLevel.Pass,
                        "非公网URL，跳过API审核",
                        md5_hash,
                        downloaded_image_data,
                        False,
                    )
                raise
            risk_reason = ", ".join(risk_words) if risk_words else ""
            logger.debug(
                f"静图检测完成，风险等级: {risk_level.name}, 原因: {risk_reason}"
            )

            # 如果是动图且启用了动图增强检测，覆盖动图检测结果
            if (
                is_animated
                and frame_count > 1
                and self._config.get("enable_gif_enhanced_detection", False)
                and self._gif_censor
                and self._config.get("image_censor_provider") == "VLAI"
            ):
                logger.info(f"检测到多帧动图，帧数: {frame_count}，启动动图增强检测")
                try:
                    (
                        gif_risk_level,
                        gif_risk_reason,
                        gif_error,
                    ) = await self._gif_censor.detect_animated_image(
                        downloaded_image_data, usage_sink, umo=umo
                    )
                    risk_level, risk_reason = gif_risk_level, gif_risk_reason
                    is_censor_error = gif_error is CENSOR_ERROR
                    logger.debug(
                        f"动图检测完成，风险等级: {risk_level.name}, 原因: {risk_reason}"
                    )
                except Exception as e:
                    logger.error(f"动图增强检测异常: {e}")
                    policy_level = self._error_policy.to_risk_level()
                    logger.warning(
                        f"GIF censor failed, applying fail-closed policy: {policy_level.name}"
                    )
                    risk_level = policy_level
                    risk_reason = f"动图增强检测异常: {e}"
                    is_censor_error = True

            # 7. 根据审核结果更新自动黑白名单（如果未关闭）
            if is_censor_error:
                # Censor/service errors are never auto-whitelisted; under the
                # "review" policy they are blacklisted for human re-review.
                if self._error_policy == CensorErrorPolicy.BLOCK:
                    logger.debug(
                        f"审核异常且策略为 block，跳过写入自动黑名单: {md5_hash}"
                    )
                elif not disable_auto_blacklist:
                    logger.debug(
                        f"审核异常，加入自动黑名单待复审: {md5_hash}, 风险等级: {risk_level.name}"
                    )
                    await self._db.add_to_blacklist(
                        md5_hash,
                        risk_level,
                        risk_reason,
                        base_expire_hours=expire_hours,
                        max_expire_days=expire_days,
                    )
            elif risk_level == RiskLevel.Pass:
                if not disable_auto_whitelist:
                    logger.debug(f"图片审核通过，添加到自动白名单: {md5_hash}")
                    await self._db.add_to_whitelist(
                        md5_hash,
                        base_expire_hours=expire_hours,
                        max_expire_days=expire_days,
                    )
                    logger.debug("添加到自动白名单完成")
                else:
                    logger.debug("自动白名单已禁用，不添加到白名单")

            elif risk_level in (RiskLevel.Review, RiskLevel.Block):
                if not disable_auto_blacklist:
                    logger.debug(
                        f"图片审核违规，添加到自动黑名单: {md5_hash}, 风险等级: {risk_level.name}"
                    )
                    await self._db.add_to_blacklist(
                        md5_hash,
                        risk_level,
                        risk_reason,
                        base_expire_hours=expire_hours,
                        max_expire_days=expire_days,
                    )
                    logger.debug("添加到自动黑名单完成")
                else:
                    logger.debug("自动黑名单已禁用，不添加到黑名单")

            # 如果启用了相似图片匹配，保存哈希到数据库
            if enable_similarity and downloaded_image_data is not None:
                try:
                    # 如果之前没有计算哈希，现在计算
                    if not phash and not dhash:
                        phash, dhash = await asyncio.to_thread(
                            ImageUtils.calculate_image_hashes, downloaded_image_data
                        )
                    # 根据审核结果决定保存的风险等级
                    save_risk_level = (
                        None if risk_level == RiskLevel.Pass else risk_level
                    )
                    save_risk_reason = (
                        None if risk_level == RiskLevel.Pass else risk_reason
                    )
                    await self._db.add_image_hash(
                        md5_hash,
                        phash,
                        dhash,
                        risk_level=save_risk_level,
                        risk_reason=save_risk_reason,
                        base_expire_hours=expire_hours,
                        max_expire_days=expire_days,
                    )
                    log_msg = "白名单" if risk_level == RiskLevel.Pass else "黑名单"
                    logger.debug(f"保存{log_msg}图片哈希完成，MD5: {md5_hash}")
                except Exception as e:
                    logger.debug(f"保存图片哈希失败: {e}")

            logger.debug(
                f"图片审核流程完成，最终结果: 风险等级={risk_level.name}, 原因={risk_reason}, MD5={md5_hash}"
            )
            return (
                risk_level,
                risk_reason,
                md5_hash,
                downloaded_image_data,
                is_censor_error,
            )

        except Exception as e:
            logger.debug(f"图片审核流程异常: {e}")
            raise CensorError(f"图片审核流程异常: {e}")

    @property
    def error_policy(self):
        """Return the configured fail-closed policy for censor errors."""
        return self._error_policy

    def is_image_censor_enabled(self) -> bool:
        """检查是否启用了图片审核"""
        return (
            self._config.get("enable_image_censor", True)
            and self._image_censor is not None
        )
