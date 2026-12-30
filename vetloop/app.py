"""VetLoop 網頁：飼主手機畫面與醫院後台。

只綁 127.0.0.1，沒有登入機制，僅供本機示範。
sqlite3 連線不能跨執行緒：每個 request 用 flask.g 開一條、結束就關；提醒排程 thread 自己開連線。
"""
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import Flask, current_app, g, jsonify, render_template, request, send_from_directory, url_for

from . import db, flows
from .guardrail import DISCLAIMER, SHORT_NOTE

ROOT = Path(__file__).resolve().parent.parent
TICK_SECONDS = 30
MAX_IMAGE = 5 * 1024 * 1024
# 副檔名對應檔頭：改了副檔名的執行檔進不來
IMAGE_MAGIC = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}
UPLOAD_NAME = re.compile(r"^[0-9a-f]{32}\.(?:png|jpe?g)$")
STATUS_LABELS = {
    "intake": "問診中", "awaiting_confirm": "等飼主確認", "submitted": "已送出，待開醫囑",
    "ordered": "照護計畫待核可", "in_care": "照護中",
}
KIND_LABELS = {"med": "用藥提醒", "recheck": "回診提醒"}
BLANK_MED = {"name": "", "times_per_day": 2, "timing": "", "days": 5}
REVISING_LABEL = "照護中・新醫囑待核可"
RECORDED = "已記錄"  # 手機面板只說有沒有記錄，不顯示 AI 挑出來的值


# ---- 資料庫與格式 ----

def get_db():
    if "db" not in g:
        g.db = db.connect(current_app.config["DB_PATH"])
    return g.db


def _read_snapshot(view):
    """同一頁的多次讀取共用快照，避免重設時混入不同案例的資料。"""
    @wraps(view)
    def read(*args, **kwargs):
        conn = get_db()
        if conn.in_transaction:
            return view(*args, **kwargs)
        with conn:
            conn.execute("BEGIN")
            return view(*args, **kwargs)
    return read


def _time_parts(iso):
    if not iso:
        return "", ""
    local = datetime.fromisoformat(iso).astimezone(db.TZ)
    return local.date().isoformat().replace("-", "/"), f"{local.hour:02d}:{local.minute:02d}"


def _short_time(iso):
    date, clock = _time_parts(iso)
    return f"{date[5:]} {clock}" if date else ""


def get_case(conn, case_id):
    row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        raise LookupError(f"找不到案例 {case_id}")
    return row


def clinic_status_label(status, revising) -> str:
    """醫院端的狀態標籤。照護中有待核可的新版醫囑時特別標出；飼主端 API 不帶這個資訊。"""
    return REVISING_LABEL if status == "in_care" and revising else STATUS_LABELS.get(status, status)


def pending_stats(conn):
    """重啟復原的草稿可能比其他項目更早，筆數與最大 id 都可能不變。"""
    return [row[0] for row in conn.execute(
        "SELECT id FROM drafts WHERE status = 'pending' AND kind != 'plan' AND body IS NOT NULL ORDER BY id")]


