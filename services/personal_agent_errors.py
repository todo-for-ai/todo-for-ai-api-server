"""Personal Agent 领域错误类型。

单独成模块，避免 personal_agent 与 personal_agent_messages 之间的循环导入；
API 层通过 ``services.personal_agent`` 的再导出保持原有捕获路径。
"""


class PersonalAgentError(ValueError):
    """Personal Agent 业务错误（API 层转 400）。"""


class PersonalAgentAccessError(PermissionError):
    """Personal Agent 权限错误（API 层转 403/404）。"""
