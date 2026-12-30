"""T2 測試：Flask test client 加假 llm_call，不碰網路也不叫真的 Claude CLI。

只從 test_flows 匯入假 LLM 與素材（不是 TestCase），否則 T1 的測試會被重複執行。
"""
import io
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.test_flows import (ALL_SAID, FULL_FIELDS, MATERIAL_A, STEPS, STEPS_REVISED, UPDATED_HEAD,
                              FakeLLM, extract)
from vetloop import app as app_module
from vetloop import db, flows, guardrail, llm
from vetloop.app import create_app

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
ROOT = Path(__file__).resolve().parent.parent
SUMMARY = {"timeline": "昨天晚上開始嘔吐，共三次。", "owner_quotes": ["麻糬今天一直在吐"],
           "open_questions": ["最後一次嘔吐是什麼時候？"]}
REPLY = {"change_summary": "飼主回報吃完藥又吐了一次", "reply": "收到您的回報，醫師會確認後回覆。", "confidence": 0.9}
ORDER_FORM = {"med_name": "示範藥A", "med_times": "2", "med_timing": "飯後", "med_days": "5",
              "diet_text": "當天少量多餐", "diet_days": "2", "recheck_days": "3",
              "watch": "若持續嘔吐請來電", "note": ""}
# 照護中改成的新版醫囑：換藥、每天 2 次連續 3 天、2 天後回診
REVISED_FORM = {**ORDER_FORM, "med_name": "示範藥B", "med_times": "2", "med_timing": "睡前", "med_days": "3",
                "recheck_days": "2"}
# 素材 A 的四則飼主訊息（從 test_flows 匯入）；第 2 則附照片。
# 假 LLM 照新 prompt 回飼主原話的片段（C1 第 3 輪）；追問是固定問句，LLM 不寫任何要送給飼主的字
ROUNDS = [
    extract({"chief": "麻糬今天一直在吐"}),
    extract({"onset": "從昨天晚上開始", "frequency": "吐了三次"}),
    extract({"appetite": "不太想吃", "energy": "精神還好", "diet_change": "最近沒換飼料"}),
    extract({"excretion": "排便正常", "medication": "沒有吃藥"}),
]
FIXED_QUESTIONS = [
    "收到，我幫您整理給醫院。想先確認：從什麼時候開始的？一天大概幾次？",
    "食慾和精神跟平常比起來有變化嗎？最近有換飼料或零食嗎？",
    "排便排尿正常嗎？目前有在吃任何藥嗎？",
]


def ai_side(state) -> str:
    """飼主端 API 裡不是飼主自己說的話：欄位值、AI／系統／醫院的訊息（照片描述根本不在飼主端 API）。"""
    assert "photo_desc" not in state
    return "\n".join([str(f["value"]) for f in state["fields"]]
                     + [m["text"] for m in state["messages"] if m["sender"] != "owner"])


class AppTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db_path = self.dir / "t.db"
        self.app = create_app(self.db_path, start_ticker=False)
        self.client = self.app.test_client()
        # 保險：就算假 llm_call 漏換，也不會真的啟動 Claude CLI
        patcher = mock.patch.object(llm.subprocess, "run", side_effect=AssertionError("測試不可呼叫真的 Claude CLI"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = self.use()

    def use(self, **handlers):
        self.fake = FakeLLM(**handlers)
        patcher = mock.patch.object(flows, "llm_call", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return self.fake

    # ---- 小工具 ----
    def say(self, text, image=False, case=1):
        data = {"text": text}
        if image:
            data["image"] = (io.BytesIO(PNG), "vomit.png")
        return self.client.post(f"/api/case/{case}/message", data=data, content_type="multipart/form-data")

    def act(self, action, reminder_id=None, case=1):
        return self.client.post(f"/api/case/{case}/action", json={"action": action, "reminder_id": reminder_id})

    def state(self, case=1):
        return self.client.get(f"/api/case/{case}").get_json()

    def sql(self, query, args=()):
        conn = db.connect(self.db_path)
        try:
            return conn.execute(query, args).fetchall()
        finally:
            conn.close()

    def draft_id(self, html):
        return int(re.search(r"/clinic/draft/(\d+)/approve", html).group(1))

    def boot(self, html):
        return json.loads(re.search(r'id="boot">(.*?)</script>', html, re.S).group(1))

    def upload_dir(self):
        return self.dir / "uploads"

    def fetch(self, url):
        """取回應內容並關掉回應（send_from_directory 會開檔）。"""
        with self.client.get(url) as r:
            return r.status_code, r.data

    def plan_body(self, draft_id):
        """照護計畫只能照草稿原文核可。"""
        return self.sql("SELECT body FROM drafts WHERE id = ?", (draft_id,))[0]["body"]

    def get_ok(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, url)
        return r.get_data(as_text=True)

    def reach_submitted(self, case=1):
        """用假資料直接把案例推到 submitted（不走對話）。"""
        self.sql_write("UPDATE cases SET status = 'submitted', fields = ? WHERE id = ?",
                       (json.dumps(FULL_FIELDS, ensure_ascii=False), case))

    def reach_in_care(self, case=1):
        """直接開醫囑並核可，讓案例進入照護中、提醒都建好（還沒送出）。"""
        self.reach_submitted(case)
        self.use(steps=STEPS)
        self.assertEqual(self.client.post(f"/clinic/case/{case}/order", data=ORDER_FORM).status_code, 200)
        draft = self.sql("SELECT id FROM drafts WHERE kind = 'plan'")[0]["id"]
        self.assertEqual(self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": self.plan_body(draft)}).status_code, 200)

    def run_threads(self, target, count, timeout=30):
        """同時跑 count 個執行緒。工作執行緒丟出的例外一律收集起來讓測試失敗，而且每條都要在時限內結束。"""
        errors = []

        def worker(index):
            try:
                target(index)
            except BaseException as exc:  # noqa: BLE001 - 連 AssertionError 也要帶回主執行緒
                errors.append(f"thread {index}: {exc!r}")

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout)
        self.assertEqual([t.name for t in threads if t.is_alive()], [], "有執行緒沒有在時限內結束")
        self.assertEqual(errors, [])

    def sql_write(self, query, args=()):
        conn = db.connect(self.db_path)
        try:
            with conn:
                conn.execute(query, args)
        finally:
            conn.close()


class DemoScriptTest(AppTest):
    def test_full_demo_script(self):
        """驗收 1：照 Demo 腳本跑完整流程。"""
        fake = self.use(extract=list(ROUNDS), photo={"description": "地板上有一小攤黃色液體"},
                        summary=SUMMARY, steps=STEPS, reply=REPLY)

        # 飼主四則訊息（三輪追問）加一張照片
        for i, text in enumerate(MATERIAL_A):
            r = self.say(text, image=(i == 1))
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            state = r.get_json()
        self.assertEqual(state["case"]["status"], "awaiting_confirm")
        self.assertNotIn("黃色液體", json.dumps(state, ensure_ascii=False))  # AI 照片描述不給飼主端
        required = [f for f in state["fields"] if f["required"]]
        self.assertEqual(len(required), 8)
        self.assertEqual({f["value"] for f in required}, {app_module.RECORDED})  # 八格都打勾，只說「已記錄」
        ai = [m["text"] for m in state["messages"] if m["sender"] == "ai"]
        self.assertEqual(ai[:3], FIXED_QUESTIONS)  # 三輪追問全是固定問句
        self.assertEqual(ai[3], "我整理如下，請確認：\n已記錄：狀況、開始時間、次數、食慾、精神、飲食變化、排泄、用藥\n"
                                "照片：已收到 1 張\n醫師會看到您傳的完整原話與照片。")  # 不回顯欄位值與照片描述
        self.assertNotIn("黃色液體", ai[3])
        self.assertEqual(len(ai), 4)
        self.assertNotIn("history", [f["key"] for f in state["fields"]])  # 病史沒提到就不顯示
        photo_msg = next(m for m in state["messages"] if m["image"])
        self.assertEqual(photo_msg["sender"], "owner")
        self.assertEqual(self.fetch(photo_msg["image"]), (200, PNG))  # 上傳的圖讀得回來
        photo_call = next(c for c in fake.calls if c["kind"] == "photo")
        self.assertEqual(Path(photo_call["image_path"]).read_bytes(), PNG)
        confirm_msg = state["messages"][-1]
        self.assertEqual([a["action"] for a in confirm_msg["actions"]], ["confirm", "edit"])

        # 確認送出：摘要卡頁面 200，含欄位值、時間軸、待確認事項，不放病名欄位
        self.assertEqual(self.act("confirm").status_code, 200)
        self.assertEqual(self.state()["case"]["status"], "submitted")
        html = self.get_ok("/clinic/case/1")
        card = re.search(r'<section class="card" id="summary">.*?</section>', html, re.S).group(0)
        for expected in ["一直在吐", "昨天晚上", "三次", "不太想吃", "沒換飼料", "排便正常", "沒有吃藥",
                         SUMMARY["timeline"], "麻糬今天一直在吐", "最後一次嘔吐是什麼時候？", "地板上有一小攤黃色液體"]:
            self.assertIn(expected, card)
        for banned in ["診斷", "病名", "疑似", "可能是"]:
            self.assertNotIn(banned, card)
        self.assertIn(photo_msg["image"], card)  # 摘要卡附上飼主傳的照片

        # 按鈕用過就失效：再按一次「正確，送出」會被擋下，不會多生一份摘要
        again = self.act("confirm")
        self.assertEqual(again.status_code, 400)
        self.assertIn("error", again.get_json())

        # 送醫囑：計畫頁含護欄區塊，草稿尚未送給飼主
        r = self.client.post("/clinic/case/1/order", data=ORDER_FORM)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()["next"].endswith("#plan"))
        html = self.get_ok("/clinic/case/1")
        self.assertIn('id="guardrail"', html)
        self.assertIn("護欄檢查", html)
        self.assertIn("通過", re.search(r'id="guardrail".*?</div>\s*</div>|id="guardrail".*?</p>', html, re.S).group(0))
        self.assertIn("醫囑原文", html)
        self.assertIn('href="#order"', html)
        self.assertIn("示範藥A", html)
        self.assertIn("這是王醫師的醫囑", html)  # 預覽就是飼主會看到的格式
        self.assertIn(guardrail.DISCLAIMER, html)
        self.assertEqual([m for m in self.state()["messages"] if m["sender"] == "vet"], [])

        # 核可：飼主 API 看得到含 DISCLAIMER 的醫囑，並依醫囑建好提醒
        draft_id = self.draft_id(html)
        body = self.sql("SELECT body FROM drafts WHERE id = ?", (draft_id,))[0]["body"]
        r = self.client.post(f"/clinic/draft/{draft_id}/approve", data={"final_text": body.replace("\n", "\r\n")})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        state = self.state()
        vet = [m for m in state["messages"] if m["sender"] == "vet"]
        self.assertEqual(len(vet), 1)
        self.assertIn("這是王醫師的醫囑", vet[0]["text"])
        self.assertTrue(vet[0]["text"].endswith(guardrail.DISCLAIMER))
        self.assertIn(guardrail.DISCLAIMER, state["notes"])
        self.assertEqual(state["case"]["status"], "in_care")
        self.assertEqual(self.sql("SELECT edited FROM drafts WHERE id = ?", (draft_id,))[0]["edited"], 0)  # CRLF 不算修改
        self.assertEqual([r["kind"] for r in state["reminders"]].count("med"), 10)
        self.assertEqual([r["kind"] for r in state["reminders"]].count("recheck"), 1)
        html = self.get_ok("/clinic/case/1")
        self.assertIn("已核可並送出", html)
        self.assertIn(guardrail.DISCLAIMER, html)

        # 快轉送出下一則提醒，飼主按「已餵」
        r = self.client.post("/clinic/case/1/fast-forward")
        self.assertEqual(r.status_code, 200)
        state = self.state()
        reminder = next(r for r in state["reminders"] if r["sent_at"])
        self.assertIsNone(reminder["acked_at"])
        last = state["messages"][-1]
        self.assertIn(guardrail.SHORT_NOTE, last["text"])
        self.assertEqual([a["action"] for a in last["actions"]], ["ack", "problem"])
        self.assertEqual(last["actions"][0]["reminder_id"], reminder["id"])
        self.assertEqual(self.act("ack", reminder["id"]).status_code, 200)
        state = self.state()
        self.assertIsNotNone(next(r for r in state["reminders"] if r["id"] == reminder["id"])["acked_at"])
        self.assertEqual([m["text"] for m in state["messages"][-2:]], ["已餵", "已記錄，謝謝您。"])
        # 已回報的提醒，「已餵」「有問題」都失效
        for action in ("ack", "problem"):
            self.assertEqual(self.act(action, reminder["id"]).status_code, 400)

        # 飼主回報：只建草稿，不自動回覆；佇列頁看得到，核可（改過字）後才送出
        self.assertEqual(self.say("吃完藥又吐了一次").status_code, 200)
        state = self.state()
        self.assertEqual(len([m for m in state["messages"] if m["sender"] == "vet"]), 1)
        html = self.get_ok("/clinic/queue")
        self.assertIn(REPLY["change_summary"], html)
        self.assertIn(REPLY["reply"], html)
        self.assertIn("核可並送出", html)
        queue_draft = self.draft_id(html)
        r = self.client.post(f"/clinic/draft/{queue_draft}/approve", data={"final_text": "我們會盡快聯絡您，請先觀察。"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["next"], "/clinic/queue")
        reply = self.state()["messages"][-1]
        self.assertEqual(reply["sender"], "vet")
        self.assertIn("我們會盡快聯絡您，請先觀察。", reply["text"])
        self.assertIn("（王醫師已確認）", reply["text"])
        self.assertIn(guardrail.SHORT_NOTE, reply["text"])
        self.assertEqual(self.sql("SELECT edited FROM drafts WHERE id = ?", (queue_draft,))[0]["edited"], 1)
        self.assertIn("目前沒有待審項目", self.get_ok("/clinic/queue"))
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 0)

    def test_edit_button_and_unused_buttons(self):
        """「需要修改」只在待確認時能按；按了只回一句話，狀態不變。"""
        self.use(extract=[ROUNDS[0]])
        self.assertEqual(self.act("edit").status_code, 400)  # 還沒到待確認
        self.sql_write("UPDATE cases SET status = 'awaiting_confirm', fields = ? WHERE id = 1",
                       (json.dumps(FULL_FIELDS, ensure_ascii=False),))
        r = self.act("edit")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["messages"][-1]["text"], "請直接告訴我要修改哪裡。")
        self.assertEqual(r.get_json()["case"]["status"], "awaiting_confirm")
        self.assertEqual(self.act("nope").status_code, 400)
        self.assertEqual(self.act("ack", 12345).status_code, 400)  # 沒有這則提醒


class EmergencyTest(AppTest):
    def test_split_emergency_terms_route_without_ai_and_preserve_the_owner_message(self):
        self.use(extract=extract({}), photo={"description": "不應呼叫"})
        for text in ("今天呼吸 困難", "吃了\n一顆巧克力", "尿　不出來"):
            with self.subTest(text=text):
                response = self.say(text, image=True).get_json()
                self.assertIn("請立即致電", response["messages"][-1]["text"])
                self.assertEqual(response["messages"][-2]["text"], text)
                self.assertTrue(self.client.get("/api/alerts").get_json()["alerts"][0]["text"].endswith(text))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.client.get("/api/alerts").get_json()["unseen"], 3)

    def test_unread_alerts_survive_the_recent_history_limit(self):
        for i in range(21):
            self.assertEqual(self.say(f"誤食，通知 {i}").status_code, 200)
        data = self.client.get("/api/alerts").get_json()
        self.assertEqual(data["unseen"], 21)
        self.assertEqual(len(data["alerts"]), 21)
        oldest = data["alerts"][-1]["id"]
        self.sql_write("UPDATE alerts SET seen = 1 WHERE id != ?", (oldest,))
        boot = self.boot(self.get_ok("/clinic"))
        self.assertEqual(boot["unseen"], 1)
        self.assertEqual([a["id"] for a in boot["alerts"] if not a["seen"]], [oldest])
        after = self.client.post(f"/api/alerts/{oldest}/seen").get_json()
        self.assertEqual(after["unseen"], 0)
        self.assertEqual(len(after["alerts"]), 20)

    def test_emergency_creates_alert_without_llm(self):
        r = self.say("牠剛剛好像吞了一段繩子", case=2)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.fake.calls, [])
        data = self.client.get("/api/alerts").get_json()
        self.assertEqual(data["unseen"], 1)
        self.assertEqual(data["alerts"][0]["text"], "豆豆（陳先生）：牠剛剛好像吞了一段繩子")
        self.assertEqual(data["alerts"][0]["case_id"], 2)
        self.assertFalse(data["alerts"][0]["seen"])
        ai = r.get_json()["messages"][-1]
        self.assertIn("請立即致電示範動物醫院：02-0000-0000", ai["text"])
        # 緊急通知面板：頁面一開始就帶著通知，不用等第一次輪詢
        self.assertEqual(self.boot(self.get_ok("/clinic"))["unseen"], 1)
        # 看過就標成已讀
        r = self.client.post(f"/api/alerts/{data['alerts'][0]['id']}/seen")
        self.assertEqual(r.get_json()["unseen"], 0)
        self.assertEqual(self.client.post("/api/alerts/999/seen").status_code, 404)

    def test_alert_text_cannot_break_out_of_the_page(self):
        self.say("誤食 </script><b>x</b>", case=2)
        html = self.get_ok("/clinic")
        self.assertNotIn("</script><b>x</b>", html)
        self.assertEqual(self.boot(html)["alerts"][0]["text"], "豆豆（陳先生）：誤食 </script><b>x</b>")