def case_state(conn, case_id) -> dict:
    """案例狀態（/api/case/<id>），手機畫面與醫院案例頁共用。

    欄位值是 AI 從飼主訊息挑出來的，沒經獸醫核可，所以飼主端只回「已記錄」，照片描述也不回。
    醫院端要看原值，從案例頁自己的 summary 取，不走這裡。
    """
    case = get_case(conn, case_id)
    fields = json.loads(case["fields"] or "{}")
    messages = []
    for m in conn.execute("SELECT * FROM messages WHERE case_id = ? ORDER BY id", (case_id,)):
        date, clock = _time_parts(m["created_at"])
        messages.append({
            "id": m["id"], "sender": m["sender"], "text": m["text"], "date": date, "time": clock,
            "image": url_for("uploads", name=m["image"]) if m["image"] else None,
            "actions": json.loads(m["actions"] or "[]"),
        })
    reminders = [{
        "id": r["id"], "kind": r["kind"], "kind_label": KIND_LABELS.get(r["kind"], r["kind"]),
        "due_at": r["due_at"], "due": _short_time(r["due_at"]), "text": r["text"],
        "sent_at": r["sent_at"], "sent": _short_time(r["sent_at"]),
        "acked_at": r["acked_at"], "acked": _time_parts(r["acked_at"])[1],
    } for r in conn.execute("SELECT * FROM reminders WHERE case_id = ? ORDER BY due_at, id", (case_id,))]
    photos = [m["image"] for m in messages if m["image"]]
    return {
        "case": {**{k: case[k] for k in ("id", "gen", "pet_name", "species", "owner_name", "clinic_name",
                                         "clinic_phone", "vet_name", "status")},
                 "status_label": STATUS_LABELS.get(case["status"], case["status"])},
        "fields": [{"key": k, "label": label, "value": RECORDED if fields.get(k) else None,
                    "required": k in flows.REQUIRED}
                   for k, label in flows.FIELD_LABELS.items() if k in flows.REQUIRED or fields.get(k)],
        # 照片的 AI 描述沒有獸醫核可，只放在醫院端的摘要卡，不給手機
        "photo": photos[-1] if photos else None,
        "messages": messages, "reminders": reminders,
        "notes": [DISCLAIMER, SHORT_NOTE],  # 這兩段提示文字前端會用小字顯示，但一個字都不省略
        # 飼主端的版本不含待核可醫囑或草稿的狀態
        "sig": f"{case['gen']}|{case['status']}|{len(messages)}|{sum(bool(r['sent_at']) for r in reminders)}"
               f"|{sum(bool(r['acked_at']) for r in reminders)}",
    }


def _legacy_confirm_id(messages):
    # 舊版手打的按鈕文字與真正的按鈕紀錄相同。取送出回條前、最後一次提示後的確認。
    prompted, candidate = False, None
    for m in messages:
        if m["sender"] == "system" and (m["text"].startswith("已送到") or m["text"] == "收到，已轉給醫院。"):
            return candidate
        if m["sender"] == "ai" and m["actions"] == flows.CONFIRM_ACTIONS:
            prompted, candidate = True, None
        elif prompted and m["sender"] == "owner" and not m["image"] and m["text"] == flows.ACTION_LABELS["confirm"]:
            candidate = m["id"]
    return None


def _clinic_summary(raw, messages):
    if not raw:
        return None
    summary = json.loads(raw)
    confirm_id = summary.get("confirm_id") or _legacy_confirm_id(messages)
    intake = [m for m in messages if m["sender"] == "owner" and m["id"] < (confirm_id or 0)]
    if "photo" in summary:
        photo = url_for("uploads", name=summary["photo"]) if summary["photo"] else None
    else:
        latest = next((m for m in reversed(intake) if m["image"]), None)
        photo = latest["image"] if latest else None
        summary["photo_desc"] = flows.photo_description(latest, summary.get("photo_desc"))
    # 顯示整則原訊息，避免摘錄切掉否定語境。符合多則時留給醫師看完整對話。
    originals = {m["text"] for m in intake if m["text"] and m["text"] not in flows.ACTION_LABELS.values()}
    quotes = []
    for quote in summary.get("owner_quotes", [])[:3]:
        matches = [text for text in originals if quote in text]
        if len(matches) == 1 and matches[0] not in quotes:
            quotes.append(matches[0])
    return {**summary, "photo_url": photo, "owner_quotes": quotes}


def alerts_state(conn) -> dict:
    rows = conn.execute(
        "SELECT * FROM alerts WHERE seen = 0 OR id IN (SELECT id FROM alerts ORDER BY id DESC LIMIT 20)"
        " ORDER BY seen, id DESC").fetchall()
    alerts = [{"id": a["id"], "case_id": a["case_id"], "text": a["text"],
               "time": _short_time(a["created_at"]), "seen": bool(a["seen"])} for a in rows]
    return {"alerts": alerts, "unseen": sum(not a["seen"] for a in alerts)}


def _clinic_versions(case, message_id, plan_id, ready, provisional, interrupted):
    version = flows.order_version(case, plan_id)
    plan_stopped = not ready and ("plan", plan_id) in interrupted
    summary_stopped = bool(provisional) and ("summary", case["gen"]) in interrupted
    sig = f"{version}|{message_id or 0}|{int(bool(ready))}|{int(bool(provisional))}"
    return dict(order_version=version, clinic_sig=sig + ("|interrupted" if plan_stopped or summary_stopped else ""),
                plan_stopped=plan_stopped, summary_stopped=summary_stopped)


