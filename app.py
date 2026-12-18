import calendar
import json
import os
from datetime import date
from flask import Flask, render_template, request, jsonify, Response
from ortools.sat.python import cp_model

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "roster_config.json")
DRAFT_FILE = os.path.join(BASE_DIR, "draft_schedules.json")

DEFAULT_ROSTER = [
    {"name": "A", "req_w": 4, "req_h": 2},
    {"name": "B", "req_w": 3, "req_h": 2},
    {"name": "C", "req_w": 3, "req_h": 2},
    {"name": "D", "req_w": 3, "req_h": 2},
    {"name": "E", "req_w": 3, "req_h": 2},
    {"name": "F", "req_w": 1, "req_h": 0},
]
DEFAULT_WARD_ROSTER = [
    {"name": item["name"], "req_w": 0, "req_h": 0}
    for item in DEFAULT_ROSTER
]


def load_json_file(filepath, default_val):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default_val


def save_json_file(filepath, data):
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_saved_rosters():
    data = load_json_file(CONFIG_FILE, DEFAULT_ROSTER)
    if isinstance(data, list):
        # Existing installations have one roster; keep it under ICU and start
        # the ward with its own independent copy of the default placeholders.
        return {"ICU": data or DEFAULT_ROSTER, "WARD": [dict(item) for item in DEFAULT_WARD_ROSTER]}
    if not isinstance(data, dict):
        data = {}
    return {
        "ICU": data.get("ICU") or DEFAULT_ROSTER,
        "WARD": data.get("WARD") or [dict(item) for item in DEFAULT_WARD_ROSTER],
    }


def load_saved_roster(department="ICU"):
    return load_saved_rosters().get(department, DEFAULT_ROSTER)


def save_roster(roster_list, department="ICU"):
    rosters = load_saved_rosters()
    rosters[department] = roster_list
    save_json_file(CONFIG_FILE, rosters)


def weekend_balance_days(year, month, num_days, holidays_1based):
    """Return days counted as Saturday/Sunday for weekend fairness."""
    saturdays = {d for d in range(num_days) if date(year, month, d + 1).weekday() == 5}
    sundays = {d for d in range(num_days) if date(year, month, d + 1).weekday() == 6}
    holiday_days = sorted(int(day) - 1 for day in holidays_1based if 1 <= int(day) <= num_days)

    block = []
    blocks = []
    for day in holiday_days:
        if block and day != block[-1] + 1:
            blocks.append(block)
            block = []
        block.append(day)
    if block:
        blocks.append(block)

    for holiday_block in blocks:
        if len(holiday_block) < 2:
            continue
        saturdays.difference_update(holiday_block)
        sundays.difference_update(holiday_block)
        saturdays.update(holiday_block[:-1])
        sundays.add(holiday_block[-1])

    return sorted(saturdays), sorted(sundays)


