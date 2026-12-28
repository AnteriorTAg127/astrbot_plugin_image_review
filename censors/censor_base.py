"""
内容审核基类模块
定义审核服务的通用接口和异常类
"""

from abc import ABC, abstractmethod
from enum import Enum
from typing import Any

from .error_policy import CENSOR_ERROR

# Re-exported for censor implementations that return a structured error marker.
__all__ = ["RiskLevel", "CensorError", "CensorBase", "CENSOR_ERROR"]


class RiskLevel(Enum):
    """风险等级枚举"""

    Pass = 0
    Review = 1
    Block = 2


class CensorError(Exception):
    """内容审核异常"""

    def __init__(self, message: str):
        self.message = message
        super().__init__(self.message)


class CensorBase(ABC):
    """内容审核基类"""

    def __init__(self, config: dict[str, Any]):
        """
        初始化审核器

        Args:
            config: 配置字典
        """
        self._config = config

    @abstractmethod
    async def detect_text(self, text: str) -> tuple[RiskLevel, set[str]]:
        """
        检测文本内容

        Args:
            text: 待检测文本

        Returns:
            (风险等级, 风险词集合)
        """
        pass

    @abstractmethod
    async def detect_image(
        self,
        image: str,
        image_data: bytes | None = None,
        usage_sink: "Any | None" = None,
        umo: str | None = None,
    ) -> tuple[RiskLevel, set[str], object | None]:
        """
        检测图片内容

        Args:
            image: 图片URL或base64字符串
            image_data: 已下载的图片数据（可选，如果提供则跳过下载）
            usage_sink: 可选用量收集回调，签名 ``usage_sink(provider_id, usage)``，
                每次 LLM 调用成功后上报（provider_id 为实际应答的提供商，
                usage 为框架 TokenUsage，可能为 None）。用于成本统计。
            umo: unified_msg_origin，用于解析当前会话默认 LLM 提供商

        Returns:
            (风险等级, 风险描述集合, 可选的结构化审核异常标记 CENSOR_ERROR)
            第三个元素为 CENSOR_ERROR 表示服务/解析失败而非真实违规。
        """
        pass

    def _split_text(self, text: str, max_length: int = 600) -> list[str]:
        """
        将长文本分割成多个小段

        Args:
            text: 原始文本
            max_length: 每段最大长度

        Returns:
            文本段列表
        """
        if len(text) <= max_length:
            return [text]

        chunks = []
        for i in range(0, len(text), max_length):
            chunks.append(text[i : i + max_length])
        return chunks

    async def __aenter__(self):
        """异步上下文管理器入口"""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """异步上下文管理器出口"""
        try:
            await self.close()
        except Exception as e:
            # 记录异常但不掩盖原始异常
            import logging

            logging.getLogger(__name__).error(f"关闭审核器资源时发生异常: {e}")

    @abstractmethod
    async def close(self):
        """关闭资源"""
        pass
