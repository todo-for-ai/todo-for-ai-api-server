"""项目扩展字段（技术栈 / 标签 / 默认分支 / CLAUDE.md / 多环境 URL / 飞书群）的校验与同步。"""

from urllib.parse import urlparse

from models import (
    ProjectUrl,
    PROJECT_URL_ENVIRONMENTS,
    PROJECT_URL_ENVIRONMENT_ALIASES,
    db,
)

MAX_TECH_STACK_ITEMS = 50
MAX_TECH_STACK_ITEM_LENGTH = 64
MAX_TAGS_ITEMS = 50
MAX_TAG_ITEM_LENGTH = 64
MAX_DEFAULT_BRANCH_LENGTH = 100
MAX_CLAUDE_MD_LENGTH = 200000
MAX_PROJECT_URLS = 200
MAX_URL_LENGTH = 1000
MAX_URL_LABEL_LENGTH = 100
MAX_URL_DESCRIPTION_LENGTH = 500


def parse_bool(value, field_name='value'):
    """把 JSON 中的布尔值/字符串布尔值规范为 bool，非法值抛出 ValueError。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ('1', 'true', 'yes', 'on'):
            return True
        if lowered in ('0', 'false', 'no', 'off', ''):
            return False
    raise ValueError(f'{field_name} must be a boolean')


def normalize_tech_stack(value):
    """规范化技术栈倾向：去空、去重、限制长度。"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError('tech_stack must be an array of strings')
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError('tech_stack must be an array of strings')
        text = item.strip()
        if not text:
            continue
        if len(text) > MAX_TECH_STACK_ITEM_LENGTH:
            raise ValueError(
                f'tech_stack item is too long (max {MAX_TECH_STACK_ITEM_LENGTH} characters)'
            )
        if text not in seen:
            seen.add(text)
            result.append(text)
        if len(result) > MAX_TECH_STACK_ITEMS:
            raise ValueError(
                f'tech_stack supports at most {MAX_TECH_STACK_ITEMS} items'
            )
    return result


def normalize_tags(value):
    """规范化项目标签：去空、去重、限制长度。"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError('tags must be an array of strings')
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError('tags must be an array of strings')
        text = item.strip()
        if not text:
            continue
        if len(text) > MAX_TAG_ITEM_LENGTH:
            raise ValueError(
                f'tags item is too long (max {MAX_TAG_ITEM_LENGTH} characters)'
            )
        if text not in seen:
            seen.add(text)
            result.append(text)
        if len(result) > MAX_TAGS_ITEMS:
            raise ValueError(f'tags supports at most {MAX_TAGS_ITEMS} items')
    return result


def normalize_default_branch(value):
    """规范化 Git 默认分支名，空值回退 main。"""
    if value is None:
        return 'main'
    if not isinstance(value, str):
        raise ValueError('default_branch must be a string')
    text = value.strip()
    if not text:
        return 'main'
    if len(text) > MAX_DEFAULT_BRANCH_LENGTH:
        raise ValueError(
            f'default_branch is too long (max {MAX_DEFAULT_BRANCH_LENGTH} characters)'
        )
    if any(ch.isspace() for ch in text) or text.startswith('/') or text.endswith('/') or '..' in text:
        raise ValueError(f'Invalid default_branch: {value}')
    return text


def normalize_claude_md(value):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError('claude_md must be a string')
    if len(value) > MAX_CLAUDE_MD_LENGTH:
        raise ValueError(f'claude_md is too long (max {MAX_CLAUDE_MD_LENGTH} characters)')
    return value


def normalize_optional_text(value, field_name, max_length):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f'{field_name} must be a string')
    text = value.strip()
    if len(text) > max_length:
        raise ValueError(f'{field_name} is too long (max {max_length} characters)')
    return text or None


def normalize_url_environment(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return 'other'
    if not isinstance(value, str):
        raise ValueError('url environment must be a string')
    key = value.strip().lower()
    normalized = PROJECT_URL_ENVIRONMENT_ALIASES.get(key, key)
    if normalized not in PROJECT_URL_ENVIRONMENTS:
        allowed = ', '.join(PROJECT_URL_ENVIRONMENTS)
        raise ValueError(f'Invalid URL environment: {value}. Allowed: {allowed}')
    return normalized


def validate_url(url):
    text = url.strip()
    if not text:
        raise ValueError('url cannot be empty')
    if len(text) > MAX_URL_LENGTH:
        raise ValueError(f'url is too long (max {MAX_URL_LENGTH} characters)')
    if any(ch.isspace() for ch in text):
        raise ValueError(f'Invalid URL: {text}')
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
        raise ValueError(f'Invalid URL (must start with http:// or https://): {text}')
    return text


def normalize_project_urls(value):
    """校验并规范化多环境 URL 列表。

    支持数组元素为对象：
      {"environment": "test", "label": "Web", "url": "...", "description": "...",
       "is_primary": true, "sort_order": 0}
    也兼容纯字符串（环境归入 other）。
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError('urls must be an array')
    if len(value) > MAX_PROJECT_URLS:
        raise ValueError(f'urls supports at most {MAX_PROJECT_URLS} items')

    result = []
    for index, item in enumerate(value):
        if isinstance(item, str):
            raw = {'url': item}
        elif isinstance(item, dict):
            raw = item
        else:
            raise ValueError(f'urls[{index}] must be an object')

        environment = normalize_url_environment(raw.get('environment'))
        url = raw.get('url')
        if not isinstance(url, str):
            raise ValueError(f'urls[{index}].url must be a string')
        url = validate_url(url)

        label = raw.get('label')
        if label is None:
            label = ''
        if not isinstance(label, str):
            raise ValueError(f'urls[{index}].label must be a string')
        label = label.strip()
        if len(label) > MAX_URL_LABEL_LENGTH:
            raise ValueError(
                f'urls[{index}].label is too long (max {MAX_URL_LABEL_LENGTH} characters)'
            )

        description = raw.get('description')
        if description is None:
            description = ''
        if not isinstance(description, str):
            raise ValueError(f'urls[{index}].description must be a string')
        description = description.strip()
        if len(description) > MAX_URL_DESCRIPTION_LENGTH:
            raise ValueError(
                f'urls[{index}].description is too long '
                f'(max {MAX_URL_DESCRIPTION_LENGTH} characters)'
            )

        is_primary = parse_bool(
            raw.get('is_primary', False), f'urls[{index}].is_primary'
        )

        sort_order = raw.get('sort_order', index)
        if isinstance(sort_order, bool) or sort_order is None:
            sort_order = index
        try:
            sort_order = int(sort_order)
        except (TypeError, ValueError):
            raise ValueError(f'urls[{index}].sort_order must be an integer')

        result.append({
            'environment': environment,
            'label': label,
            'url': url,
            'description': description,
            'is_primary': is_primary,
            'sort_order': sort_order,
        })
    return result


