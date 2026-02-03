from flask import Flask, render_template, jsonify, request
from datetime import datetime
import json
import threading
import time
import pytz

from config import Config
from db import init_db, get_stat, set_stat, log_event
from services.openweather import get_openweather
from services.tago import get_nearby_stops, get_arrivals_by_stop
from cv.condition_cv import ConditionEstimatorCV

from logic.ai_commute import success_prob
from logic.ai_behavior import laplace_prob, risk_level
from logic.ai_checklist import order_checklist
from logic.policy import apply_policy
from logic.briefing import make_briefing

app = Flask(__name__, template_folder="web/templates", static_folder="web/static")
init_db()

tz = pytz.timezone(Config.TZ)

# ====== CV 상태 (전역) ======
cv_lock = threading.Lock()
cv_state = {
    "state": "noface",
    "face_detected": False,
    "blink_per_min": 0.0,
    "closed_ratio_10s": 1.0,
    "head_motion_std": 0.0,
    "last_update_ts": 0.0
}

def iso_now():
    return datetime.now(tz).isoformat(timespec="seconds")

def safe_int(s: str, default=0):
    try: return int(s)
    except: return default

def parse_hhmm(s: str) -> int:
    hh, mm = s.split(":")
    return int(hh)*60 + int(mm)

def cv_loop():
    est = ConditionEstimatorCV(
        cam_index=Config.CAM_INDEX,
        width=Config.CAM_WIDTH,
        height=Config.CAM_HEIGHT,
        fps_hint=15
    )
    last_logged = None
    while True:
        st = est.step()
        with cv_lock:
            cv_state.update({
                "state": st.state,
                "face_detected": st.face_detected,
                "blink_per_min": st.blink_per_min,
                "closed_ratio_10s": st.closed_ratio_10s,
                "head_motion_std": st.head_motion_std,
                "last_update_ts": st.last_update_ts
            })

        # 상태 변경 시 이벤트 로깅(너희 “AI 증빙”용)
        if last_logged != st.state:
            log_event(iso_now(), "condition_detected", json.dumps({
                "condition_state": st.state,
                "blink_per_min": st.blink_per_min,
                "closed_ratio_10s": st.closed_ratio_10s,
                "head_motion_std": st.head_motion_std
            }, ensure_ascii=False))
            last_logged = st.state

        time.sleep(0.08)  # 약 12.5Hz (Pi5에서 충분)

# CV 스레드 시작
threading.Thread(target=cv_loop, daemon=True).start()

# ====== API: UI에서 눌렀을 때 interaction 찍기 ======
@app.route("/api/interaction", methods=["POST"])
def api_interaction():
    # 지금 구현에서는 버튼/터치가 있으면 CV의 noresponse를 풀어주기 위한 훅
    # (단순히 이벤트 로깅만 하고, 필요하면 condition_cv에 hook 연결도 가능)
    log_event(iso_now(), "user_interaction", json.dumps({"type": "touch"}, ensure_ascii=False))
    return jsonify({"ok": True})

# ====== TAGO: 근처 정류장 검색 ======
@app.route("/api/nearby_stops")
def api_nearby():
    lat = float(request.args.get("lat", Config.BUS_STOP_LAT))
    lon = float(request.args.get("lon", Config.BUS_STOP_LON))
    j = get_nearby_stops(Config.TAGO_SERVICE_KEY, lat, lon, num_rows=10)
    return jsonify(j)

# ====== TAGO: 특정 정류장 도착정보 ======
@app.route("/api/arrivals")
def api_arrivals():
    city = request.args.get("cityCode") or Config.TAGO_CITY_CODE
    node = request.args.get("nodeId")
    if not city or not node:
        return jsonify({"ok": False, "error": "need cityCode and nodeId"})
    j = get_arrivals_by_stop(Config.TAGO_SERVICE_KEY, city, node)
    return jsonify(j)

