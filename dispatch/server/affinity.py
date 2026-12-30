"""独立新单的机器软偏好（纯规则，无数据库、无 Web 框架）。

独立新单（没有既有会话、没有指定机器、不是续单）优先交给最近成功执行过同一项目或同类单的空闲机器，
复用那台机器已有的本机仓库镜像和对象缓存。这只是同等条件（安全、策略顺序、订阅优先、允许名单、额度、
负载、资源分类、公平与并发规则都已满足）下的次序偏好：绝不新增硬绑定，也绝不等待某台机器——偏好机
忙、离线、额度不足、不适用或没有在轮询时，当前可用工位立即承接。会话单、钉机单与续单不参与。
"""
from typing import Iterable, Optional

HISTORY_LIMIT = 200          # 只看最近这么多条成功记录
PROJECT_TIER = 0             # 同项目
REPO_TIER = 1                # 同类单：同仓库
KIND_TIER = 2                # 同类单：无仓库时同任务类型 + 同资源分类


def _tier(task: dict, row: dict) -> Optional[int]:
    if (task.get("project") or "default") == (row.get("project") or "default"):
        return PROJECT_TIER
    repo = task.get("repo_key") or ""
    if repo:
        return REPO_TIER if row.get("repo_key") == repo else None
    if (row.get("task_type") or "") == (task.get("task_type") or "") and \
            (row.get("resource_class") or "") == (row.get("candidate_class", task.get("resource_class")) or ""):
        return KIND_TIER
    return None


def rank_hosts(task: dict, history: Iterable[dict]) -> list[str]:
    """按偏好次序返回机器（host）：同项目 / 同类单优先，同级内最近成功在前，同一机器只出现一次。
    task: {project, repo_key, task_type, resource_class}
    history 每条: {host, project, repo_key, task_type, resource_class, finished_at}"""
    matched = []
    for row in history:
        host = row.get("host")
        if not host:
            continue
        tier = _tier(task, row)
        if tier is not None:
            matched.append((tier, row.get("finished_at") or "", host))
    matched.sort(key=lambda item: item[1], reverse=True)   # 同级内最近成功在前（ISO 时间可直接比较）
    matched.sort(key=lambda item: item[0])                  # 跨级按 tier 升序（稳定排序）
    out, seen = [], set()
    for _, _, host in matched:
        if host not in seen:
            seen.add(host)
            out.append(host)
    return out