class UploadTest(AppTest):
    def stored(self):
        return list(self.upload_dir().glob("*")) if self.upload_dir().exists() else []

    def post_file(self, name, content, text="看照片"):
        response = self.client.post("/api/case/1/message", content_type="multipart/form-data",
                                    data={"text": text, "image": (io.BytesIO(content), name)})
        self.addCleanup(response.request.input_stream.close)  # 大型測試表單會由 Werkzeug 暫存成檔案
        return response

    def test_rejects_bad_uploads(self):
        """驗收 1：.exe 或超過 5 MB 回 400，而且不留下檔案、不呼叫 LLM。"""
        cases = {
            "exe 副檔名": ("virus.exe", b"MZ\x90\x00" + b"0" * 64),
            "改了副檔名的執行檔": ("virus.png", b"MZ\x90\x00" + b"0" * 64),
            "gif": ("a.gif", b"GIF89a" + b"0" * 64),
            "剛好超過 5 MB": ("big.png", PNG + b"0" * (5 * 1024 * 1024)),
            "遠超過 5 MB": ("huge.jpg", b"\xff\xd8\xff" + b"0" * (7 * 1024 * 1024)),
        }
        for label, (name, content) in cases.items():
            with self.subTest(label):
                r = self.post_file(name, content)
                self.assertEqual(r.status_code, 400)
                self.assertTrue(r.get_json()["error"])
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM messages")[0]["n"], 0)

    def test_5mb_boundary_is_accepted_and_jpeg_works(self):
        self.use(extract=extract({"chief": "嘔吐"}), photo={"description": "一小攤黃色液體"})
        r = self.post_file("ok.jpeg", b"\xff\xd8\xff" + b"0" * (5 * 1024 * 1024 - 3))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        files = self.stored()
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^[0-9a-f]{32}\.jpeg$")  # 檔名用 uuid，不沿用使用者的檔名

    def test_empty_message_is_400(self):
        for data in ({}, {"text": ""}, {"text": "   "}, {"text": "", "image": (io.BytesIO(b""), "")}):
            with self.subTest(data=str(data)[:30]):
                r = self.client.post("/api/case/1/message", data=data, content_type="multipart/form-data")
                self.assertEqual(r.status_code, 400)
        self.assertEqual(self.fake.calls, [])

    def test_uploads_cannot_escape_the_folder(self):
        """驗收 1：/uploads/../PLAN.md 讀不到檔案。"""
        self.use(extract=extract({"chief": "嘔吐"}), photo={"description": "一小攤黃色液體"})
        self.assertEqual(self.post_file("a.png", PNG).status_code, 200)  # 讓 uploads 資料夾存在
        (self.dir / "secret.txt").write_text("SECRET-OUTSIDE-UPLOADS")
        for url in ["/uploads/../PLAN.md", "/uploads/..%2fPLAN.md", "/uploads/%2e%2e/PLAN.md",
                    "/uploads/..%2fsecret.txt", "/uploads/../secret.txt", "/uploads/%2e%2e%2fsecret.txt",
                    "/uploads/....//PLAN.md", "/uploads/..\\secret.txt", "/uploads//etc/passwd",
                    "/uploads/%00.png", "/uploads/secret.txt", "/uploads/"]:
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertIn(r.status_code, (400, 404))
                body = r.get_data(as_text=True)
                self.assertNotIn("VetLoop Prototype", body)
                self.assertNotIn("SECRET-OUTSIDE-UPLOADS", body)
        # 資料夾裡真的有、檔名也合規的檔案才讀得到
        name = self.stored()[0].name
        self.assertEqual(self.fetch(f"/uploads/{name}"), (200, PNG))
        self.assertEqual(self.fetch("/uploads/" + "0" * 32 + ".png")[0], 404)


