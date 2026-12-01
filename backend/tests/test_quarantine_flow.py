"""隔离处置工作台的契约与业务场景测试。

使用独立的临时 WORKBENCH_DB，直接调用路由函数（FastAPI 端点本身就是普通函数），
覆盖需求中的 A/B 岗位交接、丢失回复幂等、三档筛选、重复处理拦截、旧凭证资格、
跨案放行防护、理由快照留痕与投递提醒开案。
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="quarantine-test-")
os.environ["WORKBENCH_DB"] = str(Path(_TMP) / "workbench.sqlite3")

from fastapi import HTTPException  # noqa: E402

from app import quarantine_disposition as qd  # noqa: E402
from app.services import service_for  # noqa: E402
from app.store import store  # noqa: E402


def _body(result):
    if hasattr(result, "status_code"):
        return result.status_code, json.loads(result.body.decode())
    return 200, result


class QuarantineFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["WORKBENCH_DB"] = str(Path(self.tmp.name) / "workbench.sqlite3")
        store.path = Path(os.environ["WORKBENCH_DB"])
        store.__init__()

    def tearDown(self):
        self.tmp.cleanup()

    def _switch(self, post="A", shift="2026-12-01-白班"):
        return qd.switch_post(qd.DutySwitch(岗位=post, 班次=shift))

    def _credential(self, case, kind="查询凭证"):
        return qd.issue_credential(qd.CredentialIssue(案件=case, 类型=kind))

    def _application(self, credential_no, reason=None):
        return qd.create_application(
            qd.ApplicationCreate(凭证号=credential_no, 处置理由=reason)
        )

    def test_seed_provides_all_three_buckets(self):
        self._switch("A")
        expired = [i["报文编号"] for i in qd._eligible(qd.BUCKET_EXPIRED)]
        confirm = [i["报文编号"] for i in qd._eligible(qd.BUCKET_CONFIRM)]
        dispose = [i["报文编号"] for i in qd._eligible(qd.BUCKET_DISPOSE)]
        self.assertIn("I20", expired)
        self.assertIn("I21", confirm)
        self.assertTrue(dispose)  # 无有效时限的样例落入待处置

    def test_full_a_to_b_handover_and_query(self):
        self._switch("A")

        # A 从到期清单定位 I20 并打开记录（理由快照留痕）。
        expired = qd.eligible(bucket="已到期", size=200, page=1)["items"]
        self.assertIn("I20", [i["报文编号"] for i in expired])
        detail = qd.case_detail(4)
        self.assertIn("报文结构校验失败", detail["当时显示的处置理由"])
        logs = qd.case_open_log(4, post="A")["items"]
        self.assertTrue(any(x["处置理由"] for x in logs))

        # A 领取查询凭证、开申请、暂停回复后提交 -> 202 回复未达。
        q_a = self._credential("I20", qd.KIND_QUERY)
        app_a = self._application(q_a["凭证号"], "I20 拟隔离退回")
        a_no = app_a["申请"]["申请编号"]
        qd.control_reply(a_no, qd.ReplyHold(暂停=True, 说明="演练回复丢失"))
        status, submitted = _body(qd.submit_application(
            a_no, qd.ApplicationSubmit(凭证号=q_a["凭证号"], 处置结论="确认隔离 I20")))
        self.assertEqual(status, 202)
        self.assertEqual(submitted["受理决定"], "已受理")
        self.assertFalse(submitted["回复送达"])

        # 同一凭证重试幂等，不产生第二份处理。
        status, replay = _body(qd.submit_application(
            a_no, qd.ApplicationSubmit(凭证号=q_a["凭证号"])))
        self.assertEqual(status, 202)
        self.assertTrue(replay["幂等"])
        self.assertEqual(len([a for a in store.rows(qd.APPLICATION) if a["case_id"] == 4]), 1)

        # 延期更正使旧凭证失效，随后移交 B。
        qd.change_deadline(4, qd.DeadlineChange(
            处置时限="2026-12-05T18:00:00+00:00", 说明="延期更正"))
        self.assertEqual(qd.credential_detail(q_a["凭证号"])["凭证状态"], "已失效")
        handover = qd.handover_case(4, qd.HandoverIn(岗位="B", 班次="夜班"))
        self.assertEqual(handover["接手岗位"], "B")
        self.assertEqual(handover["原申请编号"], a_no)

        # 切换到 B 后，B 在待处置清单看到 I20。
        self._switch("B", "2026-12-01-夜班")
        b_list = qd.eligible(bucket=None, size=200, page=1)["items"]
        i20 = next(i for i in b_list if i["报文编号"] == "I20")
        self.assertEqual(i20["分档"], "待处置")

        # B 用自己的处置凭证申请；重复开启被 409 拦截。
        q_b = self._credential("I20", qd.KIND_DISPOSITION)
        self.assertEqual(q_b["承办岗位"], "B")
        app_b = self._application(q_b["凭证号"], "B 复核延期")
        b_no = app_b["申请"]["申请编号"]
        status, dup = _body(self._application(q_b["凭证号"], "重复"))
        self.assertEqual(status, 409)
        self.assertEqual(dup["可继续申请编号"], b_no)

        # B 提交处置（A 的回复暂停是申请级控制，不影响 B）。
        status, b_sub = _body(qd.submit_application(
            b_no, qd.ApplicationSubmit(凭证号=q_b["凭证号"], 处置结论="维持隔离并放行更正报文")))
        self.assertEqual(status, 200)
        self.assertEqual(b_sub["受理决定"], "已受理")
        self.assertTrue(b_sub["回复送达"])

        # 两岗凭各自原号核对：A 看到已受理且现由 B 继续。
        a_view = qd.application_detail(a_no)
        self.assertEqual(a_view["受理决定"], "已受理")
        self.assertEqual(a_view["状态"], "已移交")
        self.assertEqual(a_view["当前承办岗位"], "B")
        self.assertIn("B", a_view["后续责任"])
        b_view = qd.application_detail(b_no)
        self.assertEqual(b_view["受理决定"], "已受理")
        self.assertEqual(b_view["当前承办岗位"], "B")

        # A 的旧查询凭证再次申请 -> 当前办理资格 + 可继续结果。
        status, stale = _body(self._application(q_a["凭证号"]))
        self.assertEqual(status, 200)
        self.assertEqual(stale["可继续申请编号"], b_no)
        self.assertEqual(stale["当前承办岗位"], "B")

        # B 不能为仍由 A 承办的 I21 签发凭证（跨岗/跨案防护）。
        with self.assertRaises(HTTPException) as ctx:
            self._credential("I21", qd.KIND_DISPOSITION)
        self.assertEqual(ctx.exception.status_code, 403)

        # 换班后 A 的历史打开理由仍可追回。
        logs = qd.case_open_log(4, post="A")["items"]
        self.assertTrue(any(x["处置理由"] == "报文结构校验失败，转入隔离待处置" for x in logs))

    def test_notice_opens_application_with_disposition_credential(self):
        self._switch("B", "夜班")
        # 补录 QUAR-0001 的可解析时限（负责人为空，当前岗可办理）。
        qd.change_deadline(1, qd.DeadlineChange(
            处置时限="2026-12-10T12:00:00+00:00", 说明="补录"))
        cred = self._credential("QUAR-0001", qd.KIND_DISPOSITION)
        notice_service = service_for("notice")
        notice, missing = notice_service.create_entry({
            "异常类别": "隔离处置提醒",
            "接收岗位": "岗位 B",
            "提醒时限": "2026-12-10T12:00:00+00:00",
            "登记编号": "NOTI-Q1",
            "负责人": "值班岗位 B",
            "附注": "请办理案件 QUAR-0001",
        })
        self.assertFalse(missing)
        result = qd.open_from_notice(
            notice["id"], qd.ApplicationCreate(凭证号=cred["凭证号"], 处置理由="提醒驱动"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["申请"]["案件编号"], "QUAR-0001")

        # 接收岗位不是当前班岗时拒绝。
        qd.switch_post(qd.DutySwitch(岗位="A", 班次="白班"))
        with self.assertRaises(HTTPException) as ctx:
            qd.open_from_notice(
                notice["id"], qd.ApplicationCreate(凭证号=cred["凭证号"]))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_unaccepted_branch_shows_successor_responsibility(self):
        """A 的旧查询凭证在更正/移交后不再获准，但必须能看到 B 的后续责任。"""
        self._switch("A", "白班")
        q_a = self._credential("I20", qd.KIND_QUERY)
        qd.change_deadline(4, qd.DeadlineChange(
            处置时限="2026-12-05T18:00:00+00:00", 说明="更正后移交"))
        qd.handover_case(4, qd.HandoverIn(岗位="B", 班次="夜班"))
        # 仍以 A 班会话用旧查询凭证提交（未切换全局岗位）。
        status, payload = _body(self._application(q_a["凭证号"]))
        self.assertEqual(status, 200)
        self.assertEqual(payload["受理决定"], "未获准")
        self.assertEqual(payload["当前承办岗位"], "B")
        self.assertEqual(payload["后续责任"], "岗位 B")

    def test_other_post_confirm_completes_case(self):
        """B 岗核对 A 岗已提交的 I21 申请后，案件结案。"""
        self._switch("A", "白班")
        cred = self._credential("I21", qd.KIND_DISPOSITION)
        self._switch("B", "夜班")
        result = qd.confirm_application(
            "APL-SEED-0001",
            qd.ApplicationSubmit(凭证号=cred["凭证号"], 处置结论="B 核对无误，放行"),
        )
        self.assertEqual(result["状态"], qd.APPLICATION_DONE)
        self.assertEqual(result["案件状态"], "已确认")
        self.assertEqual(store.find(qd.QUARANTINE, 5)["status"], "已确认")

    def test_generic_quarantine_list_supports_bucket_and_text(self):
        self._switch("A")
        service = service_for("quarantine")
        items, total = service.list_entries(filters={"分档": "已到期"}, page=1, size=20)
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["报文编号"], "I20")
        items, total = service.list_entries(keyword="I20", page=1, size=20)
        self.assertTrue(any(row["报文编号"] == "I20" for row in items))
        items, total = service.list_entries(keyword="报文结构", page=1, size=20)
        self.assertTrue(any(row["报文编号"] == "I20" for row in items))


if __name__ == "__main__":
    unittest.main()
