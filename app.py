#!/usr/bin/env python3
"""
Todo for AI - Flask 应用入口

主要功能:
- Flask 应用初始化
- 数据库连接
- API 路由注册
- MCP 服务器启动
"""

import os
import threading
from flask import Flask, jsonify
from flask_cors import CORS
from flask_migrate import Migrate
from flask_socketio import SocketIO

# 导入模型和配置
from models import db
from core.config import config
from core.middleware import setup_all_middleware
from core.github_config import github_service
from core.google_config import google_service
from core.redis_client import get_redis_client

socketio = SocketIO(cors_allowed_origins="*", async_mode='threading')


def create_app(config_name=None):
    """应用工厂函数"""
    if config_name is None:
        config_name = os.environ.get('FLASK_ENV', 'development')
    
    app = Flask(__name__)
    # 兼容 /path 与 /path/，避免前端请求尾斜杠时出现误判 404
    app.url_map.strict_slashes = False
    app.config.from_object(config[config_name])

    # 初始化 SocketIO
    socketio.init_app(app)
    from api.agent_runtime_websocket import AgentRuntimeNamespace
    from api.user_websocket import UserNamespace
    socketio.on_namespace(AgentRuntimeNamespace())
    # 把 WS 在线判定注入 services 层（分层约束：services 不静态 import api）。
    # 这样自主循环的「等待执行者」能即时感知连接，而不是只靠心跳新鲜度。
    try:
        from services.agent_presence import register_connection_checker
        from api.agent_runtime_websocket import is_agent_connected
        register_connection_checker(is_agent_connected)
    except Exception:  # noqa: BLE001 — 钩子注册失败不影响启动
        pass
    socketio.on_namespace(UserNamespace())

    # 初始化配置
    config[config_name].init_app(app)
    
    # 初始化扩展
    db.init_app(app)

    # 初始化Session存储 (解决OAuth state不匹配问题)
    session_dir = app.config.get('SESSION_FILE_DIR', '/tmp/flask-sessions')
    os.makedirs(session_dir, exist_ok=True)

    # 初始化CORS（开发环境必需，生产环境可选）
    CORS(app,
         origins=app.config['CORS_ORIGINS'],
         supports_credentials=True,
         allow_headers=['Content-Type', 'Authorization'],
         methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'])

    # 初始化OAuth服务
    github_service.init_app(app)

    # 初始化Google OAuth服务（如果配置了的话）
    try:
        google_service.init_app(app)
    except ValueError as e:
        # Google OAuth配置缺失，跳过初始化
        app.logger.warning(f"Google OAuth未配置: {e}")
        pass

    # 数据库迁移
    migrate = Migrate(app, db)

    # 设置中间件
    setup_all_middleware(app)

    # 注册蓝图
    register_blueprints(app)

    # 注册命令
    register_commands(app)
    
    return app


def register_blueprints(app):
    """注册蓝图"""
    # 基础路由
    @app.route('/')
    def index():
        from api.base import ApiResponse
        return ApiResponse.success(
            data={
                'service': 'Todo for AI API',
                'version': '1.0.0',
                'status': 'running'
            },
            message='Welcome to Todo for AI API'
        ).to_response()

    @app.route('/health')
    def health_check():
        """健康检查 - 行业标准路径"""
        from api.base import ApiResponse
        try:
            # 测试数据库连接
            with db.engine.connect() as connection:
                connection.execute(db.text('SELECT 1'))
            db_status = 'connected'
        except Exception as e:
            db_status = f'error: {str(e)}'

        try:
            redis_client = get_redis_client()
            if redis_client:
                redis_status = 'connected'
            else:
                redis_status = 'disabled_or_unavailable'
        except Exception as e:
            redis_status = f'error: {str(e)}'

        return ApiResponse.success(
            data={
                'status': 'healthy',
                'database': db_status,
                'redis': redis_status
            },
            message='Service is healthy'
        ).to_response()


    @app.route('/todo-for-ai/api/v1/health')
    def api_health_check():
        """API健康检查 - 标准路径"""
        from api.base import ApiResponse
        try:
            # 测试数据库连接
            with db.engine.connect() as connection:
                connection.execute(db.text('SELECT 1'))
            db_status = 'connected'
        except Exception as e:
            db_status = f'error: {str(e)}'

        try:
            redis_client = get_redis_client()
            if redis_client:
                redis_status = 'connected'
            else:
                redis_status = 'disabled_or_unavailable'
        except Exception as e:
            redis_status = f'error: {str(e)}'

        return ApiResponse.success(
            data={
                'status': 'healthy',
                'service': 'Todo for AI API',
                'version': '1.0.0',
                'database': db_status,
                'redis': redis_status,
                'environment': app.config.get('ENV', 'development')
            },
            message='API service is healthy'
        ).to_response()
    
    # 注册API蓝图
    from api.auth import auth_bp
    from api.memory import memory_bp
    from api.projects import projects_bp
    from api.tasks import tasks_bp
    from api.context_rules import context_rules_bp
    from api.tokens import tokens_bp
    mcp_bp = None
    try:
        from api.mcp import mcp_bp
    except Exception as e:
        app.logger.warning(f"MCP blueprint disabled: {e}")
    from api.docs import docs_bp
    from api.pins import pins_bp
    from api.dashboard import dashboard_bp
    from api.users import users_bp
    from api.user_settings import user_settings_bp
    from api.system_settings import system_settings_bp
    from api.api_tokens import api_tokens_bp
    from api.custom_prompts import custom_prompts_bp
    from api.agents import agents_bp
    from api.sse import sse_bp
    from api.organizations import organizations_bp
    from api.task_labels import task_labels_bp
    from api.agent_workspace_agents import agent_workspace_agents_bp
    from api.agent_workspace_keys import agent_workspace_keys_bp
    from api.agent_workspace_soul import agent_workspace_soul_bp
    from api.agent_workspace_secrets import agent_workspace_secrets_bp
    from api.agent_runtime_auth import agent_runtime_auth_bp
    from api.agent_runtime_pull import agent_runtime_pull_bp
    from api.agent_personal_runtime import agent_personal_runtime_bp
    from api.agent_personal_chat import agent_personal_chat_bp
    from api.agent_runtime_commit import agent_runtime_commit_bp
    from api.agent_runtime_grants import agent_runtime_grants_bp
    from api.agent_runtime_interactions import agent_runtime_interactions_bp
    from api.agent_runtime_mgmt import agent_runtime_mgmt_bp
    from api.agent_runtime_monitor import agent_runtime_monitor_bp
    from api.agent_runtime_llm_metrics import agent_runtime_llm_metrics_bp
    from api.llm_metrics import llm_metrics_bp
    from api.agent_runtime_notifications import agent_runtime_notifications_bp
    from api.agent_interaction_governance import agent_interaction_governance_bp
    from api.agent_approval_queue import approval_queue_bp
    from api.agent_automation import agent_automation_bp
    from api.channels import channels_bp
    from api.organization_agent_members import organization_agent_members_bp
    from api.task_logs import task_logs_bp
    from api.agent_workspace_insights import agent_workspace_insights_bp
    from api.notifications import notifications_bp
    from api.inbox import inbox_bp, agent_inbox_bp
    from api.agent_role_templates import agent_role_templates_bp
    from api.agent_teams import agent_teams_bp
    from api.agent_team_orchestration import agent_team_orchestration_bp
    from api.agent_analytics import agent_analytics_bp
    from api.ai_task_assistant import ai_task_assistant_bp
    from api.ai_task_split import ai_task_split_bp
    from api.admin_ai_config import admin_ai_config_bp
    from api.openai_compatible import openai_bp
    from api.agent_audit import audit_bp
    from api.agent_governance_rules import gov_rules_bp
    from api.agent_performance import perf_bp
    from api.github_proxy import github_proxy_bp
    from api.project_repo import project_repo_bp
    from api.github_app import github_app_bp
    from api.goals import goals_bp
    from api.budgets import budgets_bp
    from api.agent_budget_approval import budget_approval_bp
    from api.llm_gateway import llm_gateway_bp
    from api.knowledge_curation import knowledge_curation_bp
    from api.insight_actions import insight_actions_bp
    from api.marketplace import marketplace_bp
    from api.open_protocol import open_protocol_bp
    from api.enterprise import enterprise_bp
    from api.connectors import connectors_bp
    from api.webhooks import webhooks_bp
    from api.deploy_check import deploy_check_bp
    from api.system_monitor import system_monitor_bp
    from api.execution_nodes import execution_nodes_bp
    from api.federation import federation_bp
    from api.client_sessions import client_sessions_bp

    app.register_blueprint(auth_bp, url_prefix='/todo-for-ai/api/v1/auth')
    app.register_blueprint(memory_bp, url_prefix='/todo-for-ai/api/v1/memory')
    app.register_blueprint(projects_bp, url_prefix='/todo-for-ai/api/v1/projects')
    app.register_blueprint(tasks_bp, url_prefix='/todo-for-ai/api/v1/tasks')
    app.register_blueprint(context_rules_bp, url_prefix='/todo-for-ai/api/v1/context-rules')
    app.register_blueprint(tokens_bp, url_prefix='/todo-for-ai/api/v1/tokens')
    if mcp_bp is not None:
        app.register_blueprint(mcp_bp, url_prefix='/todo-for-ai/api/v1/mcp')
    app.register_blueprint(docs_bp, url_prefix='/todo-for-ai/api/v1/docs')
    app.register_blueprint(pins_bp, url_prefix='/todo-for-ai/api/v1/pins')
    app.register_blueprint(dashboard_bp, url_prefix='/todo-for-ai/api/v1/dashboard')
    app.register_blueprint(users_bp, url_prefix='/todo-for-ai/api/v1/users')
    app.register_blueprint(user_settings_bp, url_prefix='/todo-for-ai/api/v1/user-settings')
    app.register_blueprint(system_settings_bp, url_prefix='/todo-for-ai/api/v1/system-settings')
    app.register_blueprint(api_tokens_bp, url_prefix='/todo-for-ai/api/v1/api-tokens')
    app.register_blueprint(custom_prompts_bp, url_prefix='/todo-for-ai/api/v1/custom-prompts')
    # Personal Agent（个人代理）的用户视角端点在 agents_bp 的 /personal 下；
    # 实现位于独立包 personal-agent，本仓库只做宿主适配。
    app.register_blueprint(agents_bp, url_prefix='/todo-for-ai/api/v1/agents')

    app.register_blueprint(sse_bp, url_prefix='/todo-for-ai/api/v1/sse')
    app.register_blueprint(organizations_bp, url_prefix='/todo-for-ai/api/v1/organizations')
    app.register_blueprint(task_labels_bp, url_prefix='/todo-for-ai/api/v1/task-labels')
    app.register_blueprint(agent_workspace_agents_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_workspace_keys_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_workspace_soul_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_workspace_secrets_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_auth_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_pull_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_personal_runtime_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_personal_chat_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_commit_bp, url_prefix='/todo-for-ai/api/v1')
    # Agent 游标拉取任务聊天：daemon 侧路径为 /agent/tasks/<id>/chat，
    # 而路由定义在 tasks_bp 的 /agent/<id>/chat（前缀 tasks 后是 /tasks/agent/<id>/chat）。
    # 真实 runtime 每次 attempt 都 404，交互式会话的「用户留言注入」随之失效。
    # 兼容别名校验通过后统一转发到同一视图函数（tasks_bp 视图允许被复用）。
    from api.tasks.routes_agent_chat import get_agent_chat as _get_agent_chat_view
    app.add_url_rule(
        '/todo-for-ai/api/v1/agent/tasks/<int:task_id>/chat',
        endpoint='agent_task_chat_alias',
        view_func=_get_agent_chat_view,
        methods=['GET'],
    )
    app.register_blueprint(agent_runtime_grants_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_interactions_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_mgmt_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_monitor_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_llm_metrics_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(llm_metrics_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_runtime_notifications_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_interaction_governance_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(approval_queue_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_automation_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(channels_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(organization_agent_members_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(task_logs_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_workspace_insights_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(notifications_bp, url_prefix='/todo-for-ai/api/v1/notifications')
    app.register_blueprint(inbox_bp, url_prefix='/todo-for-ai/api/v1/inbox')
    app.register_blueprint(agent_inbox_bp, url_prefix='/todo-for-ai/api/v1/agent/inbox')
    app.register_blueprint(agent_role_templates_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_teams_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_team_orchestration_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(agent_analytics_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(ai_task_assistant_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(ai_task_split_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(admin_ai_config_bp, url_prefix='/todo-for-ai/api/v1/admin/ai-config')
    app.register_blueprint(openai_bp, url_prefix='/v1')
    app.register_blueprint(audit_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(gov_rules_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(perf_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(github_proxy_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(project_repo_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(github_app_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(goals_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(budgets_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(budget_approval_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(llm_gateway_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(knowledge_curation_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(insight_actions_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(marketplace_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(open_protocol_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(enterprise_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(connectors_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(webhooks_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(deploy_check_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(system_monitor_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(execution_nodes_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(client_sessions_bp, url_prefix='/todo-for-ai/api/v1')
    app.register_blueprint(federation_bp, url_prefix='/todo-for-ai/api/v1')





def register_commands(app):
    """注册命令行命令"""
    
    @app.cli.command()
    def init_db():
        """初始化数据库"""
        db.create_all()
        print('Database initialized.')
    
    @app.cli.command()
    def reset_db():
        """重置数据库"""
        db.drop_all()
        db.create_all()
        print('Database reset.')


def _prewarm_dashboard_cache_on_startup(flask_app):
    """启动后异步预热 dashboard 缓存，降低首个用户请求冷启动耗时"""
    with flask_app.app_context():
        try:
            from models import User, UserStatus
            from api.dashboard import (
                _build_dashboard_stats,
                _dashboard_cache_set,
                DASHBOARD_STATS_CACHE_TTL_SECONDS,
                DASHBOARD_STATS_STALE_TTL_SECONDS,
            )

            prewarm_users = int(os.environ.get('DASHBOARD_PREWARM_USERS', '3'))
            active_users = User.query.filter(
                User.status == UserStatus.ACTIVE
            ).order_by(
                User.last_active_at.desc(),
                User.id.desc()
            ).limit(
                prewarm_users
            ).all()

            for user in active_users:
                cache_key = f"user:{user.id}:stats:v2"
                data = _build_dashboard_stats(user.id)
                _dashboard_cache_set(
                    cache_key,
                    data,
                    DASHBOARD_STATS_CACHE_TTL_SECONDS,
                    DASHBOARD_STATS_STALE_TTL_SECONDS
                )
            flask_app.logger.info(f"Dashboard cache prewarm finished for {len(active_users)} users")
        except Exception as e:
            flask_app.logger.warning(f"Dashboard cache prewarm failed: {e}")


def start_dashboard_cache_prewarm(flask_app):
    """根据开关启动 dashboard 预热线程"""
    enabled = os.environ.get('DASHBOARD_PREWARM_ON_STARTUP', 'true').lower() == 'true'
    if not enabled:
        return
    blocking = os.environ.get('DASHBOARD_PREWARM_BLOCKING', 'false').lower() == 'true'
    if blocking:
        _prewarm_dashboard_cache_on_startup(flask_app)
        return
    thread = threading.Thread(
        target=_prewarm_dashboard_cache_on_startup,
        args=(flask_app,),
        daemon=True
    )
    thread.start()


# 创建应用实例 (只在非测试模式下自动创建)
if os.environ.get('FLASK_ENV') != 'testing':
    app = create_app()

    # 在应用启动时创建数据库表
    with app.app_context():
        db.create_all()
        start_dashboard_cache_prewarm(app)
    print('✅ 数据库表已创建/更新')


def _start_background_schedulers(flask_app):
    """启动可选的后台调度器（未显式启用时各自直接返回）。

    仅在模块级 app 存在时调用；testing 模式下 create_app 由用例自行调，
    不存在模块级 app，不应触发调度器（原实现会在测试里刷三条
    `name 'app' is not defined` 告警）。
    """
    # Start the built-in orchestrator scheduler if enabled (ORCHESTRATOR_ENABLED=true)
    try:
        from core.orchestrator_scheduler import start_scheduler
        if start_scheduler(flask_app):
            print('🧭 全局协作编排调度器已启动')
    except Exception as _e:
        print(f'⚠️ 编排调度器启动失败: {_e}')

    # Start the GoalLoop multi-day watchdog if enabled (GOAL_LOOP_WATCHDOG_ENABLED=true)
    try:
        from core.goal_loop_watchdog import start_goal_loop_watchdog
        if start_goal_loop_watchdog(flask_app):
            print('🐕 目标循环看门狗已启动（多日续航巡检）')
    except Exception as _e:
        print(f'⚠️ 目标循环看门狗启动失败: {_e}')

    # Start the Agent cron trigger scheduler if enabled (AGENT_CRON_SCHEDULER_ENABLED=true)
    try:
        from core.agent_cron_scheduler import start_scheduler as start_agent_cron_scheduler
        if start_agent_cron_scheduler(flask_app):
            print('⏰ Agent 定时触发调度器已启动（cron 触发/定时建任务）')
    except Exception as _e:
        print(f'⚠️ Agent 定时触发调度器启动失败: {_e}')

    # Personal Agent 主动推送（收件箱摘要 → 助手消息），默认关闭
    # 开启方式：PERSONAL_AGENT_DIGEST_INTERVAL=<秒>（单进程部署生效）
    try:
        from api.personal_agent_digest import start as start_pa_digest
        if start_pa_digest(flask_app):
            print('📬 个人代理主动推送已启动（收件箱摘要）')
    except Exception as _e:
        print(f'⚠️ 个人代理主动推送启动失败: {_e}')


if 'app' in globals():
    _start_background_schedulers(app)

# 云端 Agent Pod 回源地址（Pod → 平台 API）：默认公网地址，
# 本地/内网部署用 API_BASE_URL 环境变量覆盖（如 http://host.docker.internal:50110/...）
if os.getenv('API_BASE_URL'):
    from core.config import Config as _runtime_config
    _runtime_config.API_BASE_URL = os.getenv('API_BASE_URL')
    print(f'☁️ 云端 Agent 回源地址: {_runtime_config.API_BASE_URL}')


if __name__ == '__main__':
    # 开发服务器
    port = int(os.environ.get('PORT', 50110))
    host = os.environ.get('HOST', '127.0.0.1')
    
    print(f"🚀 启动 Todo for AI 服务器...")
    print(f"📍 地址: http://{host}:{port}")
    print(f"🗄️ 数据库: {app.config['SQLALCHEMY_DATABASE_URI']}")
    print(f"🔧 环境: {app.config.get('ENV', 'development')}")
    
    socketio.run(app, host=host, port=port, debug=app.config['DEBUG'], use_reloader=False, allow_unsafe_werkzeug=True)