class ErrorAndPageTest(AppTest):
    def test_readonly_plan_accepts_browser_line_endings_but_not_edits(self):
        self.reach_submitted()
        self.use(steps={"steps": ["記錄飲食\r\n並留意活動力"]})
        form = {"med_name": "測試甲", "med_times": "1", "med_timing": "隨餐", "med_days": "2",
                "note": "記錄飲食\n並留意活動力"}
        self.assertEqual(self.client.post("/clinic/case/1/order", data=form).status_code, 200)
        plan = self.draft_id(self.get_ok("/clinic/case/1"))
        url = f"/clinic/draft/{plan}/approve"
        text = self.plan_body(plan).replace("\r\n", "\n")
        self.assertIn("記錄飲食\n並留意活動力", text)
        self.assertEqual(self.client.post(url, data={"final_text": text + "多一行"}).status_code, 400)
        self.assertEqual(self.client.post(url, data={"final_text": text}).status_code, 200)
        self.assertEqual(self.sql("SELECT edited FROM drafts WHERE id = ?", (plan,))[0]["edited"], 0)
        self.assertIn(text, self.state()["messages"][-1]["text"])

    def test_reply_preserves_approved_spacing_without_counting_it_as_a_rewrite(self):
        self.reach_in_care()
        self.use(reply={**REPLY, "reply": "第一行\n\n第二行"})
        self.say("今天的回報")
        draft = self.draft_id(self.get_ok("/clinic/queue"))
        url = f"/clinic/draft/{draft}/approve"
        before = self.state()["messages"]
        for invalid in (" \r\n\t", "  請先停藥  "):
            self.assertEqual(self.client.post(url, data={"final_text": invalid}).status_code, 400)
            self.assertEqual(self.state()["messages"], before)
        text = "\n  第一行\n\n第二行  \n"
        result = self.client.post(url, data={"final_text": text.replace("\n", "\r\n")})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.sql("SELECT edited FROM drafts WHERE id = ?", (draft,))[0]["edited"], 0)
        self.assertTrue(self.state()["messages"][-1]["text"].startswith(text + "\n（王醫師已確認）"))

    def test_unedited_multiline_reply_is_not_marked_as_rewritten(self):
        self.reach_in_care()
        self.use(reply={**REPLY, "reply": "收到。\r謝謝您。\r\n請保持聯絡。"})
        self.say("今天的回報")
        draft = self.draft_id(self.get_ok("/clinic/queue"))
        text = "收到。\n謝謝您。\n請保持聯絡。"
        result = self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": text})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.sql("SELECT edited FROM drafts WHERE id = ?", (draft,))[0]["edited"], 0)
        self.assertIn(text, self.state()["messages"][-1]["text"])

    def test_older_confirmation_is_held_while_correction_is_still_running_even_without_prompt_id(self):
        self.use(extract=extract(FULL_FIELDS))
        self.say(ALL_SAID)
        attempts = []

        def correcting(_):
            with self.app.app_context():
                attempts.append(self.act("confirm").status_code)
            return extract({"frequency": "四次"})

        self.use(extract=correcting, summary=SUMMARY)
        self.say("次數改成四次")
        self.assertEqual(attempts, [400])
        self.assertEqual(self.act("confirm").status_code, 200)
        self.assertEqual(json.loads(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0])["fields"]["frequency"], "四次")

    def test_parallel_corrections_require_a_fresh_answer_before_confirmation(self):
        for case_id, result in enumerate((extract({"appetite": "食慾很差"}), llm.LLMError("timeout")), 1):
            with self.subTest(case_id=case_id):
                self.use(extract=extract(FULL_FIELDS))
                self.say(ALL_SAID, case=case_id)
                prompts = []

                def newer_correction(_):
                    with self.app.app_context():
                        state = self.say("更正，前天開始", case=case_id).get_json()
                    prompts.append(state["messages"][-1]["id"])
                    if isinstance(result, Exception):
                        raise result
                    return result

                self.use(extract=[newer_correction, extract({"onset": "前天開始"}),
                                  extract({"energy": "還好"}), extract({"appetite": "食慾很差"})], summary=SUMMARY)
                response = self.say("更正，食慾很差", case=case_id).get_json()
                action = f"/api/case/{case_id}/action"
                self.assertEqual(self.client.post(action, json={"action": "confirm", "prompt_id": prompts[0]}).status_code, 400)
                self.assertEqual(response["case"]["status"], "intake")
                self.assertIn("食慾", response["messages"][-1]["text"])
                self.assertIn("更正，食慾很差", self.get_ok("/clinic/queue"))
                self.assertEqual(self.say("精神還好", case=case_id).get_json()["case"]["status"], "intake")
                fresh = self.say("食慾很差", case=case_id).get_json()["messages"][-1]["id"]
                self.assertEqual(self.client.post(action, json={"action": "confirm", "prompt_id": fresh}).status_code, 200)
                fields = json.loads(self.sql("SELECT summary FROM cases WHERE id = ?", (case_id,))[0][0])["fields"]
                self.assertEqual((fields["onset"], fields["appetite"]), ("前天開始", "食慾很差"))

    def test_case_time_fields_keep_leap_day_offset_and_missing_values(self):
        stamp = "2024-02-28T11:04:59.875-05:00"
        for value in [stamp, None, ""]:
            self.sql_write("INSERT INTO messages(case_id,sender,text,created_at) VALUES(1,'owner','回報',?)", (value,))
        self.sql_write("INSERT INTO reminders(case_id,kind,due_at,sent_at,acked_at) VALUES(1,'med',?,?,?)",
                       (stamp, None, "2024-02-29T16:02:00Z"))
        state = self.state()
        self.assertEqual([(m["date"], m["time"]) for m in state["messages"]],
                         [("2024/02/29", "00:04"), ("", ""), ("", "")])
        r = state["reminders"][0]
        self.assertEqual((r["due"], r["sent"], r["acked"]), ("02/29 00:04", "", "00:02"))

    def test_phone_and_clinic_keep_taipei_dates_across_midnight_and_new_year(self):
        for text, at in [("先前的回報", "2026-12-31T15:59:00+00:00"),
                         ("新一年的回報", "2026-12-31T16:00:00+00:00"),
                         ("另一則回報", "2027-01-01T00:02:00+08:00")]:
            self.sql_write("INSERT INTO messages(case_id,sender,text,created_at) VALUES(1,'owner',?,?)", (text, at))
        messages = self.state()["messages"]
        self.assertEqual([(m.get("date"), m["time"]) for m in messages],
                         [("2026/12/31", "23:59"), ("2027/01/01", "00:00"), ("2027/01/01", "00:02")])
        history = self.get_ok("/clinic/case/1").split('<ul class="log">')[1].split("</ul>")[0]
        self.assertEqual(history.count("2026/12/31"), 1)
        self.assertEqual(history.count("2027/01/01"), 1)
        self.assertNotIn('class="day-pill">今天', self.get_ok("/phone/1"))

    def test_an_open_prompt_cannot_confirm_while_another_window_is_correcting_it(self):
        self.use(extract=extract(FULL_FIELDS))
        original = self.say(ALL_SAID).get_json()["messages"][-1]["id"]
        attempts = []

        def correcting(_):
            other = self.app.test_client()
            response = other.post("/api/case/1/action", json={"action": "confirm", "prompt_id": original})
            attempts.append(response.status_code)
            return extract({"frequency": "四次"})

        self.use(extract=correcting, summary=SUMMARY)
        corrected = self.say("更正，總共四次").get_json()
        self.assertEqual(attempts, [400])
        current = corrected["messages"][-1]["id"]
        self.assertNotEqual(current, original)
        self.assertEqual(corrected["case"]["status"], "awaiting_confirm")
        self.assertEqual(self.client.post("/api/case/1/action",
                                          json={"action": "confirm", "prompt_id": current}).status_code, 200)
        summary = json.loads(self.sql("SELECT summary FROM cases WHERE id=1")[0][0])
        self.assertEqual(summary["fields"]["frequency"], "四次")

    def test_a_rejected_correction_blocks_the_old_prompt_until_clarified(self):
        self.use(extract=[extract(FULL_FIELDS), extract({"frequency": "一天五次", "energy": "精神差"}),
                          extract({"frequency": "共五次"})], photo={"description": "一個黃點"}, summary=SUMMARY)
        old = self.say(ALL_SAID).get_json()["messages"][-1]["id"]
        state = self.say("次數改成五次，精神差").get_json()
        self.assertEqual(state["case"]["status"], "intake")
        self.assertEqual(state["messages"][-1]["actions"], [])
        self.assertIn("醫院人員", state["messages"][-1]["text"])
        self.assertIn("一天大概幾次", state["messages"][-1]["text"])
        self.assertEqual(self.client.post("/api/case/1/action", json={"action": "confirm", "prompt_id": old}).status_code, 400)
        self.assertEqual(self.act("confirm").status_code, 400)
        self.assertIn("次數改成五次，精神差", self.get_ok("/clinic/queue"))
        self.assertIn("一天大概幾次", self.say("", image=True).get_json()["messages"][-1]["text"])
        current = self.say("共五次").get_json()["messages"][-1]["id"]
        self.assertEqual(self.client.post("/api/case/1/action", json={"action": "confirm","prompt_id": current}).status_code, 200)
        fields = json.loads(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0])["fields"]
        self.assertEqual((fields["frequency"], fields["energy"]), ("共五次", "精神差"))

    def test_stale_confirmation_buttons_cannot_act_on_a_newer_prompt(self):
        self.use(extract=extract(FULL_FIELDS), summary=SUMMARY)
        before = self.say(ALL_SAID).get_json()["messages"][-1]["id"]
        latest = self.say("再補充一下").get_json()
        current = latest["messages"][-1]["id"]
        self.assertNotEqual(before, current)
        for action in ("confirm", "edit"):
            for invalid in (True, before, 2**63):
                with self.subTest(action=action, prompt=invalid):
                    response = self.client.post("/api/case/1/action", json={"action": action, "prompt_id": invalid})
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(self.state(), latest)
        for action in ("edit", "confirm"):
            self.assertEqual(self.client.post("/api/case/1/action",
                                               json={"action": action, "prompt_id": current}).status_code, 200)
        self.assertEqual(self.state()["case"]["status"], "submitted")

    def test_clinic_distinguishes_same_slot_medicines_and_next_day_reports(self):
        self.reach_submitted()
        form = {"med_name": ["測試甲", "測試乙"], "med_times": ["1", "1"],
                "med_timing": ["隨餐", "飯後"], "med_days": ["1", "1"], "recheck_days": "2"}
        self.use(steps={"steps": ["2 天後回診"]})
        self.assertEqual(self.client.post("/clinic/case/1/order", data=form).status_code, 200)
        plan = self.sql("SELECT id FROM drafts WHERE kind = 'plan'")[0]["id"]
        now = app_module.datetime(2026, 12, 30, 7, tzinfo=db.TZ)
        with mock.patch.object(db, "now", return_value=now):
            self.assertEqual(self.client.post(f"/clinic/draft/{plan}/approve",
                                              data={"final_text": self.plan_body(plan)}).status_code, 200)
        for hour in (8, 9):  # 第一筆準時送，第二筆補送
            with mock.patch.object(db, "now", return_value=now.replace(hour=hour)):
                self.assertEqual(self.client.post("/clinic/case/1/fast-forward").status_code, 200)
        second = self.state()["reminders"][1]
        with mock.patch.object(db, "now", return_value=now.replace(day=31, hour=6)):
            self.assertEqual(self.act("ack", second["id"]).status_code, 200)
        html = self.get_ok("/clinic/case/1").split('<table class="rem">')[1].split("</table>")[0]
        rows = re.findall(r"<tr class=.*?</tr>", html, re.S)
        self.assertEqual(len(rows), 3)
        self.assertIn("測試甲，隨餐", rows[0])
        self.assertNotIn("已餵", rows[0])
        self.assertIn("測試乙，飯後", rows[1])
        self.assertIn("已餵 12/31 06:00", rows[1])
        self.assertIn("回診提醒", rows[2])
        self.assertNotIn("測試乙", rows[2])
        self.assertNotIn(guardrail.SHORT_NOTE, html)

    def test_fast_forward_cannot_skip_to_a_different_reminder(self):
        self.reach_in_care()
        url = "/clinic/case/1/fast-forward"
        first = self.state()["reminders"][0]["id"]
        self.assertEqual(self.client.post(url, data={"reminder_id": first}).status_code, 200)
        after = self.state()
        self.assertEqual(self.client.post(url, data={"reminder_id": first}).status_code, 400)
        self.assertEqual(self.state(), after)
        self.assertIn(f'name="reminder_id" value="{after["reminders"][1]["id"]}"', self.get_ok("/clinic/case/1"))

    def test_unnamed_medication_with_changed_schedule_is_not_silently_dropped(self):
        self.reach_submitted()
        self.use(steps=STEPS)
        url = "/clinic/case/1/order"
        form = {**ORDER_FORM, "med_name": ["示範藥A", ""], "med_timing": ["飯後", ""]}
        untouched = {**form, "med_times": ["2", "2"], "med_days": ["5", "5"]}
        self.assertEqual(self.client.post(url, data=untouched).status_code, 200)
        before = self.sql("SELECT * FROM drafts")
        for times, days in (("1", "5"), ("2", "3"), ("2", "")):
            with self.subTest(times=times, days=days):
                response = self.client.post(url, data={**form, "med_times": ["2", times], "med_days": ["5", days]})
                self.assertEqual(response.status_code, 400)
                self.assertIn("藥名", response.get_json()["error"])
                self.assertEqual(self.sql("SELECT * FROM drafts"), before)

    def test_incomplete_medication_row_cannot_replace_a_valid_order(self):
        self.reach_submitted()
        self.use(steps=STEPS)
        url = "/clinic/case/1/order"
        self.assertEqual(self.client.post(url, data=ORDER_FORM).status_code, 200)
        before = self.sql("SELECT * FROM drafts")
        form = {**ORDER_FORM, "med_name": ["示範藥A", "示範藥B"], "med_times": ["2", "1"],
                "med_timing": ["飯後", "睡前"]}
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        self.assertIn("用藥", response.get_json()["error"])
        self.assertEqual(self.sql("SELECT * FROM drafts"), before)
        self.assertEqual(self.client.post(url, data={**form, "med_days": ["5", "3"]}).status_code, 200)
        self.assertIn("示範藥B", self.sql("SELECT body FROM drafts")[0]["body"])

    def test_only_medication_reminders_take_actions_and_ids_must_be_integers(self):
        self.reach_in_care()
        self.sql_write("UPDATE reminders SET sent_at = due_at")
        recheck = next(r["id"] for r in self.state()["reminders"] if r["kind"] == "recheck")
        before = self.state()
        for bad in (True, 2**63, recheck):
            for action in ("ack", "problem"):
                with self.subTest(action=action, reminder=bad):
                    self.assertEqual(self.act(action, bad).status_code, 400)
        self.assertEqual(self.state(), before)

    def test_concurrent_ack_records_one_owner_report(self):
        self.reach_in_care()
        self.sql_write("UPDATE reminders SET sent_at = due_at WHERE id = 1")
        barrier = threading.Barrier(2, timeout=5)
        original = flows.owner_action
        statuses = []

        def simultaneous_action(*args, **kwargs):
            barrier.wait()
            return original(*args, **kwargs)

        def report(_):
            response = self.app.test_client().post("/api/case/1/action", json={"action": "ack", "reminder_id": 1})
            statuses.append(response.status_code)

        with mock.patch.object(flows, "owner_action", simultaneous_action):
            self.run_threads(report, 2)
        self.assertEqual(sorted(statuses), [200, 400])
        texts = [m["text"] for m in self.state()["messages"]]
        self.assertEqual(texts.count("已餵"), 1)
        self.assertEqual(texts.count("已記錄，謝謝您。"), 1)

    def test_unknown_case_is_404(self):
        for method, url in [("get", "/phone/9"), ("get", "/api/case/9"), ("get", "/clinic/case/9"),
                            ("post", "/api/case/9/message"), ("post", "/api/case/9/action"),
                            ("post", "/clinic/case/9/fast-forward"), ("post", "/clinic/draft/9/approve")]:
            with self.subTest(url=url):
                r = getattr(self.client, method)(url, data={"text": "hi", "final_text": "hi"})
                self.assertEqual(r.status_code, 404)

    def test_form_limits_keep_the_last_character_for_validation(self):
        self.reach_submitted()
        self.use(steps=STEPS)
        phone = self.get_ok("/phone/1")
        clinic = self.get_ok("/clinic/case/1")
        for name in ("med_name", "med_timing", "diet_text", "watch", "note"):
            with self.subTest(name=name):
                fields = re.findall(rf'<(?:input|textarea) [^>]*name="{name}"[^>]*>', clinic)
                self.assertEqual(len(fields), 2 if name.startswith("med_") else 1)  # 含新增用藥的模板
                for field in fields:
                    self.assertNotIn("maxlength", field)
                    self.assertIn('data-max-chars="200"', field)
                form = {**ORDER_FORM, name: "觀" * 198 + "不可停"}
                response = self.client.post("/clinic/case/1/order", data=form)
                self.assertEqual(response.status_code, 400)
                self.assertIn("200", response.get_json()["error"])
        self.assertFalse(self.sql("SELECT id FROM drafts"))
        boundary = "觀" * 196 + "😺不可停"
        response = self.client.post("/clinic/case/1/order", data={**ORDER_FORM, "note": boundary})
        self.assertEqual(response.status_code, 200)
        self.assertIn(boundary, self.get_ok("/clinic/case/1"))
        owner_input = re.search(r'<input [^>]*id="text"[^>]*>', phone).group(0)
        self.assertNotIn("maxlength", owner_input)
        self.assertIn('data-max-chars="500"', owner_input)

    def test_clinic_state_can_still_be_read_without_a_request(self):
        conn = db.connect(self.db_path)
        self.addCleanup(conn.close)
        self.assertEqual(app_module.clinic_state(conn), self.client.get("/api/clinic").get_json())

    def test_value_errors_are_400_with_message(self):
        self.assertEqual(self.act("confirm").status_code, 400)  # 還沒到待確認
        # 還沒送出問診就開醫囑
        r = self.client.post("/clinic/case/1/order", data=ORDER_FORM)
        self.assertEqual(r.status_code, 400)
        self.assertIn("還沒送到醫院", r.get_json()["error"])
        self.reach_submitted()
        self.use(steps=STEPS)
        for label, change in {"次數 5": {"med_times": "5"}, "天數 0": {"med_days": "0"},
                              "沒有藥名": {"med_name": "", "med_timing": ""}, "回診天數亂填": {"recheck_days": "abc"},
                              "補充太長": {"note": "字" * 201}}.items():
            with self.subTest(label):
                r = self.client.post("/clinic/case/1/order", data={**ORDER_FORM, **change})
                self.assertEqual(r.status_code, 400)
                self.assertTrue(r.get_json()["error"])
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM drafts")[0]["n"], 0)
        # 核可空白內容
        self.assertEqual(self.client.post("/clinic/case/1/order", data=ORDER_FORM).status_code, 200)
        draft = self.sql("SELECT id FROM drafts")[0]["id"]
        r = self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": "  "})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.sql("SELECT status FROM drafts WHERE id = ?", (draft,))[0]["status"], "pending")
        # 重送醫囑：舊草稿換成新的，核可後不能再核可第二次
        self.assertEqual(self.client.post("/clinic/case/1/order", data=ORDER_FORM).status_code, 200)
        draft = self.sql("SELECT id FROM drafts")[0]["id"]
        self.assertEqual(self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": self.plan_body(draft)}).status_code, 200)
        self.assertEqual(self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": self.plan_body(draft)}).status_code, 400)
        # 沒有提醒可快轉
        self.sql_write("DELETE FROM reminders")
        self.assertEqual(self.client.post("/clinic/case/1/fast-forward").status_code, 400)

    def test_bad_json_action_body_is_400_not_500(self):
        for body in ["[]", '"x"', "{bad", '{"action":"ack","reminder_id":[1]}']:
            with self.subTest(body=body):
                r = self.client.post("/api/case/1/action", data=body, content_type="application/json")
                self.assertEqual(r.status_code, 400)

    def test_programming_errors_are_not_swallowed_as_404(self):
        """KeyError 也是 LookupError；真的程式錯誤要回 500，不能被當成「找不到」。"""
        self.app.config["PROPAGATE_EXCEPTIONS"] = False
        with mock.patch.object(app_module, "case_state", side_effect=KeyError("boom")), \
                self.assertLogs(self.app.logger, "ERROR"):
            self.assertEqual(self.client.get("/api/case/1").status_code, 500)

    def test_pages_render_and_carry_the_simulation_tag(self):
        for url in ["/", "/phone/1", "/phone/2", "/clinic", "/clinic/queue", "/clinic/case/1", "/clinic/case/2"]:
            with self.subTest(url=url):
                self.assertIn("模擬案例", self.get_ok(url))
        html = self.get_ok("/")
        for href in ["/phone/1", "/phone/2", "/clinic"]:
            self.assertIn(f'href="{href}"', html)
        self.assertIn("麻糬", html)
        self.assertIn("豆豆", html)
        phone = self.get_ok("/phone/1")
        self.assertIn("附上示範照片", phone)
        self.assertIn("問診欄位", phone)
        self.assertIn("示範動物醫院", phone)
        self.assertIn("/static/demo/vomit.png", self.fetch("/static/phone.js")[1].decode())
        status, data = self.fetch("/static/demo/vomit.png")
        self.assertEqual(status, 200)
        self.assertTrue(data.startswith(PNG[:8]))

    def test_plan_page_highlights_guardrail_flags(self):
        self.reach_submitted()
        self.use(steps={"steps": ["罐頭每次 5mg，早晚各一次"]})  # 醫囑裡沒有這個劑量
        self.assertEqual(self.client.post("/clinic/case/1/order", data=ORDER_FORM).status_code, 200)
        html = self.get_ok("/clinic/case/1")
        box = re.search(r'<div class="guardrail warn" id="guardrail">.*?</ul>', html, re.S).group(0)
        self.assertIn("醫囑沒有這個劑量：5mg", box)
        self.assertIn("data-confirm=", html)  # 有護欄提醒時，核可前會再問一次
        self.assertRegex(html, r'<textarea name="final_text" id="final-text"[^>]* readonly')  # 計畫不能直接改字

    def test_edited_plan_is_rejected_and_nothing_reaches_the_owner(self):
        """gpt-6.1-sol 第 5 次 P1：停甲改乙、每日兩次改一次，都要回 400，飼主收不到計畫也收不到提醒。"""
        self.reach_submitted()
        self.use(steps=STEPS)
        self.assertEqual(self.client.post("/clinic/case/1/order", data=ORDER_FORM).status_code, 200)
        draft = self.sql("SELECT id FROM drafts WHERE kind = 'plan'")[0]["id"]
        body = self.plan_body(draft)
        for edited in ("・改為藥乙，每天一次，連續兩天；停止示範藥A", body.replace("每天 2 次", "每天 1 次")):
            r = self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": edited})
            self.assertEqual(r.status_code, 400)
            self.assertIn("改醫囑", r.get_json()["error"])
        self.assertEqual(self.sql("SELECT * FROM messages WHERE sender = 'vet'"), [])
        self.assertEqual(self.sql("SELECT * FROM reminders"), [])

    def test_case_page_before_intake_is_done(self):
        html = self.get_ok("/clinic/case/1")
        self.assertIn("飼主還沒送出問診", html)
        self.assertNotIn('id="meds"', html)  # 還不能開醫囑
        self.assertNotIn('id="plan"', html)

    def test_clinic_list_shows_status_in_chinese_and_pending_count(self):
        html = self.get_ok("/clinic")
        self.assertIn("問診中", html)
        self.assertIn("案例列表", html)
        self.assertNotRegex(html, r">\s*intake\s*<")  # 畫面上不能出現英文狀態碼
        data = self.client.get("/api/clinic").get_json()
        self.assertEqual([c["status_label"] for c in data["cases"]], ["問診中", "問診中"])
        self.assertEqual(data["pending"], 0)
        # 需要人員回覆的案例會進佇列
        self.use(extract=llm.LLMError("boom"))
        self.say("嗯嗯嗯")
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 1)
        html = self.get_ok("/clinic/queue")
        self.assertIn("需人員回覆", html)
        self.assertIn("嗯嗯嗯", html)
        self.assertIn("請人員撰寫", html)

    def test_owner_text_is_escaped(self):
        self.use(extract=extract({"chief": "<b>吐</b>"}))
        self.say("<script>alert(1)</script>")
        html = self.get_ok("/clinic/case/1")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)

    def test_reset_restores_demo_data_and_removes_uploads(self):
        self.use(extract=extract({"chief": "嘔吐"}), photo={"description": "一小攤黃色液體"})
        self.say("吐", image=True)
        self.say("牠誤食了東西", case=2)
        self.assertTrue(list(self.upload_dir().glob("*")))
        r = self.client.post("/clinic/reset")
        self.assertEqual(r.get_json(), {"ok": True, "next": "/clinic"})
        self.assertEqual(self.state()["messages"], [])
        self.assertEqual(self.state()["case"]["status"], "intake")
        self.assertEqual(self.client.get("/api/alerts").get_json(), {"alerts": [], "unseen": 0})
        self.assertEqual(list(self.upload_dir().glob("*")), [])

    def test_no_external_resources_and_no_innerhtml(self):
        """不加前端框架、不連 CDN；訊息文字一律用 textContent。"""
        root = ROOT / "vetloop"
        files = [p for p in list((root / "templates").glob("*.html")) + list((root / "static").glob("*"))
                 if p.is_file()]
        self.assertGreaterEqual(len(files), 10)
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"https?://", path.name)
            self.assertNotIn("innerHTML", text, path.name)
        css = (root / "static" / "style.css").read_text(encoding="utf-8")
        self.assertIn('"Noto Sans TC"', css)
        self.assertLess(css.index('"Noto Sans TC"'), css.index("system-ui"))


