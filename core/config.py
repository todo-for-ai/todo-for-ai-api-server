"""
Flask 应用配置
"""

import os
from dotenv import load_dotenv

def load_env_files():
    """
    加载环境变量文件，支持多种启动方式：
    1. 本地启动: 读取根目录/.env
    2. Docker环境变量传递: 不加载文件，直接使用环境变量
    3. Docker文件传递: 通过ENV_FILE环境变量指定.env文件路径
    """
    # 获取当前文件所在目录（backend/app/）
    current_dir = os.path.dirname(os.path.abspath(__file__))
    backend_dir = os.path.dirname(current_dir)  # backend/
    project_root = os.path.dirname(backend_dir)  # 项目根目录

    # 检查是否通过ENV_FILE环境变量指定了.env文件路径
    env_file_path = os.environ.get('ENV_FILE')
    if env_file_path:
        if os.path.exists(env_file_path):
            print(f"📄 加载指定的环境变量文件: {env_file_path}")
            load_dotenv(env_file_path)
            return env_file_path
        else:
            print(f"⚠️  指定的环境变量文件不存在: {env_file_path}")

    # Docker 环境：优先使用注入环境变量，不从项目根目录加载 .env
    if os.environ.get('DOCKER_ENV') == 'true':
        print("🐳 Docker环境检测到，使用环境变量配置")
        return "environment_variables"

    # 本地启动：读取根目录.env
    root_env = os.path.join(project_root, '.env')
    if os.path.exists(root_env):
        print(f"📄 本地启动 - 加载环境变量(覆盖旧值): {root_env}")
        # 本地开发常见场景是 shell 中遗留了旧 DATABASE_URL，这里强制以项目 .env 为准
        load_dotenv(root_env, override=True)
        return root_env
    else:
        print("⚠️  未找到环境变量文件，使用默认配置")
        return None

# 加载环境变量
loaded_env_file = load_env_files()