def diagnose_infeasibility(
    month,
    staff_names,
    num_days,
    weekdays,
    holidays,
    req_weekdays,
    req_holidays,
    day_off_dates,
    fixed_shift_dates,
    prev_second_last_staff=None,
    prev_last_staff=None,
):
    num_staff = len(staff_names)
    diag_model = cp_model.CpModel()
    X = {
        (i, d): diag_model.NewBoolVar(f"diag_x_{i}_{d}")
        for i in range(num_staff)
        for d in range(num_days)
    }

    for d in range(num_days):
        diag_model.Add(sum(X[i, d] for i in range(num_staff)) == 1)
    for i in range(num_staff):
        for d in range(num_days - 1):
            diag_model.Add(X[i, d] + X[i, d + 1] <= 1)

    assumptions = []
    assumption_labels = {}

    def add_tracked(constraint_expr, label_text):
        lit = diag_model.NewBoolVar(f"assume_{len(assumptions)}")
        constraint_expr.OnlyEnforceIf(lit)
        assumptions.append(lit)
        assumption_labels[lit.Index()] = label_text

    for i, fixed_days in fixed_shift_dates.items():
        for day in fixed_days:
            add_tracked(
                diag_model.Add(X[i, day - 1] == 1),
                f"[指定班] {staff_names[i]} 指定值班 {month}/{day:02d}",
            )

    for i, off_dates in day_off_dates.items():
        for day in off_dates:
            add_tracked(
                diag_model.Add(X[i, day - 1] == 0),
                f"[預休] {staff_names[i]} 預約休假 {month}/{day:02d}",
            )

    for i in range(num_staff):
        add_tracked(
            diag_model.Add(sum(X[i, d] for d in weekdays) == req_weekdays[i]),
            f"[額度] {staff_names[i]} 平日額度 ({req_weekdays[i]} 班)",
        )
        add_tracked(
            diag_model.Add(sum(X[i, d] for d in holidays) == req_holidays[i]),
            f"[額度] {staff_names[i]} 假日額度 ({req_holidays[i]} 班)",
        )

    if prev_last_staff is not None:
        add_tracked(
            diag_model.Add(X[prev_last_staff, 0] == 0),
            f"[跨月] {staff_names[prev_last_staff]} 上月最後一日值班，導致 {month}/01 不可排班",
        )

    diag_model.AddAssumptions(assumptions)
    solver = cp_model.CpSolver()
    status = solver.Solve(diag_model)

    if status == cp_model.INFEASIBLE:
        conflicts = [
            assumption_labels[idx]
            for idx in solver.SufficientAssumptionsForInfeasibility()
        ]
        if not conflicts:
            return ["基礎人力與不可連續值班結構無法滿足該月天數，請檢查總人數與額度。"]
        return conflicts
    return ["條件過於複雜或存在未知衝突，請檢查輸入資料。"]


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/ascii_art")
def ascii_art():
    art_path = os.path.join(BASE_DIR, "ascii_art")
    try:
        with open(art_path, "r", encoding="utf-8") as art_file:
            return Response(art_file.read(), mimetype="text/plain; charset=utf-8")
    except OSError:
        return Response("", mimetype="text/plain; charset=utf-8")


@app.route("/api/roster", methods=["GET", "POST"])
def api_roster():
    department = request.args.get("department", "ICU").upper()
    if department not in ("ICU", "WARD"):
        return jsonify({"error": "Invalid department"}), 400
    drafts = load_json_file(DRAFT_FILE, {})
    year = request.args.get("year")
    month = request.args.get("month")
    if request.method == "GET":
        key = f"{department}-{year}-{month}" if year and month else None
        monthly_roster = (drafts.get(key) or {}).get("roster") if key else None
        return jsonify({"roster": monthly_roster or load_saved_roster(department)})

    data = request.json
    roster = [
        {
            "name": str(item.get("name", "")).strip(),
            "req_w": int(item.get("req_w", 0)),
            "req_h": int(item.get("req_h", 0)),
            "req_w_full": int(item.get("req_w_full", 0)),
            "req_h_full": int(item.get("req_h_full", 0)),
        }
        for item in data.get("roster", [])
    ]
    year = data.get("year")
    month = data.get("month")
    if year is not None and month is not None:
        key = f"{department}-{int(year)}-{int(month)}"
        drafts.setdefault(key, {})["roster"] = roster
        save_json_file(DRAFT_FILE, drafts)
    else:
        save_roster(roster, department)
    return jsonify({"saved": True})


@app.route("/api/draft", methods=["GET", "POST"])
def api_draft():
    """按年月讀取或儲存預班草稿，並記錄最後選定的年月"""
    drafts = load_json_file(DRAFT_FILE, {})
    department = request.args.get("department", "ICU").upper()
    if request.method == "POST":
        department = (request.json or {}).get("department", department).upper()
    if department not in ("ICU", "WARD"):
        return jsonify({"error": "Invalid department"}), 400
    if request.method == "GET":
        last_sel = drafts.get("last_selected", {"year": 2026, "month": 2})
        last_by_department = drafts.get("last_selected_by_department", {})
        department_last = last_by_department.get(department, last_sel if department == "ICU" else {"year": 2026, "month": 2})
        # 若前端有指定 year/month 則用指定的，否則自動帶入上次最後停留的年月
        req_year = request.args.get("year")
        req_month = request.args.get("month")
        target_year = int(req_year) if req_year else int(department_last["year"])
        target_month = int(req_month) if req_month else int(department_last["month"])

        key = f"{department}-{target_year}-{target_month}"
        draft = drafts.get(key)
        if draft is None and department == "ICU":
            draft = drafts.get(f"{target_year}-{target_month}")
        return jsonify({
            "year": target_year,
            "month": target_month,
            "department": department,
            "draft": draft,
        })

    data = request.json
    year = int(data["year"])
    month = int(data["month"])
    drafts.setdefault("last_selected_by_department", {})[department] = {"year": year, "month": month}
    if department == "ICU":
        drafts["last_selected"] = {"year": year, "month": month}

    # 若有傳入草稿內容才覆寫該月草稿；若只是單純切換月份則僅更新 last_selected
    if "holidays" in data and "staff_marks" in data:
        key = f"{department}-{year}-{month}"
        drafts.setdefault(key, {}).update({
            "holidays": data["holidays"],
            "staff_marks": data["staff_marks"],
        })

    save_json_file(DRAFT_FILE, drafts)
    return jsonify({"saved": True})

