"""隔离处置工作流：处置凭证、资格筛选、处置申请、时限更正与岗位交接。

通用资源接口只提供文字检索；本模块补齐“按处置资格筛选”以及整套隔离处置
办理链路。关键约束：

* 隔离处置凭证绑定 ``案件 + 承办岗位 + 班次 + 处置时限快照``。一张凭证只能
  办理它签发的那个案件，接班岗位无法拿上一班的处置时限给别的案件放行。
* 资格筛选与新建处置申请只对当前承办岗开放。
* 同一个案件最多只有一个活动处置申请；后到岗位只能“继续”原案，不能另开一份。
* 时限更正或移交会让旧凭证失效。旧查询凭证再次提交时，返回“当前办理资格”
  或“可继续的请求”，而不是再开一份新处理。
* 每次打开记录都会保存当时显示的处置理由快照，换班后仍可按案件追回。
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.store import store

QUARANTINE = "quarantine"
CREDENTIAL = "quarantine_credential"
APPLICATION = "quarantine_application"
CASE = "quarantine_case"
OPEN_LOG = "quarantine_open"
DUTY = "quarantine_duty"
NOTICE = "notice"

BUCKET_DISPOSE = "待处置"
BUCKET_CONFIRM = "待另一岗确认"
BUCKET_EXPIRED = "已到期"
BUCKETS = (BUCKET_DISPOSE, BUCKET_CONFIRM, BUCKET_EXPIRED)

KIND_QUERY = "查询凭证"
KIND_DISPOSITION = "处置凭证"
CREDENTIAL_VALID = "有效"
CREDENTIAL_INVALID = "已失效"

APPLICATION_OPEN = "进行中"
APPLICATION_SUBMITTED = "待另一岗确认"
APPLICATION_ACCEPTED = "已受理"
APPLICATION_CONTINUED = "已继续"
APPLICATION_HANDED = "已移交"
APPLICATION_DONE = "已完成"
APPLICATION_RETURNED = "未获准"
ACTIVE_STATES = (APPLICATION_OPEN, APPLICATION_SUBMITTED)

router = APIRouter(prefix="/api/quarantine", tags=["隔离处置"])


# --------------------------------------------------------------------------- 时间与岗位
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().isoformat()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _post_from_owner(value: Any) -> str | None:
    text = str(value or "").strip()
    match = re.search(r"岗位[\s:：]*([A-Za-z])", text)
    if match:
        return match.group(1).upper()
    match = re.search(r"([A-Za-z])$", text)
    return match.group(1).upper() if match else None


def _session() -> str:
    rows = store.rows(DUTY)
    post = rows[0]["当班岗位"] if rows else None
    if not post:
        raise HTTPException(409, detail="尚未设置当班岗位，无法使用隔离处置资格")
    return post


def _case_key(row: dict[str, Any]) -> str:
    return str(row.get("报文编号") or row.get("登记编号") or row["id"])


def _case_row(case_id: int) -> dict[str, Any] | None:
    return store.find(QUARANTINE, case_id)


def _state(case_id: int, *, create: bool = False) -> dict[str, Any] | None:
    rows = store.rows(CASE)
    row = next((item for item in rows if item["case_id"] == case_id), None)
    if row is None and create:
        row = {
            "id": max((int(item.get("id", 0)) for item in rows), default=0) + 1,
            "case_id": case_id,
            "case_no": "",
            "restarted": False,
            "active_application": None,
        }
        rows.append(row)
    return row


def _active_application(case_id: int) -> dict[str, Any] | None:
    """Return the one open processing request for a case (duplicate guard)."""
    applications = store.rows(APPLICATION)
    for item in applications:
        if item["case_id"] == case_id and item["状态"] in ACTIVE_STATES:
            return item
    return None


def _latest_application(case_id: int) -> dict[str, Any] | None:
    applications = [
        item for item in store.rows(APPLICATION) if item["case_id"] == case_id
    ]
    return max(applications, key=lambda item: item["id"], default=None)


def _bucket(case_row: dict[str, Any], *, restarted: bool = False) -> str:
    if case_row.get("status") == "已确认":
        return "已完成"
    latest = _latest_application(case_row["id"])
    if latest is not None and latest["状态"] == APPLICATION_SUBMITTED:
        return BUCKET_CONFIRM
    deadline = _parse_time(case_row.get("处置时限"))
    if deadline is not None and deadline <= _now():
        return BUCKET_EXPIRED
    return BUCKET_DISPOSE


def _credential_status(credential: dict[str, Any]) -> str:
    case_row = _case_row(credential["case_id"])
    if case_row is None:
        return CREDENTIAL_INVALID
    if credential.get("班次") != _session():
        return CREDENTIAL_INVALID
    if credential.get("截止时限") != case_row.get("处置时限"):
        return CREDENTIAL_INVALID
    if _parse_time(credential.get("截止时限")) is None:
        return CREDENTIAL_INVALID
    return CREDENTIAL_VALID


def _public_credential(credential: dict[str, Any]) -> dict[str, Any]:
    return credential | {"状态": _credential_status(credential)}


def _issue_credential(
    case_row: dict[str, Any],
    *,
    kind: str,
    post: str,
    session: str,
    application_id: int | None = None,
    issued_at: str | None = None,
) -> dict[str, Any]:
    rows = store.rows(CREDENTIAL)
    issued = issued_at or _stamp()
    credential = {
        "id": max((int(item.get("id", 0)) for item in rows), default=0) + 1,
        "凭证号": f"Q{len(rows) + 1:04d}",
        "类型": kind,
        "case_id": case_row["id"],
        "案件编号": _case_key(case_row),
        "承办岗位": post,
        "班次": session,
        "截止时限": case_row.get("处置时限"),
        "处置理由": case_row.get("拒绝原因"),
        "申请编号": application_id,
        "签发时刻": issued,
    }
    rows.append(credential)
    return credential


# --------------------------------------------------------------------------- 请求模型
class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class DutySwitch(_Model):
    岗位: str = Field(
        min_length=1, max_length=20,
        validation_alias=AliasChoices("岗位", "post"),
    )
    班次: str = Field(
        min_length=1, max_length=40,
        validation_alias=AliasChoices("班次", "session"),
    )


class CredentialIssue(_Model):
    案件: str = Field(
        min_length=1, max_length=40,
        validation_alias=AliasChoices("案件", "case", "编号"),
    )
    类型: str = Field(
        default=KIND_QUERY, max_length=20,
        validation_alias=AliasChoices("类型", "kind"),
    )


class ApplicationCreate(_Model):
    凭证号: str = Field(
        min_length=1, max_length=40,
        validation_alias=AliasChoices("凭证号", "credential", "凭证"),
    )
    处置理由: str | None = Field(
        default=None, max_length=500,
        validation_alias=AliasChoices("处置理由", "reason"),
    )


class ApplicationSubmit(_Model):
    凭证号: str = Field(
        min_length=1, max_length=40,
        validation_alias=AliasChoices("凭证号", "credential", "凭证"),
    )
    处置结论: str | None = Field(
        default=None, max_length=500,
        validation_alias=AliasChoices("处置结论", "conclusion"),
    )


class CredentialLookup(_Model):
    凭证号: str = Field(
        min_length=1, max_length=40,
        validation_alias=AliasChoices("凭证号", "credential", "凭证"),
    )


class DeadlineChange(_Model):
    处置时限: str = Field(
        min_length=1, max_length=40,
        validation_alias=AliasChoices("处置时限", "deadline"),
    )
    说明: str | None = Field(
        default=None, max_length=500,
        validation_alias=AliasChoices("说明", "remark", "更正说明"),
    )


class HandoverIn(_Model):
    岗位: str = Field(
        min_length=1, max_length=20,
        validation_alias=AliasChoices("岗位", "to_post", "接手岗位"),
    )
    班次: str = Field(
        default="交接班次", max_length=40,
        validation_alias=AliasChoices("班次", "session", "接手班次"),
    )
    说明: str | None = Field(
        default=None, max_length=500,
        validation_alias=AliasChoices("说明", "remark"),
    )


# --------------------------------------------------------------------------- 当班岗位
@router.get("/posts")
def posts() -> dict[str, Any]:
    """当前承办岗信息，附带各分档统计，供值班台初始化。"""
    rows = store.rows(DUTY)
    current = rows[0] if rows else None
    return {
        "当班岗位": current["当班岗位"] if current else None,
        "班次": current["班次"] if current else None,
        "分档": {bucket: len(_eligible(bucket)) for bucket in BUCKETS},
    }


@router.post("/posts/switch")
def switch_post(payload: DutySwitch) -> dict[str, Any]:
    """切换当班岗位/班次。旧凭证随即失效，但已保存的处置理由快照仍可追回。"""
    post = payload.岗位.strip().upper()
    if not post.isalpha() or len(post) != 1:
        raise HTTPException(422, detail="岗位须为单个字母标识，例如 A 或 B")
    with store.edit_many(DUTY) as rows:
        duty_rows = rows[DUTY]
        duty_rows.clear()
        duty_rows.append({
            "id": 1, "当班岗位": post, "班次": payload.班次,
            "切换时刻": _stamp(), "pending": False, "abnormal": False,
        })
    return {
        "当班岗位": post,
        "班次": payload.班次,
        "已切换到": f"岗位 {post}",
        "分档": {bucket: len(_eligible(bucket)) for bucket in BUCKETS},
    }


# --------------------------------------------------------------------------- 资格筛选
def _eligible(bucket: str | None = None) -> list[dict[str, Any]]:
    """按当前承办岗列举可办理的隔离案，并归入待处置/待另一岗确认/已到期分档。

    只返回“当前承办岗有资格办理”的案件：已确认的不再出现，活动申请沿用基线
    case 的归属判断。交接到其他岗位的案件不会出现在本岗清单里。
    """
    session = _session()
    items = []
    for case_row in store.rows(QUARANTINE):
        if case_row.get("负责人") and _post_from_owner(case_row["负责人"]) not in (None, session):
            continue
        status = _bucket(case_row)
        if status not in BUCKETS:
            continue
        active = _active_application(case_row["id"])
        deadline = _parse_time(case_row.get("处置时限"))
        item = case_row | {
            "报案号": _case_key(case_row),
            "处置资格": f"岗位 {session}",
            "分档": status,
            "已到期": bool(deadline is not None and deadline <= _now()),
            "申请编号": active["申请编号"] if active else None,
            "活动申请岗位": active["承办岗位"] if active else None,
        }
        items.append(item)
    if bucket:
        items = [item for item in items if item["分档"] == bucket]
    items.sort(key=lambda item: (BUCKETS.index(item["分档"]), item["id"]))
    return items


@router.get("/eligible")
def eligible(
    bucket: str | None = Query(default=None),
    size: int = Query(default=50, ge=1, le=200),
    page: int = Query(default=1, ge=1),
) -> dict[str, Any]:
    """按处置资格筛选隔离案；``bucket`` 区分待处置、待另一岗确认和已到期。"""
    if bucket and bucket not in BUCKETS:
        raise HTTPException(422, detail={"bucket": f"分档须为 {'、'.join(BUCKETS)}"})
    items = _eligible(bucket)
    start = (page - 1) * size
    return {
        "当班岗位": _session(),
        "分档": bucket,
        "total": len(items),
        "items": items[start:start + size],
        "counts": {key: len(_eligible(key)) for key in BUCKETS},
    }


# --------------------------------------------------------------------------- 凭证
def _find_credential(credential_no: str) -> dict[str, Any] | None:
    return next(
        (item for item in store.rows(CREDENTIAL) if item["凭证号"] == credential_no),
        None,
    )


def _resolve_case(value: str) -> dict[str, Any] | None:
    text = str(value or "").strip()
    match = re.search(r"^(\d+)$", text)
    if match:
        case_row = _case_row(int(match.group(1)))
        if case_row is not None:
            return case_row
    rows = store.rows(QUARANTINE)
    return next(
        (row for row in rows
         if text.casefold() in (str(row.get("报文编号", "")).casefold(),
                                str(row.get("登记编号", "")).casefold())),
        None,
    )


def _case_owner_post(case_row: dict[str, Any]) -> str | None:
    return _post_from_owner(case_row.get("负责人"))


def _require_case_for_post(case_row: dict[str, Any], post: str) -> None:
    owner = _case_owner_post(case_row)
    if owner is not None and owner != post:
        raise HTTPException(403, detail=f"案件 {_case_key(case_row)} 由岗位 {owner} 承办，当前岗位 {post} 无处置资格")


@router.post("/credentials", status_code=201)
def issue_credential(payload: CredentialIssue) -> dict[str, Any]:
    """为当前承办岗签发隔离处置凭证（查询凭证或处置凭证）。

    凭证带班次与处置时限快照；换班或时限更正后自动失效，不能跨案复用。
    """
    kind = payload.类型.strip()
    if kind not in (KIND_QUERY, KIND_DISPOSITION):
        raise HTTPException(422, detail={"类型": f"须为 {KIND_QUERY} 或 {KIND_DISPOSITION}"})
    with store.edit_many(QUARANTINE, CREDENTIAL, APPLICATION, CASE, DUTY) as rows:
        session = _session()
        case_row = _resolve_case(payload.案件)
        if case_row is None:
            raise HTTPException(404, detail=f"隔离案件 {payload.案件} 不存在")
        _require_case_for_post(case_row, session)
        if case_row.get("status") == "已确认":
            raise HTTPException(409, detail="案件已确认，不能再签发处置凭证")
        credential = _issue_credential(
            case_row, kind=kind, post=session, session=session)
        return _public_credential(credential)


@router.get("/credentials/{credential_no}")
def credential_detail(credential_no: str) -> dict[str, Any]:
    """凭原凭证号查询：受理状态、当前承办岗位、后续责任与办理资格。"""
    credential = _find_credential(credential_no)
    if credential is None:
        raise HTTPException(404, detail=f"凭证 {credential_no} 不存在")
    case_row = _case_row(credential["case_id"])
    application = next(
        (item for item in store.rows(APPLICATION) if item["case_id"] == credential["case_id"]),
        None,
    )
    state = _credential_status(credential)
    return {
        "凭证号": credential["凭证号"],
        "类型": credential["类型"],
        "案件编号": credential["案件编号"],
        "承办岗位": credential["承办岗位"],
        "签发班次": credential["班次"],
        "凭证状态": state,
        "当前办理资格": _session() if case_row else None,
        "分档": _bucket(case_row) if case_row else "已完成",
        "受理状态": application["状态"] if application else "未申请",
        "受理决定": application.get("受理决定") if application else None,
        "当前承办岗位": application.get("当前承办岗位") if application else None,
        "后续责任": (
            f"岗位 {application['当前承办岗位']}"
            if application and application.get("当前承办岗位") else None
        ),
        "申请编号": application["申请编号"] if application else None,
        "处置理由": credential.get("处置理由"),
    }


# --------------------------------------------------------------------------- 案件详情与理由快照
def _log_open(case_row: dict[str, Any], post: str, session: str, bucket: str) -> dict[str, Any]:
    rows = store.rows(OPEN_LOG)
    entry = {
        "id": max((int(item.get("id", 0)) for item in rows), default=0) + 1,
        "case_id": case_row["id"],
        "案件编号": _case_key(case_row),
        "查看岗位": post,
        "班次": session,
        "分档": bucket,
        "处置理由": case_row.get("拒绝原因"),
        "处置时限": case_row.get("处置时限"),
        "查看时刻": _stamp(),
    }
    rows.append(entry)
    return entry


@router.get("/cases/{case_id}")
def case_detail(case_id: int) -> dict[str, Any]:
    """打开隔离案：返回当前处置理由，并留存“当时显示的处置理由”快照。"""
    with store.edit_many(QUARANTINE, CASE, APPLICATION, DUTY, OPEN_LOG) as rows:
        case_row = _case_row(case_id)
        if case_row is None:
            raise HTTPException(404, detail=f"隔离案件 {case_id} 不存在")
        post = _session()
        _require_case_for_post(case_row, post)
        bucket = _bucket(case_row)
        snapshot = _log_open(case_row, post, _session(), bucket)
        active = _active_application(case_id)
        return case_row | {
            "报案号": _case_key(case_row),
            "分档": bucket,
            "当前承办岗位": _case_owner_post(case_row),
            "处置资格": f"岗位 {post}",
            "申请编号": active["申请编号"] if active else None,
            "当时显示的处置理由": snapshot["处置理由"],
            "快照编号": snapshot["id"],
        }


@router.get("/cases/{case_id}/open-log")
def case_open_log(
    case_id: int,
    post: str | None = Query(default=None, max_length=20),
) -> dict[str, Any]:
    """追查案件曾经打开的记录；切换岗位后仍可按查看岗位/班次取回当时的处置理由。"""
    rows = [item for item in store.rows(OPEN_LOG) if item["case_id"] == case_id]
    if post:
        wanted = _post_from_owner(post) or post.strip().upper()
        rows = [item for item in rows if item["查看岗位"] == wanted]
    return {
        "case_id": case_id,
        "total": len(rows),
        "items": sorted(rows, key=lambda item: item["id"], reverse=True),
    }


# --------------------------------------------------------------------------- 处置申请
def _application_view(application: dict[str, Any] | None) -> dict[str, Any] | None:
    if application is None:
        return None
    owner = application.get("当前承办岗位") or application.get("承办岗位")
    return application | {
        "已受理": application.get("受理决定") == "已受理",
        "后续责任": f"岗位 {owner}" if owner else None,
    }


def _application_by_no(number: str) -> dict[str, Any] | None:
    return next(
        (item for item in store.rows(APPLICATION) if item["申请编号"] == number),
        None,
    )


def _credential_for(number: str) -> dict[str, Any]:
    credential = _find_credential(number)
    if credential is None:
        raise HTTPException(404, detail=f"凭证 {number} 不存在")
    return credential


def _case_refs_in_text(text: Any) -> list[str]:
    haystack = str(text or "")
    refs: list[str] = []
    for row in store.rows(QUARANTINE):
        for field in ("报文编号", "登记编号"):
            value = str(row.get(field) or "")
            if value and value in haystack and value not in refs:
                refs.append(value)
    return refs


def _open_application(
    case_row: dict[str, Any],
    credential: dict[str, Any],
    *,
    reason: str | None,
    post: str,
) -> dict[str, Any]:
    rows = store.rows(APPLICATION)
    entry = {
        "id": max((int(item.get("id", 0)) for item in rows), default=0) + 1,
        "申请编号": f"APL-{len(rows) + 1:04d}",
        "case_id": case_row["id"],
        "案件编号": _case_key(case_row),
        "发起岗位": post,
        "承办岗位": post,
        "当前承办岗位": post,
        "凭证号": credential["凭证号"],
        "申请依据": credential["类型"],
        "处置理由": reason or case_row.get("拒绝原因"),
        "受理决定": "待受理",
        "状态": APPLICATION_OPEN,
        "回复送达": True,
        "提交记录": [],
        "创建时刻": _stamp(),
        "提交时刻": None,
        "处置结论": None,
        "pending": True,
        "abnormal": False,
    }
    rows.append(entry)
    state = _state(case_row["id"], create=True)
    state["active_application"] = entry["申请编号"]
    state["case_no"] = _case_key(case_row)
    return entry


def _eligibility_payload(
    case_row: dict[str, Any], credential: dict[str, Any], session: str
) -> dict[str, Any]:
    owner = _case_owner_post(case_row)
    eligible = owner in (None, session)
    return {
        "ok": eligible,
        "受理决定": "未获准",
        "凭证状态": _credential_status(credential),
        "当前办理资格": f"岗位 {session}" if eligible else None,
        "当前承办岗位": owner,
        "后续责任": f"岗位 {owner}" if owner else None,
        "分档": _bucket(case_row),
        "说明": "旧查询凭证不能直接办理；请核对当前资格或继续原申请",
    }


def _lookup_result(
    case_row: dict[str, Any], credential: dict[str, Any], session: str
) -> dict[str, Any]:
    """旧查询凭证提交时的结果：当前办理资格 + 可继续的活动申请。"""
    owner = _case_owner_post(case_row)
    active = _active_application(case_row["id"])
    payload = _eligibility_payload(case_row, credential, session)
    payload.update({
        "ok": True,
        "说明": "旧查询凭证不能直接办理；可核对当前资格或继续原申请",
    })
    if active is not None:
        payload["可继续申请"] = _application_view(active)
        payload["可继续申请编号"] = active["申请编号"]
    return payload


def _stale_submit_payload(
    application: dict[str, Any],
    case_row: dict[str, Any],
    credential: dict[str, Any],
    session: str,
) -> dict[str, Any]:
    owner = _case_owner_post(case_row) or application.get("当前承办岗位")
    active = _active_application(case_row["id"])
    payload = {
        "ok": False,
        "受理决定": "未获准",
        "凭证状态": _credential_status(credential),
        "原申请编号": application["申请编号"],
        "原申请状态": application["状态"],
        "当前承办岗位": owner,
        "当前办理资格": f"岗位 {session}" if owner in (None, session) else None,
        "后续责任": f"岗位 {owner}" if owner else None,
        "分档": _bucket(case_row),
        "说明": "凭证已随时限更正或岗位切换失效；可凭当前资格继续",
    }
    if active is not None:
        payload["可继续申请"] = _application_view(active)
        payload["可继续申请编号"] = active["申请编号"]
    return payload


def _duplicate_response(case_row: dict[str, Any], active: dict[str, Any]) -> Any:
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=409,
        content={
            "ok": False,
            "error": "同一案件已有进行中的处置申请",
            "message": "同一个案子不允许开启重复处理，可在原申请上继续",
            "案件编号": _case_key(case_row),
            "可继续申请编号": active["申请编号"],
            "可继续申请": _application_view(active),
            "当前承办岗位": active["当前承办岗位"],
        },
    )


@router.post("/applications", status_code=201)
def create_application(payload: ApplicationCreate) -> Any:
    """按隔离处置凭证开启处置申请。

    有效凭证（查询/处置均可，须绑定本案且属于当前当班岗）登记一份申请；
    旧凭证返回当前办理资格或可继续的请求；同案已有活动申请时返回 409。
    """
    with store.edit_many(QUARANTINE, CREDENTIAL, APPLICATION, CASE, DUTY) as rows:
        session = _session()
        credential = _credential_for(payload.凭证号)
        case_row = _case_row(credential["case_id"])
        if case_row is None:
            raise HTTPException(404, detail="凭证绑定的案件不存在")
        owner = _case_owner_post(case_row)
        valid = _credential_status(credential) == CREDENTIAL_VALID and owner in (None, session)
        if not valid:
            if credential["类型"] == KIND_QUERY:
                return JSONResponse(
                    status_code=200,
                    content=_lookup_result(case_row, credential, session),
                )
            raise HTTPException(
                409,
                detail={
                    "error": "处置凭证已失效",
                    "message": "处置时限已变更或值班岗位已切换，请用当前资格重新申请",
                    **_eligibility_payload(case_row, credential, session),
                },
            )
        if owner is not None and owner != session:
            raise HTTPException(
                403,
                detail=f"案件已由岗位 {owner} 承办，当前岗位 {session} 不能新开申请",
            )
        active = _active_application(case_row["id"])
        if active is not None:
            return _duplicate_response(case_row, active)
        entry = _open_application(
            case_row, credential, reason=payload.处置理由, post=session)
        return {
            "ok": True,
            "message": "处置申请已开启",
            "申请": _application_view(entry),
            "凭证": _public_credential(credential),
            "分档": _bucket(case_row),
        }


@router.get("/applications/{number}")
def application_detail(number: str) -> dict[str, Any]:
    """两岗凭原申请号核对：是否已受理、谁现在继续、后续责任由谁承担。"""
    application = _application_by_no(number)
    if application is None:
        raise HTTPException(404, detail=f"申请 {number} 不存在")
    return {
        "申请编号": number,
        "状态": application["状态"],
        "受理决定": application.get("受理决定"),
        "已受理": application.get("受理决定") == "已受理",
        "当前承办岗位": application.get("当前承办岗位"),
        "后续责任": f"岗位 {application['当前承办岗位']}" if application.get("当前承办岗位") else None,
        "凭证号": application["凭证号"],
        "申请依据": application.get("申请依据"),
        "处置理由": application.get("处置理由"),
        "处置结论": application.get("处置结论"),
        "回复送达": application.get("回复送达", True),
        "提交记录": application.get("提交记录", []),
        "申请": _application_view(application),
    }


# --------------------------------------------------------------------------- 提交处置与回复
class ReplyHold(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    暂停: bool = Field(validation_alias=AliasChoices("暂停", "paused", "hold"))
    说明: str | None = Field(
        default=None, max_length=300,
        validation_alias=AliasChoices("说明", "reason"),
    )


@router.post("/applications/{number}/submit")
def submit_application(number: str, payload: ApplicationSubmit) -> Any:
    """提交处置结论。

    * 同一凭证重复提交（例如接收回复丢失后重试）幂等返回原受理结果；
    * 案件被时限更正/移交后，旧凭证提交返回“当前办理资格/可继续”结果；
    * 若该申请的处置回复被暂停，服务端仍记录受理，但返回 202 且回复未送达。
    """
    with store.edit_many(QUARANTINE, CREDENTIAL, APPLICATION, CASE, DUTY) as rows:
        session = _session()
        credential = _credential_for(payload.凭证号)
        application = _application_by_no(number)
        if application is None:
            raise HTTPException(404, detail=f"申请 {number} 不存在")
        case_row = _case_row(application["case_id"])
        if case_row is None:
            raise HTTPException(404, detail="申请关联的案件不存在")
        if credential["case_id"] != application["case_id"]:
            raise HTTPException(409, detail={
                "error": "凭证与申请不匹配",
                "message": "凭证与申请指向不同案件，拒绝跨案放行",
            })

        # 幂等重放：同一凭证已经提交过，直接返回当时的受理结果。
        for record in application.get("提交记录", []):
            if record["凭证号"] == credential["凭证号"]:
                held = not application.get("回复送达", True)
                body = {
                    "ok": True, "幂等": True,
                    "申请编号": number,
                    "受理决定": application.get("受理决定"),
                    "状态": application["状态"],
                    "处置结论": application.get("处置结论"),
                    "回复送达": application.get("回复送达", True),
                    "当前承办岗位": application.get("当前承办岗位"),
                    "后续责任": f"岗位 {application['当前承办岗位']}" if application.get("当前承办岗位") else None,
                    "说明": "重复提交返回原受理结果，未重复处理",
                    "申请": _application_view(application),
                }
                if held:
                    return JSONResponse(status_code=202, content=body)
                return body

        valid_now = (
            _credential_status(credential) == CREDENTIAL_VALID
            and _case_owner_post(case_row) in (None, session)
        )
        if application["状态"] in ACTIVE_STATES and not valid_now:
            return _stale_submit_payload(application, case_row, credential, session)
        if application["状态"] not in ACTIVE_STATES:
            return {
                "ok": True,
                "申请编号": number,
                "状态": application["状态"],
                "受理决定": application.get("受理决定"),
                "当前承办岗位": application.get("当前承办岗位"),
                "说明": "申请已终结，返回当前记录",
                "申请": _application_view(application),
            }

        conclusion = (payload.处置结论 or "").strip() or application.get("处置理由")
        # 回复暂停是申请级控制：A 的回复暂停不影响 B 后续申请的回复投递。
        held = bool(application.get("回复暂停"))
        record = {
            "凭证号": credential["凭证号"],
            "岗位": session,
            "结论": conclusion,
            "时刻": _stamp(),
            "回复送达": not held,
        }
        application.setdefault("提交记录", []).append(record)
        application["处置结论"] = conclusion
        application["受理决定"] = "已受理"
        application["状态"] = APPLICATION_SUBMITTED
        application["当前承办岗位"] = session
        application["提交时刻"] = record["时刻"]
        application["回复送达"] = not held
        application["pending"] = False
        case_row["status"] = "待确认"
        case_row["pending"] = True
        case_row["处置结论"] = conclusion
        body = {
            "ok": True,
            "申请编号": number,
            "受理决定": "已受理",
            "状态": APPLICATION_SUBMITTED,
            "处置结论": conclusion,
            "回复送达": not held,
            "回复状态": "回复未到达（已暂停）" if held else "已送达",
            "当前承办岗位": session,
            "分档": _bucket(case_row),
            "说明": (
                "处置已受理，但处置回复按控制要求暂停投递"
                if held else "处置已受理，等待另一岗确认"
            ),
            "申请": _application_view(application),
        }
        if held:
            return JSONResponse(status_code=202, content=body)
        return body


@router.post("/applications/{number}/reply-control")
def control_reply(number: str, payload: ReplyHold) -> dict[str, Any]:
    """暂停/恢复某申请所属案件的处置回复投递，用于复现回复丢失与补达。"""
    with store.edit_many(APPLICATION, CASE) as rows:
        application = _application_by_no(number)
        if application is None:
            raise HTTPException(404, detail=f"申请 {number} 不存在")
        state = _state(application["case_id"], create=True)
        state["回复暂停"] = payload.暂停
        state["回复控制说明"] = payload.说明
        state["回复控制时刻"] = _stamp()
        application["回复暂停"] = payload.暂停
        application["回复送达"] = not payload.暂停
        return {
            "ok": True,
            "申请编号": number,
            "回复暂停": payload.暂停,
            "回复送达": not payload.暂停,
            "说明": payload.说明,
        }


@router.post("/applications/{number}/confirm")
def confirm_application(number: str, payload: ApplicationSubmit) -> dict[str, Any]:
    """另一岗核对后确认处置：案件结案，申请进入已完成。"""
    with store.edit_many(QUARANTINE, CREDENTIAL, APPLICATION, CASE, DUTY) as rows:
        session = _session()
        credential = _credential_for(payload.凭证号)
        application = _application_by_no(number)
        if application is None:
            raise HTTPException(404, detail=f"申请 {number} 不存在")
        case_row = _case_row(application["case_id"])
        if case_row is None:
            raise HTTPException(404, detail="申请关联的案件不存在")
        if credential["case_id"] != application["case_id"]:
            raise HTTPException(409, detail="凭证与申请指向不同案件")
        if application["状态"] != APPLICATION_SUBMITTED:
            raise HTTPException(
                409,
                detail={"message": f"申请当前状态为 {application['状态']}，不能确认"},
            )
        conclusion = (payload.处置结论 or "").strip() or application.get("处置结论")
        application["状态"] = APPLICATION_DONE
        application["受理决定"] = "已受理"
        application["当前承办岗位"] = session
        application["处置结论"] = conclusion
        application["确认时刻"] = _stamp()
        application["pending"] = False
        case_row["status"] = "已确认"
        case_row["pending"] = False
        case_row["abnormal"] = False
        case_row["负责人"] = f"值班岗位 {session}"
        state = _state(case_row["id"], create=True)
        if state:
            state["active_application"] = None
        return {
            "ok": True,
            "申请编号": number,
            "状态": APPLICATION_DONE,
            "受理决定": "已受理",
            "确认岗位": session,
            "案件状态": "已确认",
            "申请": _application_view(application),
        }


# --------------------------------------------------------------------------- 时限更正与岗位移交
@router.post("/cases/{case_id}/deadline")
def change_deadline(case_id: int, payload: DeadlineChange) -> dict[str, Any]:
    """延期更正：更新处置时限。旧凭证因时限快照不一致立即失效。"""
    with store.edit_many(QUARANTINE, CREDENTIAL, APPLICATION, CASE, DUTY) as rows:
        session = _session()
        case_row = _case_row(case_id)
        if case_row is None:
            raise HTTPException(404, detail=f"隔离案件 {case_id} 不存在")
        _require_case_for_post(case_row, session)
        deadline = _parse_time(payload.处置时限)
        if deadline is None:
            raise HTTPException(422, detail={"处置时限": "须为 ISO 8601 时刻，例如 2026-12-05T18:00:00+00:00"})
        previous = case_row.get("处置时限")
        case_row["处置时限"] = deadline.isoformat()
        case_row["附注"] = payload.说明 or case_row.get("附注")
        case_row.setdefault("时限更正记录", []).append({
            "原时限": previous, "新时限": case_row["处置时限"],
            "更正岗位": session, "说明": payload.说明, "时刻": _stamp(),
        })
        return {
            "ok": True,
            "案件编号": _case_key(case_row),
            "原处置时限": previous,
            "处置时限": case_row["处置时限"],
            "分档": _bucket(case_row),
            "失效凭证": [
                item["凭证号"] for item in rows[CREDENTIAL]
                if item["case_id"] == case_id and item.get("截止时限") != case_row["处置时限"]
            ],
            "说明": "延期更正已记录，旧处置凭证失效，需用当前资格重新申请",
        }


@router.post("/cases/{case_id}/handover")
def handover_case(case_id: int, payload: HandoverIn) -> dict[str, Any]:
    """把案件移交下一承办岗；原活动申请标记已移交，接班人凭自己的资格另开申请。

    原申请的受理决定与处置理由保留，两岗仍可凭各自原号核对。
    """
    with store.edit_many(QUARANTINE, CREDENTIAL, APPLICATION, CASE, DUTY) as rows:
        session = _session()
        case_row = _case_row(case_id)
        if case_row is None:
            raise HTTPException(404, detail=f"隔离案件 {case_id} 不存在")
        _require_case_for_post(case_row, session)
        target = payload.岗位.strip().upper()
        if not target.isalpha() or len(target) != 1:
            raise HTTPException(422, detail="接手岗位须为单个字母标识，例如 B")
        if target == session:
            raise HTTPException(409, detail="移交岗位与当前承办岗相同")
        active = _active_application(case_id)
        case_row["负责人"] = f"值班岗位 {target}"
        case_row.setdefault("移交记录", []).append({
            "交出岗位": session, "接手岗位": target,
            "班次": payload.班次, "说明": payload.说明, "时刻": _stamp(),
        })
        state = _state(case_id, create=True)
        if state:
            state["active_application"] = None
        handed_number = None
        if active is not None:
            active["状态"] = APPLICATION_HANDED
            active["当前承办岗位"] = target
            active["移交班次"] = payload.班次
            active["移交时刻"] = _stamp()
            active["后续责任"] = f"岗位 {target}"
            handed_number = active["申请编号"]
        return {
            "ok": True,
            "案件编号": _case_key(case_row),
            "交出岗位": session,
            "接手岗位": target,
            "原申请编号": handed_number,
            "原申请受理决定": active.get("受理决定") if active else None,
            "当前承办岗位": target,
            "后续责任": f"岗位 {target}",
            "分档": _bucket(case_row),
            "说明": "案件已移交；接班人须凭本岗处置凭证开启申请，不得复用旧凭证或跨案放行",
        }


# --------------------------------------------------------------------------- 投递提醒开启申请
@router.post("/notices/{notice_id}/open-application", status_code=201)
def open_from_notice(notice_id: int, payload: ApplicationCreate) -> Any:
    """投递提醒按隔离处置凭证开启处置申请。

    提醒的接收岗位必须是当前当班岗；凭证须为处置凭证且绑定提醒所指案件。
    凭旧查询凭证提交时，返回当前办理资格或可继续的请求结果。
    """
    with store.edit_many(NOTICE, CREDENTIAL, QUARANTINE, APPLICATION, CASE, DUTY) as rows:
        session = _session()
        notice = store.find(NOTICE, notice_id)
        if notice is None:
            raise HTTPException(404, detail=f"投递提醒 {notice_id} 不存在")
        notice_post = _post_from_owner(notice.get("接收岗位"))
        if notice_post is not None and notice_post != session:
            raise HTTPException(
                403,
                detail=f"投递提醒接收岗位为 {notice.get('接收岗位')}，当前岗位 {session} 不能开启",
            )
        refs = _case_refs_in_text(
            " ".join(str(notice.get(key) or "") for key in
                     ("异常类别", "接收岗位", "提醒时限", "登记编号", "附注"))
        )
        case_row = None
        for ref in refs:
            candidate = _resolve_case(ref)
            if candidate is not None:
                case_row = candidate
                break
        if case_row is None:
            raise HTTPException(409, detail="投递提醒未关联可办理的隔离案件")
        credential = _credential_for(payload.凭证号)
        if credential["case_id"] != case_row["id"]:
            raise HTTPException(409, detail="处置凭证与投递提醒指向的案件不一致")
        if credential["类型"] != KIND_DISPOSITION:
            return _eligibility_payload(case_row, credential, session)
        if _credential_status(credential) != CREDENTIAL_VALID:
            raise HTTPException(409, detail={
                "error": "隔离处置凭证已失效",
                **_eligibility_payload(case_row, credential, session),
            })
        owner = _case_owner_post(case_row)
        if owner is not None and owner != session:
            raise HTTPException(403, detail=f"案件由岗位 {owner} 承办")
        active = _active_application(case_row["id"])
        if active is not None:
            return _duplicate_response(case_row, active)
        entry = _open_application(
            case_row, credential, reason=payload.处置理由 or notice.get("异常类别"),
            post=session)
        notice["状态"] = "待确认"
        notice["pending"] = True
        notice["附注"] = f"{notice.get('附注') or ''}｜已开启申请 {entry['申请编号']}".strip("｜")
        return {
            "ok": True,
            "message": "投递提醒已按隔离处置凭证开启处置申请",
            "投递提醒": notice,
            "申请": _application_view(entry),
            "分档": _bucket(case_row),
        }
