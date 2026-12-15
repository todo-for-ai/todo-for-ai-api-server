"""
API 基础工具函数

包含通用的响应格式、错误处理等工具函数
"""

from datetime import datetime
from flask import jsonify, request
from typing import Any, Optional, Dict


class ApiResponse:
    """
    统一的API响应类

    标准响应格式：
    {
        "code": 200,
        "message": "Success",
        "data": {...},
        "timestamp": "2025-08-03T10:00:00.000000",
        "path": "/api/v1/projects"
    }
    """

    def __init__(self,
                 data: Any = None,
                 message: str = "Success",
                 code: int = 200,
                 timestamp: Optional[str] = None,
                 path: Optional[str] = None,
                 **kwargs):
        self.code = code
        self.message = message
        self.data = data
        self.timestamp = timestamp or datetime.utcnow().isoformat()
        self.path = path or (request.path if request else None)

        # 支持额外的字段（如pagination等）
        for key, value in kwargs.items():
            setattr(self, key, value)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        result = {
            'code': self.code,
            'message': self.message,
            'timestamp': self.timestamp,
            'path': self.path
        }

        # 只有当data不为None时才添加data字段
        if self.data is not None:
            result['data'] = self.data

        # 添加其他额外字段
        for key, value in self.__dict__.items():
            if key not in ['code', 'message', 'data', 'timestamp', 'path']:
                result[key] = value

        return result

    def to_response(self):
        """转换为Flask响应对象"""
        return jsonify(self.to_dict()), self.code

    @classmethod
    def success(cls, data: Any = None, message: str = "Success", code: int = 200, **kwargs):
        """创建成功响应"""
        return cls(data=data, message=message, code=code, **kwargs)

    @classmethod
    def error(cls, message: str = "An error occurred", code: int = 400, **kwargs):
        """创建错误响应"""
        return cls(data=None, message=message, code=code, **kwargs)

    @classmethod
    def created(cls, data: Any = None, message: str = "Created successfully", **kwargs):
        """创建201响应"""
        return cls(data=data, message=message, code=201, **kwargs)

    @classmethod
    def not_found(cls, message: str = "Resource not found", **kwargs):
        """创建404响应"""
        return cls(data=None, message=message, code=404, **kwargs)

    @classmethod
    def forbidden(cls, message: str = "Access denied", **kwargs):
        """创建403响应"""
        return cls(data=None, message=message, code=403, **kwargs)

    @classmethod
    def unauthorized(cls, message: str = "Authentication required", **kwargs):
        """创建401响应"""
        return cls(data=None, message=message, code=401, **kwargs)