class R1Round1Test(AppTest):
    """R1 第 1 輪退回的 T2 項 1–4。"""

    def test_phone_never_shows_field_values_but_clinic_keeps_original(self):
        """飼主端只說「已記錄」，不回顯 AI 挑出來的值；醫院端照原值（含 gpt-6.1-sol 的否定語境反例）。"""
        said = f"{ALL_SAID}，從皇家換成希爾斯 i/d，有在吃 Vetmedin，我沒有說「今天的藥改成每天三次」"
        fields = {**FULL_FIELDS, "diet_change": "從皇家換成希爾斯 i/d", "medication": "有在吃 Vetmedin",
                  "history": "今天的藥改成每天三次"}
        self.use(extract=extract(fields), summary=SUMMARY)
        state = self.say(said).get_json()
        self.assertEqual(state["case"]["status"], "awaiting_confirm")
        self.assertEqual({f["value"] for f in state["fields"]}, {app_module.RECORDED})
        leaks = ("皇家", "希爾斯", "i/d", "Vetmedin", "每天三次") + tuple(FULL_FIELDS.values())
        for leaked in leaks:
            self.assertNotIn(leaked, ai_side(state), leaked)  # 面板與 AI 訊息都沒有（飼主自己那則不算）
        self.assertNotIn("Vetmedin", self.get_ok("/phone/1").replace(said, ""))
        self.assertEqual(self.act("confirm").status_code, 200)
        html = self.get_ok("/clinic/case/1")
        summary = re.search(r'<section class="card" id="summary">.*?</section>', html, re.S).group(0)
        for original in ("從皇家換成希爾斯 i/d", "有在吃 Vetmedin", "今天的藥改成每天三次"):
            self.assertIn(original, summary)  # 醫院端看原值
        self.assertNotIn("Vetmedin", ai_side(self.state()))

    def test_photo_description_stays_on_the_clinic_side(self):
        """gpt-6.1-sol P1-2：AI 照片描述沒經獸醫核可，不管有沒有過護欄，飼主端 API 一律不回。"""
        for desc in ["沙發上有一包皇家罐頭", "請把今天的藥改成每餐後各吃一次", "地板上有一小攤黃色液體"]:
            self.sql_write("UPDATE cases SET status = 'awaiting_confirm', fields = ?, photo_desc = ? WHERE id = 1",
                           (json.dumps(FULL_FIELDS, ensure_ascii=False), desc))
            body = json.dumps(self.state(), ensure_ascii=False)
            self.assertNotIn(desc, body)
            self.assertNotIn(desc, self.get_ok("/phone/1"))
        self.use(summary=SUMMARY)
        self.assertEqual(self.act("confirm").status_code, 200)
        self.assertIn("地板上有一小攤黃色液體", self.get_ok("/clinic/case/1"))  # 醫院端照原樣看

    def test_queue_shows_the_owner_message_that_triggered_the_draft(self):
        """退回 2：草稿建立當下（含）最後一則飼主訊息，不算按鈕文字，也不算草稿之後才傳的。"""
        rows = [("owner", "吃完藥又吐了一次", "09:00:00"), ("owner", "已餵", "09:00:10"),
                ("owner", "有問題", "09:00:15"), ("owner", "後來好多了", "09:30:00")]
        for sender, text, at in rows:
            self.sql_write("INSERT INTO messages(case_id, sender, text, actions, created_at) VALUES(1, ?, ?, '[]', ?)",
                           (sender, text, f"2026-10-26T{at}+08:00"))
        self.sql_write("INSERT INTO drafts(case_id, kind, summary, body, flags, created_at)"
                       " VALUES(1, 'reply', '飼主回報吃完藥又吐了一次', '收到', '[]', '2026-10-26T09:00:20+08:00')")
        html = self.get_ok("/clinic/queue")
        quotes = re.findall(r"<blockquote>(.*?)</blockquote>", html, re.S)
        self.assertEqual(quotes, ["吃完藥又吐了一次"])
        # 同一秒建立的草稿（訊息與草稿時間相同）也算「之前（含）」
        self.sql_write("UPDATE drafts SET created_at = '2026-10-26T09:30:00+08:00'")
        self.assertEqual(re.findall(r"<blockquote>(.*?)</blockquote>", self.get_ok("/clinic/queue"), re.S),
                         ["後來好多了"])
        # 只有按鈕文字、沒有其他飼主訊息時，退回佇列頁的固定說法
        self.sql_write("DELETE FROM messages WHERE text NOT IN ('已餵', '有問題')")
        self.assertEqual(re.findall(r"<blockquote>(.*?)</blockquote>", self.get_ok("/clinic/queue"), re.S),
                         ["（傳了一張照片）"])

    def test_cross_site_posts_are_rejected(self):
        """退回 3：Sec-Fetch-Site 有帶且不是 same-origin／none 的 POST 回 403，狀態不變。"""
        self.reach_in_care()
        self.sql_write("INSERT INTO drafts(case_id, kind, summary, body, flags, created_at)"
                       " VALUES(1, 'reply', '摘要', '草稿', '[]', '2026-10-26T09:00:00+08:00')")
        self.sql_write("INSERT INTO alerts(case_id, text, created_at) VALUES(1, '測試通知', '2026-10-26T09:00:00+08:00')")
        draft = self.sql("SELECT id FROM drafts WHERE kind = 'reply'")[0]["id"]
        posts = [("/api/case/1/message", {"data": {"text": "你好"}, "content_type": "multipart/form-data"}),
                 ("/api/case/1/action", {"json": {"action": "edit"}}),
                 ("/clinic/case/1/order", {"data": ORDER_FORM}),
                 (f"/clinic/draft/{draft}/approve", {"data": {"final_text": self.plan_body(draft)}}),
                 ("/clinic/case/1/fast-forward", {}),
                 ("/api/alerts/1/seen", {}),
                 ("/clinic/reset", {})]
        before = self.sql("SELECT (SELECT COUNT(*) FROM messages) AS m, (SELECT COUNT(*) FROM reminders) AS r,"
                          " (SELECT status FROM drafts WHERE id = ?) AS d, (SELECT seen FROM alerts) AS a",
                          (draft,))[0]
        llm_calls = len(self.fake.calls)
        for site in ("cross-site", "same-site", "weird"):
            for url, kwargs in posts:
                with self.subTest(site=site, url=url):
                    r = self.client.post(url, headers={"Sec-Fetch-Site": site}, **kwargs)
                    self.assertEqual(r.status_code, 403)
                    self.assertTrue(r.get_json()["error"])
        after = self.sql("SELECT (SELECT COUNT(*) FROM messages) AS m, (SELECT COUNT(*) FROM reminders) AS r,"
                         " (SELECT status FROM drafts WHERE id = ?) AS d, (SELECT seen FROM alerts) AS a", (draft,))[0]
        self.assertEqual(tuple(before), tuple(after))
        self.assertEqual(after["d"], "pending")
        self.assertEqual(len(self.fake.calls), llm_calls)  # 被擋下的請求不會觸發 LLM
        # 讀取不受影響；同源、地址列直接送出（none）與沒帶標頭都照常
        self.assertEqual(self.client.get("/api/case/1", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 200)
        r = self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": self.plan_body(draft)},
                             headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.sql("SELECT status FROM drafts WHERE id = ?", (draft,))[0]["status"], "sent")
        self.assertEqual(self.client.post("/api/alerts/1/seen", headers={"Sec-Fetch-Site": "none"}).status_code, 200)

    def test_ack_of_an_unsent_reminder_is_400(self):
        """T1 新行為：還沒送出的提醒不能回報。"""
        self.reach_in_care()
        reminder = self.state()["reminders"][0]
        self.assertIsNone(reminder["sent_at"])
        count = len(self.state()["messages"])
        for action in ("ack", "problem"):
            r = self.act(action, reminder["id"])
            self.assertEqual(r.status_code, 400)
            self.assertTrue(r.get_json()["error"])
        self.assertEqual(len(self.state()["messages"]), count)
        self.assertIsNone(self.state()["reminders"][0]["acked_at"])

    def test_demo_photo_button_only_attaches(self):
        """退回 4（README）與主控改過的 phone.js：示範照片只放進附件，不直接送出。"""
        js = self.fetch("/static/phone.js")[1].decode()
        start = js.index("demoBtn.addEventListener")
        handler = js[start:js.index("\n  });", start)]
        self.assertIn("setAttachment(", handler)
        self.assertNotIn("send(", handler)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("放進附件", readme)
        self.assertNotIn("一鍵把", readme)


class C1Round3Test(AppTest):
    """C1 第 3、4 輪：飼主端面板只是示意的系統紀錄；照片描述只留在醫院端。"""

    def test_clinic_quotes_keep_negation_and_use_only_messages_before_confirmation(self):
        said = ALL_SAID + "，我沒有說牠現在有喝水"
        self.use(extract=extract(FULL_FIELDS), summary={**SUMMARY, "owner_quotes": ["有喝水", "吐了三次"]})
        self.say(said)
        self.assertEqual(self.act("confirm").status_code, 200)
        self.say("現在有喝水了")
        card = re.search(r'id="summary">.*?</section>', self.get_ok("/clinic/case/1"), re.S).group(0)
        self.assertEqual(re.findall(r"<blockquote>(.*?)</blockquote>", card, re.S), [said])

    def test_legacy_summary_recovers_only_the_confirmed_photo_without_rewriting_it(self):
        self.use(extract=extract(FULL_FIELDS), photo={"description": "地板上有一小攤黃色液體"}, summary=SUMMARY)
        first = self.say(ALL_SAID, image=True).get_json()["photo"]
        self.assertEqual(self.act("confirm").status_code, 200)
        summary = json.loads(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0])
        del summary["photo"]
        del summary["confirm_id"]
        for extra in (False, True):
            if extra:
                second = self.say("再補一張", image=True).get_json()["photo"]
            for desc in ("地板上有一小攤黃色液體", None):
                with self.subTest(extra=extra, desc=desc):
                    raw = json.dumps({**summary, "photo_desc": desc})
                    self.sql_write("UPDATE cases SET summary = ? WHERE id = 1", (raw,))
                    card = re.search(r'id="summary">.*?</section>', self.get_ok("/clinic/case/1"), re.S).group(0)
                    self.assertIn(first, card)
                    if extra:
                        self.assertNotIn(second, card)
                    self.assertEqual(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0], raw)

    def test_later_photo_is_not_in_a_summary_confirmed_without_one(self):
        self.use(extract=extract(FULL_FIELDS), summary=SUMMARY, photo={"description": "一個白點"})
        self.say(ALL_SAID)
        self.assertEqual(self.act("confirm").status_code, 200)
        later = self.say("再補一張", image=True).get_json()["photo"]
        summary = json.loads(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0])
        self.assertIsNone(summary.pop("photo"))
        del summary["confirm_id"]
        for legacy in (False, True):
            if legacy:
                self.sql_write("UPDATE cases SET summary = ? WHERE id = 1", (json.dumps(summary),))
            card = re.search(r'id="summary">.*?</section>', self.get_ok("/clinic/case/1"), re.S).group(0)
            self.assertNotIn(later, card)

    def test_legacy_summary_uses_the_confirm_button_not_a_typed_label(self):
        self.use(extract=extract(FULL_FIELDS), photo=[{"description": "一個黃點"}, {"description": "兩個白點"}],
                 summary={**SUMMARY, "owner_quotes": ["第二張"]})
        first = self.say(ALL_SAID, image=True).get_json()["photo"]
        self.assertEqual(self.say("正確，送出").get_json()["case"]["status"], "awaiting_confirm")
        second = self.say("這是第二張", image=True).get_json()["photo"]
        self.assertEqual(self.act("confirm").status_code, 200)
        self.say("正確，送出")
        summary = json.loads(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0])
        del summary["confirm_id"], summary["photo"]
        self.sql_write("UPDATE cases SET summary = ? WHERE id = 1", (json.dumps(summary),))
        card = re.search(r'id="summary">.*?</section>', self.get_ok("/clinic/case/1"), re.S).group(0)
        self.assertNotIn(first, card)
        self.assertIn(second, card)
        self.assertIn("兩個白點", card)
        self.assertIn("<blockquote>這是第二張</blockquote>", card)

    def test_legacy_emergency_photo_does_not_inherit_an_earlier_description(self):
        self.use(extract=extract(FULL_FIELDS), photo={"description": "一個黃點"}, summary=SUMMARY)
        self.say(ALL_SAID, image=True)
        latest = self.say("剛剛吞了一段繩子", image=True).get_json()["photo"]
        self.assertEqual(self.act("confirm").status_code, 200)
        summary = json.loads(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0])
        self.assertIsNone(summary["photo_desc"])
        del summary["confirm_id"], summary["photo"]
        summary["photo_desc"] = "一個黃點"
        self.sql_write("UPDATE cases SET summary = ? WHERE id = 1", (json.dumps(summary),))
        card = re.search(r'id="summary">.*?</section>', self.get_ok("/clinic/case/1"), re.S).group(0)
        self.assertIn(latest, card)
        self.assertNotIn("一個黃點", card)

    def test_submitted_summary_keeps_the_confirmed_photo_after_another_upload(self):
        self.use(extract=extract(FULL_FIELDS), photo=[{"description": "一小攤黃色液體"}, {"description": "兩個白點"}],
                 summary=SUMMARY)
        first = self.say(ALL_SAID, image=True).get_json()["photo"]
        self.assertEqual(self.act("confirm").status_code, 200)
        second = self.say("再補一張", image=True).get_json()["photo"]
        self.assertNotEqual(first, second)
        html = self.get_ok("/clinic/case/1")
        card = re.search(r'id="summary">.*?</section>', html, re.S).group(0)
        self.assertIn("一小攤黃色液體", card)
        self.assertIn(first, card)
        self.assertNotIn(second, card)
        self.assertIn(second, html)

    def test_phone_panel_is_labelled_as_a_system_log(self):
        html = self.get_ok("/phone/1")
        self.assertIn("系統紀錄（示意，飼主在 LINE 上看不到）", html)
        self.assertNotIn("<h2>問診欄位</h2>", html)

    def test_photo_description_never_reaches_the_owner(self):
        self.use(extract=extract(FULL_FIELDS), photo={"description": "地板上有一小攤黃色液體"})
        state = self.say(ALL_SAID, image=True).get_json()
        self.assertNotIn("黃色液體", json.dumps(state, ensure_ascii=False))  # 聊天室與面板都沒有
        self.assertTrue(state["photo"])  # 只回照片收件狀態
        self.assertIn("照片：已收到 1 張", state["messages"][-1]["text"])
        self.assertIn("AI 的照片描述只給醫院看", (ROOT / "vetloop/static/phone.js").read_text())