def _queue_progress(conn):
    cases = conn.execute(
        "SELECT id, status, order_json FROM cases WHERE status = 'in_care' AND id IN"
        " (SELECT case_id FROM drafts WHERE status = 'pending' AND kind != 'plan' AND body IS NOT NULL)")
    return {c["id"]: flows.med_progress(conn, c) for c in cases}


def clinic_state(conn, interrupted=()) -> dict:
    rows = conn.execute(
        "SELECT c.id, c.pet_name, c.status, c.gen, c.revision_json IS NOT NULL AS revision_json,"
        " m.id AS message_id, m.created_at AS last_at,"
        " p.id AS plan_id, p.body IS NOT NULL AS ready, json_extract(c.summary, '$.provisional') AS provisional"
        " FROM cases c LEFT JOIN messages m ON m.id = (SELECT MAX(id) FROM messages WHERE case_id = c.id)"
        " LEFT JOIN drafts p ON p.id = (SELECT MAX(id) FROM drafts WHERE case_id = c.id AND kind = 'plan')"
        " ORDER BY c.id")
    cases = [{"id": c["id"], "pet_name": c["pet_name"], "status": c["status"],
              "status_label": clinic_status_label(c["status"], c["revision_json"]),
              "last": _short_time(c["last_at"]) or "—",
              "sig": _clinic_versions(c, c["message_id"], c["plan_id"], c["ready"],
                                      c["provisional"], interrupted)["clinic_sig"]}
             for c in rows]
    ids = pending_stats(conn)
    return {"cases": cases, "pending": len(ids), "last_pending_id": ids[-1] if ids else 0, "pending_ids": ids,
            "med_progress": {k: flows.progress_key(v) for k, v in _queue_progress(conn).items()} if ids else {}}


def _read_image(file):
    ext = Path(file.filename).suffix.lower()
    if ext not in IMAGE_MAGIC:
        raise ValueError("圖片只收 png、jpg、jpeg")
    data = file.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise ValueError("圖片不可超過 5 MB")
    if not data.startswith(IMAGE_MAGIC[ext]):
        raise ValueError("檔案內容不是 png 或 jpg 圖片")
    return ext, data


def _save_image(ext, data) -> Path:
    folder = current_app.config["UPLOAD_DIR"]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}{ext}"
    path.write_bytes(data)
    return path


def _new_request(conn, case, params, parts, data=b""):
    if "request_id" not in params:  # 舊版表單沒有傳送識別碼
        return True
    request_id = params["request_id"]
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("傳送識別碼格式錯誤")
    if params.get("case_gen") != case["gen"]:
        raise ValueError("示範案例已重設，請確認目前的案例後再傳送。")
    fingerprint = hashlib.sha256(json.dumps(parts).encode())
    fingerprint.update(data)
    key = (case["id"], request_id)
    previous = conn.execute("SELECT fingerprint FROM message_requests WHERE case_id = ? AND request_id = ?", key).fetchone()
    if previous:
        if previous["fingerprint"] != fingerprint.digest():
            raise ValueError("重試內容與原訊息不同，請再確認。")
        return False
    conn.execute("INSERT INTO message_requests(case_id, request_id, fingerprint) VALUES(?,?,?)",
                 (*key, fingerprint.digest()))
    return True


def _form_text(name) -> str:
    """瀏覽器送出 textarea 會把換行變成 \r\n；統一成 \n，免得沒改字也被算成「已修改」。"""
    return request.form.get(name, "").replace("\r\n", "\n")


def _error(message, status):
    if request.method == "GET" and not request.path.startswith("/api/"):
        return message, status, {"Content-Type": "text/plain; charset=utf-8"}
    return jsonify(error=message), status


def _ok(next_url):
    return jsonify(ok=True, next=next_url)


# ---- 提醒排程 ----

def _ticker(app, path):
    while True:
        time.sleep(TICK_SECONDS)
        try:
            conn = db.connect(path)
            try:
                flows.tick(conn)
            finally:
                conn.close()
        except Exception:
            app.logger.exception("提醒排程失敗")