def build_urls_from_legacy(local_url, production_url):
    """从旧字段 local_url / production_url 生成 project_urls 行。"""
    rows = []
    for environment, value in (('local', local_url), ('prod', production_url)):
        if isinstance(value, str) and value.strip():
            rows.append({
                'environment': environment,
                'label': '',
                'url': value,
                'description': '',
                'is_primary': True,
                'sort_order': len(rows),
            })
    return normalize_project_urls(rows) if rows else []


def _pick_environment_url(urls, environment):
    candidates = [u for u in urls if u.get('environment') == environment]
    if not candidates:
        return ''
    candidates.sort(key=lambda u: (not bool(u.get('is_primary')), u.get('sort_order', 0)))
    return candidates[0].get('url', '')


def sync_legacy_url_fields(project, normalized_urls=None):
    """把环境 URL 中的 local / prod 主入口同步回旧字段，保持旧调用方兼容。"""
    if normalized_urls is None:
        normalized_urls = [
            {
                'environment': row.environment,
                'url': row.url,
                'is_primary': bool(row.is_primary),
                'sort_order': row.sort_order or 0,
            }
            for row in project.urls
        ]
    project.local_url = _pick_environment_url(normalized_urls, 'local')
    project.production_url = _pick_environment_url(normalized_urls, 'prod')


def sync_project_urls(project, normalized_urls, created_by=None):
    """用规范化后的列表整体替换项目的环境 URL（写操作）。"""
    project.urls.clear()
    for index, item in enumerate(normalized_urls):
        project.urls.append(ProjectUrl(
            project_id=project.id,
            environment=item['environment'],
            label=item['label'],
            url=item['url'],
            description=item['description'],
            is_primary=item['is_primary'],
            sort_order=item['sort_order'],
            created_by=created_by,
        ))
    sync_legacy_url_fields(project, normalized_urls)


def sync_legacy_field_to_urls(project, environment, raw_url, created_by=None):
    """兼容旧客户端只传 local_url / production_url 的更新场景。"""
    if raw_url is None:
        raw_url = ''
    if not isinstance(raw_url, str):
        raise ValueError(f'{environment} url must be a string')
    url = raw_url.strip()
    if url and len(url) > 500:
        raise ValueError('legacy url is too long (max 500 characters)')

    existing = [row for row in project.urls if row.environment == environment]
    if not url:
        for row in existing:
            project.urls.remove(row)
    elif existing:
        target = next((row for row in existing if row.is_primary), existing[0])
        target.url = url
    else:
        project.urls.append(ProjectUrl(
            project_id=project.id,
            environment=environment,
            label='',
            url=url,
            description='',
            is_primary=True,
            sort_order=0,
            created_by=created_by,
        ))

    if environment == 'local':
        project.local_url = url
    elif environment == 'prod':
        project.production_url = url


def parse_profile_payload(data):
    """提取并校验请求中出现的项目扩展字段。

    返回 (updates, error_message)。updates 中 urls 为规范化后的列表（不存在则无该键）。
    """
    updates = {}
    try:
        if 'tech_stack' in data:
            updates['tech_stack'] = normalize_tech_stack(data.get('tech_stack'))
        if 'tags' in data:
            updates['tags'] = normalize_tags(data.get('tags'))
        if 'default_branch' in data:
            updates['default_branch'] = normalize_default_branch(data.get('default_branch'))
        if 'claude_md' in data:
            updates['claude_md'] = normalize_claude_md(data.get('claude_md'))
        if 'feishu_group_linked' in data:
            updates['feishu_group_linked'] = parse_bool(
                data.get('feishu_group_linked'), 'feishu_group_linked'
            )
        if 'feishu_chat_id' in data:
            updates['feishu_chat_id'] = normalize_optional_text(
                data.get('feishu_chat_id'), 'feishu_chat_id', 128
            )
        if 'feishu_group_name' in data:
            updates['feishu_group_name'] = normalize_optional_text(
                data.get('feishu_group_name'), 'feishu_group_name', 255
            )
        if 'urls' in data:
            updates['urls'] = normalize_project_urls(data.get('urls'))
    except ValueError as exc:
        return None, str(exc)
    return updates, None
