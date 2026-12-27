"""``PersonalAgentProfile.settings`` 的写入校验（PUT /agents/personal）。

``settings`` 是 JSON 列，契约层允许自由扩展；但不能「什么都收」：
- ``push`` 块强校验（见 ``personal_agent_digest.normalize_push_settings``）；
- ``persona_preset`` 只接受四档预设名或 null；
- ``skills`` 只接受 ``tasks/reminders/inbox/memory`` 四个布尔键。

失败一律返回 ``(None, 错误消息)``，由路由转成 400；成功返回清理后的
dict（**整块替换**，调用方必须先读旧值再合并本次要改的键）。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

# 与契约层 ``chat_service.PERSONA_PRESETS`` 保持一致（那里是唯一实现方，
# 这里只做写入侧校验；两边不一致时以契约层为行为准，本处仅拦非法输入）。
PERSONA_PRESETS = ('brief', 'professional', 'warm', 'playful')
SKILL_KEYS = ('tasks', 'reminders', 'inbox', 'memory')


def normalize_agent_settings(settings: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """校验 ``settings``：返回 ``(cleaned, error)``，二者必有其一为 None。"""
    if settings is None:
        return None, None
    if not isinstance(settings, dict):
        return None, 'settings must be an object'

    cleaned = dict(settings)

    preset = cleaned.get('persona_preset')
    if preset is not None:
        if not isinstance(preset, str):
            return None, 'settings.persona_preset must be a string'
        preset = preset.strip()
        if preset == '':
            cleaned.pop('persona_preset', None)
        elif preset not in PERSONA_PRESETS:
            return None, ('settings.persona_preset must be one of '
                          f'{", ".join(PERSONA_PRESETS)}')
        else:
            cleaned['persona_preset'] = preset

    skills = cleaned.get('skills')
    if skills is not None:
        if not isinstance(skills, dict):
            return None, 'settings.skills must be an object'
        unknown = sorted(set(skills) - set(SKILL_KEYS))
        if unknown:
            return None, (f'settings.skills has unknown keys: {", ".join(unknown)}; '
                          f'allowed: {", ".join(SKILL_KEYS)}')
        cleaned_skills = {}
        for key in SKILL_KEYS:
            if key not in skills:
                continue
            value = skills[key]
            if not isinstance(value, bool):
                return None, f'settings.skills.{key} must be a boolean'
            cleaned_skills[key] = value
        if cleaned_skills:
            cleaned['skills'] = cleaned_skills
        else:
            cleaned.pop('skills', None)

    from api.personal_agent_digest import normalize_push_settings
    cleaned, err = normalize_push_settings(cleaned)
    if err:
        return None, err
    return cleaned, None