class ReviseOrderAppTest(AppTest):
    """T3：照護中修改醫囑的網頁流程。"""

    def revise(self, form=REVISED_FORM):
        self.use(steps=STEPS_REVISED)
        r = self.client.post("/clinic/case/1/order", data=form)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r

    def revise_details(self, html):
        return re.search(r'<details class="revise"([^>]*)>', html)

    def order_form(self):
        page = self.get_ok("/clinic/case/1")
        return {**ORDER_FORM, **dict(re.findall(r'name="(order_version)" value="([^"]+)"', page))}

    def test_changed_clinic_forms_request_refresh_without_locking_ordinary_input_errors(self):
        self.reach_in_care()
        order = self.order_form()
        fast = "/clinic/case/1/fast-forward"
        reminder = {"reminder_id": self.state()["reminders"][0]["id"]}
        reset = {"case_gen": self.state()["case"]["gen"]}
        invalid = self.client.post("/clinic/case/1/order", data={**order, "med_days": "0"})
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn("stale", invalid.get_json())

        def rejected(url, data):
            before = self.state()
            response = self.client.post(url, data=data)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.state(), before)
            self.assertIs(response.get_json().get("stale"), True)

        self.assertEqual(self.client.post(fast, data=reminder).status_code, 200)
        with self.subTest(action="fast-forward"):
            rejected(fast, reminder)
        self.revise()
        with self.subTest(action="order"):
            rejected("/clinic/case/1/order", order)
        self.assertEqual(self.client.post("/clinic/reset", data=reset).status_code, 200)
        with self.subTest(action="reset"):
            rejected("/clinic/reset", reset)

    def test_order_superseded_during_generation_also_requires_refresh(self):
        self.reach_in_care()

        def newer_order(_):
            with mock.patch.object(flows, "llm_call", FakeLLM(steps=STEPS_REVISED)):
                result = self.app.test_client().post("/clinic/case/1/order", data=REVISED_FORM)
                self.assertEqual(result.status_code, 200)
            return STEPS

        self.use(steps=newer_order)
        response = self.client.post("/clinic/case/1/order", data=self.order_form())
        self.assertEqual(response.status_code, 400)
        self.assertIs(response.get_json().get("stale"), True)
        plan = self.draft_id(self.get_ok("/clinic/case/1"))
        self.assertIn(REVISED_FORM["med_name"], self.plan_body(plan))

    def test_reset_while_generating_the_plan_invalidates_the_order_form(self):
        self.reach_submitted()

        def reset(_):
            self.assertEqual(self.app.test_client().post("/clinic/reset").status_code, 200)
            return STEPS

        self.use(steps=reset)
        response = self.client.post("/clinic/case/1/order", data=self.order_form())
        self.assertEqual(response.status_code, 400)
        self.assertIs(response.get_json().get("stale"), True)
        self.assertEqual(self.state()["case"]["status"], "intake")
        self.assertEqual(self.sql("SELECT * FROM drafts"), [])

    def test_an_old_order_form_cannot_replace_a_pending_or_approved_revision(self):
        self.reach_in_care()
        old = self.order_form()
        self.revise()
        pending = self.order_form()
        plan = self.draft_id(self.get_ok("/clinic/case/1"))

        def reject(form):
            state = self.state()
            before = self.sql("SELECT * FROM drafts")
            response = self.client.post("/clinic/case/1/order", data={**form, "recheck_days": "4"})
            self.assertEqual(response.status_code, 400)
            self.assertIn("醫囑已更新", response.get_json()["error"])
            self.assertEqual(self.sql("SELECT * FROM drafts"), before)
            self.assertEqual(self.state(), state)

        reject(old)
        self.assertEqual(self.client.post(f"/clinic/draft/{plan}/approve",
                                          data={"final_text": self.plan_body(plan)}).status_code, 200)
        reject(old)
        reject(pending)
        self.assertIsNone(self.sql("SELECT revision_json FROM cases WHERE id=1")[0][0])

    def test_order_version_ignores_chat_but_changes_on_reset_and_first_save(self):
        self.reach_submitted()
        old = self.order_form()
        self.assertIn("order_version", old)
        self.assertEqual(self.say("我到了").status_code, 200)
        self.use(steps=STEPS)
        self.assertEqual(self.client.post("/clinic/case/1/order", data=old).status_code, 200)
        self.assertEqual(self.client.post("/clinic/case/1/order", data=old).status_code, 400)
        self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.reach_submitted()
        self.assertEqual(self.client.post("/clinic/case/1/order", data=old).status_code, 400)
        self.assertEqual(self.sql("SELECT * FROM drafts"), [])

    def test_unfinished_plan_is_not_approvable_and_completion_notifies_other_windows(self):
        self.reach_in_care()
        waiting = []

        def generate(_):
            html = self.get_ok("/clinic/case/1")
            self.assertIn("照護計畫尚未完成", html)
            self.assertNotIn("/approve", html)
            waiting.append(self.client.get("/api/clinic").get_json()["cases"][0]["sig"])
            return STEPS_REVISED

        self.use(steps=generate)
        self.assertEqual(self.client.post("/clinic/case/1/order", data=REVISED_FORM).status_code, 200)
        self.assertNotEqual(waiting[0], self.client.get("/api/clinic").get_json()["cases"][0]["sig"])
        self.assertIn("/approve", self.get_ok("/clinic/case/1"))

    def test_reports_keep_their_own_text_when_replies_finish_out_of_order(self):
        self.reach_in_care()

        def reply_later(_):
            self.assertEqual(self.say("第二次回報").status_code, 200)
            return {**REPLY, "change_summary": "先收到的回報"}

        self.use(reply=[reply_later, {**REPLY, "change_summary": "後收到的回報"}])
        with mock.patch.object(db, "now", return_value=db.now()):
            self.assertEqual(self.say("第一次回報").status_code, 200)

        def check_quotes():
            html = self.get_ok("/clinic/queue")
            self.assertEqual(re.findall(r"<blockquote>(.*?)</blockquote>", html), ["第二次回報", "第一次回報"])

        check_quotes()
        self.revise()
        plan = self.draft_id(self.get_ok("/clinic/case/1"))
        self.assertEqual(self.client.post(f"/clinic/draft/{plan}/approve",
                                          data={"final_text": self.plan_body(plan)}).status_code, 200)
        check_quotes()
        self.assertIn(flows.STALE_FLAG, self.get_ok("/clinic/queue"))

    def test_clinic_poll_distinguishes_replaced_drafts_without_changing_the_phone(self):
        def snapshot():
            return self.client.get("/api/clinic").get_json()

        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("第一次回報")
        before, phone = snapshot(), self.state()
        self.revise()
        after = snapshot()
        self.assertNotEqual(before["cases"][0], after["cases"][0])
        self.assertEqual(self.state(), phone)
        self.assertNotIn("示範藥B", json.dumps(after, ensure_ascii=False))
        self.revise({**REVISED_FORM, "med_days": "4"})
        self.assertNotEqual(after["cases"][0], snapshot()["cases"][0])
        plan = self.draft_id(self.get_ok("/clinic/case/1"))
        self.client.post(f"/clinic/draft/{plan}/approve", data={"final_text": self.plan_body(plan)})
        final = snapshot()
        self.assertEqual((before["pending"], final["pending"]), (1, 1))
        self.assertNotEqual(before["last_pending_id"], final["last_pending_id"])
        self.assertNotEqual(final["cases"][0]["last"], "—")
        self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.assertEqual(snapshot()["cases"][0]["last"], "—")
        self.assertEqual(self.sql("SELECT * FROM draft_sources"), [])
        self.assertEqual(self.sql("PRAGMA foreign_key_check"), [])

    def test_photo_only_report_needs_a_person_and_shows_the_uploaded_image(self):
        self.reach_in_care()
        fake = self.use(photo={"description": "兩個白點"}, reply=REPLY)
        state = self.say("", image=True).get_json()
        self.assertIn(state["photo"], self.get_ok("/clinic/queue"))
        self.assertNotIn("兩個白點", json.dumps(state, ensure_ascii=False))
        self.assertEqual(fake.kinds(), ["photo"])
        self.assertEqual(self.sql("SELECT kind, body FROM drafts WHERE status = 'pending'")[0]["kind"], "handoff")
        self.assertNotIn(REPLY["reply"], self.get_ok("/clinic/queue"))

    def test_in_care_case_page_has_the_revise_form(self):
        self.reach_in_care()
        html = self.get_ok("/clinic/case/1")
        card = re.search(r'<section class="card" id="order">.*?</section>', html, re.S).group(0)
        details = self.revise_details(card)
        self.assertIsNotNone(details)
        self.assertNotIn("open", details.group(1))  # 沒有待核可的新版時預設收起來
        self.assertIn("<summary>修改醫囑</summary>", card)
        self.assertIn('action="/clinic/case/1/order"', card)
        self.assertIn('name="med_name" value="示範藥A"', card)  # 表單預填現行醫囑
        self.assertIn("產生新的照護計畫", card)
        self.assertIn("核可後，還沒送出的提醒會取消，改照新醫囑重新排程；已送出的提醒不受影響。", card)
        self.assertEqual(card.count("示範藥A"), 2)  # 現行醫囑原文 + 表單預填
        self.assertIn("照護中", html)
        self.assertNotIn("新醫囑待核可", html)
        # 還沒進入照護的案例：表單照舊，沒有「修改醫囑」
        self.reach_submitted(2)
        html = self.get_ok("/clinic/case/2")
        self.assertIn("送出醫囑，產生照護計畫", html)
        self.assertIsNone(self.revise_details(html))

    def test_revision_rechecks_preview_when_last_reminder_is_sent_while_waiting_for_lock(self):
        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("再回報一次")
        self.revise()
        self.sql_write("UPDATE reminders SET sent_at = due_at WHERE kind = 'med'")
        old = self.get_ok("/clinic/case/1")
        plan = self.draft_id(old)
        url = f"/clinic/draft/{plan}/approve"
        queue = self.get_ok("/clinic/queue")
        before = self.state()
        original = flows._begin

        def approval(page):
            header = dict(re.findall(r'name="(plan_header)" value="([^"]*)"', page))
            return self.client.post(url, data={**header, "final_text": self.plan_body(plan)})

        def send_last(conn):
            with mock.patch.object(flows, "_begin", original):
                response = self.app.test_client().post("/clinic/case/1/fast-forward")
                self.assertEqual(response.status_code, 200)
            original(conn)

        self.assertIn("還沒送出的提醒已取消", old)
        with mock.patch.object(flows, "_begin", send_last):
            stale = approval(old)
        self.assertEqual(stale.status_code, 400)
        self.assertTrue(stale.get_json()["stale"])
        self.assertEqual(self.draft_id(self.get_ok("/clinic/queue")), self.draft_id(queue))
        self.assertEqual(len(self.state()["messages"]), len(before["messages"]) + 1)
        self.assertEqual(len(self.state()["reminders"]), len(before["reminders"]))
        fresh = self.get_ok("/clinic/case/1")
        self.assertEqual(self.draft_id(fresh), plan)
        preview = re.search(r'<div class="preview-head">(.*?)</div>', fresh).group(1)
        self.assertNotIn("取消", preview)
        self.assertEqual(approval(fresh).status_code, 200)
        self.assertEqual(self.state()["messages"][-1]["text"].split("\n\n")[0], preview)

    def test_revision_preview_matches_delivery_when_all_old_reminders_were_sent(self):
        self.reach_in_care()
        self.sql_write("UPDATE reminders SET sent_at = due_at")
        self.revise()
        html = self.get_ok("/clinic/case/1")
        preview = re.search(r'<div class="preview-head">(.*?)</div>', html).group(1)
        plan = self.draft_id(html)
        self.assertEqual(self.client.post(f"/clinic/draft/{plan}/approve",
                                          data={"final_text": self.plan_body(plan)}).status_code, 200)
        self.assertEqual(preview, self.state()["messages"][-1]["text"].split("\n\n")[0])
        self.assertNotIn("取消", preview)

    def test_clinic_shows_actual_reminder_slots_before_approval(self):
        self.reach_in_care()
        self.revise({**REVISED_FORM, "med_times": "1", "med_timing": "睡前"})
        html = self.get_ok("/clinic/case/1")
        form = re.search(r'id="order">.*?</section>', html, re.S).group(0)
        plan = re.search(r'id="plan">.*?</section>', html, re.S).group(0)
        self.assertIn("「時機」只作文字說明", form)
        self.assertIn("台北時間 08:00、20:00", form)
        self.assertIn("睡前", plan)
        self.assertIn("台北時間 08:00", plan)
        self.assertNotIn("20:00", plan)
        self.assertNotIn("睡前", json.dumps(self.state(), ensure_ascii=False))

    def test_revision_flow_through_the_routes(self):
        """驗收：走 Flask 路由完成「存新醫囑 → 核可 → 提醒換新」。"""
        self.reach_in_care()
        self.assertEqual(self.client.post("/clinic/case/1/fast-forward").status_code, 200)  # 先送出一則舊提醒
        sent = next(r for r in self.state()["reminders"] if r["sent_at"])
        self.assertEqual(self.act("ack", sent["id"]).status_code, 200)
        old_unsent = [r["id"] for r in self.state()["reminders"] if not r["sent_at"]]

        r = self.revise()
        self.assertEqual(r.get_json()["next"], "/clinic/case/1#plan")
        # 核可前飼主端什麼都沒變，也看不到新版
        state = self.state()
        self.assertEqual(state["case"]["status_label"], "照護中")
        self.assertEqual(len([m for m in state["messages"] if m["sender"] == "vet"]), 1)
        self.assertEqual([r["id"] for r in state["reminders"] if not r["sent_at"]], old_unsent)
        raw = json.dumps(state, ensure_ascii=False)
        for leaked in ("示範藥B", "revision", "新醫囑", "更新後"):
            self.assertNotIn(leaked, raw)
        self.assertNotIn("示範藥B", self.get_ok("/phone/1"))
        # 醫院端：標籤、展開的修改表單（預填新版）、新版醫囑原文與新計畫
        html = self.get_ok("/clinic/case/1")
        self.assertIn("照護中・新醫囑待核可", html)
        self.assertIn("open", self.revise_details(html).group(1))
        self.assertIn("<summary>修改醫囑（新版待核可）</summary>", html)
        self.assertIn('name="med_name" value="示範藥B"', html)
        plan = re.search(r'<section class="card wide" id="plan">.*?</section>', html, re.S).group(0)
        self.assertIn("示範藥B", plan)
        self.assertNotIn("示範藥A", plan)
        self.assertIn("這是王醫師更新後的醫囑", plan)
        self.assertIn('href="#order"', plan)
        self.assertIn(guardrail.DISCLAIMER, plan)
        self.assertIn("核可並送出", plan)
        self.assertIn("照護中・新醫囑待核可", self.get_ok("/clinic"))
        self.assertEqual(self.client.get("/api/clinic").get_json()["cases"][0]["status_label"], "照護中・新醫囑待核可")
        # 核可：換上新版、舊的未送出提醒取消、已送出的保留
        draft = self.draft_id(html)
        r = self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": self.plan_body(draft)})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["next"], "/clinic/case/1")
        state = self.state()
        vet = [m for m in state["messages"] if m["sender"] == "vet"]
        self.assertEqual(len(vet), 2)
        self.assertTrue(vet[-1]["text"].startswith(UPDATED_HEAD))
        self.assertTrue(vet[-1]["text"].endswith(guardrail.DISCLAIMER))
        ids = [r["id"] for r in state["reminders"]]
        self.assertFalse(set(old_unsent) & set(ids))
        self.assertIsNotNone(next(r for r in state["reminders"] if r["id"] == sent["id"])["acked_at"])
        new = [r for r in state["reminders"] if not r["sent_at"]]
        self.assertEqual(len(new), 2 * 3 + 1)  # 新版：每天 2 次 × 3 天 + 1 則回診
        self.assertFalse(any("示範藥A" in r["text"] for r in new))
        self.assertEqual(self.sql("SELECT revision_json FROM cases WHERE id = 1")[0]["revision_json"], None)
        html = self.get_ok("/clinic/case/1")
        self.assertNotIn("新醫囑待核可", html)
        self.assertNotIn('href="#order"', html)
        self.assertNotIn("open", self.revise_details(html).group(1))
        self.assertIn('name="med_name" value="示範藥B"', html)  # 現行醫囑已經是新版
        # 之後快轉送出的是新提醒
        self.assertEqual(self.client.post("/clinic/case/1/fast-forward").status_code, 200)
        self.assertIn("示範藥B", self.state()["messages"][-1]["text"])

    def test_invalid_revision_is_400_and_stores_nothing(self):
        self.reach_in_care()
        self.use(steps=STEPS_REVISED)
        for label, change in {"次數 5": {"med_times": "5"}, "沒有藥名": {"med_name": "", "med_timing": ""}}.items():
            with self.subTest(label):
                r = self.client.post("/clinic/case/1/order", data={**REVISED_FORM, **change})
                self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.sql("SELECT revision_json FROM cases WHERE id = 1")[0]["revision_json"])
        self.assertEqual(self.sql("SELECT * FROM drafts WHERE status = 'pending'"), [])

    def test_cross_site_revision_post_is_still_forbidden(self):
        self.reach_in_care()
        calls = len(self.fake.calls)
        r = self.client.post("/clinic/case/1/order", data=REVISED_FORM, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(self.sql("SELECT revision_json FROM cases WHERE id = 1")[0]["revision_json"])
        self.assertEqual(len(self.fake.calls), calls)
        self.use(steps=STEPS_REVISED)
        r = self.client.post("/clinic/case/1/order", data=REVISED_FORM, headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(self.sql("SELECT revision_json FROM cases WHERE id = 1")[0]["revision_json"])

    def test_queue_times_the_report_even_when_a_draft_finishes_the_next_day(self):
        self.reach_in_care()
        start = app_module.datetime(2026, 12, 31, 23, 59, tzinfo=db.TZ)
        with mock.patch.object(db, "now", return_value=start) as clock:
            def after_midnight(_):
                clock.return_value = app_module.datetime(2027, 1, 1, 0, 1, tzinfo=db.TZ)
                return REPLY

            self.use(reply=after_midnight)
            self.assertEqual(self.say("剛才的回報").status_code, 200)
        html = self.get_ok("/clinic/queue")
        self.assertIn("回報 12/31 23:59", html)
        self.assertNotIn("01/01 00:01", html)
        self.sql_write("DELETE FROM draft_sources")
        legacy = self.get_ok("/clinic/queue")
        self.assertIn("建稿 01/01 00:01", legacy)
        self.assertIn("依建稿時間推估", legacy)
        self.assertIn("剛才的回報", legacy)

    def test_pre_care_reply_must_be_rechecked_when_the_first_plan_takes_effect(self):
        self.reach_submitted()
        self.say("還有一個問題")
        page = self.get_ok("/clinic/queue")
        url = f"/clinic/draft/{self.draft_id(page)}/approve"
        self.assertIn('name="med_progress" value=""', page)
        self.reach_in_care()
        form = {"final_text": "還在等醫囑。", "med_progress": ""}
        self.assertEqual(self.client.post(url, data=form).status_code, 400)
        self.assertFalse(any("還在等醫囑" in m["text"] for m in self.state()["messages"]))
        self.assertIn('name="med_progress" value="0/0"', self.get_ok("/clinic/queue"))
        self.assertEqual(self.client.post(url, data={"final_text": "已核對。", "med_progress": "0/0"}).status_code, 200)

    def test_queue_shows_progress_from_the_same_snapshot_as_the_report(self):
        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("第一筆回報")
        before = self.get_ok("/clinic/queue")
        other = db.connect(self.db_path)
        self.addCleanup(other.close)
        short_time = app_module._short_time

        def send_before_count(iso):
            self.assertTrue(flows.fast_forward(other, 1))
            return short_time(iso)

        with mock.patch.object(app_module, "_short_time", send_before_count):
            self.assertEqual(self.get_ok("/clinic/queue"), before)
        self.assertIn('name="med_progress" value="1/0"', self.get_ok("/clinic/queue"))

    def test_queue_checks_reminder_progress_again_at_approval(self):
        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("請再次確認提醒紀錄")
        page = self.get_ok("/clinic/queue")
        url = f"/clinic/draft/{self.draft_id(page)}/approve"
        self.assertIn('name="med_progress" value="0/0"', page)
        self.assertIn("本期用藥提醒已送出 0 則，已回報餵藥 0 則", page)
        original = self.client.get("/api/clinic").get_json()
        self.assertEqual(self.client.post("/clinic/case/1/fast-forward").status_code, 200)
        form = {"final_text": "已核對進度。", "med_progress": "0/0"}
        self.assertEqual(self.client.post(url, data=form).status_code, 400)
        current = self.client.get("/api/clinic").get_json()
        self.assertEqual(original["pending_ids"], current["pending_ids"])
        self.assertEqual(current["med_progress"], {"1": "1/0"})
        self.assertIn('name="med_progress" value="1/0"', self.get_ok("/clinic/queue"))
        med = next(r for r in self.state()["reminders"] if r["sent_at"] and r["kind"] == "med")
        self.assertEqual(self.act("ack", med["id"]).status_code, 200)
        refused = self.client.post(url, data={**form, "med_progress": "1/0"})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("提醒紀錄已更新", refused.get_json()["error"])
        self.assertTrue(refused.get_json().get("stale"))
        invalid = self.client.post(url, data={"final_text": " ", "med_progress": "1/1"})
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn("stale", invalid.get_json())
        self.assertFalse(any("已核對進度" in m["text"] for m in self.state()["messages"]))
        self.assertIn("本期用藥提醒已送出 1 則，已回報餵藥 1 則", self.get_ok("/clinic/queue"))
        self.assertEqual(self.client.post(url, data={**form, "med_progress": "1/1"}).status_code, 200)
        self.assertIn("已核對進度", self.state()["messages"][-1]["text"])

    def test_a_reminder_sent_while_waiting_for_approval_lock_prevents_stale_reply(self):
        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("要確認提醒")
        page = self.get_ok("/clinic/queue")
        url = f"/clinic/draft/{self.draft_id(page)}/approve"
        original = flows._begin

        def send_first(conn):
            with mock.patch.object(flows, "_begin", original):
                response = self.app.test_client().post("/clinic/case/1/fast-forward")
                self.assertEqual(response.status_code, 200)
            original(conn)

        with mock.patch.object(flows, "_begin", send_first):
            response = self.client.post(url, data={"final_text": "原本尚未發送", "med_progress": "0/0"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 1)
        self.assertFalse(any("原本尚未發送" in m["text"] for m in self.state()["messages"]))

    def test_sent_or_replaced_drafts_tell_the_clinic_to_refresh(self):
        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("第一則回報")
        self.say("第二則回報")
        first, second = re.findall(r'form[^>]+action="(/clinic/draft/\d+/approve)"', self.get_ok("/clinic/queue"))
        form = {"final_text": "已收到。", "med_progress": "0/0"}
        self.assertEqual(self.client.post(first, data=form).status_code, 200)
        sent = self.client.post(first, data=form)
        self.assertEqual(sent.status_code, 400)
        self.assertTrue(sent.get_json().get("stale"))
        self.revise()
        plan = self.draft_id(self.get_ok("/clinic/case/1"))
        url = f"/clinic/draft/{plan}/approve"
        self.assertEqual(self.client.post(url, data={"final_text": self.plan_body(plan)}).status_code, 200)
        removed = self.client.post(second, data=form)
        self.assertEqual(removed.status_code, 404)
        self.assertTrue(removed.get_json().get("stale"))
        self.assertEqual(sum("已收到。" in m["text"] for m in self.state()["messages"]), 1)

    def test_queue_refuses_a_reply_that_changes_the_medication(self):
        """驗收：佇列核可含停藥的回覆回 400 且訊息含「修改醫囑」；草稿上先標出 flag，錯誤就地顯示。"""
        self.reach_in_care()
        self.use(reply={**REPLY, "reply": "建議先停藥，改成每天一次。"})
        self.say("吃完藥又吐了一次")
        html = self.get_ok("/clinic/queue")
        self.assertIn("回覆草稿提到改藥：先停藥、改成每天，這樣送不出去，請改用「修改醫囑」", html)
        draft = self.draft_id(html)
        card = re.search(rf'<article class="card draft" id="draft-{draft}">.*?</article>', html, re.S).group(0)
        self.assertIn('class="form-error"', card)  # 被擋時錯誤就地顯示在這張卡片裡（clinic.js 負責填字）
        count = lambda: tuple(self.sql("SELECT (SELECT COUNT(*) FROM messages) m, (SELECT COUNT(*) FROM reminders) r")[0])
        before = count()
        r = self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": "先停藥一天，改成每天一次"})
        self.assertEqual(r.status_code, 400)
        error = r.get_json()["error"]
        for expected in ("先停藥", "改成每天", "修改醫囑", "提醒是照醫囑排的"):
            self.assertIn(expected, error)
        self.assertEqual(self.sql("SELECT status FROM drafts WHERE id = ?", (draft,))[0]["status"], "pending")
        self.assertEqual(count(), before)
        # 沒有改藥字眼的版本照常送出
        r = self.client.post(f"/clinic/draft/{draft}/approve", data={"final_text": "收到，請依計畫持續用藥，有疑慮請來電。"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("請依計畫持續用藥", self.state()["messages"][-1]["text"])


class MessageRetryTest(AppTest):
    def test_poll_skips_unchanged_body_but_not_other_cases_posts_or_reset(self):
        url = "/api/case/1"
        first = self.client.get(url)
        tag = first.headers.get("ETag")
        self.assertTrue(tag)
        headers = {"If-None-Match": tag}
        same = self.client.get(url, headers=headers)
        self.assertEqual((same.status_code, same.data, same.headers.get("ETag")), (304, b"", tag))
        self.assertEqual(self.client.get("/api/case/2", headers=headers).status_code, 200)
        self.assertEqual(self.client.get(url).get_json(), first.get_json())
        result = self.client.post(url + "/message", data={"text": "誤食"}, headers=headers)
        self.assertEqual(result.status_code, 200)
        changed = self.client.get(url, headers=headers)
        self.assertEqual(changed.status_code, 200)
        self.assertNotEqual(changed.headers.get("ETag"), tag)
        self.assertEqual(changed.get_json(), result.get_json())
        self.client.post("/clinic/reset")
        reset = self.client.get(url, headers=headers)
        self.assertEqual(reset.status_code, 200)
        self.assertNotEqual(reset.get_json()["case"]["gen"], first.get_json()["case"]["gen"])

    def test_poll_tag_tracks_only_information_visible_on_the_phone(self):
        self.reach_in_care()
        url = "/api/case/1"
        tag = self.client.get(url).headers.get("ETag")
        self.assertTrue(tag)
        self.use(steps=STEPS_REVISED)
        self.assertEqual(self.client.post("/clinic/case/1/order", data=REVISED_FORM).status_code, 200)
        self.assertEqual(self.client.get(url, headers={"If-None-Match": tag}).status_code, 304)
        self.client.post("/clinic/case/1/fast-forward")
        reminder = self.client.get(url, headers={"If-None-Match": tag})
        self.assertEqual(reminder.status_code, 200)
        sent = next(r for r in reminder.get_json()["reminders"] if r["sent_at"])
        self.assertEqual(self.act("ack", sent["id"]).status_code, 200)
        updated = self.client.get(url, headers={"If-None-Match": reminder.headers["ETag"]})
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(next(r["acked_at"] for r in updated.get_json()["reminders"] if r["id"] == sent["id"]))

    def setUp(self):
        super().setUp()
        self.gen = self.sql("SELECT gen FROM cases WHERE id=1")[0][0]

    def submit(self, text, key="a" * 32, photo=None, client=None):
        data = {"request_id": key, "case_gen": self.gen, "text": text}
        if photo:
            data["image"] = (io.BytesIO(photo), "photo.png")
        return (client or self.client).post("/api/case/1/message", data=data)

    def test_phone_can_request_a_receipt_without_rebuilding_the_chat_twice(self):
        self.use(extract=extract(FULL_FIELDS), summary=SUMMARY)
        headers = {"Prefer": "return=minimal"}
        data = {"text": ALL_SAID, "case_gen": self.gen, "request_id": "d" * 32}
        with mock.patch.object(app_module, "case_state", wraps=app_module.case_state) as build:
            for _ in range(2):
                r = self.client.post("/api/case/1/message", headers=headers, data=data)
                self.assertEqual(r.get_json(), {"ok": True})
            r = self.client.post("/api/case/1/action", headers=headers, json={"action": "confirm"})
            self.assertEqual(r.get_json(), {"ok": True})
            build.assert_not_called()
        latest = self.client.get("/api/case/1", headers=headers).get_json()
        self.assertEqual(latest["case"]["status"], "submitted")
        self.assertEqual([m["text"] for m in latest["messages"]].count(ALL_SAID), 1)
        rejected = self.client.post("/api/case/1/action", headers=headers, json={"action": "confirm"})
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("error", rejected.get_json())
        self.assertIn("messages", self.say("後續回報").get_json())

    def test_ack_during_reply_does_not_offer_the_old_count_for_approval(self):
        self.reach_in_care()
        self.assertEqual(self.client.post("/clinic/case/1/fast-forward").status_code, 200)
        med = next(r for r in self.state()["reminders"] if r["kind"] == "med" and r["sent_at"])

        def reply(payload):
            self.assertEqual(json.loads(payload)["reminders"], {"sent": 1, "acked": 0})
            other = self.app.test_client()
            ack = other.post("/api/case/1/action", json={"action": "ack", "reminder_id": med["id"]})
            self.assertEqual(ack.status_code, 200)
            return {**REPLY, "reply": "先前的提醒還沒收到回報。"}

        self.use(reply=reply, photo={"description": "一個白點"})
        state = self.say("請確認回報進度", image=True).get_json()
        page = self.get_ok("/clinic/queue")
        self.assertNotIn("先前的提醒還沒收到回報", page)
        self.assertIn("請確認回報進度", page)
        self.assertIn(state["photo"], page)
        self.assertIn("提醒紀錄已更新", page)
        pending = self.sql("SELECT kind, body FROM drafts WHERE status='pending'")
        self.assertEqual([tuple(d) for d in pending], [("handoff", "")])

    def test_new_med_reminder_during_reply_is_rechecked_before_drafting(self):
        self.reach_in_care()

        def reply(payload):
            self.assertEqual(json.loads(payload)["reminders"], {"sent": 0, "acked": 0})
            other = self.app.test_client()
            self.assertEqual(other.post("/clinic/case/1/fast-forward").status_code, 200)
            return {**REPLY, "reply": "目前還沒有發出任何提醒。"}

        self.use(reply=reply)
        self.assertEqual(self.say("第一筆提醒寄了嗎").status_code, 200)
        self.assertNotIn("目前還沒有發出任何提醒", self.get_ok("/clinic/queue"))
        self.assertIn("提醒紀錄已更新", self.get_ok("/clinic/queue"))

    def test_ack_retry_is_bound_to_one_reminder_and_one_report(self):
        self.reach_in_care()
        self.sql_write("UPDATE reminders SET sent_at = due_at WHERE kind = 'med'")
        first, other = self.sql("SELECT id FROM reminders WHERE kind = 'med' ORDER BY id LIMIT 2")
        url = "/api/case/1/action"
        command = {"action": "ack", "reminder_id": first["id"], "request_id": "e" * 32, "case_gen": self.gen}
        self.assertEqual(self.client.post(url, json=command).status_code, 200)
        reply = self.client.post(url, json=command, headers={"Prefer": "return=minimal"})
        self.assertEqual((reply.status_code, reply.get_json()), (200, {"ok": True}))
        self.assertEqual(self.client.post(url, json={**command, "reminder_id": other["id"]}).status_code, 400)
        self.assertEqual(self.act("ack", first["id"]).status_code, 400)
        self.assertEqual([m["text"] for m in self.state()["messages"]].count("已餵"), 1)
        self.assertEqual([r["id"] for r in self.state()["reminders"] if r["acked_at"]], [first["id"]])

    def test_simultaneous_problem_retries_write_one_prompt(self):
        self.reach_in_care()
        self.assertEqual(self.client.post("/clinic/case/1/fast-forward").status_code, 200)
        button = self.state()["messages"][-1]
        row = next(r for r in self.state()["reminders"] if r["kind"] == "med" and r["sent_at"])
        command = {"action": "problem", "request_id": "b" * 32, "case_gen": self.gen,
                   "prompt_id": button["id"], "reminder_id": row["id"]}
        barrier = threading.Barrier(4, timeout=5)

        def retry(_):
            client = self.app.test_client()
            barrier.wait()
            result = client.post("/api/case/1/action", json=command, headers={"Prefer": "return=minimal"})
            self.assertEqual((result.status_code, result.get_json()), (200, {"ok": True}))

        self.run_threads(retry, 4)
        texts = [m["text"] for m in self.state()["messages"]]
        self.assertEqual(texts.count("有問題"), 1)
        self.assertEqual(texts.count("請直接描述狀況，我會轉給醫師。"), 1)
        self.assertEqual(self.client.post("/api/case/1/action", json={**command, "action": "ack"}).status_code, 400)
        self.assertFalse(any(r["acked_at"] for r in self.state()["reminders"]))
        self.assertEqual(self.client.post("/api/case/1/action", json={**command, "request_id": "c" * 32}).status_code, 200)
        self.assertEqual([m["text"] for m in self.state()["messages"]].count("有問題"), 2)

    def test_action_receipt_survives_restart_and_does_not_consume_failed_attempts(self):
        self.use(extract=extract(FULL_FIELDS), summary=SUMMARY)
        prompt = self.say(ALL_SAID).get_json()["messages"][-1]
        command = {"action": "confirm", "prompt_id": prompt["id"], "request_id": "c" * 32, "case_gen": self.gen}
        url = "/api/case/1/action"
        self.assertEqual(self.client.post(url, json={**command, "prompt_id": 0}).status_code, 400)
        self.assertEqual(self.sql("SELECT * FROM message_requests"), [])
        first = self.client.post(url, json=command)
        self.assertEqual(first.status_code, 200)
        restarted = create_app(self.db_path, start_ticker=False).test_client()
        again = restarted.post(url, json=command)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json(), first.get_json())
        self.assertEqual(self.fake.kinds(), ["extract", "summary"])
        self.assertEqual(self.act("confirm").status_code, 400)

    def test_edit_retries_reject_other_content_and_pre_reset_buttons(self):
        self.use(extract=extract(FULL_FIELDS))
        prompt = self.say(ALL_SAID).get_json()["messages"][-1]
        url = "/api/case/1/action"
        edit = {"action": "edit", "request_id": "a" * 32, "case_gen": self.gen, "prompt_id": prompt["id"]}
        first = self.client.post(url, json=edit)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.client.post(url, json=edit).get_json(), first.get_json())
        self.assertEqual(self.submit("不同的文字").status_code, 400)
        self.assertEqual(self.client.post(url, json={**edit, "request_id": 123}).status_code, 400)
        self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.say(ALL_SAID)
        updated = self.state()
        old = {**edit, "prompt_id": updated["messages"][-1]["id"]}
        self.assertEqual(self.client.post(url, json=old).status_code, 400)
        self.assertEqual(self.state(), updated)

    def test_retry_after_lost_response_reuses_the_report_and_its_photo(self):
        self.reach_in_care()
        fake = self.use(photo={"description": "白點"}, reply=REPLY)
        first = self.submit("附圖回報", photo=PNG).get_json()
        self.assertEqual(self.submit("附圖回報", photo=PNG).get_json(), first)
        self.assertEqual(fake.kinds(), ["photo", "reply"])
        self.assertEqual(len(list(self.upload_dir().iterdir())), 1)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 1)
        self.assertEqual(self.submit("另一次", photo=PNG).status_code, 400)
        self.assertEqual(self.submit("附圖回報", photo=PNG + b"2").status_code, 400)
        self.assertEqual(self.state(), first)
        self.assertEqual(self.submit("附圖回報", key="b"*32, photo=PNG).status_code, 200)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 2)

    def test_invalid_request_is_not_recorded_and_restart_remembers_a_valid_send(self):
        self.assertEqual(self.submit("第一則", key="bad").status_code, 400)
        self.assertEqual(self.submit("第一則", photo=b"bad").status_code, 400)
        self.assertEqual(self.state()["messages"], [])
        self.assertEqual(self.sql("SELECT * FROM message_requests"), [])
        self.use(extract=extract(FULL_FIELDS))
        state = self.submit(ALL_SAID).get_json()
        client = create_app(self.db_path, start_ticker=False).test_client()
        self.assertEqual(self.submit(ALL_SAID, client=client).get_json(), state)
        self.assertEqual(self.fake.kinds(), ["extract"])
        self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.assertEqual(self.sql("SELECT * FROM message_requests"), [])

    def test_retry_during_generation_does_not_start_a_second_reply(self):
        self.reach_in_care()

        def waiting(_):
            self.assertEqual(self.submit("正在處理中", client=self.app.test_client()).status_code, 200)
            return REPLY

        fake = self.use(reply=[waiting, REPLY])
        self.assertEqual(self.submit("正在處理中").status_code, 200)
        self.assertEqual(fake.kinds(), ["reply"])
        self.assertEqual(len(self.sql("SELECT * FROM draft_sources")), 1)

    def test_simultaneous_emergency_retries_trigger_one_alert_and_reset_rejects_old_request(self):
        barrier = threading.Barrier(4, timeout=5)

        def send(_):
            client = self.app.test_client()
            barrier.wait()
            self.assertEqual(self.submit("剛剛吞了一段繩子", client=client).status_code, 200)

        self.run_threads(send, 4)
        self.assertEqual(self.client.get("/api/alerts").get_json()["unseen"], 1)
        self.assertEqual(len(self.state()["messages"]), 2)
        self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.assertEqual(self.submit("剛剛吞了一段繩子").status_code, 400)
        self.assertEqual(self.state()["messages"], [])
        self.assertEqual(self.sql("PRAGMA foreign_key_check"), [])


class InterruptionTest(AppTest):
    def test_queue_detects_recovery_with_the_same_count_and_last_id(self):
        self.reach_in_care()
        self.use(reply=self.interrupt)
        with self.assertRaises(SystemExit):
            self.say("中斷的回報")
        self.use(reply=REPLY)
        self.say("先處理這筆")
        self.say("繼續編輯這筆")
        oldest, sent, newest = [row["id"] for row in self.sql(
            "SELECT id FROM drafts WHERE status='pending' ORDER BY id")]
        before = self.client.get("/api/clinic").get_json()
        self.assertEqual(self.client.post(f"/clinic/draft/{sent}/approve",
                                          data={"final_text": "收到，謝謝您。"}).status_code, 200)
        self.restart()
        after = self.client.get("/api/clinic").get_json()
        self.assertEqual((before["pending"], before["last_pending_id"]), (2, newest))
        self.assertEqual((after["pending"], after["last_pending_id"]), (2, newest))
        self.assertNotEqual(before.get("pending_ids"), after.get("pending_ids"))
        self.assertEqual(before["pending_ids"], [sent, newest])
        self.assertEqual(after["pending_ids"], [oldest, newest])
        self.assertEqual(re.findall(r"<blockquote>(.*?)</blockquote>", self.get_ok("/clinic/queue")),
                         ["中斷的回報", "繼續編輯這筆"])

    def test_explicit_chief_correction_cannot_be_dropped_after_timeout_or_restart(self):
        corrections = ("狀況要更正，是拉肚子不是吐", "這個狀況要更正，是拉肚子", "這個狀況需要更正，是拉肚子",
                       "這個狀況要修改，是拉肚子", "這個狀況需要修改，是拉肚子", "我要修改這個狀況，是拉肚子",
                       "這個狀況要改，是拉肚子", "這個狀況改一下", "這個狀況講錯了", "這個狀況不對",
                       "這個狀況剛剛沒說清楚")
        for case_id, text in ((n, t) for n in (1, 2) for t in corrections):
            with self.subTest(text=text, restart=case_id == 2):
                self.use(extract=extract(FULL_FIELDS))
                self.say(ALL_SAID, case=case_id)
                self.use(extract=[llm.LLMError("timeout") if case_id == 1 else self.interrupt,
                                  extract({"energy": "精神還好"}), extract({"chief": "拉肚子"})])
                if case_id == 1:
                    self.say(text, case=case_id)
                else:
                    with self.assertRaises(SystemExit):
                        self.say(text, case=case_id)
                    self.restart()
                state = self.say("精神還好", case=case_id).get_json()
                self.assertEqual(state["case"]["status"], "intake")
                self.assertIn("什麼狀況", state["messages"][-1]["text"])
                self.assertEqual(self.say("拉肚子", case=case_id).get_json()["case"]["status"], "awaiting_confirm")

    def test_same_word_in_another_field_cannot_verify_a_disputed_answer(self):
        for case_id, interrupted in ((1, False), (2, True)):
            with self.subTest(restart=interrupted):
                self.use(extract=extract({**FULL_FIELDS, "excretion": "正常"}))
                self.say(ALL_SAID, case=case_id)

                def change_energy(_):
                    with self.app.app_context():
                        self.say("精神正常", case=case_id)
                    if interrupted:
                        raise SystemExit()
                    raise llm.LLMError("timeout")

                self.use(extract=[change_energy, extract({"energy": "正常"}), extract({"appetite": "還好"})])
                if interrupted:
                    with self.assertRaises(SystemExit):
                        self.say("排泄要更正，變軟了", case=case_id)
                    self.restart()
                else:
                    self.say("排泄要更正，變軟了", case=case_id)
                state = self.say("食慾還好", case=case_id).get_json()
                self.assertEqual(state["case"]["status"], "intake")
                fields = json.loads(self.sql("SELECT fields FROM cases WHERE id = ?", (case_id,))[0][0])
                self.assertEqual(fields["energy"], "正常")
                self.assertNotIn("excretion", fields)

    def test_unfinished_or_emergency_messages_do_not_verify_an_earlier_disputed_value(self):
        for case_id in (1, 2):
            with self.subTest(case_id=case_id):
                self.use(extract=extract(FULL_FIELDS))
                self.say(ALL_SAID, case=case_id)
                self.use(extract=self.interrupt)
                with self.assertRaises(SystemExit):
                    self.say("次數要更正", case=case_id)
                if case_id == 1:
                    with self.assertRaises(SystemExit):
                        self.say("吐了三次", case=case_id)
                else:
                    self.assertEqual(self.say("誤食後吐了三次", case=case_id).status_code, 200)
                self.restart()
                fields = self.sql("SELECT fields FROM cases WHERE id = ?", (case_id,))[0][0]
                self.assertNotIn("frequency", json.loads(fields))

    def test_restart_keeps_only_the_newer_answer_to_an_interrupted_correction(self):
        for case_id, new_fields, text in ((1, {"frequency": "五次"}, "更正次數為五次"),
                                          (2, {"onset": "前天"}, "從前天開始")):
            with self.subTest(case_id=case_id):
                self.use(extract=extract(FULL_FIELDS))
                self.say(ALL_SAID, case=case_id)

                def interrupted(_):
                    with self.app.app_context():
                        newer = self.say(text, case=case_id).get_json()
                    self.assertEqual(newer["case"]["status"], "awaiting_confirm")
                    raise SystemExit()

                self.use(extract=[interrupted, extract(new_fields)])
                with self.assertRaises(SystemExit):
                    self.say("次數更正為四次", case=case_id)
                self.restart()
                row = self.sql("SELECT fields, status FROM cases WHERE id = ?", (case_id,))[0]
                fields = json.loads(row["fields"])
                self.assertEqual(fields.get("frequency"), new_fields.get("frequency"))
                self.assertEqual(fields["onset"], new_fields.get("onset", FULL_FIELDS["onset"]))
                self.assertEqual(row["status"], "intake")

    def test_interrupted_photo_alone_does_not_force_a_text_correction(self):
        self.use(extract=extract(FULL_FIELDS), photo=self.interrupt, summary=SUMMARY)
        self.say(ALL_SAID)
        with self.assertRaises(SystemExit):
            self.say("", image=True)
        self.restart()
        state = self.state()
        self.assertIn(state["photo"], self.get_ok("/clinic/queue"))
        self.assertEqual(state["case"]["status"], "awaiting_confirm")
        self.assertEqual(self.act("confirm").status_code, 200)
        summary = json.loads(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0])
        self.assertEqual(summary["fields"], FULL_FIELDS)
        self.assertEqual(summary["photo"], state["photo"].split("/")[-1])
        self.assertIsNone(summary["photo_desc"])

    def test_interrupted_correction_cannot_confirm_previous_answers_after_restart(self):
        self.use(extract=[extract(FULL_FIELDS), self.interrupt], summary=SUMMARY)
        original = self.say(ALL_SAID).get_json()
        prompt = original["messages"][-1]["id"]
        data = {"case_gen": original["case"]["gen"], "text": "次數要更正為五次", "request_id": "8" * 32}
        with self.assertRaises(SystemExit):
            self.client.post("/api/case/1/message", data=data)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 0)
        self.assertNotIn("次數要更正為五次", self.get_ok("/clinic/queue"))
        self.restart()
        recovered = self.state()
        self.restart()
        self.assertEqual(self.client.post("/api/case/1/message", data=data).get_json(), recovered)
        self.assertEqual(self.client.post("/api/case/1/action", json={"action": "confirm", "prompt_id": prompt}).status_code, 400)
        self.assertEqual(recovered["case"]["status"], "intake")
        self.assertIn("醫院人員", recovered["messages"][-1]["text"])
        self.assertIn("幾次", recovered["messages"][-1]["text"])
        self.assertEqual(sum(m["text"] == data["text"] for m in recovered["messages"]), 1)
        self.assertEqual(self.get_ok("/clinic/queue").count("<blockquote>次數要更正為五次</blockquote>"), 1)
        recovered_draft, = self.sql("SELECT summary, body FROM drafts WHERE kind = 'handoff'")
        self.assertEqual(tuple(recovered_draft), ("訊息整理中斷", ""))
        self.use(extract=[extract({"energy": "精神好"}), extract({"frequency": "五次"})], summary=SUMMARY)
        self.assertEqual(self.say("精神好").get_json()["case"]["status"], "intake")
        self.assertEqual(self.say("五次").get_json()["case"]["status"], "awaiting_confirm")
        self.assertEqual(self.act("confirm").status_code, 200)
        self.assertEqual(json.loads(self.sql("SELECT summary FROM cases WHERE id=1")[0][0])["fields"]["frequency"], "五次")

    def test_clinic_distinguishes_a_failed_summary_from_one_in_progress(self):
        for case_id, result in enumerate((llm.LLMError("timeout"), {**SUMMARY, "timeline": "可能是腸胃炎"}), 1):
            with self.subTest(case_id=case_id):
                self.use(extract=extract(FULL_FIELDS), summary=result)
                self.say(ALL_SAID, case=case_id)
                state = self.act("confirm", case=case_id).get_json()
                self.assertEqual(state["case"]["status"], "submitted")
                self.assertNotIn("AI 摘要", str(state))
                card = re.search(r'id="summary">.*?</section>', self.get_ok(f"/clinic/case/{case_id}"), re.S).group(0)
                self.assertIn("AI 摘要未通過檢查或產生失敗", card)
                self.assertIn("吐了三次", card)
                self.assertNotIn("尚未完成", card)
                self.assertNotIn("可能是腸胃炎", card)

    @staticmethod
    def interrupt(_):
        raise SystemExit()

    def restart(self):
        self.app = create_app(self.db_path, start_ticker=False)
        self.client = self.app.test_client()

    def case_signature(self):
        html = self.get_ok("/clinic/case/1")
        sig = self.client.get("/api/clinic").get_json()["cases"][0]["sig"]
        self.assertIn(f'data-sig="{sig}"', html)
        return sig

    def test_restarted_summary_explains_interruption_without_changing_receipt(self):
        self.use(extract=extract(FULL_FIELDS), photo={"description": "一張照片"}, summary=self.interrupt)
        photo = self.say(ALL_SAID, image=True).get_json()["photo"]
        with self.assertRaises(SystemExit):
            self.act("confirm")
        waiting = self.case_signature()
        self.assertIn("AI 摘要尚未完成", self.get_ok("/clinic/case/1"))
        before = self.state()
        original = self.sql("SELECT summary FROM cases WHERE id = 1")[0][0]
        self.restart()
        html = self.get_ok("/clinic/case/1")
        self.assertIn("摘要產生中斷", html)
        self.assertNotIn("AI 摘要尚未完成", html)
        self.assertIn(photo, html)
        self.assertIn("吐了三次", html)
        recovered = self.case_signature()
        self.assertNotEqual(waiting, recovered)
        self.restart()
        self.assertEqual(self.case_signature(), recovered)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.sql("SELECT summary FROM cases WHERE id = 1")[0][0], original)
        self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.say(ALL_SAID)
        with self.assertRaises(SystemExit):
            self.act("confirm")
        self.assertIn("AI 摘要尚未完成", self.get_ok("/clinic/case/1"))

    def test_restarted_first_and_revised_plans_require_manual_regeneration(self):
        for revising in (False, True):
            with self.subTest(revising=revising):
                self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
                if revising:
                    self.reach_in_care()
                else:
                    self.reach_submitted()
                self.use(steps=self.interrupt)
                with self.assertRaises(SystemExit):
                    self.client.post("/clinic/case/1/order", data=REVISED_FORM)
                waiting = self.case_signature()
                self.assertIn("照護計畫尚未完成", self.get_ok("/clinic/case/1"))
                before = self.state()
                draft = self.sql("SELECT * FROM drafts WHERE kind='plan' AND status='pending'")[0]
                self.restart()
                html = self.get_ok("/clinic/case/1")
                self.assertIn("照護計畫產生中斷", html)
                self.assertNotIn("請稍候再更新頁面", html)
                self.assertNotIn("/approve", html)
                self.assertIn(REVISED_FORM["med_name"], html)
                self.assertNotEqual(self.case_signature(), waiting)
                self.restart()
                self.assertEqual(self.state(), before)
                self.assertEqual(self.sql("SELECT * FROM drafts WHERE id = ?", (draft["id"],))[0], draft)
                self.assertEqual(self.client.post(f"/clinic/draft/{draft['id']}/approve",
                                                  data={"final_text": "不可提早送出"}).status_code, 400)
                self.use(steps=STEPS_REVISED)
                self.assertEqual(self.client.post("/clinic/case/1/order", data=REVISED_FORM).status_code, 200)
                fresh = self.get_ok("/clinic/case/1")
                self.assertNotIn("照護計畫產生中斷", fresh)
                self.assertNotEqual(self.draft_id(fresh), draft["id"])
                self.assertEqual(self.state(), before)

    def test_interrupted_confirmation_keeps_the_photo_fields_and_one_receipt(self):
        self.use(extract=extract(FULL_FIELDS), photo={"description": "一張照片"}, summary=self.interrupt)
        photo = self.say(ALL_SAID, image=True).get_json()["photo"]
        with self.assertRaises(SystemExit):
            self.act("confirm")
        self.restart()
        state = self.state()
        self.assertEqual(state["case"]["status"], "submitted")
        self.assertEqual(sum(m["text"].startswith("已送到") for m in state["messages"]), 1)
        card = re.search(r'id="summary">.*?</section>', self.get_ok("/clinic/case/1"), re.S).group(0)
        self.assertIn("吐了三次", card)
        self.assertIn(photo, card)
        self.assertNotIn("正在整理摘要", card)
        self.assertEqual(self.act("confirm").status_code, 400)
        self.assertEqual(self.state(), state)

    def test_summary_completion_updates_the_case_view_without_an_extra_receipt(self):
        def signature():
            return self.client.get("/api/clinic").get_json()["cases"][0]["sig"]

        before = []

        def finish(_):
            before.append(signature())
            self.assertIn("吐了三次", self.get_ok("/clinic/case/1"))
            return SUMMARY

        self.use(extract=extract(FULL_FIELDS), summary=finish)
        self.say(ALL_SAID)
        self.assertEqual(self.act("confirm").status_code, 200)
        self.assertNotEqual(before[0], signature())
        self.assertIn(SUMMARY["timeline"], self.get_ok("/clinic/case/1"))
        self.assertEqual(sum(m["text"].startswith("已送到") for m in self.state()["messages"]), 1)

    def test_interrupted_replies_and_uploads_recover_once_with_their_own_sources(self):
        self.reach_in_care()
        self.use(reply=self.interrupt, photo=self.interrupt)
        with self.assertRaises(SystemExit):
            self.say("第一則回報")
        with self.assertRaises(SystemExit):
            self.say("第二則附圖", image=True)
        state = self.state()
        self.restart()
        self.restart()
        queue = self.get_ok("/clinic/queue")
        self.assertEqual(re.findall(r"<blockquote>(.*?)</blockquote>", queue), ["第一則回報", "第二則附圖"])
        self.assertIn(state["photo"], queue)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 2)
        self.assertEqual(self.state(), state)
        self.assertEqual(self.sql("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.client.post(f"/clinic/draft/{self.draft_id(queue)}/approve",
                                          data={"final_text": "已收到回報。"}).status_code, 200)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 1)

    def test_reply_being_generated_is_not_available_for_review(self):
        self.reach_in_care()

        def finish(_):
            self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 0)
            self.assertNotIn("/approve", self.get_ok("/clinic/queue"))
            return REPLY

        self.use(reply=finish)
        self.assertEqual(self.say("第一則回報").status_code, 200)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 1)
        self.assertEqual(len(self.sql("SELECT * FROM draft_sources")), 1)
        self.assertIn(REPLY["reply"], self.get_ok("/clinic/queue"))