@app.route("/api/calendar", methods=["GET"])
def get_calendar():
    year = int(request.args.get("year", 2026))
    month = int(request.args.get("month", 2))
    _, num_days = calendar.monthrange(year, month)
    days_info = []
    for day in range(1, num_days + 1):
        w = date(year, month, day).weekday()
        days_info.append({"day": day, "is_holiday": w >= 5})
    return jsonify({"year": year, "month": month, "days": days_info})


def solve_ward_schedule(data, staff_list):
    month = int(data["month"])
    year = int(data.get("year", 2026))
    num_days = int(data["num_days"])
    holidays_1based = set(int(day) for day in data["holidays"])
    seed = int(data.get("seed", 1))
    num_staff = len(staff_list)
    if num_staff == 0:
        return jsonify({"success": False, "errors": ["\u8acb\u5148\u65b0\u589e\u4e00\u822c\u75c5\u623f\u4eba\u54e1\u3002"]})

    names = [str(staff.get("name", "")).strip() or f"人員{idx + 1}" for idx, staff in enumerate(staff_list)]
    req_weekdays = [int(staff["req_w"]) for staff in staff_list]
    req_holidays = [int(staff["req_h"]) for staff in staff_list]
    req_full_weekdays = [int(staff.get("req_w_full", 0)) for staff in staff_list]
    req_full_holidays = [int(staff.get("req_h_full", 0)) for staff in staff_list]
    weekday_points = [req_weekdays[i] + 2 * req_full_weekdays[i] for i in range(num_staff)]
    holiday_points = [req_holidays[i] + 2 * req_full_holidays[i] for i in range(num_staff)]
    weekdays = [day for day in range(num_days) if day + 1 not in holidays_1based]
    holidays = [day for day in range(num_days) if day + 1 in holidays_1based]
    if sum(weekday_points) != len(weekdays) * 2:
        return jsonify({"success": False, "errors": [f"\u4e00\u822c\u75c5\u623f\u5e73\u65e5\u9ede\u6578\u7e3d\u548c ({sum(weekday_points)}) \u9808\u7b49\u65bc\u672c\u6708\u5e73\u65e5\u7e3d\u9ede\u6578 ({len(weekdays) * 2}\uff1b9F\u30016F \u5404\u4e00\u4eba)\u3002"]})
    if sum(holiday_points) != len(holidays) * 2:
        return jsonify({"success": False, "errors": [f"\u4e00\u822c\u75c5\u623f\u5047\u65e5\u9ede\u6578\u7e3d\u548c ({sum(holiday_points)}) \u9808\u7b49\u65bc\u672c\u6708\u5047\u65e5\u7e3d\u9ede\u6578 ({len(holidays) * 2}\uff1b9F\u30016F \u5404\u4e00\u4eba)\u3002"]})

    model = cp_model.CpModel()
    x = {(i, d, area): model.NewBoolVar(f"ward_{i}_{d}_{area}")
         for i in range(num_staff) for d in range(num_days) for area in range(2)}
    worked = {(i, d): model.NewBoolVar(f"ward_worked_{i}_{d}")
              for i in range(num_staff) for d in range(num_days)}
    full = {(i, d): model.NewBoolVar(f"ward_full_{i}_{d}")
            for i in range(num_staff) for d in range(num_days)}

    for d in range(num_days):
        for area in range(2):
            model.Add(sum(x[i, d, area] for i in range(num_staff)) == 1)
        for i in range(num_staff):
            model.Add(sum(x[i, d, area] for area in range(2)) == worked[i, d] + full[i, d])
            model.Add(full[i, d] <= worked[i, d])

    for i, staff in enumerate(staff_list):
        model.Add(sum(worked[i, d] - full[i, d] for d in weekdays) == req_weekdays[i])
        model.Add(sum(worked[i, d] - full[i, d] for d in holidays) == req_holidays[i])
        model.Add(sum(full[i, d] for d in weekdays) == req_full_weekdays[i])
        model.Add(sum(full[i, d] for d in holidays) == req_full_holidays[i])
        for d in staff.get("day_off", []):
            model.Add(worked[i, int(d) - 1] == 0)
        for d in staff.get("fixed_shifts", []):
            model.Add(worked[i, int(d) - 1] == 1)
        for d in range(num_days - 1):
            model.Add(worked[i, d] + worked[i, d + 1] <= 1)

    for d in range(num_days):
        fixed_staff = [i for i, staff in enumerate(staff_list) if d + 1 in staff.get("fixed_shifts", [])]
        if len(fixed_staff) > 2:
            return jsonify({"success": False, "errors": [f"{month}/{d + 1:02d} \u6307\u5b9a\u503c\u73ed\u8d85\u904e\u5169\u4eba\uff0c9F \u8207 6F \u6bcf\u5340\u5404\u9700\u4e00\u4eba\u3002"]})
        # Each person can only be fixed to one floor on a given day.

    for i, staff in enumerate(staff_list):
        if staff.get("prev_m1") and num_days:
            model.Add(worked[i, 0] == 0)

    qods = {i: [] for i in range(num_staff)}
    for i in range(num_staff):
        for d in range(num_days - 2):
            qod = model.NewBoolVar(f"ward_qod_{i}_{d}")
            model.Add(worked[i, d] + worked[i, d + 2] - 1 <= qod)
            qods[i].append(qod)
        if staff_list[i].get("prev_m1") and num_days > 1:
            qods[i].append(worked[i, 1])
        if staff_list[i].get("prev_m2") and num_days:
            qods[i].append(worked[i, 0])

    max_qod = model.NewIntVar(0, num_days, "ward_max_qod")
    for i in range(num_staff):
        model.Add(sum(qods[i]) <= max_qod)
    all_qods = [qod for values in qods.values() for qod in values]

    min_diff = int(data.get("min_diff_days", 2))
    for previous in data.get("excluded_schedules", []):
        if len(previous) == num_days * 2:
            model.Add(sum(x[int(previous[d * 2 + area]), d, area]
                          for d in range(num_days) for area in range(2))
                      <= num_days * 2 - min_diff)

    saturdays, sundays = weekend_balance_days(year, month, num_days, holidays_1based)
    weekend_imbalance = []
    for i in range(num_staff):
        sat_points = sum(worked[i, d] + full[i, d] for d in saturdays)
        sun_points = sum(worked[i, d] + full[i, d] for d in sundays)
        difference = model.NewIntVar(0, num_days * 2, f"ward_weekend_imbalance_{i}")
        model.AddAbsEquality(difference, sat_points - sun_points)
        weekend_imbalance.append(difference)
    weekend_priority = num_staff * num_days * 2 + 1
    model.Minimize(weekend_priority * (10 * max_qod + sum(all_qods)) + sum(weekend_imbalance))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 10.0
    solver.parameters.random_seed = seed
    solver.parameters.randomize_search = True
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return jsonify({"success": False, "errors": ["\u4e00\u822c\u75c5\u623f\u7121\u6cd5\u6392\u51fa\u7b26\u5408\u9650\u5236\u7684\u73ed\u8868\uff0c\u8acb\u6aa2\u67e5\u4eba\u54e1\u984d\u5ea6\u3001\u9810\u4f11\u8207\u6307\u5b9a\u503c\u73ed\u3002"]})

    schedule = []
    assignment_indices = []
    for d in range(num_days):
        area_staff = []
        for area in range(2):
            idx = next(i for i in range(num_staff) if solver.Value(x[i, d, area]))
            area_staff.append(names[idx])
            assignment_indices.append(idx)
        schedule.append({"day": d + 1, "is_holiday": d + 1 in holidays_1based,
                         "staff_9f": area_staff[0], "staff_6f": area_staff[1]})

    stats = []
    for i in range(num_staff):
        stats.append({
            "name": names[i],
            "weekday_count": sum(solver.Value(x[i, d, area]) for d in weekdays for area in range(2)),
            "holiday_count": sum(solver.Value(x[i, d, area]) for d in holidays for area in range(2)),
            "qod_count": sum(solver.Value(qod) for qod in qods[i]),
        })
    return jsonify({"success": True, "seed": seed,
                    "total_qod": sum(item["qod_count"] for item in stats),
                    "schedule": schedule, "stats": stats,
                    "assignment_indices": assignment_indices})