def create_app(db_path=None, start_ticker=True) -> Flask:
    app = Flask(__name__)
    path = Path(db_path) if db_path else ROOT / "instance" / "vetloop.db"
    # 上傳的圖放在資料庫旁邊，測試用暫存資料庫時也不會弄髒專案目錄
    app.config.update(DB_PATH=path, UPLOAD_DIR=path.parent / "uploads", MAX_CONTENT_LENGTH=MAX_IMAGE + 1024 * 1024)

    conn = db.connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")  # 輪詢讀取不擋寫入
        if conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 0:
            db.reset_demo(conn)
        flows.recover_reports(conn)
        # 單一服務重啟前的工作不會繼續執行。只記住未完成的案例世代與草稿編號，不改寫原稿。
        interrupted = {tuple(row) for row in conn.execute(
            "SELECT 'summary', gen FROM cases WHERE json_extract(summary, '$.provisional')"
            " UNION ALL SELECT 'plan', id FROM drafts WHERE kind = 'plan' AND status = 'pending' AND body IS NULL")}
    finally:
        conn.close()

    @app.teardown_appcontext
    def close_db(_):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.before_request
    def reject_cross_site_writes():
        # 瀏覽器會自己帶 Sec-Fetch-Site；本機示範沒有登入，至少擋掉別的網站對這裡送出的表單。
        # 沒帶標頭的（curl、測試）照常放行。
        site = request.headers.get("Sec-Fetch-Site")
        if request.method not in ("GET", "HEAD", "OPTIONS") and site not in (None, "same-origin", "none"):
            return _error("不接受跨站送出的請求", 403)

    @app.errorhandler(ValueError)
    def bad_request(e):
        if isinstance(e, flows.StaleForm) or (request.endpoint == "post_order" and isinstance(e, flows.StaleCase)):
            return jsonify(error=str(e), stale=True), 400
        return _error(str(e), 400)

    @app.errorhandler(LookupError)
    def not_found(e):
        if isinstance(e, (KeyError, IndexError)):  # 這是程式錯誤，不要被當成 404 吞掉
            raise e
        if request.endpoint == "approve":
            return jsonify(error=str(e), stale=True), 404
        return _error(str(e), 404)

    @app.errorhandler(413)
    def too_large(_):
        return _error("圖片不可超過 5 MB", 400)

    @app.template_filter("hm")
    def hm(iso):
        return _time_parts(iso)[1]

    def render_clinic(template, **context):
        pending = len(context["drafts"]) if "drafts" in context else len(pending_stats(get_db()))
        return render_template(template, pending=pending, **context)

    # ---- 首頁與飼主手機 ----

    @app.get("/")
    def index():
        return render_template("index.html", cases=get_db().execute("SELECT * FROM cases ORDER BY id").fetchall())

    @app.get("/phone/<int:case_id>")
    def phone(case_id):
        return render_template("phone.html", case=get_case(get_db(), case_id))

    @app.get("/api/case/<int:case_id>")
    @_read_snapshot
    def api_case(case_id):
        response = jsonify(case_state(get_db(), case_id))
        if request.method in ("GET", "HEAD"):
            # 只比對飼主可見的完整回應，不把待審資料或醫囑版本帶進手機輪詢。
            response.cache_control.no_store = True
            response.add_etag()
            response.make_conditional(request)
        return response

    def post_result(case_id):
        # 手機收到回條後才讀最新對話。舊版呼叫仍直接取得完整狀態。
        if request.headers.get("Prefer") == "return=minimal":
            return jsonify(ok=True)
        return api_case(case_id)

    @app.post("/api/case/<int:case_id>/message")
    def post_message(case_id):
        conn = get_db()
        get_case(conn, case_id)
        text = _form_text("text")
        image = request.files.get("image")
        if image is not None and not image.filename:  # 沒選檔案時瀏覽器會送空的欄位
            image = None
        if not text.strip() and image is None:
            raise ValueError("訊息不可空白")
        ext, data = _read_image(image) if image else ("", b"")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if _new_request(conn, get_case(conn, case_id), request.form, [text, ext], data):
                path = _save_image(ext, data) if image else None
                flows.owner_message(conn, case_id, text, str(path) if path else None)
        return post_result(case_id)

    @app.post("/api/case/<int:case_id>/action")
    def post_action(case_id):
        conn = get_db()
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        action, reminder, prompt = data.get("action"), data.get("reminder_id"), data.get("prompt_id")
        with conn:
            fresh = True
            if "request_id" in data:
                conn.execute("BEGIN IMMEDIATE")
                fresh = _new_request(conn, get_case(conn, case_id), data, ["action", action, reminder, prompt])
            if fresh:
                flows.owner_action(conn, case_id, action, reminder, prompt_id=prompt)
        return post_result(case_id)

    @app.get("/uploads/<name>")
    def uploads(name):
        if not UPLOAD_NAME.match(name):
            raise LookupError("找不到檔案")
        return send_from_directory(current_app.config["UPLOAD_DIR"], name)

    # ---- 醫院後台 ----

    @app.get("/api/alerts")
    def api_alerts():
        return jsonify(alerts_state(get_db()))

    @app.post("/api/alerts/<int:alert_id>/seen")
    def alert_seen(alert_id):
        conn = get_db()
        if conn.execute("UPDATE alerts SET seen = 1 WHERE id = ?", (alert_id,)).rowcount == 0:
            raise LookupError("找不到這則通知")
        conn.commit()
        return jsonify(alerts_state(conn))

    @app.get("/api/clinic")
    @_read_snapshot
    def api_clinic():
        return jsonify(clinic_state(get_db(), interrupted))

    @app.get("/clinic")
    @_read_snapshot
    def clinic():
        conn = get_db()
        cases = conn.execute(
            "SELECT c.*, (SELECT created_at FROM messages WHERE case_id = c.id ORDER BY id DESC LIMIT 1) AS last_at"
            " FROM cases c ORDER BY c.id").fetchall()
        rows = [{**dict(c), "status_label": clinic_status_label(c["status"], c["revision_json"]),
                 "last": _short_time(c["last_at"]) or "—"} for c in cases]
        return render_clinic("clinic.html", cases=rows, boot=alerts_state(conn))

    @app.get("/clinic/case/<int:case_id>")
    @_read_snapshot
    def clinic_case(case_id):
        conn = get_db()
        state = case_state(conn, case_id)
        case = get_case(conn, case_id)
        plan = flows.latest_plan(conn, case_id)
        order = json.loads(case["order_json"]) if case["order_json"] else None
        revision = json.loads(case["revision_json"]) if case["revision_json"] else None
        summary = _clinic_summary(case["summary"], state["messages"])
        for reminder in state["reminders"]:
            if reminder["kind"] == "med":
                # 從該次提醒取藥名與時機，不能拿後來換過的醫囑替舊回報加標籤。
                text = reminder["text"].removesuffix(f"（{case['vet_name']}醫囑）\n{SHORT_NOTE}")
                reminder["kind_label"] = text.partition("：")[2] or text
                reminder["acked"] = _short_time(reminder["acked_at"])
        # 計畫左邊的「醫囑原文」要是產生這份草稿的那一版：照護中的新版計畫對的是 revision，不是現行醫囑
        plan = {**dict(plan), "ready": plan["body"] is not None,
                "flags": json.loads(plan["flags"] or "[]"), "sent": _short_time(plan["sent_at"]),
                "order": json.loads(plan["order_json"]) if plan["order_json"] else order} if plan else None
        return render_clinic(
            "clinic_case.html", case=case, state=state, plan=plan, field_labels=flows.FIELD_LABELS,
            **_clinic_versions(case, state["messages"][-1]["id"] if state["messages"] else 0,
                               plan and plan["id"], plan and plan["ready"], summary and summary.get("provisional"),
                               interrupted),
            blank_med=BLANK_MED,
            summary=summary, order=order, revision=revision,
            reminder_slots={n: "、".join(f"{h:02d}:00" for h in hours) for n, hours in flows.REMINDER_SLOTS.items()},
            status_label=clinic_status_label(case["status"], revision), disclaimer=DISCLAIMER,
            plan_header=flows.plan_header(case["vet_name"], case["status"] == "in_care",
                                          any(not r["sent_at"] for r in state["reminders"])))

    @app.post("/clinic/case/<int:case_id>/order")
    def post_order(case_id):
        form = request.form
        columns = [form.getlist(k) for k in ("med_name", "med_times", "med_timing", "med_days")]
        if len({len(column) for column in columns}) != 1:
            raise ValueError("用藥欄位不完整，請確認每一筆用藥後再送出")
        meds = []
        for name, times, timing, days in zip(*columns):
            if not name.strip() and not timing.strip() and (
                    times == str(BLANK_MED["times_per_day"]) and days == str(BLANK_MED["days"])):
                continue  # 只跳過保留表單預設值的空列
            meds.append({"name": name, "times_per_day": times, "timing": timing, "days": days})
        order = {"meds": meds, "diet": {"text": form.get("diet_text", ""), "days": form.get("diet_days") or "0"},
                 "recheck_days": form.get("recheck_days") or "0",
                 "watch": _form_text("watch"), "note": _form_text("note")}
        flows.save_order(get_db(), case_id, order, expected_version=form.get("order_version"))
        return _ok(url_for("clinic_case", case_id=case_id, _anchor="plan"))

    @app.post("/clinic/draft/<int:draft_id>/approve")
    def approve(draft_id):
        conn = get_db()
        draft = conn.execute("SELECT case_id, kind FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if draft is None:
            raise LookupError(f"找不到草稿 {draft_id}")
        flows.approve_draft(conn, draft_id, _form_text("final_text"),
                            expected_progress=request.form.get("med_progress"),
                            expected_header=request.form.get("plan_header"))
        if draft["kind"] == "plan":
            return _ok(url_for("clinic_case", case_id=draft["case_id"]))
        return _ok(url_for("queue"))

    @app.post("/clinic/case/<int:case_id>/fast-forward")
    def fast_forward(case_id):
        conn = get_db()
        get_case(conn, case_id)
        if not flows.fast_forward(conn, case_id, expected_id=request.form.get("reminder_id")):
            raise ValueError("沒有尚未送出的提醒")
        return _ok(url_for("clinic_case", case_id=case_id))

    @app.post("/clinic/reset")
    def reset():
        expected = request.form.get("case_gen")
        conn = get_db()
        # 上傳也先拿寫入鎖。重設提交後只清理舊檔，避免刪到下一輪剛上傳的照片。
        conn.execute("BEGIN IMMEDIATE")
        if expected is not None and expected != get_case(conn, 1)["gen"]:
            conn.rollback()
            raise flows.StaleForm("示範資料已經重設，請重新整理後再操作。")
        old_files = [f for f in current_app.config["UPLOAD_DIR"].glob("*") if UPLOAD_NAME.fullmatch(f.name)]
        db.reset_demo(conn)
        for f in old_files:
            f.unlink(missing_ok=True)
        return _ok(url_for("clinic"))

    @app.get("/clinic/queue")
    @_read_snapshot
    def queue():
        conn = get_db()
        # 新草稿直接對應原訊息。只有舊資料需要依時間找最近的一則，略過按鈕文字。
        labels = tuple(flows.ACTION_LABELS.values())
        rows = conn.execute(
            "SELECT d.*, c.pet_name, c.owner_name, c.vet_name, m.text AS owner_text, m.image AS owner_image"
            ", CASE WHEN s.message_id IS NOT NULL THEN m.created_at END AS reported_at"
            " FROM drafts d JOIN cases c ON c.id = d.case_id"
            " LEFT JOIN draft_sources s ON s.draft_id = d.id"
            " LEFT JOIN messages m ON m.case_id = d.case_id AND m.id = COALESCE(s.message_id,"
            "  (SELECT id FROM messages WHERE case_id = d.case_id AND sender = 'owner'"
            f"   AND created_at <= d.created_at AND text NOT IN ({','.join('?' * len(labels))})"
            "   ORDER BY id DESC LIMIT 1))"
            " WHERE d.status = 'pending' AND d.kind != 'plan' AND d.body IS NOT NULL ORDER BY d.id", labels).fetchall()
        drafts = [{**dict(r), "flags": json.loads(r["flags"] or "[]"),
                   "time": _short_time(r["reported_at"] or r["created_at"])} for r in rows]
        return render_clinic("queue.html", drafts=drafts, short_note=SHORT_NOTE,
                             progress=_queue_progress(conn), progress_key=flows.progress_key)

    if start_ticker:
        threading.Thread(target=_ticker, args=(app, path), daemon=True, name="vetloop-ticker").start()
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # 不開 reloader：它會多開一個行程，也就多一條提醒排程
    create_app().run(host="127.0.0.1", port=5050, threaded=True, debug=False, use_reloader=False)