class Config:
    """基础配置类"""
    
    # Flask 基础配置
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'dev-secret-key-change-in-production'

    # Session 配置 (解决OAuth state不匹配问题)
    SESSION_TYPE = 'filesystem'
    SESSION_PERMANENT = False
    SESSION_USE_SIGNER = True
    SESSION_KEY_PREFIX = 'todo-for-ai:'
    SESSION_FILE_DIR = '/tmp/flask-sessions'

    # 站点对外地址（自建部署的连接链接基地址；空则回退官方域名）
    FRONTEND_URL = os.environ.get('FRONTEND_URL', '')

    # Agent 运行时环境后端（k8s | docker | compose | baremetal | remote）
    RUNTIME_PROVIDER = os.environ.get('RUNTIME_PROVIDER', 'k8s')
    DOCKER_RUNTIME_IMAGE = os.environ.get('DOCKER_RUNTIME_IMAGE', 'todo4ai/agent-runtime:latest')
    DOCKER_RUNTIME_NETWORK = os.environ.get('DOCKER_RUNTIME_NETWORK', '')
    DOCKER_API_BASE_URL = os.environ.get('DOCKER_API_BASE_URL', '')
    COMPOSE_RUNTIME_DIR = os.environ.get('COMPOSE_RUNTIME_DIR', '/tmp/todo4ai-compose')
    BAREMETAL_STATE_DIR = os.environ.get('BAREMETAL_STATE_DIR', '/tmp/todo4ai-baremetal')
    BAREMETAL_RUNTIME_COMMAND = os.environ.get('BAREMETAL_RUNTIME_COMMAND', '')
    BAREMETAL_RUNTIME_CWD = os.environ.get('BAREMETAL_RUNTIME_CWD', '')
    # remote 后端：daemon 心跳新鲜窗（秒），超过视为离线
    REMOTE_ONLINE_WINDOW_SECONDS = int(os.environ.get('REMOTE_ONLINE_WINDOW_SECONDS', '90'))

    
    # 数据库配置
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL') or \
        'mysql+pymysql://root:password@localhost:3306/todo_for_ai'
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # 连接池：pool_size 默认只有 5 且 max_overflow=0，意味着**任何并发超过 5**
    # 的请求都会在 pool_timeout 后直接失败（不只是个人代理，全站接口都受影响；
    # 流式接口因为「请求线程 + nova 后台线程」各占一条，更容易撞上）。
    # 这里按 socketio threading 模式的实际并发上调，并允许溢出兜住峰值。
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_pre_ping': True,
        'pool_recycle': 300,
        'pool_timeout': 30,
        'pool_size': int(os.environ.get('SQLALCHEMY_POOL_SIZE', '20')),
        'max_overflow': int(os.environ.get('SQLALCHEMY_MAX_OVERFLOW', '20')),
    }
    
    # 文件上传配置
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER') or 'uploads'
    MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', 16 * 1024 * 1024))  # 16MB
    ALLOWED_EXTENSIONS = {
        'txt', 'pdf', 'png', 'jpg', 'jpeg', 'gif', 'doc', 'docx', 
        'xls', 'xlsx', 'ppt', 'pptx', 'zip', 'rar', 'md'
    }

    # CORS 配置（开发环境需要，生产环境可选）
    CORS_ORIGINS = os.environ.get('CORS_ORIGINS', 'http://localhost:5173,http://localhost:50111,http://localhost:50112').split(',')

    # JWT 配置
    JWT_SECRET_KEY = os.environ.get('JWT_SECRET_KEY') or SECRET_KEY
    JWT_ACCESS_TOKEN_EXPIRES = 86400  # 1 day (24 hours)
    # PyJWT ≥2.10 默认校验 sub 必须是字符串；历史令牌的 sub 是 int，
    # 开着会把老用户全部登出。签发侧已统一转 str（user_identity_loader），
    # 这里放宽解码侧，保证升级期间新旧令牌都能用。
    JWT_VERIFY_SUB = False
    JWT_REFRESH_TOKEN_EXPIRES = 2592000  # 30 days (1 month)
    # SSE / EventSource 通过 ?token=<JWT> 携带登录令牌，仅由
    # unified_sse_auth_required 显式指定 locations=['query_string'] 时生效。
    JWT_QUERY_STRING_NAME = 'token'

    # Redis 配置（默认本地启动无密码）
    REDIS_ENABLED = os.environ.get('REDIS_ENABLED', 'true').lower() == 'true'
    DASHBOARD_CACHE_ENABLED = os.environ.get('DASHBOARD_CACHE_ENABLED', 'true').lower() == 'true'
    REDIS_HOST = os.environ.get('REDIS_HOST', '127.0.0.1')
    REDIS_PORT = int(os.environ.get('REDIS_PORT', 6379))
    REDIS_DB = int(os.environ.get('REDIS_DB', 0))
    REDIS_PASSWORD = os.environ.get('REDIS_PASSWORD') or None
    REDIS_URL = os.environ.get('REDIS_URL') or (
        f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"
        if REDIS_PASSWORD is None else
        f"redis://:{REDIS_PASSWORD}@{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"
    )

    

    

    
    # 日志配置
    LOG_LEVEL = os.environ.get('LOG_LEVEL') or 'INFO'
    LOG_FILE = os.environ.get('LOG_FILE') or 'app.log'

    # 全局协作编排自调度（内置后台线程，免外部 cron 依赖）
    # 多 worker 部署时仅在一 worker 设置 ORCHESTRATOR_ENABLED=true，避免重复执行
    ORCHESTRATOR_ENABLED = os.environ.get('ORCHESTRATOR_ENABLED', 'false').lower() == 'true'
    ORCHESTRATOR_INTERVAL_SECONDS = int(os.environ.get('ORCHESTRATOR_INTERVAL_SECONDS', '300'))  # default 5 min
    ORCHESTRATOR_USER_ID = int(os.environ.get('ORCHESTRATOR_USER_ID', '0') or '0')  # owner scope; 0 = skip

    # 依赖解锁的交接沉降窗口（秒）：上游任务 commit 终态后等待 N 秒才放行
    # 下游派发，给交接产出（shared_context）写入留出时间——上游终态与交接
    # 写入是两个动作，空闲 Agent 在窗口内抢走下游会拿不到 upstream 数据。
    # 0 = 关闭（终态即放行，历史行为）。
    AGENT_HANDOFF_SETTLE_SECONDS = int(os.environ.get('AGENT_HANDOFF_SETTLE_SECONDS', '0') or '0')
    
    @staticmethod
    def init_app(app):
        """初始化应用配置"""
        # 创建上传目录
        upload_folder = app.config['UPLOAD_FOLDER']
        if not os.path.exists(upload_folder):
            os.makedirs(upload_folder)


class DevelopmentConfig(Config):
    """开发环境配置"""
    DEBUG = True
    SQLALCHEMY_ECHO = False  # 关闭 SQL 打印，避免日志膨胀


class TestingConfig(Config):
    """测试环境配置"""
    TESTING = True
    # 测试默认关闭真实 Redis 与看板缓存，避免进程内/单测数据污染本机 Redis；
    # 需要缓存/Redis 的测试可显式打开并打桩 redis_client。
    REDIS_ENABLED = False
    DASHBOARD_CACHE_ENABLED = False
    SQLALCHEMY_DATABASE_URI = os.environ.get('TEST_DATABASE_URL') or \
        'sqlite:///:memory:'
    WTF_CSRF_ENABLED = False
    # Override engine options for SQLite compatibility
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_pre_ping': True,
    }


class ProductionConfig(Config):
    """生产环境配置"""
    DEBUG = False
    SQLALCHEMY_ECHO = False
    
    @classmethod
    def init_app(cls, app):
        Config.init_app(app)
        
        # 生产环境特定配置
        import logging
        from logging.handlers import RotatingFileHandler
        
        if not app.debug:
            file_handler = RotatingFileHandler(
                'logs/todo_for_ai.log', 
                maxBytes=10240000, 
                backupCount=10
            )
            file_handler.setFormatter(logging.Formatter(
                '%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'
            ))
            file_handler.setLevel(logging.INFO)
            app.logger.addHandler(file_handler)
            
            app.logger.setLevel(logging.INFO)
            app.logger.info('Todo for AI startup')


# 配置映射
config = {
    'development': DevelopmentConfig,
    'testing': TestingConfig,
    'production': ProductionConfig,
    'default': DevelopmentConfig
}