@app.route("/api/solve", methods=["POST"])
def api_solve():
    data = request.json
    department = str(data.get("department", "ICU")).upper()
    if department not in ("ICU", "WARD"):
        return jsonify({"success": False, "errors": ["無效的單位"]}), 400
    month = int(data["month"])
    year = int(data.get("year", 2026))
    holidays_1based = set(data["holidays"])
    num_days = int(data["num_days"])
    staff_list = data["staff"]
    seed = int(data.get("seed", 1))

    save_roster([
        {"name": s["name"].strip(), "req_w": int(s["req_w"]), "req_h": int(s["req_h"]),
         "req_w_full": int(s.get("req_w_full", 0)), "req_h_full": int(s.get("req_h_full", 0))}
        for s in staff_list
    ], department)

    if department == "WARD":
        return solve_ward_schedule(data, staff_list)

    num_staff = len(staff_list)
    if num_staff == 0:
        return jsonify({"success": False, "errors": ["請至少加入一位人員"]})

    staff_names = [s["name"].strip() or f"人員{idx+1}" for idx, s in enumerate(staff_list)]
    req_weekdays = [int(s["req_w"]) for s in staff_list]
    req_holidays = [int(s["req_h"]) for s in staff_list]

    weekdays = [d for d in range(num_days) if (d + 1) not in holidays_1based]
    holidays = [d for d in range(num_days) if (d + 1) in holidays_1based]

    if sum(req_weekdays) != len(weekdays):
        return jsonify({
            "success": False,
            "errors": [f"平日班數總和 ({sum(req_weekdays)}) 不等於本月平日總天數 ({len(weekdays)})！"]
        })
    if sum(req_holidays) != len(holidays):
        return jsonify({
            "success": False,
            "errors": [f"假日班數總和 ({sum(req_holidays)}) 不等於本月假日總天數 ({len(holidays)})！"]
        })

    day_off_dates = {}
    fixed_shift_dates = {}
    prev_second_last_staff = None
    prev_last_staff = None
    assigned_day_owner = {}

    for i, s in enumerate(staff_list):
        if s.get("prev_m2"):
            prev_second_last_staff = i
        if s.get("prev_m1"):
            prev_last_staff = i

        offs = s.get("day_off", [])
        fixeds = s.get("fixed_shifts", [])
        day_off_dates[i] = offs
        fixed_shift_dates[i] = fixeds

        fw_cnt = sum(1 for d in fixeds if d not in holidays_1based)
        fh_cnt = sum(1 for d in fixeds if d in holidays_1based)
        if fw_cnt > req_weekdays[i]:
            return jsonify({"success": False, "errors": [f"{staff_names[i]} 指定了 {fw_cnt} 個平日班，超過平日額度 ({req_weekdays[i]})"]})
        if fh_cnt > req_holidays[i]:
            return jsonify({"success": False, "errors": [f"{staff_names[i]} 指定了 {fh_cnt} 個假日班，超過假日額度 ({req_holidays[i]})"]})

        for d in fixeds:
            if d in assigned_day_owner:
                owner = staff_names[assigned_day_owner[d]]
                return jsonify({"success": False, "errors": [f"{month}/{d:02d} 同時被指定給 {owner} 與 {staff_names[i]}"]})
            assigned_day_owner[d] = i

    model = cp_model.CpModel()
    X = {(i, d): model.NewBoolVar(f"x_{i}_{d}") for i in range(num_staff) for d in range(num_days)}

    for d in range(num_days):
        model.Add(sum(X[i, d] for i in range(num_staff)) == 1)

    for i in range(num_staff):
        model.Add(sum(X[i, d] for d in weekdays) == req_weekdays[i])
        model.Add(sum(X[i, d] for d in holidays) == req_holidays[i])

    for i, fixeds in fixed_shift_dates.items():
        for d in fixeds:
            model.Add(X[i, d - 1] == 1)

    for i, offs in day_off_dates.items():
        for d in offs:
            model.Add(X[i, d - 1] == 0)

    for i in range(num_staff):
        for d in range(num_days - 1):
            model.Add(X[i, d] + X[i, d + 1] <= 1)

    staff_qods = {i: [] for i in range(num_staff)}
    for i in range(num_staff):
        for d in range(num_days - 2):
            is_qod = model.NewBoolVar(f"qod_{i}_{d}")
            model.Add(X[i, d] + X[i, d + 2] - 1 <= is_qod)
            staff_qods[i].append(is_qod)

    if prev_last_staff is not None:
        model.Add(X[prev_last_staff, 0] == 0)
        staff_qods[prev_last_staff].append(X[prev_last_staff, 1])

    if prev_second_last_staff is not None:
        staff_qods[prev_second_last_staff].append(X[prev_second_last_staff, 0])

    max_qod = model.NewIntVar(0, num_days, "max_qod")
    for i in range(num_staff):
        model.Add(sum(staff_qods[i]) <= max_qod)

    all_qods = [q for i in range(num_staff) for q in staff_qods[i]]

    excluded_schedules = data.get("excluded_schedules", [])
    min_diff_days = int(data.get("min_diff_days", 2))  # 強制新班表至少要跟舊班表有 2 天以上不同

    for past_assign in excluded_schedules:
        if len(past_assign) == num_days:
            # 計算新班表與這張舊班表「排到同一人」的天數總和，限制它不能超過 (總天數 - 最小差異天數)
            model.Add(
                sum(X[past_assign[d], d] for d in range(num_days)) <= num_days - min_diff_days
            )
    



    saturdays, sundays = weekend_balance_days(year, month, num_days, holidays_1based)
    weekend_imbalance = []
    for i in range(num_staff):
        sat_count = sum(X[i, d] for d in saturdays)
        sun_count = sum(X[i, d] for d in sundays)
        difference = model.NewIntVar(0, num_days, f"weekend_imbalance_{i}")
        model.AddAbsEquality(difference, sat_count - sun_count)
        weekend_imbalance.append(difference)
    weekend_priority = (num_staff + 10) * num_days + 1
    model.Minimize(weekend_priority * (10 * max_qod + sum(all_qods)) + sum(weekend_imbalance))



    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 10.0
    solver.parameters.random_seed = seed
    solver.parameters.randomize_search = True
    status = solver.Solve(model)

    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        schedule = []
        for d in range(num_days):
            assigned_name = ""
            for i in range(num_staff):
                if solver.Value(X[i, d]) == 1:
                    assigned_name = staff_names[i]
                    break
            schedule.append({
                "day": d + 1,
                "is_holiday": (d + 1) in holidays_1based,
                "staff": assigned_name
            })

        stats = []
        for i in range(num_staff):
            w_cnt = sum(int(solver.Value(X[i, d])) for d in weekdays)
            h_cnt = sum(int(solver.Value(X[i, d])) for d in holidays)
            q_cnt = sum(int(solver.Value(q)) for q in staff_qods[i])
            stats.append({
                "name": staff_names[i],
                "weekday_count": w_cnt,
                "holiday_count": h_cnt,
                "qod_count": q_cnt
            })
        assignment_indices = []
        for d in range(num_days):
            for i in range(num_staff):
                if solver.Value(X[i, d]) == 1:
                    assignment_indices.append(i)
                    break

        return jsonify({
            "success": True,
            "seed": seed,
            "total_qod": sum(s["qod_count"] for s in stats),
            "schedule": schedule,
            "stats": stats,
            "assignment_indices": assignment_indices,
        })

    elif status == cp_model.INFEASIBLE:
        conflicts = diagnose_infeasibility(
            month, staff_names, num_days, weekdays, holidays,
            req_weekdays, req_holidays, day_off_dates, fixed_shift_dates,
            prev_second_last_staff, prev_last_staff
        )
        return jsonify({"success": False, "errors": conflicts})
    else:
        return jsonify({"success": False, "errors": [f"求解超時或異常 ({solver.StatusName(status)})"]})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
