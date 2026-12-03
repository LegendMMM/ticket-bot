"""Local UI fixture: never connects to Chrome, ShowTimes, or Discord."""

from pathlib import Path

from flask import Flask, jsonify, render_template, request

ROOT = Path(__file__).resolve().parents[1] / "showtimes_bot"
app = Flask(__name__, template_folder=str(ROOT / "templates"),
            static_folder=str(ROOT / "static"))
jobs = {
    "default": {"name": "主要任務", "debug_port": 9333},
    "demo-b": {"name": "特別場 B", "debug_port": 9334},
    "demo-c": {"name": "特別場 C", "debug_port": 9335},
    "demo-d": {"name": "特別場 D", "debug_port": 9336},
}
states = {
    "demo-b": {"running": True, "status": "running", "mode": "takeover",
               "logs": ["[模擬] 場次：19:00；票數：2；自動中央",
                        "[模擬] 正在等候可用座位", "[模擬] 尚無空位，依原設定重試"]},
    "demo-c": {"running": False, "status": "success", "mode": "takeover",
               "logs": ["[模擬] 已選取 2 席", "[模擬] 抵達確認訂單頁，停止操作",
                        "[模擬] 尚未送出訂單、尚未付款"]},
    "demo-d": {"running": False, "status": "error", "mode": "takeover",
               "logs": ["[模擬] Chrome 分頁已關閉", "[模擬] 流程未完成，請確認 Chrome"]},
}


def state(job):
    return states.setdefault(job, {
        "running": False, "status": "idle", "mode": "idle",
        "discord_configured": True, "discord_enabled": True,
        "logs": ["[預覽] 這是模擬紀錄，不會啟動搶票或傳送通知。"],
    })


@app.get("/")
@app.get("/jobs/<job>/")
def index(job="default"):
    info = jobs[job]
    return render_template("index.html", job_id=job, job_name=info["name"],
                           debug_port=info["debug_port"], preview_mode=True,
                           api_prefix="" if job == "default" else f"/jobs/{job}")


@app.get("/mobile")
def mobile():
    return ('<title>手機尺寸預覽</title><body style="margin:0;background:#ddd">'
            '<iframe title="390px 手機預覽" src="/" '
            'style="width:390px;height:844px;border:0"></iframe></body>')


@app.route("/api/jobs", methods=["GET", "POST"])
def job_list():
    if request.method == "POST":
        key = f"demo-{len(jobs)}"
        jobs[key] = {"name": request.json.get("name", "新任務"), "debug_port": 9333 + len(jobs)}
        return jsonify(job={"id": key, **jobs[key]})
    return jsonify(jobs=[{"id": key, **info, **state(key), "reservation_count": 0}
                         for key, info in jobs.items()])


@app.route("/api/<path:action>", methods=["GET", "POST", "DELETE"])
@app.route("/jobs/<job>/api/<path:action>", methods=["GET", "POST", "DELETE"])
def api(action, job="default"):
    current = state(job)
    if action == "status":
        return jsonify(current)
    if action == "takeover/showtimes":
        return jsonify(showtimes=[{"option_id": "demo-1900", "value": "19:00", "text": "19:00 · 模擬場次"}])
    if action == "start":
        current.update(running=True, status="running", mode="takeover")
        current["logs"].append("[預覽] 開始模擬；設定已鎖定，可隨時停止。")
    elif action == "stop":
        current.update(running=False, status="stopped", mode="idle")
    elif action == "notifications/discord/enabled":
        current["discord_enabled"] = request.json["enabled"]
    elif action == "notifications/discord":
        current["discord_test_status"] = "success"
    return jsonify(ok=True, message="預覽操作完成，未連線外部服務。", cleared=0, retained_active=0)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5051, debug=False)
