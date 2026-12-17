"""兼容薄壳：实现已迁到独立包 ``personal-agent``。"""

from personal_agent.platform.service import inbox_bundle  # noqa: F401

__all__ = ['inbox_bundle']