@app.route("/")
def dashboard():
    now = datetime.now(tz)
    now_min = now.hour*60 + now.minute

    # ---- CV 상태 가져오기 ----
    with cv_lock:
        cond = dict(cv_state)

    policy = apply_policy(cond["state"])

    # ---- Weather ----
    weather = get_openweather(Config.OWM_API_KEY, Config.HOME_LAT, Config.HOME_LON)
    precip_prob = float(weather.get("precip_prob", 0.0)) if weather.get("ok") else 0.0
    rain_like = precip_prob >= 0.5

    # ---- TAGO: “근처 정류장 1개 자동 선택” + ETA ----
    eta_min = None
    chosen_stop = None
    arrivals_preview = []
    city_code = Config.TAGO_CITY_CODE or ""

    try:
        near = get_nearby_stops(Config.TAGO_SERVICE_KEY, Config.BUS_STOP_LAT, Config.BUS_STOP_LON, num_rows=8)
        if near.get("ok") and near["stops"]:
            chosen_stop = near["stops"][0]  # 제일 가까운 정류장
            # cityCode는 필수라서: 기본은 env에서 넣고, 없으면 UI에서 선택하도록
            if city_code:
                arr = get_arrivals_by_stop(Config.TAGO_SERVICE_KEY, city_code, chosen_stop["nodeId"], num_rows=20)
                eta_min = arr.get("eta_min")
                arrivals_preview = (arr.get("arrivals") or [])[:5]
    except Exception:
        pass

    # ---- 개인 통계(간단) ----
    avg_depart = get_stat("avg_departure_hhmm", "08:10")
    late_7 = safe_int(get_stat("late_count_7days", "0"), 0)

    depart_delay = max(now_min - parse_hhmm(avg_depart), 0)

    # congestion proxy:
    # - 버스 ETA가 길면 혼잡으로 간주(대중교통 기반)
    # - ETA 없으면 중립값
    if eta_min is None:
        congestion = 0.5
    else:
        # 3~20분 ETA를 0~1로 매핑(임시)
        congestion = min(max((eta_min - 5) / 15.0, 0.0), 1.0)

    # ---- 외출 성공확률 ----
    now_r = success_prob(congestion, late_7, depart_delay)
    early_r = success_prob(congestion, late_7, max(depart_delay - 5, 0))

    # ---- 우산 행동리스크 ----
    rain_cnt = safe_int(get_stat("rain_cnt", "0"))
    miss_umb = safe_int(get_stat("rain_umbrella_missed_cnt", "0"))
    umb_p = laplace_prob(miss_umb, rain_cnt) if rain_like else 0.0
    umb_level = risk_level(umb_p) if rain_like else "low"

    # ---- 체크리스트 ----
    base_items = ["차키", "지갑", "휴대폰", "우산"]
    miss_freq = {
        "차키": safe_int(get_stat("miss_car_key", "0")),
        "지갑": safe_int(get_stat("miss_wallet", "0")),
        "휴대폰": safe_int(get_stat("miss_phone", "0")),
        "우산": safe_int(get_stat("miss_umbrella", "0")),
    }
    checklist_order = order_checklist(base_items, miss_freq, {
        "rain": rain_like,
        "weekend": now.strftime("%a") in ("Sat", "Sun")
    })

    checklist_risks = []
    if rain_like and umb_level in ("mid", "high"):
        checklist_risks.append("우산")
    if checklist_order and checklist_order[0] == "차키":
        checklist_risks.append("차키")

    # ---- 추천 출발(간단 룰) ----
    p_now = now_r["p"]
    if p_now >= 0.7:
        rec_depart = 0
    elif p_now >= 0.5:
        rec_depart = 5
    else:
        rec_depart = 10

    # ---- 브리핑 ----
    brief = make_briefing({
        "success_prob_now": p_now,
        "success_prob_early": early_r["p"],
        "recommend_depart_in_min": rec_depart,
        "precip_prob": precip_prob,
        "eta_min": eta_min,
        "checklist_risks": checklist_risks
    })

    # ---- 정책 적용 로그 ----
    log_event(iso_now(), "routine_policy_applied", json.dumps({
        "condition_state": cond["state"],
        "ui_mode": policy["ui_mode"],
        "success_prob": p_now,
        "congestion": congestion,
        "precip_prob": precip_prob
    }, ensure_ascii=False))

    return render_template(
        "dashboard.html",
        now=now.strftime("%Y-%m-%d %H:%M"),
        cond=cond,
        policy=policy,

        weather=weather if weather.get("ok") else {"temp": None, "feels_like": None, "precip_prob": 0.0},
        precip_prob=precip_prob,

        stop=chosen_stop,
        city_code=city_code,
        eta_min=eta_min,
        arrivals_preview=arrivals_preview,

        congestion=round(congestion, 3),
        risk_now=now_r,
        risk_early=early_r,

        umb_p=round(umb_p, 3),
        umb_level=umb_level,

        checklist_order=checklist_order,
        checklist_risks=checklist_risks,

        briefing=brief
    )

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, debug=False)