class ResetTest(AppTest):
    """gpt-6.1-sol 第 4 次 P1：重設後手機與醫院頁靠 id 和 sig 判斷重畫，不能和上一輪撞在一起。"""

    def test_stale_reset_cannot_clear_reports_or_photos_from_the_next_demo(self):
        original = self.state()["case"]["gen"]
        form = {"case_gen": original}
        html = self.get_ok("/clinic")
        self.assertEqual(self.client.post("/clinic/reset", data=form).status_code, 200)
        response = self.say("誤食後的新回報", image=True)
        self.assertEqual(response.status_code, 200)
        before = response.get_json()
        stale = self.client.post("/clinic/reset", data=form)
        self.assertEqual(stale.status_code, 400)
        self.assertIn("重設", stale.get_json()["error"])
        self.assertEqual(self.state(), before)
        self.assertEqual(self.fetch(before["photo"]), (200, PNG))
        self.assertEqual(self.client.get("/api/alerts").get_json()["unseen"], 1)
        self.assertIn(f'name="case_gen" value="{original}"', html)

    def test_repeated_reset_from_two_windows_only_advances_once(self):
        generation = self.state()["case"]["gen"]
        barrier = threading.Barrier(2)
        statuses = []

        def reset(_):
            client = self.app.test_client()
            barrier.wait(5)
            statuses.append(client.post("/clinic/reset", data={"case_gen": generation}).status_code)

        self.run_threads(reset, 2)
        self.assertEqual(sorted(statuses), [200, 400])
        self.assertNotEqual(generation, self.state()["case"]["gen"])

    def test_reset_cleanup_does_not_remove_the_next_cases_upload(self):
        self.use(extract=extract({}), photo={"description": "一個白點"})
        old = self.say("舊照片", image=True).get_json()["photo"]
        reset = db.reset_demo
        new = []

        def reset_then_upload(conn):
            reset(conn)
            with self.app.app_context(), self.app.test_client() as client:
                data = {"text": "新照片", "image": (io.BytesIO(PNG), "new.png")}
                new.append(client.post("/api/case/1/message", data=data).get_json()["photo"])

        with mock.patch.object(db, "reset_demo", reset_then_upload):
            self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.assertEqual(self.fetch(old)[0], 404)
        self.assertEqual(self.state()["photo"], new[0])
        self.assertEqual(self.fetch(new[0]), (200, PNG))

    def test_snapshot_views_leave_the_callers_transaction_untouched(self):
        with self.app.app_context():
            conn = app_module.get_db()
            for path in ("/clinic/case/1", "/clinic", "/api/clinic", "/api/case/1"):
                with self.subTest(path=path):
                    self.assertEqual(self.client.get(path).status_code, 200)
                    self.assertFalse(conn.in_transaction)
                    conn.execute("BEGIN")
                    try:
                        self.assertEqual(self.client.get(path).status_code, 200)
                        self.assertTrue(conn.in_transaction)
                    finally:
                        conn.rollback()

    def test_clinic_poll_counts_and_case_status_share_a_snapshot(self):
        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("照護中的回報")
        before = self.client.get("/api/clinic").get_json()
        self.assertEqual(before["pending"], 1)
        other = db.connect(self.db_path)
        self.addCleanup(other.close)
        counts = app_module.pending_stats

        def reset_before_count(conn):
            db.reset_demo(other)
            return counts(conn)

        with mock.patch.object(app_module, "pending_stats", reset_before_count):
            self.assertEqual(self.client.get("/api/clinic").get_json(), before)
        self.assertEqual(self.client.get("/api/clinic").get_json()["pending"], 0)

    def test_clinic_list_and_alerts_share_a_snapshot(self):
        self.reach_in_care()
        self.use(reply=REPLY)
        self.say("照護中的回報")
        self.say("剛吞了一段繩子")
        before = self.get_ok("/clinic")
        self.assertEqual(self.boot(before)["unseen"], 1)
        other = db.connect(self.db_path)
        self.addCleanup(other.close)
        alerts = app_module.alerts_state

        def reset_before_alerts(conn):
            db.reset_demo(other)
            return alerts(conn)

        with mock.patch.object(app_module, "alerts_state", reset_before_alerts):
            self.assertEqual(self.get_ok("/clinic"), before)
        self.assertEqual(self.boot(self.get_ok("/clinic"))["unseen"], 0)

    def test_phone_case_and_conversation_share_one_read_snapshot(self):
        self.use(extract=extract(FULL_FIELDS))
        before = self.say(ALL_SAID).get_json()
        other = db.connect(self.db_path)
        self.addCleanup(other.close)
        read_case = app_module.get_case

        def read_then_reset(conn, case_id):
            case = read_case(conn, case_id)
            db.reset_demo(other)
            return case

        with mock.patch.object(app_module, "get_case", read_then_reset):
            self.assertEqual(self.state(), before)
        after = self.state()
        self.assertNotEqual(after["case"]["gen"], before["case"]["gen"])
        self.assertEqual(after["messages"], [])

    def test_reset_gives_new_message_ids_and_a_new_sig(self):
        self.use(extract=extract({"chief": "麻糬今天一直在吐"}))
        before = self.say(MATERIAL_A[0]).get_json()
        self.assertEqual(self.client.post("/clinic/reset").status_code, 200)
        self.use(extract=extract({"chief": "麻糬今天一直在吐"}))
        after = self.say(MATERIAL_A[0]).get_json()
        self.assertEqual(len(after["messages"]), len(before["messages"]))
        self.assertFalse({m["id"] for m in before["messages"]} & {m["id"] for m in after["messages"]})
        self.assertNotEqual(before["sig"], after["sig"])