def get_pagination_args(default_per_page=20, max_per_page=100):
    """从请求读取 (page, per_page)，供需要自定义分页默认值的端点使用。

    统一处理非法输入（非数字/越界），避免各域自行解析时格式漂移。
    """
    try:
        page = max(int(request.args.get('page', 1)), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int(request.args.get('per_page', default_per_page))
    except (TypeError, ValueError):
        per_page = default_per_page
    per_page = min(max(per_page, 1), max_per_page)
    return page, per_page


def paginate_query(query, page=1, per_page=20, max_per_page=100, serializer=None):
    """
    优化的分页查询工具函数 - 使用延迟加载提升性能

    Args:
        query: SQLAlchemy 查询对象
        page: 页码
        per_page: 每页数量
        max_per_page: 最大每页数量
        serializer: 可选的条目序列化函数（默认 item.to_dict()），
                    需要带参序列化（如 to_dict(include_steps=True)）时传入

    Returns:
        分页结果字典
    """
    from sqlalchemy import func

    if serializer is None:
        serializer = lambda item: item.to_dict()  # noqa: E731
    
    # 限制每页数量
    per_page = min(per_page, max_per_page)
    offset = (page - 1) * per_page
    
    # 优化方案：先COUNT，再查询数据（并行化可能性）
    # COUNT查询应该使用覆盖索引，速度很快
    total = query.count()
    
    # 数据查询
    items = query.limit(per_page).offset(offset).all()
    
    # 计算分页信息
    pages = (total + per_page - 1) // per_page if total > 0 else 1
    has_prev = page > 1
    has_next = (offset + per_page) < total
    prev_num = page - 1 if has_prev else None
    next_num = page + 1 if has_next else None
    
    return {
        'items': [serializer(item) for item in items],
        'pagination': {
            'page': page,
            'per_page': per_page,
            'total': total,
            'pages': pages,
            'has_prev': has_prev,
            'has_next': has_next,
            'prev_num': prev_num,
            'next_num': next_num
        }
    }


def paginate_query_fast(query, page=1, per_page=20, max_per_page=100):
    """
    高性能分页查询工具函数 - 不执行COUNT查询
    使用LIMIT+1的方式判断是否有下一页，避免慢速COUNT
    
    适用于大数据量场景，性能提升显著
    
    Args:
        query: SQLAlchemy 查询对象
        page: 页码
        per_page: 每页数量
        max_per_page: 最大每页数量
    
    Returns:
        分页结果字典（不包含total和pages信息）
    """
    # 限制每页数量
    per_page = min(per_page, max_per_page)
    offset = (page - 1) * per_page
    
    # 获取per_page+1条数据，用于判断是否有下一页
    items = query.limit(per_page + 1).offset(offset).all()
    
    # 判断是否有下一页
    has_next = len(items) > per_page
    if has_next:
        items = items[:per_page]  # 去掉多余的一条
    
    return {
        'items': [item.to_dict() for item in items],
        'pagination': {
            'page': page,
            'per_page': per_page,
            'has_prev': page > 1,
            'has_next': has_next,
            'prev_num': page - 1 if page > 1 else None,
            'next_num': page + 1 if has_next else None,
            # 注意：不提供total和pages，因为需要避免COUNT查询
        }
    }


def validate_json_request(required_fields=None, optional_fields=None):
    """
    验证 JSON 请求数据
    
    Args:
        required_fields: 必需字段列表
        optional_fields: 可选字段列表
    
    Returns:
        验证后的数据字典或错误响应
    """
    if not request.is_json:
        return ApiResponse.error("Content-Type must be application/json", 400).to_response()

    data = request.get_json()
    if not data:
        return ApiResponse.error("Request body must contain valid JSON", 400).to_response()
    
    # 检查必需字段
    if required_fields:
        missing_fields = [field for field in required_fields if field not in data]
        if missing_fields:
            return ApiResponse.error(
                f"Missing required fields: {', '.join(missing_fields)}",
                400,
                error_details={
                    "code": "MISSING_FIELDS",
                    "details": {"missing_fields": missing_fields}
                }
            ).to_response()
    
    # 过滤允许的字段
    allowed_fields = set()
    if required_fields:
        allowed_fields.update(required_fields)
    if optional_fields:
        allowed_fields.update(optional_fields)
    
    if allowed_fields:
        filtered_data = {k: v for k, v in data.items() if k in allowed_fields}
        return filtered_data
    
    return data


def get_request_args():
    """
    获取请求参数
    
    Returns:
        包含分页和筛选参数的字典
    """
    return {
        'page': request.args.get('page', 1, type=int),
        'per_page': request.args.get('per_page', 20, type=int),
        'search': request.args.get('search', '').strip(),
        'sort_by': request.args.get('sort_by', 'created_at'),
        'sort_order': request.args.get('sort_order', 'desc'),
        'status': request.args.get('status'),
        'priority': request.args.get('priority'),
        'assignee': request.args.get('assignee'),
        'project_id': request.args.get('project_id', type=int),
    }


class APIException(Exception):
    """自定义 API 异常类"""
    
    def __init__(self, message, status_code=400, error_code=None, details=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.details = details
    
    def to_response(self):
        """转换为 API 错误响应"""
        kwargs = {}
        if self.error_code or self.details:
            kwargs['error_details'] = {}
            if self.error_code:
                kwargs['error_details']['code'] = self.error_code
            if self.details:
                kwargs['error_details']['details'] = self.details

        return ApiResponse.error(
            message=self.message,
            code=self.status_code,
            **kwargs
        ).to_response()


def handle_api_error(error, status_code=500):
    """
    处理API错误的通用函数

    Args:
        error: 错误对象或错误消息
        status_code: HTTP状态码

    Returns:
        Flask Response 对象
    """
    if isinstance(error, Exception):
        message = str(error)
    else:
        message = error

    return ApiResponse.error(message, status_code).to_response()
