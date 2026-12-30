#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy「派猫猫旅行」自动脚本（与 workbuddy_checkin.py 共用同一份凭据解析）

状态机（与服务端状态对齐，天然幂等）：
  * arrived   → 先 POST /travel/claim 领奖励，再重新查询状态
  * idle      → 且 daily_limit_reached=false 时 POST /travel/depart 派出
  * traveling → 本轮跳过，只报告剩余时间
  * 其他/失败 → 只报告，不改签到主流程的成败

接口（base: https://<domain>，不带 /v2）：
  GET  /activity/growth/buddy/travel/status
  GET  /activity/growth/buddy/travel/config
  POST /activity/growth/buddy/travel/claim   body: {record_id} / {}
  POST /activity/growth/buddy/travel/depart  body: {location_id, buddy_id} / {location_id} / {}
  GET  /activity/growth/buddy/info           → buddy.instance_id

用法：
  python workbuddy_travel.py [--check-only] [--location <id或code>]
  python workbuddy_travel.py --summary travel_result.json   # 输出 Step Summary 用 Markdown
"""

import argparse
import datetime
import json
import os
import random
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from workbuddy_checkin import resolve_credential  # noqa: E402

TRAVEL_PREFIX = "/activity/growth/buddy/travel"
BUDDY_INFO = "/activity/growth/buddy/info"
TRAVEL_DOMAIN = os.environ.get("WB_TRAVEL_DOMAIN") or "www.workbuddy.cn"
UA = "WorkBuddy-Checkin-Script/2.1"
HTTP_TIMEOUT = 30

STATE_LABEL = {"idle": "在家", "traveling": "旅行中", "arrived": "已到家待领奖"}


def _request(base, method, path, token, payload=None):
    data = None
    if method != "GET":
        data = json.dumps(payload if payload is not None else {}).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", "Bearer %s" % token)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", UA)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(body)
            except json.JSONDecodeError:
                return resp.status, {"raw": body}
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(body)
            except json.JSONDecodeError:
                return e.code, {"raw": body}
        except Exception:
            return e.code, {"raw": ""}


def _msg(obj, text=""):
    if isinstance(obj, dict):
        return str(obj.get("msg") or obj.get("message") or obj.get("error") or "")
    return ""


def _ok(status_code, obj):
    return status_code and 200 <= status_code < 300 and isinstance(obj, dict) and obj.get("code") in (0, None, "0")


def _fmt_remain(arrive_at, now):
    try:
        remain = int(arrive_at) - int(now)
    except Exception:
        return None
    if remain <= 0:
        return "即将到达"
    minutes = remain // 60
    h, m = divmod(minutes, 60)
    return ("%d 小时 %d 分钟" % (h, m)) if h else ("%d 分钟" % m)


def _loc_name(data):
    loc = data.get("location")
    if isinstance(loc, dict):
        return loc.get("name") or loc.get("location_name") or loc.get("title") or "-"
    return str(loc) if loc else "-"


def _get_status(base, token):
    st, obj = _request(base, "GET", TRAVEL_PREFIX + "/status", token)
    if not _ok(st, obj):
        raise RuntimeError("状态查询失败：HTTP %s %s" % (st, _msg(obj)))
    data = obj.get("data")
    return data if isinstance(data, dict) else {}


def _get_locations(base, token):
    st, obj = _request(base, "GET", TRAVEL_PREFIX + "/config", token)
    if not _ok(st, obj):
        return []
    data = obj.get("data")
    items = data if isinstance(data, list) else None
    if isinstance(data, dict):
        for key in ("locations", "location_list", "list", "places", "travel_locations", "destinations"):
            if isinstance(data.get(key), list):
                items = data.get(key)
                break
    out = []
    for it in items or []:
        if isinstance(it, dict):
            lid = it.get("id", it.get("location_id", it.get("locationId")))
            if lid is not None:
                out.append({"id": lid, "code": it.get("code") or "", "name": it.get("name") or str(lid)})
    return out


def _get_buddy(base, token):
    st, obj = _request(base, "GET", BUDDY_INFO, token)
    if not _ok(st, obj):
        return {}
    data = obj.get("data") or {}
    buddy = data.get("buddy") if isinstance(data, dict) else {}
    return buddy if isinstance(buddy, dict) else {}


def _claim(base, token, record_id):
    payloads = []
    if record_id not in (None, "", 0, "0"):
        payloads += [{"record_id": record_id}, {"recordId": record_id}]
    payloads.append({})
    last = ""
    for payload in payloads:
        st, obj = _request(base, "POST", TRAVEL_PREFIX + "/claim", token, payload)
        if _ok(st, obj):
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            return True, data, ""
        msg = _msg(obj)
        last = "HTTP %s %s" % (st, msg or "")
        if any(k in msg for k in ("已领取", "已领过", "already", "重复")):
            return True, {}, "already"
        if any(k in msg for k in ("上限", "limit")):
            break
    return False, {}, last


def _depart(base, token, location_id, buddy_id):
    attempts = []
    if location_id is not None and buddy_id is not None:
        attempts.append({"location_id": location_id, "buddy_id": buddy_id})
    if location_id is not None:
        attempts.append({"location_id": location_id})
        attempts.append({"locationId": location_id})
        attempts.append({"location": location_id})
    attempts.append({})
    seen, uniq = set(), []
    for a in attempts:
        k = json.dumps(a, sort_keys=True)
        if k not in seen:
            seen.add(k)
            uniq.append(a)
    last = ""
    for payload in uniq:
        st, obj = _request(base, "POST", TRAVEL_PREFIX + "/depart", token, payload)
        if _ok(st, obj):
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            return True, data, ""
        msg = _msg(obj)
        last = "HTTP %s %s" % (st, msg or "")
        if any(k in msg for k in ("上限", "limit", "已派出", "旅行中", "traveling", "每日", "已用完")):
            break
    return False, {}, last


def _pick_credit(claim_data, status_data):
    for src in (claim_data, status_data):
        if isinstance(src, dict):
            for k in ("reward_credit", "credit", "reward", "credits"):
                if src.get(k) is not None:
                    return src.get(k)
    return None


def run(check_only=False, prefer_location=None):
    res = {"status": "ok", "action": "skip_check_only", "msg": "", "state": None,
           "state_before": None, "state_after": None, "location": None, "credit": None,
           "arrive_at": None, "remaining": None, "detail": {}}
    result_holder = {"detail": {}}
    token, domain, err = resolve_credential(result_holder)
    if err:
        res.update(status="error", action="failed", msg="凭据解析失败：%s" % err)
        return res
    res["detail"]["credential"] = result_holder["detail"].get("credential")
    base = "https://%s" % (os.environ.get("WB_TRAVEL_DOMAIN") or TRAVEL_DOMAIN)

    try:
        data = _get_status(base, token)
    except Exception as e:
        res.update(status="error", action="failed", msg=str(e))
        return res

    state = str(data.get("state") or "").lower()
    limit = bool(data.get("daily_limit_reached", data.get("dailyLimitReached")))
    loc = _loc_name(data)
    arrive_at = data.get("arrive_at", data.get("arriveAt"))
    res.update(state=state, state_before=state, state_after=state, location=loc,
               arrive_at=arrive_at, daily_limit_reached=limit)
    if state == "traveling" and arrive_at:
        res["remaining"] = _fmt_remain(arrive_at, data.get("server_now"))

    if check_only:
        res.update(action="skip_check_only", msg="只读查询：猫猫当前「%s」（%s）%s" % (
            STATE_LABEL.get(state, state or "未知"), loc,
            ("，预计剩余 " + res["remaining"]) if res["remaining"] else ""))
        return res

    claimed = False
    if state == "arrived":
        rid = data.get("record_id", data.get("recordId"))
        ok, cdata, cerr = _claim(base, token, rid)
        if not ok:
            res.update(status="error", action="failed", msg="领取旅行奖励失败：%s" % cerr)
            return res
        credit = _pick_credit(cdata, data)
        res["credit"] = credit
        claimed = True
        try:
            data = _get_status(base, token)
            state = str(data.get("state") or "").lower()
            limit = bool(data.get("daily_limit_reached", data.get("dailyLimitReached")))
            if state != "idle":
                loc = _loc_name(data)
            arrive_at = data.get("arrive_at", data.get("arriveAt"))
            res.update(state=state, state_after=state, location=loc, arrive_at=arrive_at,
                       daily_limit_reached=limit)
        except Exception:
            state = "idle"

    if state == "traveling":
        remain = _fmt_remain(data.get("arrive_at"), data.get("server_now")) or res.get("remaining")
        res["remaining"] = remain
        res.update(action="claimed" if claimed else "traveling",
                   msg=("奖励已领取（+%s 积分）；" % res["credit"] if claimed else "") +
                       "猫猫正在「%s」旅行，预计剩余 %s" % (loc, remain or "未知"))
        res["status"] = "ok"
        return res

    if limit:
        res.update(action="claimed" if claimed else "limit",
                   msg=("旅行奖励已领取（+%s 积分）；" % res["credit"] if claimed else "") +
                       "今日旅行次数已达上限，明天再派")
        return res

    if state not in ("idle", "", "none"):
        res.update(action="skip", msg="猫猫当前状态「%s」，本轮不操作" % state)
        return res

    # idle → 派出
    locations = _get_locations(base, token)
    chosen = None
    if prefer_location is not None:
        for it in locations:
            if str(it["id"]) == str(prefer_location) or str(it.get("code")) == str(prefer_location):
                chosen = it
                break
        if chosen is None:
            chosen = {"id": prefer_location, "name": str(prefer_location)}
    elif locations:
        chosen = random.choice(locations)
    else:
        chosen = {"id": None, "name": "随机地点"}

    buddy = _get_buddy(base, token)
    buddy_id = buddy.get("instance_id") or data.get("buddy_id")
    ok, ddata, derr = _depart(base, token, chosen["id"], buddy_id)
    if not ok:
        res.update(status="error" if not claimed else "ok",
                   action="claimed" if claimed else "failed",
                   msg=("奖励已领取；" if claimed else "") + "派出旅行失败：%s" % derr)
        return res
    arr = ddata.get("arrive_at", ddata.get("arriveAt")) if isinstance(ddata, dict) else None
    res.update(action="claimed_and_departed" if claimed else "departed",
               state_after="traveling", location=chosen["name"], arrive_at=arr,
               msg=("旅行奖励已领取（+%s 积分）；" % res["credit"] if claimed else "") +
                   "已派出%s去「%s」旅行" % (
                       ("「%s」" % buddy.get("name")) if buddy.get("name") else "猫猫", chosen["name"]))
    return res


def build_summary(data):
    lines = ["", "## 派猫猫旅行", "", "| 项目 | 值 |", "|---|---|"]
    action_label = {
        "departed": "🚀 已派出旅行", "claimed_and_departed": "🎁 已领奖并再次派出",
        "claimed": "🎁 已领取旅行奖励", "traveling": "🚄 旅行中（本轮跳过）",
        "limit": "⏭️ 今日已达上限", "skip_check_only": "🔍 仅查询",
        "skip": "⏭️ 跳过", "failed": "❌ 旅行操作失败",
    }
    lines.append("| 结果 | %s |" % ("成功" if data.get("status") == "ok" else "异常"))
    lines.append("| 动作 | %s |" % action_label.get(data.get("action"), data.get("action") or "-"))
    if data.get("state_before") or data.get("state"):
        st = data.get("state_before") or data.get("state")
        lines.append("| 当前状态 | %s |" % STATE_LABEL.get(st, st))
    if data.get("location"):
        lines.append("| 地点 | %s |" % data.get("location"))
    if data.get("credit") is not None:
        lines.append("| 旅行奖励 | +%s 积分 |" % data.get("credit"))
    if data.get("remaining"):
        lines.append("| 预计剩余 | %s |" % data.get("remaining"))
    if data.get("msg"):
        lines.append("| 说明 | %s |" % data.get("msg"))
    lines.append("")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--location", default=None)
    ap.add_argument("--summary", default=None, help="读取该结果 JSON 并输出 Markdown 摘要")
    args = ap.parse_args()

    if args.summary:
        p = args.summary
        if os.path.isfile(p):
            try:
                data = json.load(open(p, "r", encoding="utf-8"))
                sys.stdout.write(build_summary(data))
            except Exception as e:
                sys.stdout.write("\n## 派猫猫旅行\n\n（结果解析失败：%s）\n" % e)
        return

    try:
        res = run(check_only=args.check_only, prefer_location=args.location)
    except Exception as e:  # 兜底：任何异常都不影响签到主流程
        res = {"status": "error", "action": "failed", "msg": "脚本未捕获异常: %s" % e}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res.get("status") == "ok" else 1)


if __name__ == "__main__":
    main()