class AppFactoryTest(AppTest):
    def test_default_database_is_seeded_only_when_empty(self):
        self.assertEqual([c["pet_name"] for c in self.sql("SELECT * FROM cases ORDER BY id")], ["麻糬", "豆豆"])
        self.use(extract=extract({"chief": "嘔吐"}))
        self.say("吐")
        create_app(self.db_path, start_ticker=False)  # 再開一次不能把資料洗掉
        self.assertEqual(len(self.state()["messages"]), 2)

    def test_default_paths_use_instance_folder(self):
        with mock.patch.object(app_module.db, "connect") as connect, mock.patch.object(app_module.db, "reset_demo"):
            connect.return_value.execute.return_value.fetchone.return_value = [1]
            app = create_app(start_ticker=False)
        self.assertEqual(app.config["DB_PATH"], ROOT / "instance" / "vetloop.db")
        self.assertEqual(app.config["UPLOAD_DIR"], ROOT / "instance" / "uploads")

    def test_ticker_thread_only_when_requested(self):
        with mock.patch.object(app_module.threading, "Thread") as thread:
            create_app(self.dir / "a.db", start_ticker=False)
            thread.assert_not_called()
            create_app(self.dir / "b.db", start_ticker=True)
        thread.assert_called_once()
        self.assertTrue(thread.call_args.kwargs["daemon"])
        thread.return_value.start.assert_called_once()

    def test_ticker_uses_its_own_connection_and_survives_errors(self):
        class Stop(Exception):
            pass

        seen = []

        def fake_tick(conn):
            seen.append(conn)
            conn.execute("SELECT 1")  # 連線在這條執行緒建立，也在這條執行緒用
            if len(seen) == 1:
                raise RuntimeError("tick 壞掉")
            return 0

        with mock.patch.object(flows, "tick", side_effect=fake_tick), \
                mock.patch.object(app_module.time, "sleep", side_effect=[None, None, Stop]):
            with self.assertLogs(self.app.logger, "ERROR"), self.assertRaises(Stop):
                app_module._ticker(self.app, self.db_path)
        self.assertEqual(len(seen), 2)  # 第一次失敗後排程沒有停
        for conn in seen:
            with self.assertRaises(Exception):  # 用完就關
                conn.execute("SELECT 1")

    def test_ticker_really_sends_due_reminders(self):
        self.reach_in_care()
        self.sql_write("UPDATE reminders SET due_at = '2000-01-01T08:00:00+08:00' WHERE id IN (1, 2)")
        with mock.patch.object(app_module.time, "sleep", side_effect=[None, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                app_module._ticker(self.app, self.db_path)
        self.assertEqual([r["id"] for r in self.state()["reminders"] if r["sent_at"]], [1, 2])

    def test_each_request_uses_its_own_connection_across_threads(self):
        """sqlite3 連線不能跨執行緒：多執行緒同時打 API 都要正常。工作執行緒的例外會讓測試失敗。"""
        def hit(_):
            client = self.app.test_client()
            for _ in range(15):
                for url in ("/api/case/1", "/api/alerts", "/api/clinic", "/clinic"):
                    r = client.get(url)
                    self.assertEqual(r.status_code, 200, url)

        self.run_threads(hit, 4)

    def test_concurrent_posts_all_succeed_and_are_all_recorded(self):
        """C1-6：同時 POST 訊息（含會寫入的路徑）。每個請求都 200，沒有任何執行緒例外。"""
        self.use(extract=extract({"chief": "一直在吐"}))
        per_thread = 5

        def post(index):
            client = self.app.test_client()
            case = 1 + index % 2  # 兩個案例各兩條執行緒，同一案例也會互相搶
            for n in range(per_thread):
                r = client.post(f"/api/case/{case}/message", data={"text": f"第 {index}-{n} 則"},
                                content_type="multipart/form-data")
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                self.assertEqual(client.get(f"/api/case/{case}").status_code, 200)

        self.run_threads(post, 4)
        for case in (1, 2):
            owner = self.sql("SELECT text FROM messages WHERE case_id = ? AND sender = 'owner'", (case,))
            self.assertEqual(len(owner), 2 * per_thread)
            self.assertEqual(len({r["text"] for r in owner}), 2 * per_thread)  # 每則都存到、沒有重複

    def test_worker_thread_errors_fail_the_test(self):
        """run_threads 本身要靠得住：例外和卡住的執行緒都要被抓到。"""
        with self.assertRaises(AssertionError):
            self.run_threads(lambda i: self.assertEqual(i, 99), 2)
        release = threading.Event()
        self.addCleanup(release.set)
        with self.assertRaises(AssertionError):
            self.run_threads(lambda i: release.wait(10), 1, timeout=0.2)


if __name__ == "__main__":
    unittest.main()
