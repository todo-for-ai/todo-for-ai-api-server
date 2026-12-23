"""项目环境 URL 模型。

同一个环境（local/dev/test/pre/prod/other）允许配置多个入口 URL，
例如测试环境同时有 Web、API、管理后台，或者生产环境有主站和备用域名。

旧字段 `projects.local_url` / `projects.production_url` 保留兼容，
由 API 在写入时与 `project_urls` 中该环境的主入口保持同步。
"""

from sqlalchemy import Boolean, Column, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import relationship

from .base import BaseModel


PROJECT_URL_ENVIRONMENTS = (
    'local',
    'dev',
    'test',
    'pre',
    'prod',
    'other',
)

PROJECT_URL_ENVIRONMENT_ALIASES = {
    'development': 'dev',
    'dev': 'dev',
    'local': 'local',
    'test': 'test',
    'testing': 'test',
    'qa': 'test',
    'pre': 'pre',
    'preprod': 'pre',
    'pre-production': 'pre',
    'preproduction': 'pre',
    'staging': 'pre',
    'stage': 'pre',
    'prod': 'prod',
    'production': 'prod',
    'online': 'prod',
    'other': 'other',
}

PROJECT_URL_ENVIRONMENT_LABELS = {
    'local': '本地',
    'dev': '开发',
    'test': '测试',
    'pre': '预发',
    'prod': '生产',
    'other': '其他',
}


class ProjectUrl(BaseModel):
    """项目某个环境下的访问入口 URL。"""

    __tablename__ = 'project_urls'

    project_id = Column(
        Integer,
        ForeignKey('projects.id'),
        nullable=False,
        index=True,
        comment='所属项目ID',
    )
    environment = Column(
        String(20),
        nullable=False,
        default='other',
        index=True,
        comment='环境: local/dev/test/pre/prod/other',
    )
    label = Column(
        String(100),
        nullable=False,
        default='',
        comment='入口名称，如 Web / API / 管理后台',
    )
    url = Column(String(1000), nullable=False, comment='访问地址')
    description = Column(Text, comment='备注说明')
    is_primary = Column(
        Boolean,
        nullable=False,
        default=False,
        comment='是否该环境主入口',
    )
    sort_order = Column(
        Integer,
        nullable=False,
        default=0,
        comment='排序值，越小越靠前',
    )

    project = relationship('Project', back_populates='urls')

    __table_args__ = (
        Index('ix_project_urls_project_env', 'project_id', 'environment'),
    )

    def to_dict(self):
        result = super().to_dict()
        result['environment'] = self.environment or 'other'
        result['label'] = self.label or ''
        result['url'] = self.url or ''
        result['description'] = self.description or ''
        result['is_primary'] = bool(self.is_primary)
        result['sort_order'] = int(self.sort_order or 0)
        return result

    def __repr__(self):
        return f'<ProjectUrl {self.id}: project={self.project_id} {self.environment} {self.url}>'
