"""
Agent Runtime Controller

K8s Operator 风格的控制器，管理 Agent 容器的生命周期
"""

import asyncio
import base64
import os
from datetime import datetime
from typing import Dict, List, Optional
from uuid import uuid4

def _k8s():
    """kubernetes 包惰性导入（非 K8s 部署不需要安装它）。"""
    import kubernetes
    return kubernetes


def _k8s_client():
    import kubernetes.client
    return kubernetes.client


def _k8s_api_exception():
    from kubernetes.client.rest import ApiException
    return ApiException

from core.config import Config
from models.agent import Agent
from services.cloud_runtime import manifests
from services.runtime_env.base import RuntimeProvider, normalize_runtime
from utils.logger import logger


class AgentRuntimeController(RuntimeProvider):
    """Agent 运行时控制器（K8s 后端，RuntimeProvider 接口的 k8s 实现）

    其他后端（docker/compose/baremetal）见 services/runtime_env/，
    调用方通过 get_runtime_provider() 获取当前后端。
    """

    # 运行时镜像映射（定义移至 services/cloud_runtime/manifests.py）
    RUNTIME_IMAGES = manifests.RUNTIME_IMAGES

    # 运行时凭据 Secret（per-namespace，key = agent-<id>；AGENT_KEY 以 secretKeyRef 注入，不再落明文）
    RUNTIME_SECRET_NAME = 'todo4ai-runtime-keys'
    # 工作区共享卷（协作 Agent 的文件产物通道；ReadWriteMany）
    SHARED_WORKSPACE_PVC_PREFIX = 'todo4ai-ws'
    # 单工作区同时运行的 Agent Pod 上限（防成本失控；0 = 不限，可被 Config 覆盖）
    MAX_PODS_PER_WORKSPACE = 10
    # Agent Pod 空闲回收阈值（分钟；0 = 不回收，可被 Config/工作区设置覆盖）
    POD_IDLE_TIMEOUT_MINUTES = 30

    # 沙箱资源配置（定义移至 services/cloud_runtime/manifests.py）
    SANDBOX_RESOURCES = manifests.SANDBOX_RESOURCES

    def __init__(self):
        self.namespace = getattr(Config, 'K8S_AGENT_NAMESPACE', None) or 'todo4ai-agents'
        self.k8s_client = None
        self.core_v1 = None
        # 无集群配置时如实标记（不假装可用）：构造本身不抛异常，具体操作
        # 才报「k8s 不可用」，避免「查看/保存配额」之类的只读端点在没有
        # k8s 的部署里直接 500。
        self.unavailable_reason = None
        self._init_k8s_client()

    def _init_k8s_client(self):
        """初始化 K8s 客户端。

        依次尝试集群内配置与本地 kubeconfig；两者都缺失（CI、docker、
        baremetal 等非 k8s 部署）时标记 unavailable_reason 而不是抛出
        ConfigException——此前 __init__ 会直接崩，任何顺带取类常量默认值的
        调用路径都会 500。
        """
        config_exc = _k8s().config.config_exception.ConfigException
        try:
            _k8s().config.load_incluster_config()
            logger.info("controller.k8s_loaded source=incluster")
        except config_exc:
            try:
                _k8s().config.load_kube_config()
                logger.info("controller.k8s_loaded source=kubeconfig")
            except config_exc as exc:
                self.unavailable_reason = str(exc)
                logger.warning("controller.k8s_unavailable %s", exc)
                return

        self.k8s_client = _k8s_client().ApiClient()
        self.core_v1 = _k8s_client().CoreV1Api(self.k8s_client)

    def spawn_agent_pod(
        self,
        agent: Agent,
        agent_key: str,
        sandbox_profile: str = 'standard'
    ) -> Dict:
        """
        启动 Agent Pod

        Args:
            agent: Agent 模型实例
            agent_key: Agent 密钥
            sandbox_profile: 沙箱配置档位 (minimal/standard/performance)

        Returns:
            Pod 信息字典
        """
        pod_name = f"agent-{agent.id}-{uuid4().hex[:8]}"

        policy = self._agent_policy(agent)
        # 凭据与共享卷在 Pod 引用它们之前必须存在（幂等）
        self.ensure_runtime_secret(agent.id, agent_key)
        if policy.get('shared_workspace'):
            self.ensure_workspace_shared_pvc(agent.workspace_id)

        # 构建 Pod 配置
        pod = self._build_pod(
            name=pod_name,
            agent=agent,
            agent_key=agent_key,
            sandbox_profile=sandbox_profile
        )

        try:
            # 创建 Pod
            created_pod = self.core_v1.create_namespaced_pod(
                namespace=self.namespace,
                body=pod
            )

            logger.info(
                "controller.pod_created pod=%s agent_id=%s namespace=%s",
                pod_name, agent.id, self.namespace,
            )

            return {
                'pod_name': pod_name,
                'pod_uid': created_pod.metadata.uid,
                'status': 'creating',
                'agent_id': agent.id,
                'created_at': datetime.utcnow().isoformat(),
            }

        except _k8s_api_exception() as e:
            logger.error(
                "controller.pod_create_failed pod=%s error=%s", pod_name, e,
            )
            raise RuntimeError(f"Failed to create pod: {e}")

    # ── Phase 1：多 Agent 云端协作的三个接缝（凭据 Secret 化 / 共享工作区卷 / 幂等确保在岗）──

    def _agent_policy(self, agent: Agent) -> dict:
        return manifests.agent_policy(agent)

    def _runtime_secret_field(self, agent_id: int) -> str:
        return manifests.runtime_secret_field(agent_id)

    def ensure_runtime_secret(self, agent_id: int, agent_key: str) -> str:
        """确保运行时 Secret 存在且包含该 Agent 的密钥；返回 Secret 名。

        Secret 为 per-namespace 聚合式（todo4ai-runtime-keys），key = agent-<id>。
        已存在且值一致时不做写操作（幂等）。
        """
        import base64

        secret_name = self.RUNTIME_SECRET_NAME
        field = self._runtime_secret_field(agent_id)
        encoded = base64.b64encode((agent_key or '').encode('utf-8')).decode('utf-8')
        try:
            secret = self.core_v1.read_namespaced_secret(secret_name, self.namespace)
            data = dict(secret.data or {})
            if data.get(field) == encoded:
                return secret_name
            data[field] = encoded
            self.core_v1.patch_namespaced_secret(
                name=secret_name, namespace=self.namespace, body={'data': data}
            )
            logger.info("controller.runtime_secret_patched agent_id=%s", agent_id)
            return secret_name
        except _k8s_api_exception() as e:
            if e.status != 404:
                raise
        self.core_v1.create_namespaced_secret(
            namespace=self.namespace,
            body=_k8s_client().V1Secret(
                metadata=_k8s_client().V1ObjectMeta(name=secret_name),
                type='Opaque',
                data={field: encoded},
            ),
        )
        logger.info("controller.runtime_secret_created agent_id=%s", agent_id)
        return secret_name

    def shared_workspace_pvc_name(self, workspace_id: int) -> str:
        return f'{self.SHARED_WORKSPACE_PVC_PREFIX}-{workspace_id}-shared'

    def ensure_workspace_shared_pvc(self, workspace_id: int) -> str:
        """确保工作区共享卷存在（协作 Agent 的文件产物通道，ReadWriteMany）。"""
        pvc_name = self.shared_workspace_pvc_name(workspace_id)
        try:
            self.core_v1.read_namespaced_persistent_volume_claim(
                name=pvc_name, namespace=self.namespace
            )
            return pvc_name
        except _k8s_api_exception() as e:
            if e.status != 404:
                raise
        storage_class = getattr(Config, 'K8S_SHARED_WORKSPACE_STORAGE_CLASS', None)
        spec_kwargs = {}
        if storage_class:
            spec_kwargs['storage_class_name'] = storage_class
        self.core_v1.create_namespaced_persistent_volume_claim(
            namespace=self.namespace,
            body=_k8s_client().V1PersistentVolumeClaim(
                metadata=_k8s_client().V1ObjectMeta(
                    name=pvc_name,
                    labels={'app': 'todo4ai-workspace', 'workspace-id': str(workspace_id)},
                ),
                spec=_k8s_client().V1PersistentVolumeClaimSpec(
                    access_modes=['ReadWriteMany'],
                    resources=_k8s_client().V1ResourceRequirements(requests={'storage': '10Gi'}),
                    **spec_kwargs,
                ),
            ),
        )
        logger.info("controller.shared_pvc_created workspace_id=%s pvc=%s",
                    workspace_id, pvc_name)
        return pvc_name

    def _list_workspace_pods(self, workspace_id: int) -> List:
        """工作区内全部 Agent Pod（含非 Running，用于配额判断）。"""
        try:
            pods = self.core_v1.list_namespaced_pod(
                namespace=self.namespace,
                label_selector=f'app=todo4ai-agent,workspace-id={workspace_id}',
            )
            return pods.items
        except _k8s_api_exception():
            return []

    def ensure_agent_pod(self, agent: Agent, agent_key: str, sandbox_profile: str = None) -> Dict:
        """幂等确保 Agent 的云端运行时在岗；编排派发前调用。

        - 已有 Running/Pending Pod：不动作（already_running）；
        - 工作区在岗 Pod 数达到上限：不创建（workspace_pod_limit，任务留在队列）；
        - 否则先确保 Secret / 共享卷（按策略），再 spawn。
        返回 {'status': already_running|created|workspace_pod_limit, ...}。
        """
        existing = self.get_agent_pod_status(agent.id)
        if existing and existing.get('phase') in ('Running', 'Pending'):
            return {'status': 'already_running', 'pod': existing}

        # 工作区配额：DB 设置 > Config > 类默认（services/workspace_runtime_policy.py）
        from services.workspace_runtime_policy import get_workspace_runtime_setting
        cap = get_workspace_runtime_setting(self, agent.workspace_id)['max_pods']
        if cap > 0:
            running = [
                p for p in self._list_workspace_pods(agent.workspace_id)
                if p.status and p.status.phase in ('Running', 'Pending')
            ]
            if len(running) >= cap:
                logger.warning(
                    "controller.workspace_pod_limit workspace_id=%s running=%s cap=%s",
                    agent.workspace_id, len(running), cap,
                )
                return {'status': 'workspace_pod_limit', 'running': len(running), 'cap': cap}

        policy = self._agent_policy(agent)
        result = self.spawn_agent_pod(
            agent=agent,
            agent_key=agent_key,
            sandbox_profile=sandbox_profile or agent.sandbox_profile or 'standard',
        )
        return {'status': 'created', 'pod': result}

    # ── RuntimeProvider 接口（多后端抽象，见 services/runtime_env/base.py）──

    def spawn(self, agent: Agent, agent_key: str, sandbox_profile: str = None) -> Dict:
        self.spawn_agent_pod(agent=agent, agent_key=agent_key,
                             sandbox_profile=sandbox_profile)
        return self.get_runtime_status(agent.id) or normalize_runtime(
            name=f'agent-{agent.id}', agent_id=agent.id,
            workspace_id=agent.workspace_id, phase='Pending')

    def terminate(self, agent_id) -> bool:
        return self.terminate_agent_pod(agent_id)

    def get_runtime_status(self, agent_id) -> Optional[Dict]:
        pod = self.get_agent_pod_status(agent_id)
        if not pod:
            return None
        info = dict(pod)
        info.update({
            'runtime_id': pod.get('pod_uid'),
            'name': pod.get('pod_name'),
            'address': pod.get('pod_ip'),
            'started_at': pod.get('start_time'),
        })
        return info

    def list_runtimes(self, workspace_id=None) -> List[Dict]:
        runtimes = []
        for pod in self.list_agent_pods(workspace_id=workspace_id):
            info = dict(pod)
            info.update({
                'runtime_id': pod.get('pod_uid'),
                'name': pod.get('pod_name'),
                'address': pod.get('pod_ip'),
                'started_at': pod.get('start_time'),
            })
            runtimes.append(info)
        return runtimes

    def ensure_runtime(self, agent: Agent, agent_key: str,
                       sandbox_profile: str = None) -> Dict:
        """接口实现：复用既有 ensure_agent_pod 幂等流程（含工作区 Pod 配额）。"""
        result = self.ensure_agent_pod(agent, agent_key, sandbox_profile)
        mapped = {'status': result['status']}
        if 'pod' in result:
            mapped['runtime'] = result['pod']
        if 'cap' in result:
            mapped['cap'] = result['cap']
        return mapped

    def terminate_agent_pod(self, agent_id: int) -> bool:
        """
        终止 Agent Pod

        Args:
            agent_id: Agent ID

        Returns:
            是否成功终止
        """
        # 查找 Pod
        pods = self._find_pods_by_agent(agent_id)

        if not pods:
            logger.warning("controller.no_pods_found agent_id=%s", agent_id)
            return False

        deleted = False
        for pod in pods:
            try:
                self.core_v1.delete_namespaced_pod(
                    name=pod.metadata.name,
                    namespace=self.namespace,
                    body=_k8s_client().V1DeleteOptions(
                        grace_period_seconds=30
                    )
                )
                deleted = True
                logger.info(
                    "controller.pod_deleted pod=%s agent_id=%s",
                    pod.metadata.name, agent_id,
                )
            except _k8s_api_exception() as e:
                logger.error(
                    "controller.pod_delete_failed pod=%s error=%s",
                    pod.metadata.name, e,
                )

        return deleted

    def get_agent_pod_status(self, agent_id: int) -> Optional[Dict]:
        """
        获取 Agent Pod 状态

        Args:
            agent_id: Agent ID

        Returns:
            Pod 状态字典或 None
        """
        pods = self._find_pods_by_agent(agent_id)

        if not pods:
            return None

        pod = pods[0]  # 取第一个
        return self._format_pod_status(pod)

    def list_agent_pods(
        self,
        workspace_id: Optional[int] = None
    ) -> List[Dict]:
        """
        列出 Agent Pods

        Args:
            workspace_id: 可选的工作区过滤

        Returns:
            Pod 状态列表
        """
        label_selector = 'app=todo4ai-agent'
        if workspace_id:
            label_selector += f',workspace-id={workspace_id}'

        try:
            pods = self.core_v1.list_namespaced_pod(
                namespace=self.namespace,
                label_selector=label_selector
            )

            return [self._format_pod_status(pod) for pod in pods.items]

        except _k8s_api_exception() as e:
            logger.error("controller.list_pods_failed error=%s", e)
            return []

    def _build_pod(self, name: str, agent: Agent, agent_key: str,
                   sandbox_profile: str):
        """构建 Agent Pod 清单（声明式部分见 services/cloud_runtime/manifests.py）。"""
        return manifests.build_pod(
            name=name, agent=agent, secret_name=self.RUNTIME_SECRET_NAME,
            sandbox_profile=sandbox_profile,
        )

    def _build_env_vars(self, agent: Agent, agent_key: str) -> List:
        """环境变量（AGENT_KEY 走 SecretKeyRef，见 manifests.build_env_vars）。"""
        return manifests.build_env_vars(agent)

    def _get_runtime_type(self, agent: Agent) -> str:
        return manifests.runtime_type(agent)

    def _get_network_mode(self, agent: Agent) -> str:
        return manifests.network_mode(agent)

    def _find_pods_by_agent(self, agent_id: int) -> List:
        """根据 Agent ID 查找 Pods"""
        try:
            pods = self.core_v1.list_namespaced_pod(
                namespace=self.namespace,
                label_selector=f'app=todo4ai-agent,agent-id={agent_id}'
            )
            return pods.items
        except _k8s_api_exception():
            return []

    def _list_all_agent_pods(self) -> List:
        """命名空间内全部 Agent Pod（空闲回收巡检用）"""
        try:
            pods = self.core_v1.list_namespaced_pod(
                namespace=self.namespace,
                label_selector='app=todo4ai-agent'
            )
            return pods.items
        except _k8s_api_exception():
            return []

    def _format_pod_status(self, pod) -> Dict:
        """格式化 Pod 状态"""
        return {
            'pod_name': pod.metadata.name,
            'pod_uid': pod.metadata.uid,
            'agent_id': int(pod.metadata.labels.get('agent-id', 0)),
            'workspace_id': int(pod.metadata.labels.get('workspace-id', 0)),
            'runtime_type': pod.metadata.labels.get('runtime-type', 'unknown'),
            'phase': pod.status.phase,
            'pod_ip': pod.status.pod_ip,
            'host_ip': pod.status.host_ip,
            'start_time': pod.status.start_time.isoformat() if pod.status.start_time else None,
            'conditions': [
                {
                    'type': c.type,
                    'status': c.status,
                    'reason': c.reason,
                }
                for c in (pod.status.conditions or [])
            ],
        }


    @staticmethod
    def auto_assign_task(task, preferred_agent_id=None):
        """Auto-assign AI task to an active agent on creation.

        This creates an AgentTaskAttempt and AgentTaskLease immediately
        so the runtime can pull the task without waiting for WebSocket push.

        只有「真正想自动干活」的 Agent 才会被选中：auto_run_enabled（意愿）
        与 runner_enabled（能力）同时为真，且任务项目落在该 Agent 的授权范围内。
        """
        from models import Agent, AgentTaskAttempt, AgentTaskLease, TaskStatus, db
        from models.project import Project
        from api.agent_common import generate_id, now_utc
        from datetime import timedelta

        # owner_id 是用户 ID、workspace_id 是组织 ID，二者属不同 ID 空间；
        # 任务的工作区归属以其所属项目的 organization_id 为准。
        from services.agent_working_schedule import is_in_working_window
        from services.workspace_runtime_policy import (
            agent_active_lease_count,
            check_dispatch_capacity,
        )
        from services.budget_service import check_budgets, raise_budget_exceeded

        def _allows_project(candidate):
            """授权的项目范围为 [] 时表示整个 workspace（组织）。"""
            allowed = [int(pid) for pid in (candidate.allowed_project_ids or []) if str(pid).isdigit()]
            if not allowed:
                return True
            if not task.project_id:
                return False
            return int(task.project_id) in allowed

        def _picker_workspace_id(candidate):
            """门禁事件归属的工作区：先看候选自身的 workspace，再退回任务所属组织。"""
            return int(candidate.workspace_id or org_id) if (candidate.workspace_id or org_id) else None

        def _blocked(candidate, gate, detail=None):
            """记一次候选被挡下：日志照旧，另写一条持久化阻断（节流、不抛）。"""
            try:
                from services.auto_run_block_log import record_dispatch_blocked
                record_dispatch_blocked(
                    workspace_id=_picker_workspace_id(candidate),
                    agent_id=candidate.id,
                    gate=gate,
                    task_id=getattr(task, 'id', None),
                    detail=detail,
                )
            except Exception:  # noqa: BLE001 — 观测记录不得影响派发
                pass

        def _pick_dispatchable_agent(query, scope_workspace_id):
            """多 Agent 编排派发选择器：依次过 授权项目范围 → 工作时间区间 →
            token 预算 → 并发容量（工作区「同时干活」Agent 上限）四道门，
            再按当前活跃租约数升序（负载均衡，次序稳定）挑出执行者。

            被门禁挡下的候选只跳过不报错：任务留在 TODO，等窗口打开 /
            预算恢复 / 有 Agent 空出来后由 pull 兜底领取。每次挡下都写一条
            `dispatch.blocked` 活动事件，让「开了自动干活为什么没干活」在
            overview 接口/前端可读，而不是只剩一行日志。
            """
            best_key, best_agent = None, None
            for candidate in query.all():
                if not _allows_project(candidate):
                    logger.info(
                        "runtime.auto_assign_project_skipped agent_id=%s project_id=%s",
                        candidate.id, task.project_id,
                    )
                    _blocked(candidate, 'project_scope', {'project_id': task.project_id})
                    continue

                # 明确离线的 Agent 不抢单：任务留在 TODO，等它上线后由 pull 领取，
                # 避免租约被离线 Agent 占住直到过期。
                from services.agent_presence import is_agent_usable
                if not is_agent_usable(candidate):
                    logger.info(
                        "runtime.auto_assign_offline_skipped agent_id=%s", candidate.id,
                    )
                    _blocked(candidate, 'offline')
                    continue

                if not is_in_working_window(candidate.working_schedule or {}):
                    logger.info(
                        "runtime.auto_assign_window_skipped agent_id=%s", candidate.id,
                    )
                    _blocked(candidate, 'working_window')
                    continue

                from services.quota_guard import has_pending_quota_block
                if has_pending_quota_block(candidate.id):
                    logger.info(
                        "runtime.auto_assign_quota_blocked agent_id=%s", candidate.id,
                    )
                    _blocked(candidate, 'quota_blocked')
                    continue

                violations = check_budgets(
                    workspace_id=int(scope_workspace_id),
                    agent_id=int(candidate.id),
                    project_id=int(task.project_id) if task.project_id else None,
                )
                if violations:
                    raise_budget_exceeded(
                        workspace_id=int(scope_workspace_id),
                        violations=violations,
                        context={'agent_id': int(candidate.id), 'task_id': int(task.id)},
                    )
                    logger.info(
                        "runtime.auto_assign_budget_blocked agent_id=%s violations=%s",
                        candidate.id, len(violations),
                    )
                    _blocked(candidate, 'budget', {'violations': len(violations)})
                    continue

                capacity = check_dispatch_capacity(scope_workspace_id, candidate.id)
                if not capacity['allowed']:
                    logger.info(
                        "runtime.auto_assign_capacity_skipped agent_id=%s active=%s limit=%s",
                        candidate.id, capacity['active_agents'], capacity['limit'],
                    )
                    _blocked(candidate, 'capacity', {
                        'active_agents': capacity['active_agents'],
                        'limit': capacity['limit'],
                    })
                    continue

                key = (agent_active_lease_count(candidate.id), candidate.id)
                if best_key is None or key < best_key:
                    best_key, best_agent = key, candidate
            return best_agent

        org_id = None
        if task.project_id:
            org_id = db.session.get(Project, task.project_id).organization_id

        # 触发器指定的执行者优先：仍然要走同一套门禁，只是候选池收窄。
        if preferred_agent_id:
            preferred = Agent.query.filter_by(
                id=int(preferred_agent_id),
                auto_run_enabled=True,
                runner_enabled=True,
                status='ACTIVE',
            ).first()
            if preferred is not None:
                scope_ws = preferred.workspace_id
                agent = _pick_dispatchable_agent(
                    Agent.query.filter_by(id=preferred.id), scope_ws,
                )
            else:
                logger.info(
                    "runtime.auto_assign_preferred_unavailable agent_id=%s", preferred_agent_id,
                )
                agent = None
        else:
            agent = None

        if agent is None and org_id is not None:
            agent = _pick_dispatchable_agent(Agent.query.filter_by(
                workspace_id=org_id,
                auto_run_enabled=True,
                runner_enabled=True,
                status='ACTIVE'
            ), org_id)
        if agent is None:
            agent = _pick_dispatchable_agent(Agent.query.filter_by(
                workspace_id=task.owner_id,
                auto_run_enabled=True,
                runner_enabled=True,
                status='ACTIVE'
            ), task.owner_id)
        if not agent:
            # 候选池整体为空时也给用户一个可读原因（否则任务静静躺在 TODO 没人领）。
            # 工作区归属以任务项目所属组织为准；项目无组织则跳过（事件表要求工作区）。
            try:
                from services.auto_run_block_log import record_dispatch_blocked
                record_dispatch_blocked(
                    workspace_id=org_id,
                    gate='no_eligible_agent',
                    task_id=getattr(task, 'id', None),
                    detail={'project_id': task.project_id},
                )
            except Exception:  # noqa: BLE001 — 观测记录不得影响派发
                pass
            return

        now = now_utc()
        attempt_id = generate_id('att')
        lease_id = generate_id('lea')
        from services.lease_policy import effective_lease_ttl
        lease_exp = now + timedelta(seconds=effective_lease_ttl(agent_id=agent.id))

        attempt = AgentTaskAttempt(
            attempt_id=attempt_id,
            task_id=task.id,
            agent_id=agent.id,
            workspace_id=agent.workspace_id,
            state='ACTIVE',
            lease_id=lease_id,
            started_at=now,
            created_by='system',
        )
        lease = AgentTaskLease(
            lease_id=lease_id,
            task_id=task.id,
            attempt_id=attempt_id,
            agent_id=agent.id,
            workspace_id=agent.workspace_id,
            expires_at=lease_exp,
            active=True,
            created_by='system',
        )
        db.session.add(attempt)
        db.session.add(lease)
        if task.status == TaskStatus.TODO:
            task.status = TaskStatus.IN_PROGRESS
        db.session.commit()

        # Push task to connected agent via WebSocket
        try:
            from api.agent_runtime_websocket import push_task_to_agent
            task_data = {
                'task_id': task.id,
                'attempt_id': attempt_id,
                'lease_id': lease_id,
                'payload': {
                    'title': task.title,
                    'content': task.content,
                    'prompt': task.title or task.content or '',
                },
                'project_id': task.project_id,
                'priority': str(task.priority) if task.priority else None,
                'created_at': task.created_at.isoformat() if task.created_at else None,
                'workspace_id': agent.workspace_id,
            }
            push_task_to_agent(agent.id, task_data)
        except Exception as e:
            logger.warning("websocket.push_failed error=%s", e)


# 单例实例
_controller: Optional[AgentRuntimeController] = None


def get_agent_controller() -> AgentRuntimeController:
    """获取控制器单例"""
    global _controller
    if _controller is None:
        _controller = AgentRuntimeController()
    return _controller
