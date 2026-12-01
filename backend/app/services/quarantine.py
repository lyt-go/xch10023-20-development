"""隔离记录领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

在通用文字检索之上，``list_entries`` 额外支持 ``分档`` / ``bucket`` /
``处置资格`` 筛选，结果与隔离处置工作台的三档（待处置、待另一岗确认、已到期）
保持同一套领域判定。
"""

from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class QuarantineService(BaseModuleService):
    MODULE = "quarantine"
    ENTITY = "隔离记录"
    OPERATION_TERM = "转入隔离"
    ACTION_HOLD = None
    # 分档/处置资格是虚拟筛选字段：路由会把它们透传进来，本服务在分页前拦截。
    LIST_FIELDS = [
        "拒绝原因", "报文编号", "处置时限", "登记编号",
        "负责人", "生效版本", "附注", "分档", "处置资格",
    ]
    REQUIRED_FIELDS = ["拒绝原因", "报文编号", "处置时限"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"转入隔离": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        filters = dict(filters or {})
        bucket = (
            filters.pop("分档", None)
            or filters.pop("bucket", None)
            or filters.pop("处置资格", None)
        )
        if bucket in ("待处置", "待另一岗确认", "已到期"):
            # 延迟导入避免服务注册表与工作台模块之间的导入环。
            from app.quarantine_disposition import _eligible

            items = _eligible(bucket)
            total = len(items)
            start = (page - 1) * size
            return items[start:start + size], total
        # 文字检索覆盖全部业务字段（基类默认只搜第一个字段）。
        items, _ = super().list_entries(
            filters=filters, keyword=None, status=status, page=1, size=1_000_000
        )
        if keyword:
            needle = keyword.casefold()
            searchable = [f for f in self.LIST_FIELDS if f not in ("分档", "处置资格")]
            items = [
                row for row in items
                if any(needle in str(row.get(field, "")).casefold() for field in searchable)
            ]
        total = len(items)
        start = (page - 1) * size
        return items[start:start + size], total
