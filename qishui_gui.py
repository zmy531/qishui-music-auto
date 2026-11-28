# -*- coding: utf-8 -*-
"""
汽水音乐自动化本地部署 — 可视化控制台
======================================
复用 qishui_auto.py 的全部逻辑（截图 / OCR / 点击优先级 / ROI 防误点），
外面套一层本地网页界面：浏览器打开就能开始、停止、看实时画面、看日志、记免费听天数。

启动：双击 控制台.bat，或 python qishui_gui.py
只用标准库 + 已装好的 cv2/numpy，不引入任何新依赖。
"""
import atexit
import json
import os
import re
import socket
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import qishui_auto as q  # noqa: E402
import ios_wda  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PORT = int(os.environ.get("QISHUI_PORT") or 8788)
PREVIEW_WIDTH = 720
JPEG_QUALITY = 76
MAX_LOG = 400
VIP_FILE = os.path.join(BASE_DIR, "vip_state.json")
STATS_FILE = os.path.join(BASE_DIR, "stats_state.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")
AVATAR_PATH = os.path.join(BASE_DIR, "assets", "avatar.png")
MAX_CURVE = 120



# ============================ 状态 ============================
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.logs = []
        self.running = False
        self.stop_flag = threading.Event()
        self.clicks = 0
        self.rounds = 0
        self.start_ts = None
        self.frame = None
        self.frame_ts = 0.0
        self.device = {"connected": False, "model": "", "w": 0, "h": 0, "android": ""}
        self.device_ts = 0.0
        self.vip = {"start_days": 0, "per": 3, "cap": 30, "total": 0, "real_days": -1}
        self.real_ts = 0.0
        self.wda_prompt = False
        # ── 统计（会话内 + 历史持久化）──
        self.stat = {"session_start": None, "clicks": 0, "rounds": 0,
                     "errors": 0, "round_secs": [], "last_round_ts": None}
        self.stat_h = {"sessions": 0, "total_rounds": 0, "total_clicks": 0,
                       "total_errors": 0, "total_seconds": 0, "best_days": 0}
        self.day_curve = []          # [{"t": epoch, "days": n}]
        self.day_src = {"home": -1, "home_ts": 0.0,
                        "reward": -1, "reward_ts": 0.0}
        self.log_file = None

    def log(self, text, level="info"):
        ts = datetime.now().strftime("%H:%M:%S")
        line = text.rstrip("\n")
        with self.lock:
            self.logs.append((ts, level, line))
            if len(self.logs) > MAX_LOG:
                del self.logs[: len(self.logs) - MAX_LOG]
            self._write_log_file(ts, level, line)

    def _write_log_file(self, ts, level, line):
        if not self.log_file:
            return
        try:
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] [{level}] {line}\n")
        except Exception:
            pass

    def open_log_file(self):
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            name = datetime.now().strftime("run_%Y%m%d_%H%M%S.log")
            self.log_file = os.path.join(LOG_DIR, name)
            with open(self.log_file, "w", encoding="utf-8") as f:
                f.write(f"# 汽水音乐自动化 会话日志  {datetime.now():%Y-%m-%d %H:%M:%S}\n")
        except Exception:
            self.log_file = None

    def close_log_file(self):
        self.log_file = None

    def snapshot_logs(self, since=0):
        with self.lock:
            return len(self.logs), self.logs[since:]


S = State()
WDA = ios_wda.get_manager()
WDA.set_log_sink(lambda text, level="info": S.log(text, level))
atexit.register(WDA.shutdown)


def _release_frame_cache():
    """程序退出时释放预览帧内存缓存，并清理调试截图磁盘缓存。"""
    try:
        S.frame = None
        S.frame_ts = 0.0
    except Exception:
        pass
    try:
        d = getattr(q, "DEBUG_DIR", "")
        if d and os.path.isdir(d):
            for f in os.listdir(d):
                if f.lower().endswith(".png"):
                    try:
                        os.remove(os.path.join(d, f))
                    except Exception:
                        pass
    except Exception:
        pass


atexit.register(_release_frame_cache)


def load_vip():
    try:
        with open(VIP_FILE, encoding="utf-8") as f:
            d = json.load(f)
        for k in ("start_days", "per", "cap", "total", "real_days"):
            if k in d:
                S.vip[k] = int(d[k])
    except Exception:
        pass


def save_vip():
    try:
        with open(VIP_FILE, "w", encoding="utf-8") as f:
            json.dump(S.vip, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ============================ 统计采集与持久化 ============================
def load_stats():
    try:
        with open(STATS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        for k in ("sessions", "total_rounds", "total_clicks", "total_errors",
                  "total_seconds", "best_days"):
            if k in d.get("history", {}):
                S.stat_h[k] = int(d["history"][k])
        curve = d.get("curve") or []
        S.day_curve = [{"t": int(x["t"]), "days": int(x["days"])}
                        for x in curve if isinstance(x, dict) and "days" in x][-MAX_CURVE:]
    except Exception:
        pass


def save_stats():
    try:
        payload = {"history": S.stat_h, "curve": S.day_curve[-MAX_CURVE:]}
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def record_round():
    """看完一条激励视频：记本轮耗时，更新条数。"""
    now = time.time()
    S.stat["rounds"] += 1
    if S.stat["last_round_ts"]:
        secs = now - S.stat["last_round_ts"]
        if 0 < secs < 1800:
            S.stat["round_secs"].append(round(secs, 1))
            if len(S.stat["round_secs"]) > 200:
                S.stat["round_secs"].pop(0)
    S.stat["last_round_ts"] = now


def record_error():
    S.stat["errors"] += 1


def push_day_curve(days):
    if days is None or days < 0:
        return
    now = time.time()
    last = S.day_curve[-1] if S.day_curve else None
    if last and last["days"] == int(days) and now - last["t"] < 30:
        return
    S.day_curve.append({"t": int(now), "days": int(days)})
    if len(S.day_curve) > MAX_CURVE:
        S.day_curve.pop(0)


def session_seconds():
    if S.stat["session_start"]:
        return int(time.time() - S.stat["session_start"])
    return 0


def stats_summary():
    """汇总会话内 + 历史数据，供前端看板渲染。"""
    h = S.stat_h
    rounds = S.stat["rounds"]
    clicks = S.stat["clicks"]
    errors = S.stat["errors"]
    total_rounds = h["total_rounds"] + rounds
    total_clicks = h["total_clicks"] + clicks
    total_errors = h["total_errors"] + errors
    done = rounds + h["total_rounds"]
    fail = errors + h["total_errors"]
    success = round(100 * done / (done + fail)) if (done + fail) > 0 else 100
    secs = S.stat["round_secs"]
    avg_sec = round(sum(secs) / len(secs), 1) if secs else 0.0
    online = h["total_seconds"] + session_seconds()
    real = int(S.vip.get("real_days", -1))
    best = max(h["best_days"], real if real >= 0 else 0)
    return {
        "session": {"rounds": rounds, "clicks": clicks, "errors": errors,
                    "seconds": session_seconds(), "avg_sec": avg_sec,
                    "secs": S.stat["round_secs"][-30:]},
        "history": {"rounds": total_rounds, "clicks": total_clicks,
                    "errors": total_errors, "seconds": online,
                    "success": success, "best_days": best},
        "curve": S.day_curve[-30:],
    }


def merge_history_on_stop():
    """会话结束：把本次会话数据并入历史累计并落盘。"""
    h = S.stat_h
    h["sessions"] += 1
    h["total_rounds"] += S.stat["rounds"]
    h["total_clicks"] += S.stat["clicks"]
    h["total_errors"] += S.stat["errors"]
    h["total_seconds"] += session_seconds()
    real = int(S.vip.get("real_days", -1))
    if real >= 0:
        h["best_days"] = max(h["best_days"], real)
    save_stats()


def vip_days():
    """优先用手机实测天数，读不到才退回本地估算。"""
    cap = max(1, int(S.vip["cap"]))
    real = int(S.vip.get("real_days", -1))
    if real >= 0:
        return min(cap, real)
    per = max(1, int(S.vip["per"]))
    start = max(0, int(S.vip["start_days"]))
    return min(cap, start + int(S.vip["total"]) // per)


def vip_estimate():
    per = max(1, int(S.vip["per"]))
    cap = max(1, int(S.vip["cap"]))
    start = max(0, int(S.vip["start_days"]))
    return min(cap, start + int(S.vip["total"]) // per)


def cap_reached():
    """手机实测天数已经够上限了就不该再刷（用户设的上限，默认 30 天）"""
    try:
        cap = int(S.vip.get("cap", 30))
        real = int(S.vip.get("real_days", -1))
    except Exception:
        return False
    return cap > 0 and real >= 0 and real >= cap


def refresh_real_days(force=False):
    """OCR 首页「免费听N天」，把真实天数写进状态。"""
    now = time.time()
    if not force and now - S.real_ts < 12.0:
        return
    S.real_ts = now
    try:
        n = q.read_free_days(fast=True)
    except Exception:
        n = None
    apply_real_days(n)


def apply_real_days(n, source="home"):
    if n is None:
        return
    try:
        n = int(n)
    except Exception:
        return
    if n < 0:
        return
    now = time.time()
    src = S.day_src
    if source == "home":
        src["home"], src["home_ts"] = n, now
    else:
        src["reward"], src["reward_ts"] = n, now
    cur = int(S.vip.get("real_days", -1))

    # 双源对照：首页胶囊（home）是权威总数；弹窗到账（reward）作兜底。
    h, r = src["home"], src["reward"]
    if h >= 0 and r >= 0 and abs(h - r) >= 2:
        S.log(f"天数两源不一致：首页 {h} 天 / 弹窗 {r} 天，保留较大值并安排复核", "dim")
        S.real_ts = 0.0  # 打破 12s 冷却，尽快重新读首页

    # 首页胶囊是权威读数，允许向下修正（旧缓存 / 串扰值）；
    # 弹窗兜底只增不减，读到更小值视为旧帧 / 灰卡串扰，不回退覆盖。
    if source != "home" and cur >= 0 and n < cur:
        return

    if n != cur:
        S.vip["real_days"] = n
        save_vip()
        push_day_curve(n)
        S.log("📱 手机实测免费听：%d 天（%s）" % (n, "首页" if source == "home" else "弹窗"), "ok")


# ============================ stdout 劫持 ============================
class Tee:
    def __init__(self, original):
        self.original = original

    def write(self, s):
        try:
            self.original.write(s)
        except Exception:
            pass
        if s and s.strip():
            S.log(s, "dim")
        return len(s)

    def flush(self):
        try:
            self.original.flush()
        except Exception:
            pass

    def __getattr__(self, item):
        return getattr(self.original, item)


# ============================ 设备 ============================
_device_key = {"v": ""}


def apply_device_info(info):
    """把 q.get_device_info() 的结果同步到全局状态，前端轮询直接可见。"""
    info = info or {}
    S.device = {
        "connected": bool(info.get("connected")),
        "ready": bool(info.get("ready", info.get("connected"))),
        "state": info.get("state") or "no_device",
        "platform": info.get("platform") or q.PLATFORM,
        "driver": info.get("driver") or "",
        "model": info.get("model") or "",
        "name": info.get("name") or info.get("model") or "",
        "device_name": info.get("device_name") or "",
        "brand": info.get("brand") or "",
        "serial": info.get("serial") or "",
        "w": int(info.get("width") or 0),
        "h": int(info.get("height") or 0),
        "physical_w": int(info.get("physical_width") or 0),
        "physical_h": int(info.get("physical_height") or 0),
        "points_w": int(info.get("points_width") or 0),
        "points_h": int(info.get("points_height") or 0),
        "density": int(info.get("density") or 0),
        "android": info.get("android") or "",
        "ios": info.get("ios") or "",
        "build": info.get("build") or "",
        "developer_mode": info.get("developer_mode"),
        "hint": info.get("hint") or "",
        "wda": info.get("wda") or q.IOS_WDA_URL,
        "bundle": info.get("bundle") or q.IOS_BUNDLE_ID,
        "needs_wda": bool(info.get("needs_wda")),
        "wda_version": info.get("wda_version") or "",
        "error": info.get("error") or "",
    }
    S.device_ts = time.time()
    if S.device["connected"]:
        q.set_screen_size(S.device["w"], S.device["h"])
    # 切换到另一台设备：清掉上一个号残留的实测天数与本次累计，避免新号显示旧天数
    new_key = "|".join([S.device.get("serial") or S.device.get("model") or "",
                        S.device.get("platform") or ""])
    if _device_key["v"] and new_key and new_key != _device_key["v"]:
        S.vip["real_days"] = -1
        S.vip["total"] = 0
        save_vip()
        S.log("已切换设备，清空上一号的天数记录", "dim")
    _device_key["v"] = new_key
    return S.device["connected"]


def detect_device(force=False):
    return apply_device_info(q.get_device_info(force=force))


# ============================ 画面 ============================
def encode_frame(img):
    h, w = img.shape[:2]
    if w > PREVIEW_WIDTH:
        s = PREVIEW_WIDTH / float(w)
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
    return buf.tobytes() if ok else None


def preview_worker():
    """空闲时尽可能连续抓帧（受限于 adb screencap 本身约 1~1.5s/张）"""
    while True:
        try:
            if not S.running and S.device.get("connected"):
                if time.time() - S.frame_ts > 0.15:
                    img = q.screenshot()
                    if img is not None:
                        jpg = encode_frame(img)
                        if jpg:
                            S.frame = jpg
                            S.frame_ts = time.time()
        except Exception:
            pass
        time.sleep(0.05)


def ocr_prewarm_worker():
    """空闲时提前加载 OCR，避免第一次点开始还要等模型初始化。"""
    time.sleep(1.2)
    try:
        if not q.ocr_available():
            return
        q.get_ocr()
        import numpy as np
        q.ocr_nodes(np.zeros((64, 64, 3), dtype=np.uint8))
        S.log("OCR 引擎已预热", "dim")
    except Exception as e:
        S.log(f"OCR 预热失败：{e}", "warn")


def days_bootstrap_worker():
    """启动后校准一次首页天数，修正上次退出时留下的旧缓存。"""
    for delay in (4.0, 8.0, 15.0, 25.0, 40.0):
        time.sleep(delay)
        if S.running:
            return
        try:
            n = q.read_free_days(fast=True)
        except Exception:
            n = None
        if n is not None:
            apply_real_days(n)
            return


# ============================ 点击计数 ============================
_orig_do_click = q.do_click


def _counting_do_click(x, y, target, label, source, screen=None):
    ok = _orig_do_click(x, y, target, label, source, screen)
    if ok:
        S.clicks += 1
        S.stat["clicks"] += 1
        if target == "领取奖励":
            S.rounds += 1
            record_round()
            before = vip_days()
            S.vip["total"] = int(S.vip["total"]) + 1
            save_vip()
            after = vip_days()
            if after != before:
                S.log(f"看完一条 → 估算 {after} 天（手机实测为准，上限 {S.vip['cap']} 天）", "ok")
    return ok


q.do_click = _counting_do_click


# ============================ 主循环 ============================
def worker():
    # 读取机型参数（GUI 保存的配置在这里生效）
    q.load_profile()
    try:
        if q.PROFILE.get("ocr_width"):
            q.OCR_MAX_WIDTH = int(q.PROFILE["ocr_width"])
    except Exception:
        pass
    if q.PLATFORM == "ios":
        info = q.get_ios_device_info(force=True)
        apply_device_info(info)
        try:
            major = int(str(S.device.get("ios") or "").split(".", 1)[0])
        except Exception:
            major = 0
        if (0 < major < 27) or S.device.get("needs_wda"):
            if not q.ios_available():
                S.log("iOS 17–26.x 需要 WebDriverAgent，正在准备兼容通道…", "info")
                ok, err = WDA.ensure_running(dict(S.device or {}))
                if not ok:
                    S.wda_prompt = True
                    S.log(err or "WDA 启动失败", "error")
                    S.running = False
                    return
                q.configure_platform("ios", ios_wda.WDA_URL, q.IOS_BUNDLE_ID)
                q.screen_cache = None
                q._ios_device_cache.update(v=None, ts=0.0)
            S.log("旧版 iPhone 兼容通道已就绪", "ok")
        elif not q.ios_available():
            S.log("iPhone USB 已连接，正在准备免签直连（首次可能需要几分钟）…", "info")
            ok, err, code = q.ios_prepare()
            if not ok and not q.ios_available():
                if code == "developer_mode":
                    S.log("请在 iPhone 打开「设置 → 隐私与安全性 → 开发者模式」，开启并重启后再点开始", "error")
                else:
                    S.log(err or "iPhone 直连准备失败", "error")
                S.running = False
                return
            q.screen_cache = None
            q._ios_device_cache.update(v=None, ts=0.0)
            S.log("iPhone 免签直连已就绪", "ok")
    if not detect_device():
        if q.PLATFORM == "ios":
            S.log(S.device.get("error") or "未检测到 iPhone，请检查 USB、解锁并信任电脑", "error")
        else:
            S.log("未检测到设备：请检查 USB 连接与「USB 调试」授权", "error")
        S.running = False
        return

    sw, sh = q.screen_size()
    S.log(f"设备已连接：{S.device.get('name') or S.device.get('model')}  {sw}x{sh}"
          f"  {'iOS ' + S.device.get('ios', '') if q.PLATFORM == 'ios' else 'Android ' + S.device.get('android', '')}", "ok")
    S.log(f"OCR 主通道已启用，缩放宽度 {q.OCR_MAX_WIDTH}", "info")

    if q.PLATFORM == "ios":
        if not q.ios_launch_app():
            S.log("汽水音乐启动失败：请确认 App 已安装、手机已解锁后重试", "error")
            S.running = False
            return
        time.sleep(1.8)
        S.log("汽水音乐已切换到前台", "dim")

    if q.MUTE_ON_START:
        q.mute_on_start()

    # 启动先复核一次首页真实天数，覆盖上一号残留 / 旧读数；仍显示到上限再精复核
    try:
        n0 = q.read_free_days(fast=True)
    except Exception:
        n0 = None
    apply_real_days(n0)
    if cap_reached():
        try:
            n0 = q.read_free_days(fast=False)
        except Exception:
            n0 = None
        apply_real_days(n0)
    else:
        S.log("启动优化：直接进入广告流程，天数在运行中校验", "dim")

    if cap_reached():
        S.log("🎉 免费听已到上限 %d 天，不用再刷了" % int(S.vip.get("cap", 30)), "ok")
        try:
            q.unmute()
        except Exception:
            pass
        S.running = False
        return

    idle = 0
    feeder_idle = 0
    feed_tries = 0
    live_fails = 0
    outside_idle = 0
    S.start_ts = time.time()
    try:
        while not S.stop_flag.is_set():
            # 息屏 / 黑屏先亮屏解锁，否则截图全黑、永远识别不到按钮
            if q.wake_if_needed():
                S.log("检测到息屏 / 黑屏，已尝试亮屏解锁", "warn")
                time.sleep(0.6)
                continue

            # 任何路径下只要手机实测天数够上限就收工
            if cap_reached():
                S.log("🎉 免费听已到上限 %d 天，自动停止挂机" % int(S.vip.get("cap", 30)), "ok")
                break

            # 直播间检测：被拖进直播间后永远等不到目标按钮，必须主动逃出
            if (q.PLATFORM != "ios" or idle >= 6) and q.in_live_room():
                S.log("检测到进入直播间，正在退出…", "warn")
                ok = q.escape_live_room()
                idle = 0
                feeder_idle = 0
                if ok:
                    live_fails = 0
                else:
                    live_fails += 1
                    time.sleep(min(15, 3 * live_fails))
                continue

            # 误入广告落地页（电商 / 下载 / 店铺插件页）：自动返回退出
            if q.in_ad_landing():
                S.log("误入广告落地页，正在返回退出…", "warn")
                q.escape_ad_landing()
                idle = 0
                feeder_idle = 0
                continue

            # 前台不在汽水音乐（桌面 / 其它 App / 系统页）：禁止对屏幕坐标点击，
            # 第三方外部 App 先按返回关闭，连续几轮仍在外面再拉起 App。
            if not q.foreground_is_app():
                outside_idle += 1
                if outside_idle < 3:
                    q.escape_external_app()
                else:
                    S.log("前台不在汽水音乐，重新拉起 App", "warn")
                    q.launch_app()
                    outside_idle = 0
                time.sleep(1.0)
                continue
            outside_idle = 0

            # 停在首页说明广告流程断了（常见：领完奖励弹「恭喜获得第N天」模态弹窗）
            if "MainActivity" in q.current_focus():
                refresh_real_days()
                if cap_reached():
                    S.log("🎉 免费听已到上限 %d 天，自动停止挂机" % int(S.vip.get("cap", 30)), "ok")
                    S.stop_flag.set()
                    break
                feeder_idle += 1
                if feeder_idle >= 1:
                    feeder_idle = 0
                    feed_tries += 1
                    if feed_tries >= 3:
                        # 奖励弹窗点不动 = App UI 线程假死，只有强杀能救
                        S.log("首页弹窗点不动（App 假死），强杀重启 App", "warn")
                        q.restart_app()
                        feed_tries = 0
                    else:
                        S.log("停在首页，接续下一条广告", "warn")
                        q.enter_next_ad()
                        apply_real_days(q.LAST_FREE_DAYS)
                time.sleep(q.POLL_INTERVAL)
                continue
            feeder_idle = 0
            feed_tries = 0

            clicked = False
            screen = q.screenshot()
            if q._screen_black(screen):
                q.wake_if_needed(screen)
                time.sleep(0.6)
                continue
            if screen is not None:
                S.frame = encode_frame(screen)
                S.frame_ts = time.time()
                try:
                    target, nodes = q.fast_scan_and_click(screen, "ocr", idle=idle)
                    try:
                        n_day = q.parse_free_days(nodes)
                        if n_day is not None:
                            apply_real_days(n_day, source="home")
                        else:
                            n_reward = q.parse_reward_days(nodes)
                            if n_reward is None:
                                n_reward = q.read_reward_days(screen)
                            apply_real_days(n_reward, source="reward")
                    except Exception:
                        pass
                    if cap_reached():
                        S.log("🎉 免费听已到上限 %d 天，自动停止挂机" % int(S.vip.get("cap", 30)), "ok")
                        S.stop_flag.set()
                        break
                    if target:
                        clicked = True
                except Exception as e:
                    record_error()
                    S.log(f"识别/点击异常：{e}", "error")

            if clicked:
                idle = 0
                time.sleep(q.CLICK_COOLDOWN)
            else:
                idle += 1
                if idle % 12 == 0:
                    S.log(f"等待中…（{idle} 轮没找到可点按钮，广告可能还在播）", "dim")
                time.sleep(q.POLL_INTERVAL)
    except Exception as e:
        record_error()
        S.log(f"运行异常：{e}", "error")
    finally:
        try:
            q.unmute()
        except Exception:
            pass
        merge_history_on_stop()
        S.running = False
        S.stop_flag.clear()
        S.log("已停止", "warn")
        S.close_log_file()


def start_run():
    if S.running:
        return {"started": False, "running": True}
    if not S.device.get("connected") and not detect_device():
        if q.PLATFORM == "ios":
            S.log(S.device.get("error") or "未检测到 iPhone，请检查 USB 连接并信任电脑", "error")
        else:
            S.log("未检测到设备：请检查 USB 连接与「USB 调试」授权", "error")
        return {"started": False, "running": False}
    if q.PLATFORM == "ios" and S.device.get("needs_wda") and not q.ios_available():
        status = WDA.status(device=dict(S.device or {}), deep=True)
        if not status.get("installed") or status.get("needs_resign"):
            S.wda_prompt = True
            message = ("WDA 签名已过期，请重新安装/续签" if status.get("needs_resign")
                       else "iOS 17–26.x 需要先安装 WDA")
            S.log(message, "warn")
            return {
                "started": False,
                "running": False,
                "needs_wda_setup": True,
                "wda": status,
            }
    S.wda_prompt = False
    S.clicks = 0
    S.rounds = 0
    S.stat = {"session_start": time.time(), "clicks": 0, "rounds": 0,
              "errors": 0, "round_secs": [], "last_round_ts": None}
    S.running = True
    S.stop_flag.clear()
    S.open_log_file()
    S.log("开始运行", "ok")
    threading.Thread(target=worker, daemon=True).start()
    return {"started": True, "running": True}


def _safe_unmute():
    for _ in range(40):
        if not S.running:
            break
        time.sleep(0.25)
    try:
        q.unmute()
    except Exception:
        pass


def stop_run():
    if not S.running:
        return
    S.stop_flag.set()
    S.log("正在停止…", "warn")
    threading.Thread(target=_safe_unmute, daemon=True).start()


# ============================ 页面 ============================
PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>汽水音乐自动化本地部署</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%237c9bff'/%3E%3Cstop offset='1' stop-color='%238b5cf6'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='64' height='64' rx='16' fill='url(%23g)'/%3E%3Ctext x='32' y='44' font-size='34' text-anchor='middle' fill='white' font-family='sans-serif'%3E%E6%B1%BD%3C/text%3E%3C/svg%3E">
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{
  font:14px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro SC","PingFang SC","Microsoft YaHei",sans-serif;
  color:#0b0d16;overflow:hidden;-webkit-font-smoothing:antialiased;
}
/* 蓝紫渐变背景 + 两团柔光 */
body::before{
  content:"";position:fixed;inset:0;z-index:-2;
  background:linear-gradient(150deg,#dfe6ff 0%,#e9e2ff 38%,#e4ecff 68%,#eee6ff 100%);
}
body::after{
  content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
  background:
    radial-gradient(620px 420px at 14% -6%, rgba(110,140,255,.42), transparent 70%),
    radial-gradient(560px 400px at 88% 4%, rgba(160,110,255,.34), transparent 72%),
    radial-gradient(680px 460px at 62% 104%, rgba(120,180,255,.28), transparent 74%);
}
.wrap{height:100%;max-width:1400px;margin:0 auto;padding:14px;
  display:grid;grid-template-columns:176px minmax(0,1fr) 336px;gap:12px}

/* 液态玻璃卡片 */
.glass{
  background:linear-gradient(160deg,rgba(255,255,255,.44),rgba(255,255,255,.24));
  border:1px solid rgba(255,255,255,.85);
  border-radius:20px;
  box-shadow:0 12px 34px rgba(70,90,160,.16), inset 0 1px 0 rgba(255,255,255,.95);
  backdrop-filter:blur(26px) saturate(180%);
  -webkit-backdrop-filter:blur(26px) saturate(180%);
}

/* ── 左列：项目名 ── */
.brand{display:flex;flex-direction:column;padding:18px 15px 15px;gap:0;min-height:0}
.brand .logo{width:34px;height:34px;border-radius:11px;display:grid;place-items:center;
  font-size:15px;font-weight:700;color:#fff;
  background:linear-gradient(150deg,#7c9bff,#8b5cf6);
  box-shadow:0 6px 16px rgba(124,110,255,.4)}
.brand h1{margin:10px 0 0;font-size:21px;line-height:1.5;font-weight:700;color:#080a12;letter-spacing:1px}
.brand .sub{margin-top:8px;font-size:11.5px;line-height:1.75;color:#4a5068}
.chip{display:flex;align-items:center;gap:7px;font-size:11.5px;color:#2a3050;
  padding:7px 9px;border-radius:11px;background:rgba(255,255,255,.38);
  border:1px solid rgba(255,255,255,.9);box-shadow:inset 0 1px 0 #fff}
.dot{width:6px;height:6px;border-radius:50%;background:#97a2c4}
.dot.on{background:#12b76a;box-shadow:0 0 8px rgba(18,183,106,.65)}
.dot.run{background:#7c9bff;box-shadow:0 0 8px rgba(124,155,255,.75);animation:pulse 1.4s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.qq{margin-top:2px;font-size:11px;letter-spacing:.4px;color:#5a6180;text-align:center;user-select:all}
body.dark .qq{color:#7d86a6}
.note{margin-top:10px;padding:8px 9px;border-radius:10px;font-size:10.5px;line-height:1.6;
  color:#7a4a12;background:rgba(255,196,92,.16);border:1px solid rgba(255,180,60,.28)}
body.dark .note{color:#e0b070;background:rgba(255,180,60,.09);border-color:rgba(255,180,60,.18)}

/* ── 中列 ── */
.main{display:flex;flex-direction:column;gap:12px;min-height:0}
.stack{display:flex;flex-direction:column;gap:12px;flex:1 1 auto;min-height:0}
.card{padding:14px 15px}
.card h2,.pv h2{margin:0 0 10px;font-size:11.5px;font-weight:700;letter-spacing:.05em;color:#3d4468}

.btnrow{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.btn{height:40px;border:0;border-radius:13px;font-size:14px;font-weight:700;color:#fff;
  cursor:pointer;transition:.18s;
  background:linear-gradient(150deg,#7c9bff,#6b7dff 45%,#8b5cf6);
  box-shadow:0 8px 22px rgba(110,110,255,.32), inset 0 1px 0 rgba(255,255,255,.45)}
.btn:hover{filter:brightness(1.05)}
.btn:disabled{opacity:.42;cursor:default;filter:none;box-shadow:none}
.btn.stop{background:linear-gradient(150deg,#ff9db0,#f2536f 48%,#d92d55);
  box-shadow:0 8px 22px rgba(242,83,111,.3), inset 0 1px 0 rgba(255,255,255,.4)}
.btn.mini{height:32px;font-size:12.5px;border-radius:11px}
.btn.ghost{background:rgba(255,255,255,.42);color:#20263f;
  box-shadow:inset 0 1px 0 #fff,0 2px 8px rgba(70,90,160,.1)}

.stats{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px}
.stat{padding:9px 10px;border-radius:13px;background:rgba(255,255,255,.40);
  border:1px solid rgba(255,255,255,.9)}
.stat .v{font-size:20px;font-weight:700;color:#080a12;line-height:1.2;font-variant-numeric:tabular-nums}
.stat .v.b{color:#4c5cf0}
.stat .k{font-size:11px;color:#4a5068;margin-top:2px}

.switch{display:flex;align-items:center;justify-content:space-between;margin-top:8px;font-size:13px}
.switch label{color:#151a2e;font-weight:600}
.tog{position:relative;width:42px;height:24px;flex:0 0 42px}
.tog input{position:absolute;inset:0;opacity:0;margin:0;cursor:pointer;z-index:2}
.tog span{position:absolute;inset:0;border-radius:999px;background:rgba(120,130,170,.32);transition:.2s}
.tog span::after{content:"";position:absolute;top:2px;left:2px;width:20px;height:20px;
  border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(20,30,70,.28);transition:.2s}
.tog input:checked + span{background:linear-gradient(150deg,#6b8cff,#8b5cf6)}
.tog input:checked + span::after{transform:translateX(18px)}

.viprow{display:flex;align-items:baseline;gap:8px;margin-top:2px}
.vipdays{font-size:38px;font-weight:800;line-height:1;letter-spacing:-1px;
  font-variant-numeric:tabular-nums;color:#0a0d18}
.vipunit{font-size:12px;color:#4a5068}
.vipcap{margin-left:auto;font-size:11.5px;color:#4a5068}
.bar{height:6px;border-radius:99px;background:rgba(120,140,200,.22);margin:10px 0 8px;overflow:hidden}
.bar i{display:block;height:100%;border-radius:99px;
  background:linear-gradient(90deg,#6b8cff,#8b5cf6);transition:width .4s}
.vipmeta{display:flex;gap:12px;font-size:11.5px;color:#4a5068;flex-wrap:wrap}
.vipmeta b{color:#0b0d16;font-weight:700}
.nums{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px}
.num{display:flex;flex-direction:column;gap:4px}
.num span{font-size:11px;color:#4a5068}
.num input,.cfgrow input,.cfgrow select{width:100%;height:30px;border-radius:10px;padding:0 8px;font-size:12.5px;
  color:#0b0d16;background:rgba(255,255,255,.52);border:1px solid rgba(255,255,255,.8);outline:none;
  box-shadow:inset 0 1px 2px rgba(60,80,140,.06)}
.num input:focus,.cfgrow input:focus,.cfgrow select:focus{border-color:#7c9bff}

.logbox{flex:1 1 auto;min-height:110px;overflow:auto;padding:10px 12px;border-radius:15px;
  font:12px/1.85 ui-monospace,"SF Mono",Consolas,monospace;color:#20263f;
  background:rgba(255,255,255,.36);border:1px solid rgba(255,255,255,.7);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.8)}
.logbox .t{color:#7b83a0;margin-right:6px}
.ok{color:#2f49c8}.warn{color:#a06400}.error{color:#c02b4e}
.dim{color:#5b6484}.info{color:#20263f}

/* ── 右列：参数 + 画面 ── */
.pv{display:flex;flex-direction:column;gap:10px;padding:14px;min-height:0}
.cfg{display:flex;flex-direction:column;gap:7px}
.cfgrow{display:flex;align-items:center;gap:8px;font-size:12px}
.cfgrow span{flex:0 0 44px;color:#4a5068}
.cfgrow input,.cfgrow select{flex:1 1 auto}
.iosrow{display:none}
.cfg2{display:grid;grid-template-columns:1fr 1fr;gap:7px}
.cfg2 .cfgrow span{flex:0 0 30px}
.cfghint{font-size:11px;line-height:1.6;color:#5b6484}
.devmeta{padding:7px 9px;border-radius:10px;background:rgba(124,155,255,.10);
  border:1px solid rgba(124,155,255,.18);font-size:11px;line-height:1.55;color:#3d4468;
  word-break:break-all}
.cfmsg{min-height:15px;font-size:11px;line-height:1.5;color:#5b6484}
.cfmsg.ok{color:#2f49c8}
.cfmsg.error{color:#c02b4e}
.cfgbtns{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:2px}
.preview{position:relative;flex:1 1 auto;min-height:150px;border-radius:15px;overflow:hidden;
  background:linear-gradient(155deg,#f7f8fa,#eceef2);border:1px solid rgba(255,255,255,.9);
  display:grid;place-items:center;box-shadow:0 10px 26px rgba(60,80,150,.10)}
.preview img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;display:block}
.badge{position:absolute;top:8px;left:8px;z-index:2;font-size:10.5px;padding:3px 7px;
  border-radius:8px;color:#fff;background:rgba(20,24,40,.55);
  border:1px solid rgba(255,255,255,.22);backdrop-filter:blur(8px)}
.empty{font-size:12px;color:#8f97b4;text-align:center;line-height:1.8}
.hint{font-size:11px;color:#5b6484;line-height:1.6}
/* ===== 暗色主题（body.dark 时生效） ===== */
body.dark{color:#e6e8ee}
body.dark::before{background:linear-gradient(150deg,#0a0b12,#0e0b18 40%,#07080f 100%)}
body.dark::after{background:
  radial-gradient(620px 420px at 14% -6%, rgba(96,124,255,.22), transparent 70%),
  radial-gradient(560px 400px at 88% 4%, rgba(150,104,255,.18), transparent 72%),
  radial-gradient(680px 460px at 62% 104%, rgba(80,140,255,.14), transparent 74%)}
body.dark .glass{background:linear-gradient(160deg,rgba(34,36,48,.48),rgba(18,19,26,.38));
  border-color:rgba(255,255,255,.10);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.10),0 14px 36px rgba(0,0,0,.5)}
body.dark .brand h1{color:#f4f6fb}
body.dark .brand .sub,body.dark .stat .k,body.dark .vipunit,body.dark .vipcap,
body.dark .vipmeta,body.dark .num span,body.dark .cfgrow span,
body.dark .cfghint,body.dark .hint,body.dark .cfmsg{color:#8a92ab}
body.dark .devmeta{background:rgba(124,155,255,.08);border-color:rgba(124,155,255,.16);color:#aeb7cf}
body.dark .cfmsg.ok{color:#8ea8ff}
body.dark .cfmsg.error{color:#ff8fa3}
body.dark .chip{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.08);color:#c3c9db;box-shadow:none}
body.dark .card h2,body.dark .pv h2{color:#8d95b0}
body.dark .stat{background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.07)}
body.dark .stat .v{color:#f2f4fa}
body.dark .stat .v.b{color:#8ea8ff}
body.dark .switch label{color:#cfd5e8}
body.dark .vipdays{color:#fff}
body.dark .vipmeta b{color:#dfe3f0}
body.dark .num input,body.dark .cfgrow input,body.dark .cfgrow select{background:rgba(255,255,255,.07);
  border-color:rgba(255,255,255,.10);color:#eef1f8;box-shadow:none}
body.dark .logbox{background:rgba(6,7,12,.42);border-color:rgba(255,255,255,.06);color:#b9c0d0;box-shadow:none}
body.dark .logbox .t{color:#666e86}
body.dark .dim{color:#8b93a6}
body.dark .info{color:#c3c9d8}
body.dark .ok{color:#7fb2ff}
body.dark .warn{color:#ffce7a}
body.dark .error{color:#ff8fa3}
body.dark .btn.ghost{background:rgba(255,255,255,.09);color:#dde2f0;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.12)}
body.dark .bar{background:rgba(255,255,255,.10)}
body.dark .preview{border-color:rgba(255,255,255,.10);box-shadow:0 12px 30px rgba(0,0,0,.45)}
.themebtn{margin:0 0 8px;height:28px;border:1px solid rgba(255,255,255,.9);border-radius:10px;
  background:rgba(255,255,255,.62);color:#20263f;font-size:11.5px;font-weight:600;cursor:pointer;
  box-shadow:inset 0 1px 0 #fff;transition:.18s}
.themebtn:hover{filter:brightness(1.04)}
body.dark .themebtn{background:rgba(255,255,255,.08);border-color:rgba(255,255,255,.12);color:#dde2f0;box-shadow:none}
.steps{margin:16px 0 0;padding:14px 0 0 16px;font-size:11.5px;line-height:1.7;color:#3d4468;border-top:1px solid rgba(120,140,200,.20);list-style:none;counter-reset:st}
.steps li{position:relative;margin-bottom:9px;padding-left:16px;counter-increment:st}
.steps li::before{content:counter(st);position:absolute;left:0;top:1px;width:13px;height:13px;border-radius:50%;background:rgba(124,155,255,.22);color:#4054c8;font-size:9px;font-weight:700;display:grid;place-items:center;line-height:1}
.steps li:last-child{margin-bottom:0}
.bottom{margin-top:auto;padding-top:14px;display:flex;flex-direction:column;gap:8px}
body.dark .steps{color:#98a0b8}
body.dark .steps{border-top-color:rgba(255,255,255,.08)}
body.dark .steps li::before{background:rgba(142,168,255,.20);color:#a9bdff}

/* ================= iOS 风格界面 ================= */
:root{
  --ios-blue:#007aff; --ios-green:#34c759; --ios-red:#ff3b30;
  --ios-orange:#ff9500; --ios-gray:#8e8e93; --ios-bg:#f2f2f7;
  --ios-card:#ffffff; --ios-fill:#f2f2f7; --ios-sep:rgba(60,60,67,.12);
}
body{
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","SF Pro Display",
    "PingFang SC","Microsoft YaHei",sans-serif;
  background:var(--ios-bg);color:#1c1c1e;overflow:hidden;
}
body::before,body::after{display:none}
.bg{position:fixed;inset:0;z-index:0;overflow:hidden;pointer-events:none;
  background:
    radial-gradient(42% 48% at 12% 4%, rgba(90,200,250,.20), transparent 72%),
    radial-gradient(38% 42% at 88% 8%, rgba(191,90,242,.16), transparent 72%),
    radial-gradient(44% 46% at 76% 96%, rgba(255,159,10,.14), transparent 72%),
    radial-gradient(38% 42% at 20% 92%, rgba(52,199,89,.12), transparent 72%),
    linear-gradient(150deg,#f6f8fd 0%,#f1f3fa 46%,#edf0f7 100%)}
.bg::before,.bg::after{content:"";position:absolute;border-radius:50%;
  filter:blur(60px);opacity:.40;will-change:transform}
.bg::before{width:52vw;height:52vw;left:-14vw;top:-22vw;
  background:radial-gradient(circle at 45% 45%,#5ac8fa,transparent 66%);
  animation:glassfloat 26s ease-in-out infinite alternate}
.bg::after{width:46vw;height:46vw;right:-10vw;bottom:-24vw;
  background:radial-gradient(circle at 50% 50%,#bf5af2,transparent 66%);
  animation:glassfloat 32s ease-in-out infinite alternate-reverse}
@keyframes glassfloat{from{transform:translate3d(-1.5%,-1%,0) scale(1.02)}
  to{transform:translate3d(2.5%,2%,0) scale(1.08)}}
@media (prefers-reduced-motion: reduce){.bg::before,.bg::after{animation:none}}
.wrap{height:100%;max-width:1560px;margin:0 auto;padding:14px;
  display:grid;grid-template-columns:204px minmax(0,1fr) 324px;
  grid-template-rows:auto auto minmax(0,1fr);gap:12px;position:relative;z-index:1}
.topbar{grid-column:1/-1;display:flex;align-items:center;gap:16px;
  padding:12px 16px;border-radius:22px}
.statusbar{grid-column:1/-1;display:flex;align-items:center;justify-content:space-between;
  gap:12px;padding:10px 14px;border-radius:18px}
.brand{grid-column:1;grid-row:3;padding:18px 16px 15px}
.main{grid-column:2;grid-row:3;min-height:0;
  display:grid;grid-template-columns:minmax(290px,.9fr) minmax(340px,1.1fr);gap:12px}
.pv{grid-column:3;grid-row:3;padding:12px;gap:8px;min-height:0;overflow-y:auto}
.glass{position:relative;
  background:
    radial-gradient(120% 100% at 0% 0%, rgba(255,255,255,.46), transparent 55%),
    linear-gradient(135deg, rgba(255,255,255,.72), rgba(255,255,255,.50) 52%,
      rgba(255,255,255,.64));
  border:1px solid rgba(255,255,255,.76);border-radius:24px;
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,.92),
    inset 0 -1px 0 rgba(255,255,255,.20),
    0 24px 55px rgba(30,50,90,.13),0 2px 8px rgba(30,50,90,.05);
  backdrop-filter:blur(30px) saturate(200%) brightness(1.04);
  -webkit-backdrop-filter:blur(30px) saturate(200%) brightness(1.04)}
.glass::after{content:"";position:absolute;left:16px;right:16px;top:0;height:1px;
  border-radius:1px;pointer-events:none;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.96),transparent)}
.topbrand{display:flex;align-items:center;gap:12px;min-width:220px}
.topbrand .logo{width:42px;height:42px;border-radius:13px;display:grid;place-items:center;
  font-size:18px;font-weight:700;color:#fff;
  background:linear-gradient(160deg,#0a84ff,#5e5ce6);
  box-shadow:0 8px 20px rgba(0,122,255,.28)}
.topbrand .logo.avatar{position:relative;overflow:hidden;padding:0;
  border:1.5px solid rgba(255,255,255,.88);
  background:linear-gradient(160deg,#ffb8d2,#ff8fb8);
  box-shadow:0 8px 20px rgba(255,105,160,.25)}
.topbrand .logo.avatar img{position:absolute;inset:0;display:block;
  width:100%;height:100%;object-fit:cover}
.topbrand-text h1{margin:0;font-size:22px;line-height:1.2;font-weight:700;
  letter-spacing:-.5px;color:#1c1c1e}
.topbrand-text .sub{margin-top:3px;font-size:11.5px;color:var(--ios-gray)}
.plat-switch{margin-left:auto;display:flex;gap:4px;padding:4px;
  border-radius:17px;border:1px solid rgba(255,255,255,.66);
  background:linear-gradient(135deg,rgba(255,255,255,.55),rgba(255,255,255,.26));
  box-shadow:inset 0 1px 0 rgba(255,255,255,.85),0 7px 20px rgba(30,50,90,.08);
  backdrop-filter:blur(18px) saturate(180%);
  -webkit-backdrop-filter:blur(18px) saturate(180%)}
.plat-btn{display:flex;align-items:center;gap:9px;padding:7px 14px 7px 8px;
  border:0;border-radius:13px;background:transparent;cursor:pointer;
  transition:background .18s,box-shadow .18s,transform .12s}
.plat-btn:active{transform:scale(.98)}
.plat-btn.active{background:linear-gradient(180deg,#fff,rgba(255,255,255,.90));
  box-shadow:0 2px 7px rgba(0,0,0,.14),inset 0 1px 0 #fff}
.plat-ico{width:30px;height:30px;border-radius:10px;display:grid;place-items:center;
  background:#e5e5ea;color:#3a3a3c;font-size:15px;font-weight:800;line-height:1}
.plat-ico svg{width:17px;height:17px;display:block}
.plat-btn.active .plat-ico{background:var(--ios-blue);color:#fff}
.plat-btn[data-platform="android"] .plat-ico{
  background:#e9f8ee;color:#3ddc84;
  box-shadow:inset 0 0 0 1px rgba(52,199,89,.10)}
.plat-btn[data-platform="android"] .plat-ico svg{width:19px;height:19px}
.plat-btn[data-platform="android"].active .plat-ico{
  background:#e1f7e9;color:#20bb59;
  box-shadow:inset 0 0 0 1px rgba(52,199,89,.18),0 2px 7px rgba(52,199,89,.16)}
.plat-txt{display:flex;flex-direction:column;align-items:flex-start;line-height:1.15}
.plat-txt b{font-size:13px;color:#1c1c1e}
.plat-txt small{font-size:10px;color:var(--ios-gray);margin-top:2px}
.themebtn{margin:0;height:34px;padding:0 14px;border-radius:999px;
  border:1px solid rgba(0,0,0,.08);background:rgba(255,255,255,.82);
  color:#1c1c1e;font-size:12px;font-weight:600;cursor:pointer;
  box-shadow:0 1px 2px rgba(0,0,0,.04);transition:background .16s,transform .12s}
.themebtn:active{transform:scale(.97)}
.status-main{display:flex;align-items:center;gap:10px;min-width:0}
.status-text{display:flex;flex-direction:column;min-width:0}
.status-text b{font-size:14px;color:#1c1c1e;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;max-width:70vw}
.status-text small{font-size:11px;color:var(--ios-gray);margin-top:1px}
.dot{width:8px;height:8px;flex:0 0 8px;border-radius:50%;background:#c7c7cc}
.dot.on{background:var(--ios-green);box-shadow:0 0 0 4px rgba(52,199,89,.14)}
.dot.run{background:var(--ios-blue);box-shadow:0 0 0 4px rgba(0,122,255,.14);
  animation:pulse 1.4s ease-in-out infinite}
.side-title{font-size:11px;font-weight:700;letter-spacing:.1em;
  text-transform:uppercase;color:var(--ios-gray)}
.steps{margin:12px 0 0;padding:12px 0 0;border-top:1px solid var(--ios-sep);
  font-size:12px;line-height:1.65;color:#3a3a3c;list-style:none;counter-reset:st}
.steps li{position:relative;margin-bottom:10px;padding-left:23px}
.steps li::before{width:16px;height:16px;background:var(--ios-blue);color:#fff;
  font-size:9px;font-weight:700;top:1px}
.note{margin-top:12px;padding:9px 10px;border-radius:12px;font-size:10.5px;
  line-height:1.6;color:#6e6e73;background:rgba(118,118,128,.10);
  border:1px solid rgba(118,118,128,.10)}
.card h2,.pv h2{margin:0 0 10px;font-size:11px;font-weight:700;
  letter-spacing:.09em;text-transform:uppercase;color:var(--ios-gray)}
.card{padding:16px}
.stat{background:var(--ios-fill);border:0;border-radius:16px;padding:11px 12px}
.stat .v{color:#1c1c1e;font-size:24px;letter-spacing:-.5px}
.stat .v.b{color:var(--ios-blue)}
.stat .k{color:var(--ios-gray);margin-top:3px}
.switch{font-size:13px}
.switch label{color:#1c1c1e;font-weight:500}
.tog span{background:#e5e5ea}
.tog input:checked + span{background:var(--ios-green)}
.btn{height:46px;border-radius:14px;border:0;color:#fff;
  background:linear-gradient(180deg,#339dff,#007aff 58%,#0068d7);
  font-size:15px;font-weight:600;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.38),0 9px 22px rgba(0,122,255,.28);
  transition:transform .12s,filter .16s}
.btn:active{transform:scale(.985)}
.btn:disabled{opacity:.42;box-shadow:none}
.btn.stop{background:linear-gradient(180deg,#ff6f67,#ff3b30 58%,#d92d25);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.35),0 9px 22px rgba(255,59,48,.24)}
.btn.ghost{background:#e5e5ea;color:#1c1c1e;box-shadow:none}
.btn.mini{height:36px;border-radius:11px;font-size:13px;box-shadow:none}
.vipdays{color:#1c1c1e;font-size:40px;letter-spacing:-1.5px}
.vipunit,.vipcap,.vipmeta,.num span{color:var(--ios-gray)}
.vipmeta b{color:#1c1c1e}
.bar{background:#e5e5ea;height:7px}
.bar i{background:linear-gradient(90deg,#0a84ff,#5e5ce6)}
.num input,.cfgrow input,.cfgrow select{background:var(--ios-fill);border:1px solid transparent;
  border-radius:11px;height:34px;color:#1c1c1e;box-shadow:none}
.num input:focus,.cfgrow input:focus,.cfgrow select:focus{
  border-color:var(--ios-blue);background:#fff}
.cfgrow span{color:var(--ios-gray)}
.cfg2 .cfgrow span{flex:0 0 40px}
.pv .cfg{gap:6px}
.pv .cfgrow{font-size:11.5px}
.pv .cfgrow span{flex-basis:38px}
.pv .cfgrow input,.pv .cfgrow select{height:31px;font-size:12px}
.pv .cfgbtns{gap:6px}
.pv .cfghint{font-size:10.5px;line-height:1.55}
.logbox{background:var(--ios-fill);border:0;border-radius:16px;color:#3a3a3c;
  box-shadow:none;font-size:11.5px;line-height:1.8}
.logbox .t{color:#a1a1a6}
.devmeta{background:var(--ios-fill);border:0;border-radius:12px;color:#3a3a3c;
  white-space:pre-line;max-height:none;overflow:visible;font-size:10.5px;line-height:1.55}
.cfghint,.hint,.cfmsg{color:var(--ios-gray)}
.cfmsg.ok{color:var(--ios-blue)}
.cfmsg.error{color:var(--ios-red)}
.preview{background:linear-gradient(155deg,#f7f8fa,#eceef2);border:0;border-radius:24px;
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.82),0 10px 24px rgba(30,50,90,.07)}
.preview-card{display:flex;flex-direction:column;min-height:0;padding:14px;position:relative}
.preview-head{display:flex;align-items:center;justify-content:space-between;gap:10px}
.preview-head h2{margin:0;font-size:11px;font-weight:700;letter-spacing:.09em;
  text-transform:uppercase;color:var(--ios-gray)}
.preview-expand{height:28px;padding:0 11px;border:1px solid rgba(0,0,0,.07);
  border-radius:999px;background:rgba(255,255,255,.72);color:#3a3a3c;
  font-size:11px;font-weight:600;cursor:pointer}
.preview-expand:active{transform:scale(.97)}
.preview-card .preview{flex:1 1 auto;min-height:320px;margin-top:10px}
.preview-card .hint{margin-top:8px;text-align:center}
.preview-card.zoomed{position:fixed;inset:14px;z-index:75;padding:18px;
  background:linear-gradient(145deg,rgba(252,252,254,.98),rgba(235,237,241,.98));
  border-color:rgba(255,255,255,.92);box-shadow:0 40px 100px rgba(30,41,59,.26)}
.preview-card.zoomed .preview-head h2{color:#6e6e73}
.preview-card.zoomed .preview-expand{background:rgba(255,255,255,.76);
  border-color:rgba(60,60,67,.08);color:#1c1c1e}
.preview-card.zoomed .preview{min-height:0;margin-top:14px}
.preview-card.zoomed .hint{color:#6e6e73}
.badge{background:rgba(0,0,0,.55);border-color:rgba(255,255,255,.16);border-radius:10px}
.empty{color:#8e8e93}
.iosguide{display:none;margin-top:2px;padding:10px 12px;border-radius:12px;
  background:var(--ios-fill);font-size:11.5px;color:#3a3a3c}
.iosguide summary{font-weight:600;cursor:pointer;outline:none}
.iosguide ol{margin:8px 0 0;padding-left:18px;line-height:1.65}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;
  overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.chip{background:var(--ios-fill);border:0;box-shadow:none;color:#3a3a3c;
  border-radius:12px;padding:8px 10px}
.qq{color:var(--ios-gray)}

/* ================= 旧版 iPhone WDA ================= */
.wda-card{display:none;margin-top:9px;padding:11px 12px;border-radius:16px;
  background:linear-gradient(145deg,rgba(0,122,255,.09),rgba(255,255,255,.42));
  border:1px solid rgba(0,122,255,.14)}
.wda-card.show{display:block}
.wda-card-head{display:flex;align-items:center;gap:9px}
.wda-apple{width:31px;height:31px;flex:0 0 31px;border-radius:10px;display:grid;
  place-items:center;background:linear-gradient(160deg,#4b4b50,#1c1c1e);color:#fff;
  box-shadow:0 5px 12px rgba(20,20,25,.18)}
.wda-apple svg{width:17px;height:17px}
.wda-card-title{min-width:0;flex:1;display:flex;flex-direction:column;line-height:1.25}
.wda-card-title b{font-size:12.5px;color:#1c1c1e}
.wda-card-title small{margin-top:2px;font-size:10px;color:var(--ios-gray);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wda-chip{flex:0 0 auto;padding:4px 8px;border-radius:999px;background:rgba(118,118,128,.13);
  color:#6e6e73;font-size:9.5px;font-weight:700}
.wda-chip.ok{background:rgba(52,199,89,.15);color:#248a3d}
.wda-chip.warn{background:rgba(255,149,0,.15);color:#a56400}
.wda-chip.err{background:rgba(255,59,48,.13);color:#c0271f}
.wda-card-copy{margin:8px 0 0;font-size:10.5px;line-height:1.55;color:#5b6484}
.wda-card-btn{width:100%;margin-top:8px;height:32px;border:0;border-radius:10px;
  background:linear-gradient(180deg,#339dff,#007aff);color:#fff;font:inherit;
  font-size:11.5px;font-weight:700;cursor:pointer;box-shadow:0 5px 13px rgba(0,122,255,.20)}
.wda-card-btn:active{transform:scale(.985)}
.wda-card.coredevice{background:linear-gradient(145deg,rgba(52,199,89,.10),rgba(255,255,255,.44));
  border-color:rgba(52,199,89,.16)}
.wda-card.coredevice .wda-card-btn{display:none}
.wda-sheet{width:min(620px,100%)}
.wda-hero{display:flex;align-items:flex-start;gap:13px;padding:1px 28px 0 0}
.wda-hero .wda-apple{width:45px;height:45px;flex-basis:45px;border-radius:14px}
.wda-hero .wda-apple svg{width:24px;height:24px}
.wda-hero h3{margin:0;font-size:20px;letter-spacing:-.3px;color:#1c1c1e}
.wda-hero p{margin:5px 0 0;font-size:11.5px;line-height:1.65;color:#6e6e73}
.wda-warning{display:flex;gap:8px;margin-top:13px;padding:10px 11px;border-radius:12px;
  background:rgba(255,149,0,.11);border:1px solid rgba(255,149,0,.16);
  color:#7a4a12;font-size:10.8px;line-height:1.6}
.wda-warning b{font-weight:700}
.wda-steps{margin:12px 0 0;padding:0;list-style:none;display:grid;
  grid-template-columns:repeat(3,1fr);gap:7px;counter-reset:wda}
.wda-steps li{position:relative;padding:9px 9px 9px 28px;border-radius:11px;
  background:rgba(118,118,128,.08);font-size:10px;line-height:1.45;color:#3a3a3c;
  counter-increment:wda}
.wda-steps li::before{content:counter(wda);position:absolute;left:8px;top:9px;
  width:14px;height:14px;border-radius:50%;display:grid;place-items:center;
  background:rgba(0,122,255,.14);color:#0068d7;font-size:8px;font-weight:800}
.wda-status{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin-top:12px}
.wda-status .item{padding:8px 10px;border-radius:11px;background:var(--ios-fill)}
.wda-status .k{font-size:9.5px;color:var(--ios-gray)}
.wda-status .v{margin-top:2px;font-size:11px;font-weight:600;color:#1c1c1e;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wda-progress{height:5px;margin-top:12px;border-radius:99px;background:rgba(118,118,128,.14);
  overflow:hidden;display:none}
.wda-progress.show{display:block}
.wda-progress i{display:block;height:100%;width:0;border-radius:99px;
  background:linear-gradient(90deg,#0a84ff,#5e5ce6);transition:width .3s}
.wda-actions{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:12px}
.wda-actions .btn{height:39px;font-size:12px;border-radius:11px}
.wda-actions .primary{grid-column:1/-1}
.wda-log{height:132px;margin-top:11px;padding:9px 11px;overflow:auto;border-radius:12px;
  background:rgba(0,0,0,.045);border:1px solid rgba(118,118,128,.08);
  font:10px/1.7 ui-monospace,"SF Mono",Consolas,monospace;color:#4a5068}
.wda-log .dim{color:#8e8e93}.wda-log .ok{color:#248a3d}.wda-log .error{color:#c0271f}
.wda-foot{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:10px}
.wda-foot small{font-size:9.5px;line-height:1.5;color:var(--ios-gray)}
.wda-logout{border:0;background:transparent;color:#8e8e93;font-size:10px;
  text-decoration:underline;cursor:pointer;padding:2px}
body.dark .wda-card{background:linear-gradient(145deg,rgba(10,132,255,.13),rgba(44,44,46,.60));
  border-color:rgba(10,132,255,.20)}
body.dark .wda-card.coredevice{background:linear-gradient(145deg,rgba(52,199,89,.13),rgba(44,44,46,.60));
  border-color:rgba(52,199,89,.20)}
body.dark .wda-card-title b,body.dark .wda-hero h3,body.dark .wda-status .v{color:#f2f2f7}
body.dark .wda-card-copy,body.dark .wda-hero p,body.dark .wda-foot small{color:#aeaeb2}
body.dark .wda-warning{background:rgba(255,159,10,.14);border-color:rgba(255,159,10,.20);color:#ffc46b}
body.dark .wda-steps li{background:rgba(118,118,128,.16);color:#d1d1d6}
body.dark .wda-steps li::before{background:rgba(10,132,255,.20);color:#8ec5ff}
body.dark .wda-status .item{background:#2c2c2e}
body.dark .wda-log{background:rgba(0,0,0,.22);border-color:rgba(255,255,255,.06);color:#c7c7cc}

/* ================= 支持弹窗 ================= */
.modal{position:fixed;inset:0;z-index:80;display:none;align-items:center;justify-content:center;
  padding:18px;background:rgba(12,16,28,.30);
  backdrop-filter:blur(17px) saturate(130%);-webkit-backdrop-filter:blur(17px) saturate(130%)}
.modal.show{display:flex}
.sheet{width:min(480px,100%);max-height:calc(100vh - 36px);overflow:auto;position:relative;
  background:linear-gradient(145deg,rgba(255,255,255,.93),rgba(255,255,255,.76));
  border:1px solid rgba(255,255,255,.86);border-radius:28px;padding:22px 22px 18px;
  backdrop-filter:blur(40px) saturate(200%);
  -webkit-backdrop-filter:blur(40px) saturate(200%);
  box-shadow:0 40px 100px rgba(20,30,60,.28),inset 0 1px 0 rgba(255,255,255,.96);
  animation:sheetIn .26s cubic-bezier(.22,.9,.24,1)}
@keyframes sheetIn{from{opacity:0;transform:translateY(18px) scale(.98)}
  to{opacity:1;transform:translateY(0) scale(1)}}
.sheet-close{position:absolute;top:13px;right:13px;width:30px;height:30px;border:0;border-radius:50%;
  background:rgba(118,118,128,.14);color:var(--ios-gray);font-size:15px;line-height:1;
  cursor:pointer;display:grid;place-items:center;transition:background .16s}
.sheet-close:hover{background:rgba(118,118,128,.22)}

body.dark{background:#000;color:#f2f2f7}
body.dark .bg{background:
    radial-gradient(42% 48% at 12% 4%, rgba(10,132,255,.28), transparent 72%),
    radial-gradient(38% 42% at 88% 8%, rgba(191,90,242,.22), transparent 72%),
    radial-gradient(44% 46% at 76% 96%, rgba(255,159,10,.16), transparent 72%),
    radial-gradient(38% 42% at 20% 92%, rgba(52,199,89,.14), transparent 72%),
    linear-gradient(150deg,#050507 0%,#0b0b0f 52%,#07070a 100%)}
body.dark .glass{background:
    radial-gradient(120% 100% at 0% 0%, rgba(255,255,255,.09), transparent 55%),
    linear-gradient(135deg,rgba(46,46,50,.66),rgba(20,20,24,.50));
  border-color:rgba(255,255,255,.14);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.15),0 26px 60px rgba(0,0,0,.52)}
body.dark .glass::after{background:linear-gradient(90deg,transparent,
  rgba(255,255,255,.26),transparent)}
body.dark .topbrand-text h1,body.dark .status-text b,body.dark .stat .v,
body.dark .switch label,body.dark .vipdays,body.dark .vipmeta b,
body.dark .plat-txt b,body.dark .themebtn{color:#f2f2f7}
body.dark .topbrand-text .sub,body.dark .status-text small,body.dark .stat .k,
body.dark .vipunit,body.dark .vipcap,body.dark .vipmeta,body.dark .num span,
body.dark .cfgrow span,body.dark .cfghint,body.dark .hint,body.dark .cfmsg,
body.dark .side-title,body.dark .qq{color:var(--ios-gray)}
body.dark .plat-switch{background:linear-gradient(135deg,rgba(58,58,62,.58),rgba(28,28,32,.44));
  border-color:rgba(255,255,255,.12);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.14),0 7px 20px rgba(0,0,0,.35)}
body.dark .plat-btn.active{background:linear-gradient(180deg,#48484c,#333337);
  box-shadow:0 2px 7px rgba(0,0,0,.45),inset 0 1px 0 rgba(255,255,255,.16)}
body.dark .plat-ico{background:#3a3a3c;color:#fff}
body.dark .plat-btn[data-platform="android"] .plat-ico{
  background:rgba(52,199,89,.14);color:#3ddc84;
  box-shadow:inset 0 0 0 1px rgba(61,220,132,.10)}
body.dark .plat-btn[data-platform="android"].active .plat-ico{
  background:rgba(52,199,89,.22);color:#4ee58d;
  box-shadow:inset 0 0 0 1px rgba(61,220,132,.20),0 2px 8px rgba(52,199,89,.12)}
body.dark .themebtn{background:#2c2c2e;border-color:rgba(255,255,255,.08)}
body.dark .stat,body.dark .logbox,body.dark .devmeta,body.dark .iosguide,
body.dark .num input,body.dark .cfgrow input,body.dark .cfgrow select{background:#2c2c2e}
body.dark .num input,body.dark .cfgrow input,body.dark .cfgrow select{color:#f2f2f7}
body.dark .logbox{color:#d1d1d6}
body.dark .steps{color:#c7c7cc;border-top-color:var(--ios-sep)}
body.dark .note{background:rgba(118,118,128,.16);border-color:rgba(255,255,255,.06);color:#aeaeb2}
body.dark .card h2,body.dark .pv h2{color:var(--ios-gray)}
body.dark .bar{background:#3a3a3c}
body.dark .btn.ghost{background:#3a3a3c;color:#f2f2f7}
body.dark .progress,body.dark .chip{background:#2c2c2e;color:#d1d1d6}
body.dark .sheet{background:linear-gradient(145deg,rgba(46,46,50,.94),rgba(24,24,28,.88));
  border-color:rgba(255,255,255,.14);
  box-shadow:0 40px 100px rgba(0,0,0,.72),inset 0 1px 0 rgba(255,255,255,.15)}
body.dark .preview-expand{background:rgba(255,255,255,.10);
  border-color:rgba(255,255,255,.10);color:#d1d1d6}

/* ================= 三栏工作台布局 ================= */
.wrap{
  max-width:1760px;
  grid-template-columns:minmax(312px,344px) minmax(0,1fr) minmax(286px,316px);
  grid-template-areas:
    "top top top"
    "status status status"
    "rail workspace settings";
  align-items:stretch}
.topbar{grid-area:top;padding:10px 14px;border-radius:20px}
.statusbar{grid-area:status;padding:9px 13px;border-radius:18px}
.rail{grid-area:rail;display:flex;flex-direction:column;gap:10px;min-height:0;
  overflow-y:auto;overscroll-behavior:contain;padding-right:1px}
.rail::-webkit-scrollbar{width:5px}
.rail::-webkit-scrollbar-thumb{background:rgba(118,118,128,.25);border-radius:99px}
.workspace{grid-area:workspace;display:grid;grid-template-columns:minmax(340px,42%) minmax(0,1fr);
  min-height:0;padding:0;overflow:hidden}
.pv{grid-area:settings;min-height:0;overflow-y:auto;overflow-x:visible}
.rail .card{padding:12px 13px}
.rail .control-card,.rail .vip-card{flex:0 0 auto}
.rail .side-card{flex:0 0 auto;padding:12px 13px}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:10px;
  min-height:20px;margin-bottom:10px}
.panel-head h2{margin:0!important}
.panel-chip{display:inline-flex;align-items:center;gap:4px;min-height:23px;padding:0 9px;
  border-radius:999px;background:rgba(0,122,255,.10);color:var(--ios-blue);
  font-size:10.5px;font-weight:700;white-space:nowrap}
.panel-chip.soft{background:var(--ios-fill);color:var(--ios-gray);font-weight:600}
.panel-chip.soft b{color:#1c1c1e;font-weight:700}
.panel-chip.run{background:rgba(52,199,89,.13);color:#248a3d}
.control-card .btnrow{margin-top:0}
.control-card .stats{margin-top:9px}
.control-card .switch{margin-top:7px;padding:2px 1px}
.control-card .quickhelp{margin-top:10px}
.quickhelp{margin-top:10px;padding-top:9px;border-top:1px solid var(--ios-sep)}
.quickhelp summary,.config-details summary{display:flex;align-items:center;
  justify-content:space-between;gap:10px;list-style:none;cursor:pointer;
  color:#3a3a3c;font-size:11.5px;font-weight:600;outline:none;user-select:none}
.quickhelp summary::-webkit-details-marker,.config-details summary::-webkit-details-marker{display:none}
.quickhelp summary::after,.config-details summary::after{content:"";width:7px;height:7px;
  flex:0 0 7px;border-right:1.5px solid var(--ios-gray);border-bottom:1.5px solid var(--ios-gray);
  transform:rotate(45deg) translateY(-2px);transition:transform .18s}
.quickhelp[open] summary::after,.config-details[open] summary::after{
  transform:rotate(225deg) translate(-2px,-2px)}
.quickhelp .steps{margin-top:10px;padding-top:0;border-top:0}
.quickhelp .note{margin-top:8px}
.vip-card .viprow{margin-top:-1px}
.vip-card .vipdays{font-size:36px}
.vip-card .bar{margin:9px 0 7px}
.vip-card .nums{margin-top:8px}
.vip-card .num input{height:32px}
.logcard{min-width:0;min-height:0;display:flex;flex-direction:column;
  padding:0;overflow:hidden;border-left:1px solid var(--ios-sep);border-radius:0 24px 24px 0}
.loghead{height:42px;flex:0 0 42px;padding:0 16px;display:flex;align-items:center;
  justify-content:space-between;gap:12px;border-bottom:1px solid var(--ios-sep);
  color:#3a3a3c;font-size:11px;font-weight:700;letter-spacing:.07em;text-transform:uppercase}
.log-title{display:flex;align-items:center;gap:8px}
.log-live-dot{width:7px;height:7px;border-radius:50%;background:var(--ios-green);
  box-shadow:0 0 0 4px rgba(52,199,89,.12)}
.log-meta{font-size:10px;font-weight:500;letter-spacing:.15px;text-transform:none;
  color:var(--ios-gray);white-space:nowrap}
.logcard .logbox{flex:1 1 auto;min-height:0;margin:10px 12px 12px;padding:10px 12px;
  border:1px solid rgba(118,118,128,.08);border-radius:16px;
  background:rgba(255,255,255,.30);box-shadow:none;font-size:11.5px;line-height:1.9}

/* 左栏紧凑化：保证在常见窗口高度下不需要内部拖动 */
.control-card .stats{gap:6px;margin-top:8px}
.control-card .stat{padding:8px 9px;border-radius:13px}
.control-card .stat .v{font-size:22px}
.switchgrid{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin-top:7px}
.control-card .switchgrid .switch{margin-top:0;gap:6px;font-size:11.5px}
.quickhelp{margin-top:8px;padding-top:8px}
.quickhelp .steps{margin-top:7px;font-size:10.5px;line-height:1.5}
.quickhelp .steps li{margin-bottom:6px;padding-left:18px}
.quickhelp .steps li::before{width:13px;height:13px;font-size:8px}
.quickhelp .note{margin-top:6px;padding:7px 8px;font-size:9.5px;line-height:1.5}
.vip-card .vipdays{font-size:32px}
.vip-card .bar{margin:7px 0 6px}
.vip-card .vipmeta{font-size:10.5px;gap:9px}
.vip-tip{margin-top:5px;padding:5px 7px;border-radius:9px;font-size:9px;
  line-height:1.35;color:#7a5a2e;background:rgba(255,159,10,.09);
  border:1px solid rgba(255,159,10,.14)}
body.dark .vip-tip{color:#c7a574;background:rgba(255,159,10,.07);
  border-color:rgba(255,159,10,.13)}
.vip-card .nums{gap:6px;margin-top:7px}
.vip-card .num input{height:30px}

/* iOS 风格细滚动条：去掉经典上下箭头 */
.rail,.logbox,.sheet{
  scrollbar-width:thin;
  scrollbar-color:rgba(142,142,147,.38) transparent}
.rail::-webkit-scrollbar,.logbox::-webkit-scrollbar,.sheet::-webkit-scrollbar{
  width:7px;height:7px}
.rail::-webkit-scrollbar-track,.logbox::-webkit-scrollbar-track,
.sheet::-webkit-scrollbar-track{background:transparent}
.rail::-webkit-scrollbar-thumb,.logbox::-webkit-scrollbar-thumb,
.sheet::-webkit-scrollbar-thumb{
  border-radius:999px;background:rgba(142,142,147,.36);
  border:1.5px solid transparent;background-clip:padding-box}
.rail::-webkit-scrollbar-thumb:hover,.logbox::-webkit-scrollbar-thumb:hover,
.sheet::-webkit-scrollbar-thumb:hover{background:rgba(142,142,147,.58);
  background-clip:padding-box}
.rail::-webkit-scrollbar-button,.logbox::-webkit-scrollbar-button,
.sheet::-webkit-scrollbar-button{display:none;width:0;height:0}
.rail::-webkit-scrollbar-corner,.logbox::-webkit-scrollbar-corner,
.sheet::-webkit-scrollbar-corner{background:transparent}
body.dark .rail,body.dark .logbox,body.dark .sheet{
  scrollbar-color:rgba(235,235,245,.24) transparent}
body.dark .rail::-webkit-scrollbar-thumb,
body.dark .logbox::-webkit-scrollbar-thumb,
body.dark .sheet::-webkit-scrollbar-thumb{background:rgba(235,235,245,.24);
  background-clip:padding-box}
body.dark .rail::-webkit-scrollbar-thumb:hover,
body.dark .logbox::-webkit-scrollbar-thumb:hover,
body.dark .sheet::-webkit-scrollbar-thumb:hover{background:rgba(235,235,245,.36);
  background-clip:padding-box}

.preview-card{
  display:flex;flex-direction:column;min-width:0;min-height:0;padding:14px;
  overflow:hidden;border-right:1px solid var(--ios-sep);border-radius:24px 0 0 24px}
.preview-title{display:flex;align-items:center;gap:8px}
.preview-title h2{margin:0}
.preview-live-dot{width:7px;height:7px;border-radius:50%;background:#c7c7cc;
  box-shadow:0 0 0 3px rgba(199,199,204,.13);transition:.2s}
.preview-card.is-live .preview-live-dot{background:var(--ios-green);
  box-shadow:0 0 0 4px rgba(52,199,89,.14);animation:pulse 1.4s ease-in-out infinite}
.preview-card .preview{
  position:relative;flex:1 1 auto;min-height:0;margin-top:10px;
  display:grid;place-items:center;isolation:isolate;overflow:hidden;border-radius:26px;
  background:
    radial-gradient(56% 48% at 50% 102%, rgba(0,122,255,.10), transparent 72%),
    radial-gradient(42% 38% at 88% 4%, rgba(191,90,242,.08), transparent 76%),
    linear-gradient(155deg,#f8f9fb 0%,#eceef2 52%,#f4f5f7 100%);
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.92),
    inset 0 -28px 60px rgba(60,60,67,.04),0 10px 24px rgba(30,50,90,.05)}
.preview-card .preview::before{
  content:"";position:absolute;z-index:0;left:50%;bottom:-18%;width:62%;height:34%;
  transform:translateX(-50%);border-radius:50%;background:rgba(0,122,255,.10);
  filter:blur(46px);pointer-events:none}
.preview-card .preview::after{
  content:"";position:absolute;z-index:0;inset:0;pointer-events:none;opacity:.55;
  background-image:linear-gradient(rgba(60,60,67,.035) 1px,transparent 1px),
    linear-gradient(90deg,rgba(60,60,67,.035) 1px,transparent 1px);
  background-size:42px 42px;
  mask-image:linear-gradient(to bottom,transparent,#000 24%,#000 76%,transparent)}
.preview-card .preview img{
  position:absolute;z-index:1;inset:auto;left:50%;top:50%;transform:translate(-50%,-50%);
  width:auto;height:calc(100% - 30px);max-width:calc(100% - 50px);
  object-fit:contain;border-radius:27px;
  box-shadow:0 0 0 6px #f5f6f8,0 0 0 7px rgba(60,60,67,.12),
    0 24px 46px rgba(30,41,59,.18),0 5px 14px rgba(30,41,59,.10)}
.preview-card .preview .badge{z-index:3}
.preview-card .preview .empty{z-index:2;position:relative;max-width:280px;padding:18px}
.preview-card .hint{position:absolute;z-index:4;left:50%;bottom:18px;margin:0;
  transform:translateX(-50%);padding:3px 8px;border-radius:8px;white-space:nowrap;
  background:rgba(255,255,255,.72);color:#6e6e73;text-align:center;font-size:10px;
  border:1px solid rgba(60,60,67,.06);
  backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
.preview-card.zoomed .preview img{height:calc(100% - 24px);max-width:calc(100% - 26px)}

.config-panel{padding:14px;overflow-y:auto;overflow-x:hidden;overscroll-behavior:contain;min-height:0}
.config-panel::-webkit-scrollbar{width:5px}
.config-panel::-webkit-scrollbar-thumb{background:rgba(118,118,128,.25);border-radius:99px}
.config-panel .devmeta{max-height:none;margin:0 0 9px;padding:10px 11px;
  white-space:pre-line;font-size:10.5px;line-height:1.62;border-radius:13px}
.config-actions{display:grid;grid-template-columns:1.08fr .92fr;gap:7px;margin:0}
.config-actions .btn.mini{height:35px;font-size:11.5px}
.config-panel .cfmsg{min-height:17px;margin-top:5px;font-size:10.5px}
.config-panel .cfghint{margin-top:2px;font-size:10.5px;line-height:1.55}
.config-panel .cfg{margin-top:10px;padding-top:10px;border-top:1px solid var(--ios-sep)}

body.dark .panel-chip{background:rgba(10,132,255,.18);color:#8ec5ff}
body.dark .panel-chip.soft{background:#2c2c2e;color:var(--ios-gray)}
body.dark .panel-chip.soft b{color:#f2f2f7}
body.dark .panel-chip.run{background:rgba(52,199,89,.18);color:#7ee2a0}
body.dark .quickhelp summary,body.dark .config-details summary,
body.dark .loghead{color:#d1d1d6}
body.dark .logcard .logbox{background:rgba(0,0,0,.18);border-color:rgba(255,255,255,.05)}
body.dark .preview-card .preview{
  background:
    radial-gradient(56% 48% at 50% 102%, rgba(0,122,255,.20), transparent 72%),
    radial-gradient(42% 38% at 88% 4%, rgba(191,90,242,.15), transparent 76%),
    linear-gradient(155deg,#17181d 0%,#090a0e 52%,#101117 100%);
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.06),
    inset 0 -28px 60px rgba(0,0,0,.22),0 12px 30px rgba(0,0,0,.18)}
body.dark .preview-card .preview::before{background:rgba(0,122,255,.18)}
body.dark .preview-card .preview::after{
  opacity:.22;
  background-image:linear-gradient(rgba(255,255,255,.04) 1px,transparent 1px),
    linear-gradient(90deg,rgba(255,255,255,.04) 1px,transparent 1px)}
body.dark .preview-card .preview img{
  box-shadow:0 0 0 6px #1b1c21,0 0 0 7px rgba(255,255,255,.20),
    0 30px 58px rgba(0,0,0,.58),0 6px 18px rgba(0,0,0,.42)}
body.dark .preview-card .hint{background:rgba(0,0,0,.26);color:#a1a1a6;
  border-color:transparent}
body.dark .preview-card.zoomed{background:linear-gradient(145deg,rgba(26,27,32,.97),rgba(8,9,12,.98));
  border-color:rgba(255,255,255,.14);box-shadow:0 40px 100px rgba(0,0,0,.65)}
body.dark .preview-card.zoomed .preview-head h2{color:#d1d1d6}
body.dark .preview-card.zoomed .preview-expand{background:rgba(255,255,255,.14);
  border-color:rgba(255,255,255,.16);color:#fff}
body.dark .preview-card.zoomed .hint{color:#8e8e93}


.topbrand{min-width:0}
.topbrand-text h1{white-space:nowrap}
.status-read{height:34px;padding:0 16px;border-radius:12px;font-size:12.5px;
  white-space:nowrap;flex:0 0 auto}

@media(max-height:820px) and (min-width:1121px){
  .wrap{padding:10px;gap:9px}
  .topbar{padding:8px 12px}
  .statusbar{padding:7px 11px}
  .rail{gap:7px}
  .rail .card{padding:10px 11px}
  .panel-head{margin-bottom:7px}
  .control-card .btnrow .btn{height:40px}
  .control-card .stats{margin-top:6px;gap:5px}
  .control-card .stat{padding:7px 8px}
  .control-card .stat .v{font-size:20px}
  .control-card .switch{margin-top:3px}
  .quickhelp{margin-top:6px;padding-top:6px}
  .quickhelp summary{font-size:10.5px}
  .quickhelp .steps{font-size:9.8px;line-height:1.42}
  .quickhelp .steps li{margin-bottom:4px}
  .quickhelp .note{font-size:9px;line-height:1.4;padding:6px 7px}
  .vip-card .vipdays{font-size:28px}
  .vip-card .vipmeta{font-size:9.5px;gap:7px}
  .vip-card .num span{font-size:9.5px}
  .vip-card .num input{height:27px}
}

@media(max-height:900px) and (min-width:1121px){
  .wrap{padding:12px;gap:10px}
  .topbar{padding:8px 14px;border-radius:18px}
  .statusbar{padding:7px 13px;border-radius:16px}
  .rail{gap:8px}
  .rail .card{padding:11px 12px}
  .quickhelp .steps{font-size:10.2px;line-height:1.45}
  .quickhelp .steps li{margin-bottom:5px}
  .quickhelp .note{font-size:9.2px;line-height:1.42;padding:6px 7px}
  .vip-card .vipdays{font-size:30px}
  .vip-card .bar{margin:6px 0 5px}
  .vip-card .vipmeta{font-size:10px;gap:8px}
  .vip-card .nums{margin-top:6px}
  .vip-card .num input{height:29px}
}

@media(max-height:720px) and (min-width:1121px){
  .wrap{padding:8px;gap:7px}
  .topbar{padding:6px 10px;border-radius:18px}
  .statusbar{padding:5px 9px;border-radius:16px}
  .rail{gap:5px}
  .rail .card{padding:8px 10px}
  .panel-head{margin-bottom:5px}
  .quickhelp{margin-top:5px;padding-top:5px}
  .quickhelp .steps{font-size:9.3px;line-height:1.35}
  .quickhelp .steps li{margin-bottom:3px}
  .quickhelp .note{font-size:8.5px;line-height:1.35;padding:5px 6px}
  .vip-card .vipdays{font-size:26px}
  .vip-card .vipmeta{font-size:8.8px;gap:6px}
  .vip-card .nums{margin-top:5px}
}

@media(max-width:1280px){
  .wrap{grid-template-columns:minmax(286px,312px) minmax(0,1fr) minmax(270px,292px)}
  .vip-card .vipmeta{gap:8px}
  .config-actions{grid-template-columns:1fr 1fr}
}
@media(max-width:1120px){
  body{overflow:auto}
  .wrap{height:auto;min-height:100%;grid-template-columns:1fr;
    grid-template-areas:"top" "status" "workspace" "rail" "settings"}
  .topbar{flex-wrap:wrap}
  .plat-switch{margin-left:0;order:3;width:100%;justify-content:center}
  .statusbar{order:2}
  .status-text b{max-width:62vw}
  .workspace{min-height:70vh;grid-template-columns:minmax(300px,40%) minmax(0,1fr)}
  .rail{display:grid;grid-template-columns:1fr 1fr;overflow:visible;padding-right:0}
  .pv{max-height:none;overflow:visible}
}
@media(max-width:760px){
  .rail{grid-template-columns:1fr}
  .workspace{grid-template-columns:1fr;grid-template-rows:minmax(52vh,auto) 240px}
  .preview-card{border-right:0;border-bottom:1px solid var(--ios-sep);
    border-radius:24px 24px 0 0}
  .logcard{border-left:0;border-radius:0 0 24px 24px}
  .pv{overflow:visible}
}
@media(max-width:560px){
  .wrap{padding:10px;gap:10px}
  .topbar{padding:11px 12px;gap:10px;border-radius:20px}
  .topbrand{min-width:0;flex:1}
  .topbrand .logo{width:38px;height:38px;border-radius:12px}
  .topbrand-text h1{font-size:19px}
  .themebtn{padding:0 11px}
  .plat-btn{flex:1;justify-content:center}
  .modal{padding:10px}
  .sheet{padding:20px 16px 16px;border-radius:24px}
}

/* ============================================================
   暖米白 · 新拟物（Neumorphism）覆盖层
   双层阴影基底：外柔投影 + 内高光；5 种拟真物理交互组件
   ============================================================ */
:root{
  --neu-bg:#e9e1d1;
  --neu-card:#f3ecdc;
  --neu-card-2:#ece2cf;
  --neu-ink:#3a332a;
  --neu-sub:#8a7d66;
  --neu-line:rgba(120,100,70,.14);
  --neu-accent:#c9822f;
  --neu-accent-2:#b56a24;
  --neu-green:#5e9a63;
  --neu-red:#c9563f;
  --neu-out:10px 10px 22px rgba(163,146,116,.40), -10px -10px 18px rgba(255,251,242,.72);
  --neu-out-sm:6px 6px 14px rgba(163,146,116,.36), -6px -6px 12px rgba(255,251,242,.7);
  --neu-in:inset 5px 5px 11px rgba(163,146,116,.28), inset -5px -5px 11px rgba(255,251,242,.7);
}

body{
  background:var(--neu-bg)!important;
  color:var(--neu-ink);
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro SC","PingFang SC","Microsoft YaHei",sans-serif;
}
body .bg,body::before,body::after{display:none!important}

/* ── 新拟物卡片：双层阴影 ── */
.glass{
  background:var(--neu-card)!important;
  border:1px solid rgba(255,251,242,.55);
  border-radius:24px;
  box-shadow:var(--neu-out);
  backdrop-filter:none;-webkit-backdrop-filter:none;
}
.glass::after{display:none}

/* 堆叠抽拉卡片：层叠阴影，悬停抽出 */
.rail .card,.config-panel{position:relative}
.rail .card::before,.config-panel::before{
  content:"";position:absolute;inset:6px;border-radius:20px;z-index:-1;
  background:var(--neu-card-2);
  box-shadow:7px 9px 16px rgba(163,146,116,.30);
  transition:transform .22s cubic-bezier(.22,.9,.24,1),box-shadow .22s;
}
.rail .card:hover::before,.config-panel:hover::before{
  transform:translate(3px,4px);
  box-shadow:10px 13px 22px rgba(163,146,116,.38);
}

/* ── 实体键帽按钮 ── */
.btn{
  height:46px;border:0;border-radius:16px;color:#fff;font-weight:700;letter-spacing:.02em;
  background:linear-gradient(160deg,#d99a4a,var(--neu-accent) 55%,var(--neu-accent-2));
  box-shadow:var(--neu-out-sm), inset 0 1px 0 rgba(255,255,255,.35);
  transition:transform .12s cubic-bezier(.34,1.56,.64,1), box-shadow .12s, filter .16s;
}
.btn:hover{filter:brightness(1.04)}
.btn:active,.btn.pressed{
  transform:translateY(2px) scale(.985);
  box-shadow:var(--neu-in), inset 0 1px 0 rgba(255,255,255,.18);
}
.btn:disabled{opacity:.45;box-shadow:var(--neu-out-sm);transform:none}
.btn.stop{
  background:linear-gradient(160deg,#d9715f,var(--neu-red) 55%,#a83e2c);
  box-shadow:var(--neu-out-sm), inset 0 1px 0 rgba(255,255,255,.32);
}
.btn.ghost{
  background:var(--neu-card-2);color:var(--neu-ink);
  box-shadow:var(--neu-out-sm), inset 0 1px 0 rgba(255,255,255,.5);
}
.btn.mini{height:36px;border-radius:13px;font-size:12.5px}

/* 新拟物键帽（无线 / 作者区复用） */
.neu-key{
  height:38px;padding:0 16px;border:0;border-radius:14px;cursor:pointer;
  font:600 13px/1 inherit;color:#fff;
  background:linear-gradient(160deg,#d99a4a,var(--neu-accent) 55%,var(--neu-accent-2));
  box-shadow:var(--neu-out-sm), inset 0 1px 0 rgba(255,255,255,.35);
  transition:transform .12s cubic-bezier(.34,1.56,.64,1), box-shadow .12s;
}
.neu-key.ghost{background:var(--neu-card-2);color:var(--neu-ink);
  box-shadow:var(--neu-out-sm), inset 0 1px 0 rgba(255,255,255,.5)}
.neu-key.sm{height:30px;padding:0 11px;border-radius:11px;font-size:11.5px}
.neu-key:active{transform:translateY(2px) scale(.97);box-shadow:var(--neu-in)}

/* ── 拨动开关（新拟物拨杆） ── */
.tog{width:46px;height:27px}
.tog span{
  background:var(--neu-card-2)!important;border-radius:999px;
  border:1px solid rgba(120,100,70,.18);
  box-shadow:var(--neu-in);
}
.tog span::after{
  width:21px;height:21px;top:3px;left:3px;border-radius:50%;
  background:linear-gradient(160deg,#fff,#ece5d6);
  box-shadow:2px 3px 6px rgba(120,100,70,.35), inset 0 1px 0 #fff;
  transition:transform .22s cubic-bezier(.34,1.56,.64,1);
}
.tog input:checked + span{background:var(--neu-green)!important;box-shadow:var(--neu-out-sm)}
.tog input:checked + span::after{transform:translateX(19px)}
.switchgrid .switch.span2{grid-column:1/-1}

/* ── 机械滚动数字 ── */
.stat .v,.vipdays,.num .v{
  font-variant-numeric:tabular-nums;overflow:hidden;
}
.roll{animation:neuRoll .34s cubic-bezier(.22,.9,.24,1)}
@keyframes neuRoll{
  0%{transform:translateY(-46%);opacity:.2}
  100%{transform:translateY(0);opacity:1}
}

/* ── 新增区块：无线 / 作者 / 推广 ── */
.neu-block{margin-top:12px;padding-top:12px;border-top:1px solid var(--neu-line)}
.neu-block-title{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--neu-sub);margin-bottom:9px}
details.neu-block > summary{list-style:none;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:10px}
details.neu-block > summary::-webkit-details-marker{display:none}
details.neu-block > summary .neu-block-title{margin-bottom:0}
details.neu-block .fold-body{margin-top:11px}
.fold-arrow{color:var(--neu-sub);font-size:14px;flex:0 0 auto;transition:transform .22s cubic-bezier(.34,1.56,.64,1)}
details.neu-block[open] .fold-arrow{transform:rotate(90deg)}
details.neu-block > summary:hover .neu-block-title{color:var(--neu-ink)}
.neu-field{display:flex;align-items:center;gap:9px;margin-bottom:8px;font-size:12px}
.neu-field span{flex:0 0 56px;color:var(--neu-sub)}
.neu-field input{
  flex:1 1 auto;height:34px;padding:0 11px;border:1px solid transparent;border-radius:12px;
  background:var(--neu-card-2);color:var(--neu-ink);font:inherit;outline:none;
  box-shadow:var(--neu-in);
}
.neu-field input:focus{border-color:var(--neu-accent);background:var(--neu-card)}
.neu-btnrow{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:4px 0 9px}
.neu-btnrow.single{grid-template-columns:1fr;margin-bottom:2px}
.neu-btnrow.single .neu-key{width:100%}
.neu-hint{font-size:10.5px;line-height:1.6;color:var(--neu-sub)}

.author-row{display:flex;align-items:center;gap:11px}
.author-avatar{
  width:40px;height:40px;flex:0 0 40px;border-radius:14px;display:grid;place-items:center;
  font-weight:800;font-size:17px;color:#fff;
  background:linear-gradient(160deg,#d99a4a,var(--neu-accent-2));
  box-shadow:var(--neu-out-sm), inset 0 1px 0 rgba(255,255,255,.35);
}
.author-meta{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px}
.author-meta b{font-size:13px;color:var(--neu-ink)}
.author-meta small{font-size:10.5px;color:var(--neu-sub)}

.neu-promo{
  display:flex;align-items:center;gap:11px;margin-top:12px;padding:12px 13px;border-radius:18px;
  background:var(--neu-card-2);box-shadow:var(--neu-out-sm);text-decoration:none;
  transition:transform .16s cubic-bezier(.34,1.56,.64,1), box-shadow .16s;
}
.neu-promo:hover{transform:translateY(-2px);box-shadow:var(--neu-out)}
.neu-promo:active{transform:translateY(1px)}
.neu-promo-ico{
  width:38px;height:38px;flex:0 0 38px;border-radius:13px;display:grid;place-items:center;
  font-weight:800;font-size:15px;color:#fff;
  background:linear-gradient(160deg,#7fb083,var(--neu-green));
  box-shadow:inset 0 1px 0 rgba(255,255,255,.3);
}
.neu-promo-text{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px}
.neu-promo-text b{font-size:13px;color:var(--neu-ink)}
.neu-promo-text small{font-size:10.5px;color:var(--neu-sub)}
.neu-promo-arrow{color:var(--neu-sub);font-size:16px}

/* ── 刻度旋钮 ── */
.knob-row{display:flex;align-items:center;gap:14px}
.neu-knob{
  position:relative;width:76px;height:76px;flex:0 0 76px;border-radius:50%;cursor:pointer;
  background:var(--neu-card);box-shadow:var(--neu-out);outline:none;
}
.neu-knob:focus-visible{box-shadow:var(--neu-out), 0 0 0 3px rgba(201,130,47,.35)}
.neu-knob-face{
  position:absolute;inset:13px;border-radius:50%;display:grid;place-items:center;
  background:var(--neu-card-2);box-shadow:var(--neu-in);
}
.neu-knob-face span{font-weight:800;font-size:15px;color:var(--neu-ink);font-variant-numeric:tabular-nums}
.neu-knob::before{
  content:"";position:absolute;left:50%;top:6px;width:5px;height:12px;border-radius:3px;
  background:var(--neu-accent);transform-origin:50% 32px;transform:translateX(-50%) rotate(var(--knob-rot,0deg));
  transition:transform .22s cubic-bezier(.34,1.56,.64,1);
}
.neu-knob-ticks{position:absolute;inset:-6px;border-radius:50%;opacity:.6;
  background:repeating-conic-gradient(rgba(138,125,102,.6) 0deg 2deg, transparent 2deg 30deg);
  -webkit-mask:radial-gradient(circle, transparent 61%, #000 62%, #000 73%, transparent 74%);
          mask:radial-gradient(circle, transparent 61%, #000 62%, #000 73%, transparent 74%)}
.knob-meta{display:flex;flex-direction:column;gap:3px}
.knob-meta b{font-size:13px;color:var(--neu-ink)}
.knob-meta small{font-size:10.5px;color:var(--neu-sub)}

/* 输入框 / 统计卡沿用暖调 */
.stat{background:var(--neu-card-2)!important;box-shadow:var(--neu-in)}
.stat .v{color:var(--neu-ink)}
.stat .v.b{color:var(--neu-accent-2)}
.stat .k{color:var(--neu-sub)}
.num input,.cfgrow input,.cfgrow select{
  background:var(--neu-card-2)!important;border:1px solid transparent;color:var(--neu-ink);
  box-shadow:var(--neu-in);border-radius:12px;
}
.logbox,.devmeta{background:var(--neu-card-2)!important;box-shadow:var(--neu-in);color:var(--neu-ink)}
.bar{background:var(--neu-card-2)!important}
.bar i{background:linear-gradient(90deg,var(--neu-accent),var(--neu-green))}

/* ── 暗色下的新拟物兜底 ── */
body.dark{
  --neu-bg:#1c1a16;--neu-card:#2a2722;--neu-card-2:#221f1b;
  --neu-ink:#ece5d8;--neu-sub:#a89a7e;--neu-line:rgba(255,255,255,.08);
  --neu-out:10px 10px 22px rgba(0,0,0,.5), -10px -10px 18px rgba(255,255,255,.05);
  --neu-out-sm:6px 6px 14px rgba(0,0,0,.45), -6px -6px 12px rgba(255,255,255,.05);
  --neu-in:inset 5px 5px 11px rgba(0,0,0,.35), inset -5px -5px 11px rgba(255,255,255,.05);
}
body.dark .glass{box-shadow:var(--neu-out)}
body.dark .neu-field input{color:var(--neu-ink);background:var(--neu-card-2)}
body.dark .author-meta b,body.dark .knob-meta b,body.dark .neu-promo-text b{color:var(--neu-ink)}
body.dark .neu-block{border-top-color:var(--neu-line)}
body.dark .neu-promo{background:var(--neu-card-2)}

/* ── 数据看板 ── */
.dash-card{padding:13px 14px}
.dash-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:4px}
.dash-cell{padding:9px 10px;border-radius:13px;background:rgba(255,255,255,.40);border:1px solid rgba(255,255,255,.9)}
.dash-cell .v{font-size:19px;font-weight:700;color:#080a12;line-height:1.2;font-variant-numeric:tabular-nums}
.dash-cell .v.accent{color:#4c5cf0}
.dash-cell .k{font-size:11px;color:#4a5068;margin-top:2px}
.dash-sub{display:flex;justify-content:space-between;gap:8px;margin-top:9px;font-size:11px;color:#4a5068}
.dash-sub b{color:#080a12;font-variant-numeric:tabular-nums}
.dash-chart{margin-top:10px;padding:8px 9px 6px;border-radius:13px;background:rgba(255,255,255,.34);border:1px solid rgba(255,255,255,.85)}
.dash-chart .chart-title{font-size:10.5px;color:#4a5068;display:flex;justify-content:space-between;align-items:center}
.dash-chart svg{display:block;width:100%;height:46px;margin-top:4px}
/* 模拟器列表 */
.emu-list{display:flex;flex-direction:column;gap:7px;margin-top:9px}
.emu-row{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:11px;background:rgba(255,255,255,.36);border:1px solid rgba(255,255,255,.85)}
.emu-row .emu-ico{width:28px;height:28px;border-radius:9px;display:grid;place-items:center;background:linear-gradient(150deg,#7c9bff,#8b5cf6);color:#fff;flex:0 0 28px}
.emu-row .emu-meta{flex:1;min-width:0}
.emu-row .emu-meta b{display:block;font-size:12px;color:#151a2e}
.emu-row .emu-meta small{font-size:10px;color:#6a7190}
.emu-dot{width:7px;height:7px;border-radius:50%;background:#c2c9de;flex:0 0 7px}
.emu-dot.on{background:#12b76a;box-shadow:0 0 7px rgba(18,183,106,.6)}
.emu-btn{height:28px;padding:0 11px;border:0;border-radius:9px;font-size:11.5px;font-weight:700;color:#fff;cursor:pointer;background:linear-gradient(150deg,#7c9bff,#6b7dff)}
.emu-btn.ghost{background:rgba(255,255,255,.42);color:#20263f;box-shadow:inset 0 1px 0 #fff}
.emu-dot.reach{background:#f79009;box-shadow:0 0 7px rgba(247,144,9,.55)}
.emu-dot.off{background:#c2c9de}
.emu-meta span{font-size:10px;color:#6a7190}
.emu-empty{font-size:11px;color:#6a7190;padding:6px 2px}
.emu-row button:disabled{opacity:.5;cursor:default}
.emu-modal-head h3{margin:0 0 4px;font-size:16px;color:#151a2e}
.emu-modal-head p{margin:0;font-size:11.5px;color:#6a7190;line-height:1.6}
.emu-apps{display:flex;flex-direction:column;gap:10px;margin-top:14px}
.emu-app{display:flex;align-items:center;gap:11px;padding:12px 13px;border-radius:16px;
  background:rgba(255,255,255,.4);border:1px solid rgba(255,255,255,.85);text-decoration:none;
  transition:transform .12s, background .12s}
.emu-app:hover{transform:translateY(-1px);background:rgba(255,255,255,.62)}
.emu-app:active{transform:translateY(1px)}
.emu-app-ico{width:38px;height:38px;border-radius:12px;display:grid;place-items:center;flex:0 0 38px;
  background:linear-gradient(150deg,#7c9bff,#8b5cf6);color:#fff;font-weight:800;font-size:13px}
.emu-app-meta{flex:1;min-width:0}
.emu-app-meta b{display:block;font-size:13px;color:#151a2e}
.emu-app-meta small{font-size:10.5px;color:#6a7190}
.emu-app-go{font-size:15px;color:#6a7190;flex:0 0 auto}
.emu-modal-note{margin-top:13px;font-size:10.5px;color:#6a7190;line-height:1.6;padding:10px 11px;border-radius:13px;background:rgba(118,118,128,.10)}
body.dark .emu-app{background:var(--neu-card-2);border-color:rgba(255,255,255,.08)}
body.dark .emu-app-meta b{color:var(--neu-ink)}
.log-export{margin-left:auto;border:0;background:rgba(255,255,255,.42);color:#20263f;font-size:11px;font-weight:600;padding:5px 10px;border-radius:9px;cursor:pointer}
body.dark .dash-cell,body.dark .emu-row,body.dark .dash-chart{background:var(--neu-card-2)}
body.dark .dash-cell .v,body.dark .emu-row .emu-meta b{color:var(--neu-ink)}

/* ── 页面切换（控制台 / 数据看板）── */
.page-tabs{display:flex;gap:5px;padding:4px;border-radius:13px;background:rgba(255,255,255,.34);border:1px solid rgba(255,255,255,.85)}
.page-tab{border:0;background:transparent;color:#4a5068;font-size:12.5px;font-weight:700;padding:7px 15px;border-radius:10px;cursor:pointer;transition:.18s}
.page-tab.active{background:linear-gradient(150deg,#7c9bff,#8b5cf6);color:#fff;box-shadow:0 4px 12px rgba(110,110,255,.3)}
.page-tab:not(.active):hover{background:rgba(255,255,255,.5)}
body.dark .page-tab{color:#c6cdda}
body.dark .page-tab:not(.active):hover{background:rgba(255,255,255,.08)}

.dash-view{grid-column:1 / -1;flex-direction:column;gap:14px;min-height:0}
#viewDash{display:none}
body.view-dash #viewDash{display:flex}
body.view-dash .cv{display:none !important}
.dash-head{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.dash-head h2{margin:0;font-size:19px;font-weight:800;letter-spacing:.2px;color:#080a12}
.dash-head .sub{font-size:12px;color:#4a5068}
.dash-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.dash-tile{padding:16px 17px;border-radius:18px;background:linear-gradient(160deg,rgba(255,255,255,.46),rgba(255,255,255,.24));border:1px solid rgba(255,255,255,.85);box-shadow:0 10px 28px rgba(70,90,160,.13),inset 0 1px 0 rgba(255,255,255,.9)}
.dash-tile .tk{font-size:11.5px;color:#4a5068;letter-spacing:.03em}
.dash-tile .tv{margin-top:6px;font-size:27px;font-weight:800;color:#080a12;font-variant-numeric:tabular-nums;line-height:1.1}
.dash-tile .tv small{font-size:13px;font-weight:600;color:#6a7190;margin-left:3px}
.dash-tile .td{margin-top:4px;font-size:10.5px;color:#6a7190}
.dash-tile.accent .tv{color:#4c5cf0}
.dash-tile.good .tv{color:#12b76a}
.dash-panel{padding:16px 17px;border-radius:20px;background:linear-gradient(160deg,rgba(255,255,255,.42),rgba(255,255,255,.22));border:1px solid rgba(255,255,255,.85);box-shadow:0 12px 30px rgba(70,90,160,.13)}
.dash-panel .panel-title{font-size:13px;font-weight:700;color:#1c2238;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center}
.dash-panel .panel-title small{font-weight:500;color:#6a7190;font-size:11px}
.trend-svg{display:block;width:100%;height:150px}
.trend-empty{height:150px;display:grid;place-items:center;color:#8a91ad;font-size:12px}
.dash-charts{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.bar-row{display:grid;grid-template-columns:64px 1fr 92px;align-items:center;gap:10px;margin:12px 0}
.bar-row .bar-label{font-size:12px;color:#4a5068;font-weight:600}
.bar-track{height:18px;border-radius:9px;background:rgba(120,130,160,.14);overflow:hidden;display:flex}
.bar-seg{height:100%}
.bar-seg.done{background:linear-gradient(90deg,#34c759,#12b76a)}
.bar-seg.fail{background:linear-gradient(90deg,#ff6b6b,#f04438)}
.bar-row .bar-val{font-size:11px;color:#6a7190;text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.bar-legend{display:flex;gap:14px;margin-top:6px;font-size:11px;color:#6a7190}
.bar-legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:5px}
.sec-svg{display:block;width:100%;height:150px}
.sec-empty{height:150px;display:grid;place-items:center;color:#8a91ad;font-size:12px}
@media (max-width: 900px){ .dash-charts{grid-template-columns:1fr} }
body.dark .dash-tile,body.dark .dash-panel{background:var(--neu-card-2);border-color:rgba(255,255,255,.06)}
body.dark .dash-tile .tv,body.dark .dash-head h2{color:var(--neu-ink)}
</style>
</head>
<body>
<div class="bg"></div>

<div class="wrap">
  <header class="topbar glass">
    <div class="topbrand">
      <div class="logo avatar" title="zmy531">
        <span>汽</span>
        <img src="/avatar.png" alt="作者头像" onerror="this.remove()">
      </div>
      <div class="topbrand-text">
        <h1>汽水音乐自动化</h1>
        <div class="sub">Android + iPhone 双平台控制台</div>
      </div>
    </div>
    <div class="page-tabs" role="tablist" aria-label="页面切换">
      <button class="page-tab active" id="tabConsole" type="button" data-view="console">控制台</button>
      <button class="page-tab" id="tabDash" type="button" data-view="dash">数据看板</button>
    </div>
    <div class="plat-switch" id="platSwitch" role="tablist" aria-label="选择设备平台">
      <button class="plat-btn active" data-platform="android" type="button">
        <span class="plat-ico"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M6.6 8.7 5.0 6.3c-.2-.3.2-.7.5-.4l1.9 2.6C8.8 7.8 10.3 7.4 12 7.4s3.2.4 4.6 1.1l1.9-2.6c.3-.3.7.1.5.4l-1.6 2.4c1.5 1.1 2.5 2.7 2.7 4.6H3.9c.2-1.9 1.2-3.5 2.7-4.6Z"/>
          <circle cx="8.8" cy="9.9" r=".95" fill="#fff"/>
          <circle cx="15.2" cy="9.9" r=".95" fill="#fff"/>
          <path d="M7 14.1h10v4.2c0 1-.8 1.8-1.8 1.8H8.8c-1 0-1.8-.8-1.8-1.8v-4.2Z"/>
          <rect x="4.6" y="14.1" width="1.7" height="5.1" rx=".85"/>
          <rect x="17.7" y="14.1" width="1.7" height="5.1" rx=".85"/>
          <rect x="8.4" y="20.1" width="1.7" height="2.2" rx=".85"/>
          <rect x="13.9" y="20.1" width="1.7" height="2.2" rx=".85"/>
        </svg></span>
        <span class="plat-txt"><b>Android</b><small>USB · ADB</small></span>
      </button>
      <button class="plat-btn" data-platform="ios" type="button">
        <span class="plat-ico"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.81-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M13 3.5c.73-.83 1.94-1.46 2.94-1.5.13 1.17-.34 2.35-1.04 3.19-.69.85-1.83 1.51-2.95 1.42-.15-1.15.41-2.35 1.05-3.11z"/>
        </svg></span>
        <span class="plat-txt"><b>iPhone</b><small>iOS 17+ · USB</small></span>
      </button>
    </div>
    <button class="themebtn" id="themebtn">切换暗色</button>
  </header>

  <div class="statusbar glass cv">
    <div class="status-main">
      <span class="dot" id="dot"></span>
      <div class="status-text">
        <b id="devtxt">正在检测设备…</b>
        <small id="devsub">选择平台后读取设备</small>
      </div>
    </div>
    <button class="btn mini status-read" id="heroRead">读取当前设备</button>
  </div>

  <section class="rail cv">
    <div class="card glass control-card">
      <div class="panel-head">
        <h2>控制中心</h2>
        <span class="panel-chip" id="runState">待机</span>
      </div>
      <div class="btnrow">
        <button class="btn" id="startBtn">开 始</button>
        <button class="btn stop" id="stopBtn" disabled>停 止</button>
      </div>
      <div class="stats">
        <div class="stat"><div class="v" id="clicks">0</div><div class="k">点击次数</div></div>
        <div class="stat"><div class="v b" id="rounds">0</div><div class="k">看完广告</div></div>
      </div>
      <div class="switchgrid">
        <div class="switch">
          <label>广告静音</label>
          <div class="tog"><input type="checkbox" id="mute"><span></span></div>
        </div>
        <div class="switch">
          <label title="广告出现「跳过 / 关闭广告」按钮时主动点击；注意：提前跳过激励视频可能领不到奖励">允许跳过</label>
          <div class="tog"><input type="checkbox" id="skip"><span></span></div>
        </div>
        <div class="switch span2">
          <label title="减少广告播放期间的无效画面扫描、加快响应；这是脚本扫描提速，不会把广告播放倍速">扫描提速</label>
          <div class="tog"><input type="checkbox" id="fastad"><span></span></div>
        </div>
      </div>
      <details class="quickhelp" open>
        <summary>连接步骤与使用说明</summary>
        <ol class="steps" id="guideSteps"></ol>
        <div class="note" id="guideNote"></div>
      </details>
    </div>

    <div class="card glass vip-card">
      <div class="panel-head">
        <h2>免费听天数</h2>
        <span class="panel-chip soft">停止上限 <b id="vipcap">30</b> 天</span>
      </div>
      <div class="viprow">
        <div class="vipdays" id="vipdays">--</div>
        <div class="vipunit">天 / <b id="vipsrc">读取中</b></div>
      </div>
      <div class="bar"><i id="vipbar"></i></div>
      <div class="vipmeta">
        <span>本次累计 <b id="viptotal">0</b> 条</span>
        <span>按条数估算 <b id="vipest">0</b> 天</span>
        <span>起始 <b id="vipstart">0</b> 天</span>
      </div>
      <div class="vip-tip" id="vipTip">首次使用先读取手机；30 天是停止上限，不是初始天数。</div>
      <div class="nums">
        <div class="num"><span>手动起始</span><input type="number" id="inStart" min="0" max="60" step="1"></div>
        <div class="num"><span>估算比例</span><input type="number" id="inPer" min="1" max="20" step="1"></div>
        <div class="num"><span>自动停止</span><input type="number" id="inCap" min="1" max="365" step="1"></div>
      </div>
    </div>

    <!-- 作者与交流群 / 推广位（左栏底部） -->
    <div class="card glass side-card">
      <div class="neu-block author-block" style="margin-top:0;padding-top:0;border-top:none">
        <div class="neu-block-title">作者 · zmy</div>
        <div class="author-row">
          <div class="author-avatar">z</div>
          <div class="author-meta">
            <b>交流群 1070660877</b>
            <small>反馈问题 · 领取更新</small>
          </div>
          <button class="neu-key sm" id="copyGroupBtn" type="button">复制群号</button>
        </div>
      </div>
      <a class="neu-promo" href="https://xiaobing.bond" target="_blank" rel="noopener">
        <div class="neu-promo-ico">跑</div>
        <div class="neu-promo-text">
          <b>运动世界校园跑</b>
          <small>点击前往 xiaobing.bond</small>
        </div>
        <span class="neu-promo-arrow" aria-hidden="true">→</span>
      </a>
    </div>

  </section>

  <section class="workspace glass cv">
    <section class="preview-card" id="previewCard">
      <div class="preview-head">
        <div class="preview-title">
          <span class="preview-live-dot" aria-hidden="true"></span>
          <h2>手机画面</h2>
        </div>
        <button class="preview-expand" id="previewExpand" type="button">全屏预览</button>
      </div>
      <div class="preview">
        <span class="badge" id="pbadge">预览</span>
        <div class="empty" id="pempty">等待画面…<br>Android 检查 USB 调试，iPhone 检查 USB 信任</div>
        <img id="pimg" style="display:none" alt="手机画面">
      </div>
      <div class="hint">手机亮屏 → 打开汽水音乐 → 进入广告页 → 开始运行</div>
    </section>

    <section class="logcard">
      <div class="loghead">
        <div class="log-title"><span class="log-live-dot" aria-hidden="true"></span><span>运行日志</span></div>
      <a class="log-export" href="/api/log/download" download>导出日志</a>
      <span class="log-meta">实时同步</span>
      </div>
      <div class="logbox" id="logbox"></div>
    </section>
  </section>

  <aside class="card glass pv config-panel cv">
    <div class="panel-head">
      <h2>设备与参数</h2>
      <span class="panel-chip" id="cfgPlatformLabel">Android</span>
    </div>
    <select id="cfPlatform" class="sr-only" aria-hidden="true">
      <option value="android">Android（ADB）</option>
      <option value="ios">iPhone（iOS 27+ 免签 / 17–26 WDA）</option>
    </select>
    <div class="devmeta" id="devmeta">未读取设备信息</div>
    <div class="cfgbtns config-actions">
      <button class="btn mini" id="cfRead">读取当前手机</button>
      <button class="btn mini ghost" id="cfSave">保存参数</button>
    </div>
    <div class="cfmsg" id="cfmsg"></div>
    <div class="cfghint" id="cfgHint">Android：插 USB → 点「读取 Android 手机」→「保存参数」。</div>

    <!-- 无线调试（免数据线 / PC 模拟器全自动，默认折叠） -->
    <details class="neu-block androidrow" id="wirelessBlock">
      <summary>
        <span class="neu-block-title">无线调试 · 免数据线 / 模拟器</span>
        <span class="fold-arrow" aria-hidden="true">›</span>
      </summary>
      <div class="fold-body">
        <div class="neu-field">
          <span>配对地址</span>
          <input id="wlPairAddr" placeholder="配对页的 IP:端口，如 10.37.30.84:36373" autocomplete="off">
        </div>
        <div class="neu-field">
          <span>配对码</span>
          <input id="wlPairCode" placeholder="6 位配对码" inputmode="numeric" autocomplete="off">
        </div>
        <div class="neu-btnrow">
          <button class="neu-key" id="wlPairBtn" type="button">配对</button>
          <button class="neu-key ghost" id="wlConnectBtn" type="button">直连 / 模拟器</button>
        </div>
        <div class="neu-field">
          <span>设备地址</span>
          <input id="wlAddr" placeholder="连接页的 IP:端口 或 127.0.0.1:5555" autocomplete="off">
        </div>
        <div class="neu-hint">① 配对：填「使用配对码配对设备」下的地址:端口 + 6 位码，点配对；② 直连：填无线调试主页「IP 地址和端口」，点直连；地址留空可自动发现。模拟器填 127.0.0.1:端口（雷电 5555 / MuMu 7555 / WSA 58525）。两个端口通常不同，配对码有时效，过期需刷新。电脑手机需同一热点、路由器未开启 AP 隔离。</div>
        <div class="emu-block">
          <div class="neu-btnrow single">
            <button class="neu-key ghost sm" id="emuDetectBtn" type="button">检测本机模拟器</button>
          </div>
          <div class="neu-btnrow single">
            <button class="neu-key ghost sm" id="emuInstallBtn" type="button">还没安装？下载模拟器</button>
          </div>
          <div class="emu-list" id="emuList"></div>
        </div>
        <div class="neu-btnrow single">
          <button class="neu-key ghost sm" id="clearDebugBtn" type="button">清理调试截图缓存</button>
        </div>
      </div>
    </details>

    <div class="wda-card" id="wdaCard" role="button" tabindex="0"
      aria-label="打开旧版 iPhone 兼容配置">
      <div class="wda-card-head">
        <span class="wda-apple" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="currentColor">
            <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.81-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M13 3.5c.73-.83 1.94-1.46 2.94-1.5.13 1.17-.34 2.35-1.04 3.19-.69.85-1.83 1.51-2.95 1.42-.15-1.15.41-2.35 1.05-3.11z"/>
          </svg>
        </span>
        <span class="wda-card-title">
          <b id="wdaCardTitle">检查 iPhone 兼容模式</b>
          <small id="wdaCardSub">连接并读取 iPhone 后自动判断</small>
        </span>
        <span class="wda-chip" id="wdaCardChip">检查中</span>
      </div>
      <p class="wda-card-copy" id="wdaCardCopy">
        iOS 27 及以上免签直连；iOS 17–26 可在这里一键安装并启动 WDA。
      </p>
      <button class="wda-card-btn" id="wdaCardBtn" type="button">打开兼容配置</button>
    </div>

    <div class="cfg">
      <div class="cfgrow"><span>机型</span><input id="cfName" placeholder="如 HONOR TFY-AN00"></div>
      <div class="cfg2">
        <div class="cfgrow"><span>宽</span><input id="cfW" type="number" min="320" max="4000"></div>
        <div class="cfgrow"><span>高</span><input id="cfH" type="number" min="480" max="6000"></div>
      </div>
      <div class="cfgrow"><span>OCR宽</span><input id="cfOcr" type="number" min="360" max="1600"></div>
      <div class="cfgrow androidrow"><span>序列号</span><input id="cfSn" placeholder="留空=唯一设备"></div>
      <div class="cfgrow androidrow"><span>ADB</span><input id="cfAdb" placeholder="platform-tools\adb.exe"></div>
      <div class="cfgrow iosrow"><span>WDA 地址</span><input id="cfWda" placeholder="自动使用 http://127.0.0.1:8100"></div>
      <div class="cfgrow iosrow"><span>Bundle</span><input id="cfBundle" placeholder="com.soda.music"></div>
    </div>

    <!-- 识别精度旋钮（刻度旋钮组件） -->
    <div class="neu-block androidrow">
      <div class="neu-block-title">识别精度</div>
      <div class="knob-row">
        <div class="neu-knob" id="ocrKnob" role="slider" aria-label="识别宽度档位" tabindex="0" aria-valuemin="0" aria-valuemax="2" aria-valuenow="1">
          <div class="neu-knob-face"><span id="ocrKnobVal">720</span></div>
          <div class="neu-knob-ticks" aria-hidden="true"></div>
        </div>
        <div class="knob-meta">
          <b id="ocrKnobLabel">标准</b>
          <small>省流 600 · 标准 720 · 精细 900</small>
        </div>
      </div>
    </div>

  </aside>

  <section id="viewDash" class="dash-view">
    <div class="dash-head">
      <h2>数据看板</h2>
      <span class="sub" id="dashUpdated">本机运行统计 · 数据仅保存在本地</span>
    </div>
    <div class="dash-grid">
      <div class="dash-tile accent">
        <div class="tk">本次看完广告</div>
        <div class="tv" id="dSessionRounds">0</div>
        <div class="td" id="dSessionClicks">点击 0 次</div>
      </div>
      <div class="dash-tile">
        <div class="tk">累计看完广告</div>
        <div class="tv" id="dHistRounds">0</div>
        <div class="td">跨次保留</div>
      </div>
      <div class="dash-tile good">
        <div class="tk">完成成功率</div>
        <div class="tv" id="dSuccess">–</div>
        <div class="td">看完 /（看完 + 异常）</div>
      </div>
      <div class="dash-tile">
        <div class="tk">平均单条耗时</div>
        <div class="tv" id="dAvgSec">–</div>
        <div class="td">本次会话</div>
      </div>
      <div class="dash-tile">
        <div class="tk">在线时长</div>
        <div class="tv" id="dOnline">0<small>分</small></div>
        <div class="td" id="dHistOnline">累计 0 分</div>
      </div>
      <div class="dash-tile accent">
        <div class="tk">最高实测天数</div>
        <div class="tv" id="dBest">0<small>天</small></div>
        <div class="td" id="dHistErrors">异常 0 次</div>
      </div>
    </div>
    <div class="dash-panel">
      <div class="panel-title">免费听天数趋势 <small>最近采样记录</small></div>
      <div id="dTrendWrap"></div>
    </div>
    <div class="dash-charts">
      <div class="dash-panel">
        <div class="panel-title">完成与异常 <small>本次 / 累计</small></div>
        <div id="dBarWrap"></div>
      </div>
      <div class="dash-panel">
        <div class="panel-title">单条耗时 <small>近 30 轮（秒）</small></div>
        <div id="dSecWrap"></div>
      </div>
    </div>
  </section>
</div>

<div class="modal" id="emuModal" role="dialog" aria-modal="true" aria-labelledby="emuTitle">
  <div class="sheet emu-sheet">
    <button class="sheet-close" id="emuClose" type="button" aria-label="关闭">✕</button>
    <div class="emu-modal-head">
      <h3 id="emuTitle">下载安装安卓模拟器</h3>
      <p>任选一款安装，装好后回到这里点「检测本机模拟器」即可一键连接。</p>
    </div>
    <div class="emu-apps">
      <a class="emu-app" href="https://www.ldmnq.com/" target="_blank" rel="noopener">
        <span class="emu-app-ico">雷</span>
        <span class="emu-app-meta"><b>雷电模拟器</b><small>推荐 · 端口 5555 · 兼容稳定、多开顺畅</small></span>
        <span class="emu-app-go">↗</span>
      </a>
      <a class="emu-app" href="https://mumu.163.com/" target="_blank" rel="noopener">
        <span class="emu-app-ico" style="background:linear-gradient(150deg,#3b82f6,#6366f1)">Mu</span>
        <span class="emu-app-meta"><b>MuMu 模拟器 12</b><small>网易出品 · 端口 7555 · 高帧流畅</small></span>
        <span class="emu-app-go">↗</span>
      </a>
      <a class="emu-app" href="https://learn.microsoft.com/zh-cn/windows/android/" target="_blank" rel="noopener">
        <span class="emu-app-ico" style="background:linear-gradient(150deg,#0ea5e9,#14b8a6)">WSA</span>
        <span class="emu-app-meta"><b>WSA 安卓子系统</b><small>Win11 内置 · 端口 58525 · 官方已停止新安装</small></span>
        <span class="emu-app-go">↗</span>
      </a>
    </div>
    <div class="emu-modal-note">ⓘ 模拟器装在本机即可；安装后在模拟器里登录汽水音乐、开启 ADB / 无线调试，再回来检测连接。</div>
  </div>
</div>

<div class="modal" id="wdaModal" role="dialog" aria-modal="true" aria-labelledby="wdaTitle">
  <div class="sheet wda-sheet">
    <button class="sheet-close" id="wdaClose" type="button" aria-label="关闭">✕</button>
    <div class="wda-hero">
      <span class="wda-apple" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="currentColor">
          <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.81-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M13 3.5c.73-.83 1.94-1.46 2.94-1.5.13 1.17-.34 2.35-1.04 3.19-.69.85-1.83 1.51-2.95 1.42-.15-1.15.41-2.35 1.05-3.11z"/>
        </svg>
      </span>
      <div>
        <h3 id="wdaTitle">旧版 iPhone 兼容配置</h3>
        <p>适用 iOS 17.0–26.x。向导会自动准备工具、签名安装并启动 WDA。</p>
      </div>
    </div>

    <div class="wda-warning">
      <span>ⓘ</span>
      <div>免费 Apple ID 签名通常只有 <b>约 7 天有效期</b>，这不是永久免签。
        到期后回到这里点「安装 / 续签 WDA」即可；iOS 27 及以上无需此步骤。</div>
    </div>

    <ol class="wda-steps">
      <li>打开登录入口，在 Impactor 窗口登录 Apple ID</li>
      <li>回到这里点「安装 / 续签 WDA」并等待完成</li>
      <li>点「启动 WDA」，看到已就绪后返回开始任务</li>
    </ol>

    <div class="wda-status">
      <div class="item"><div class="k">iPhone 系统</div><div class="v" id="wdaVersion">--</div></div>
      <div class="item"><div class="k">Apple ID</div><div class="v" id="wdaAccount">未登录</div></div>
      <div class="item"><div class="k">WDA 安装</div><div class="v" id="wdaInstalled">未安装</div></div>
      <div class="item"><div class="k">WDA 运行</div><div class="v" id="wdaRunning">未启动</div></div>
      <div class="item"><div class="k">签名剩余</div><div class="v" id="wdaDays">--</div></div>
      <div class="item"><div class="k">当前步骤</div><div class="v" id="wdaStep">等待检查</div></div>
    </div>

    <div class="wda-progress" id="wdaProgress"><i id="wdaProgressBar"></i></div>

    <div class="wda-actions">
      <button class="btn primary" id="wdaInstall" type="button">安装 / 续签 WDA</button>
      <button class="btn ghost" id="wdaLogin" type="button">打开 Apple ID 登录入口</button>
      <button class="btn ghost" id="wdaStart" type="button">启动 WDA</button>
      <button class="btn ghost" id="wdaCheck" type="button">检查状态</button>
      <button class="btn ghost" id="wdaStop" type="button">停止 WDA</button>
    </div>

    <div class="wda-log" id="wdaLog"></div>
    <div class="wda-foot">
      <small>密码只在 Impactor 窗口输入，本程序不读取、不保存 Apple ID 密码。</small>
      <button class="wda-logout" id="wdaLogout" type="button">清除本机登录</button>
    </div>
  </div>
</div>

<script>
let since = 0;
let currentPlatform = 'android';
let statusBusy = false;
let lastRunning = null;
let manualStopPending = false;
let wdaStatus = {};
let wdaFetchBusy = false;
let wdaFetchTs = 0;
let wdaRequestBusy = false;
let wdaLogSince = 0;
let wdaLogBusy = false;
let wdaPromptShown = false;
const wdaCard = document.getElementById('wdaCard');
const wdaModal = document.getElementById('wdaModal');
const wdaLog = document.getElementById('wdaLog');

async function j(url, opt){
  let r;
  try{
    r = await fetch(url, opt);
  }catch(e){
    throw new Error('控制台连接已断开：请保持黑色启动窗口打开，再刷新本页或重新运行一键启动');
  }
  let data = null;
  try{ data = await r.json(); }catch(e){}
  if(!r.ok) throw new Error((data && data.error) || ('HTTP ' + r.status));
  return data;
}

/* 机械滚动数字：值变化时纵向滑入动画 */
function setNum(id, val){
  const el = document.getElementById(id);
  if(!el) return;
  const next = String(val);
  if(el.textContent !== next){
    el.textContent = next;
    el.classList.remove('roll');
    void el.offsetWidth;
    el.classList.add('roll');
  }
}

async function refresh(){
  if(statusBusy) return;
  statusBusy = true;
  try{
    const s = await j('/api/status');
    const wasRunning = lastRunning;
    lastRunning = !!s.running;
    document.getElementById('dot').className = 'dot ' + (s.running ? 'run' : (s.device.connected ? 'on' : ''));
    const devtxt = document.getElementById('devtxt');
    const devsub = document.getElementById('devsub');
    if(s.device.connected){
      devtxt.textContent = (s.device.name || s.device.model) + '  ' + s.device.w + '×' + s.device.h;
      devsub.textContent = s.device.platform === 'ios'
        ? ('iPhone · iOS ' + (s.device.ios || '?')
           + ' · ' + (s.device.driver || (s.device.ready ? 'USB 直连' : 'USB'))
           + (s.device.ready || s.device.needs_wda ? '' : ' · 点开始自动准备'))
        : 'Android ' + (s.device.android || '') + ' · ADB';
    }else if(s.device.state === 'unauthorized'){
      devtxt.textContent = '设备未授权';
      devsub.textContent = '请在手机上点「允许 USB 调试」';
    }else if(s.device.state === 'offline'){
      devtxt.textContent = '设备离线';
      devsub.textContent = '请重新插拔数据线';
    }else{
      devtxt.textContent = '未连接设备';
      devsub.textContent = s.device.error || '连接设备后点「读取当前设备」';
    }
    devtxt.title = s.device.error || '';
    devsub.title = s.device.error || '';
    setNum('clicks', s.clicks);
    setNum('rounds', s.rounds);
    const startBtn = document.getElementById('startBtn');
    startBtn.disabled = !!s.running;
    startBtn.title = s.device.platform === 'ios' && s.device.needs_wda
      ? '点开始后会自动打开 iOS 17–26 兼容向导'
      : '';
    document.getElementById('stopBtn').disabled = !s.running;
    document.getElementById('pbadge').textContent = s.running ? '实时' : '预览';
    document.getElementById('pbadge').className = 'badge' + (s.running ? ' live' : '');
    const runState = document.getElementById('runState');
    runState.textContent = s.running ? '运行中' : (s.device.connected ? '已连接' : '待机');
    runState.className = 'panel-chip' + (s.running ? ' run' : ' soft');
    document.getElementById('previewCard').classList.toggle('is-live', !!s.running);
    document.getElementById('mute').checked = s.settings.mute;
    document.getElementById('skip').checked = s.settings.skip;
    document.getElementById('fastad').checked = s.settings.fast_ad;

    const v = s.vip;
    if(wasRunning === true && !s.running){
      if(manualStopPending){
        manualStopPending = false;
      }else if(v.cap > 0 && v.real_days >= v.cap){
        cfgMsg('免费听天数已达上限，本次挂机已自动停止', 'warn');
      }
    }
    const hasReading = v.real_days >= 0;
    const hasFallback = hasReading || v.total > 0 || v.start_days > 0;
    setNum('vipdays', hasFallback ? v.days : '--');
    document.getElementById('vipcap').textContent = v.cap;
    document.getElementById('viptotal').textContent = v.total;
    document.getElementById('vipest').textContent = v.estimate;
    document.getElementById('vipstart').textContent = v.start_days;
    document.getElementById('vipsrc').textContent = hasReading ? '手机实测'
      : (v.total > 0 ? '估算' : '待读取');
    document.getElementById('vipTip').style.display = hasReading ? 'none' : 'block';
    document.getElementById('vipbar').style.width =
      (hasFallback ? Math.min(100, v.days / v.cap * 100) : 0) + '%';
    if(document.activeElement !== document.getElementById('inStart'))
      document.getElementById('inStart').value = v.start_days;
    if(document.activeElement !== document.getElementById('inPer'))
      document.getElementById('inPer').value = v.per;
    if(document.activeElement !== document.getElementById('inCap'))
      document.getElementById('inCap').value = v.cap;
    if(s.wda) renderWdaCard(s.wda);
    if(s.wda_prompt && !wdaPromptShown){
      wdaPromptShown = true;
      openWda();
    }else if(!s.wda_prompt){
      wdaPromptShown = false;
    }
    if(currentPlatform === 'ios' && Date.now() - wdaFetchTs > 4500) refreshWda();
  }catch(e){}finally{ statusBusy = false; }
}

async function pullLog(){
  try{
    const d = await j('/api/log?since=' + since);
    if(d.items && d.items.length){
      const box = document.getElementById('logbox');
      const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
      for(const it of d.items){
        const div = document.createElement('div');
        div.className = 'ln ' + it[1];
        div.innerHTML = '<span class="t">' + it[0] + '</span><span class="m"></span>';
        div.querySelector('.m').textContent = it[2];
        box.appendChild(div);
      }
      while(box.childElementCount > 400) box.removeChild(box.firstChild);
      if(stick) box.scrollTop = box.scrollHeight;
    }
    since = d.total;
  }catch(e){}
}

let frameBusy = false;
async function pullFrame(){
  if(frameBusy) return;
  if(!document.getElementById('devtxt').textContent.includes('×')) return;
  frameBusy = true;
  const img = document.getElementById('pimg');
  const probe = new Image();
  probe.onload = () => { img.src = probe.src; img.style.display='block';
                         document.getElementById('pempty').style.display='none'; frameBusy=false; };
  probe.onerror = () => { frameBusy = false; };
  probe.src = '/api/frame?t=' + Date.now();
}

const previewCard = document.getElementById('previewCard');
const previewExpand = document.getElementById('previewExpand');
function setPreviewZoom(on){
  previewCard.classList.toggle('zoomed', !!on);
  previewExpand.textContent = on ? '退出全屏' : '全屏预览';
}
previewExpand.onclick = () => setPreviewZoom(!previewCard.classList.contains('zoomed'));

document.getElementById('startBtn').onclick = async () => {
  try{
    manualStopPending = false;
    const d = await j('/api/start', {method:'POST'});
    await refresh();
    if(d && d.needs_wda_setup){
      cfgMsg('iOS 17–26 需要先完成 WDA 配置，已打开兼容向导', 'warn');
      openWda();
      startWdaPolling();
    }else if(d && d.running){
      cfgMsg('任务已在后台开始运行，可以继续做别的事', 'ok');
    }else{
      cfgMsg('任务未启动：请先连接并读取手机', 'error');
    }
  }catch(e){
    cfgMsg(e.message || '启动失败', 'error');
  }
};
document.getElementById('stopBtn').onclick = async () => {
  try{
    manualStopPending = true;
    await j('/api/stop', {method:'POST'});
    await refresh();
    cfgMsg('任务已停止', 'ok');
  }catch(e){
    manualStopPending = false;
    cfgMsg(e.message || '停止失败', 'error');
  }
};
document.getElementById('mute').onchange = e => j('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({mute:e.target.checked})});
document.getElementById('skip').onchange = e => j('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({skip:e.target.checked})});
document.getElementById('fastad').onchange = e => j('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({fast_ad:e.target.checked})});

function pushVip(){
  const body = {
    start_days: +document.getElementById('inStart').value || 0,
    per: Math.max(1, +document.getElementById('inPer').value || 3),
    cap: Math.max(1, +document.getElementById('inCap').value || 30),
  };
  j('/api/vip', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)}).then(refresh);
}
['inStart','inPer','inCap'].forEach(id => document.getElementById(id).onchange = pushVip);

refresh(); pullLog(); pullFrame();
setInterval(refresh, 800);
setInterval(pullLog, 400);
setInterval(pullFrame, 900);
setInterval(pollWda, 1200);

/* ================= 页面切换 + 数据看板 ================= */
let currentView = 'console';
function switchView(view){
  currentView = view;
  const dash = view === 'dash';
  document.body.classList.toggle('view-dash', dash);
  document.getElementById('tabConsole').classList.toggle('active', !dash);
  document.getElementById('tabDash').classList.toggle('active', dash);
  try{ history.replaceState(null, '', dash ? '#dash' : '#console'); }catch(e){}
  if(dash) renderDash();
}
document.getElementById('tabConsole').onclick = () => switchView('console');
document.getElementById('tabDash').onclick = () => switchView('dash');
if((location.hash||'').indexOf('dash') >= 0) switchView('dash');

function fmtSec(s){
  s = Math.max(0, Math.round(s));
  const m = Math.floor(s/60), sec = s%60;
  return m>0 ? m+'分'+(sec?sec+'秒':'') : sec+'秒';
}

async function renderDash(){
  let d;
  try{ d = await j('/api/stats'); }catch(e){ return; }
  const sess = d.session||{}, hist = d.history||{}, curve = d.curve||[];
  document.getElementById('dSessionRounds').textContent = sess.rounds||0;
  document.getElementById('dSessionClicks').textContent = '点击 '+(sess.clicks||0)+' 次';
  document.getElementById('dHistRounds').textContent = hist.rounds||0;
  document.getElementById('dSuccess').textContent = (hist.success==null?'–':hist.success+'%');
  document.getElementById('dAvgSec').textContent = sess.avg_sec? sess.avg_sec+'s' : '–';
  document.getElementById('dOnline').innerHTML = Math.floor((hist.seconds||0)/60)+'<small>分</small>';
  document.getElementById('dHistOnline').textContent = '累计 '+fmtSec(hist.seconds||0);
  document.getElementById('dBest').innerHTML = (hist.best_days||0)+'<small>天</small>';
  document.getElementById('dHistErrors').textContent = '异常 '+(hist.errors||0)+' 次';
  drawTrend(curve);
  drawBar(sess, hist);
  drawSecs(sess.secs||[]);
  document.getElementById('dashUpdated').textContent =
    '本机运行统计 · 数据仅保存在本地 · 更新于 '+new Date().toLocaleTimeString('zh-CN');
}

function drawBar(sess, hist){
  const wrap = document.getElementById('dBarWrap');
  const rows = [
    {label:'本次', done:sess.rounds||0, fail:sess.errors||0},
    {label:'累计', done:hist.rounds||0, fail:hist.errors||0}
  ];
  const max = Math.max(1, ...rows.map(r=>r.done+r.fail));
  wrap.innerHTML = rows.map(r=>{
    const tot = r.done + r.fail;
    const dw = tot? (r.done/tot*100) : 0;
    const fw = tot? (r.fail/tot*100) : 0;
    return `<div class="bar-row">
      <span class="bar-label">${r.label}</span>
      <div class="bar-track">
        <div class="bar-seg done" style="width:${dw}%"></div>
        <div class="bar-seg fail" style="width:${fw}%"></div>
      </div>
      <span class="bar-val">完成 ${r.done} · 异常 ${r.fail}</span>
    </div>`;
  }).join('') + `<div class="bar-legend">
      <span><i style="background:#12b76a"></i>完成</span>
      <span><i style="background:#f04438"></i>异常</span>
    </div>`;
}

function drawSecs(secs){
  const wrap = document.getElementById('dSecWrap');
  if(!secs.length){
    wrap.innerHTML = '<div class="sec-empty">暂无耗时记录，看完一条广告后自动统计</div>';
    return;
  }
  const W=720,H=150,P=18;
  const maxV = Math.max(...secs, 1);
  const n = secs.length;
  const bw = (W-2*P)/n;
  const bars = secs.map((v,i)=>{
    const x = P + i*bw;
    const h = (H-2*P)*(v/maxV);
    const y = H-P-h;
    return `<rect x="${(x+bw*0.18).toFixed(1)}" y="${y.toFixed(1)}" width="${(bw*0.64).toFixed(1)}" height="${h.toFixed(1)}" rx="3" fill="#6b7dff" opacity="0.88"/>`;
  }).join('');
  const avg = secs.reduce((a,b)=>a+b,0)/n;
  const ay = H-P-(H-2*P)*(avg/maxV);
  wrap.innerHTML = `<svg class="sec-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <line x1="${P}" y1="${ay.toFixed(1)}" x2="${W-P}" y2="${ay.toFixed(1)}" stroke="#f79009" stroke-width="1.2" stroke-dasharray="5 4"/>
    ${bars}
    <text x="${W-P}" y="${(ay-6).toFixed(1)}" text-anchor="end" font-size="11" font-weight="700" fill="#f79009">均值 ${avg.toFixed(1)}s</text>
  </svg>`;
}

function drawTrend(curve){
  const wrap = document.getElementById('dTrendWrap');
  if(!curve || curve.length === 0){
    wrap.innerHTML = '<div class="trend-empty">暂无足够的天数采样，开始挂机后自动记录趋势</div>';
    return;
  }
  const W=720, H=150, P=20;
  const days = curve.map(x=>x.days);
  const maxD = Math.max(10, ...days), minD = 0;
  const single = curve.length === 1;
  const pts = curve.map((x,i)=>{
    const px = P+(W-2*P)*(single?0.5:i/(curve.length-1));
    const py = H-P-(H-2*P)*((x.days-minD)/(maxD-minD));
    return [px,py];
  });
  const dots = pts.map(p=>`<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="4" fill="#4c5cf0"/>`).join('');
  let line='', area='';
  if(!single){
    line = pts.map((p,i)=>(i?'L':'M')+p[0].toFixed(1)+' '+p[1].toFixed(1)).join(' ');
    area = line+` L${pts[pts.length-1][0].toFixed(1)} ${H-P} L${pts[0][0].toFixed(1)} ${H-P} Z`;
  }
  const last = days[days.length-1];
  wrap.innerHTML = `<svg class="trend-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <defs><linearGradient id="tg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#7c9bff" stop-opacity=".35"/><stop offset="1" stop-color="#8b5cf6" stop-opacity=".02"/>
    </linearGradient></defs>
    ${area?`<path d="${area}" fill="url(#tg)"/>`:''}
    ${line?`<path d="${line}" fill="none" stroke="#6b7dff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>`:''}
    ${dots}
    <text x="${pts[pts.length-1][0].toFixed(1)}" y="${(pts[pts.length-1][1]-8).toFixed(1)}" text-anchor="end" font-size="12" font-weight="700" fill="#4c5cf0">${last}天</text>
  </svg>`;
}
setInterval(()=>{ if(currentView==='dash') renderDash(); }, 2000);
/* ================= 机型参数 ================= */
function setPlatformUI(platform){
  currentPlatform = platform === 'ios' ? 'ios' : 'android';
  const ios = currentPlatform === 'ios';
  document.getElementById('cfPlatform').value = currentPlatform;
  document.querySelectorAll('.plat-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.platform === currentPlatform);
  });
  document.querySelectorAll('.androidrow').forEach(el => {
    el.style.display = ios ? 'none' : (el.classList.contains('neu-block') ? 'block' : 'flex');
  });
  document.querySelectorAll('.iosrow').forEach(el => el.style.display = ios ? 'flex' : 'none');
  const guideSteps = ios ? [
    'USB 连接 iPhone，解锁并信任电脑',
    '开启「设置 → 隐私与安全性 → 开发者模式」',
    '顶部选 iPhone，点「读取 iPhone」确认型号与系统',
    'iOS 27+ 直接开始；iOS 17–26 按右侧兼容卡片配置一次 WDA'
  ] : [
    '开启「开发者选项 → USB 调试」',
    'USB 连接电脑，在手机弹窗点「允许调试」',
    '顶部选 Android，点「读取 Android 手机」',
    '打开汽水音乐广告页，点「开始」',
    '纯电脑挂机：装安卓模拟器（雷电 / MuMu / WSA）并在其中装好汽水音乐，ADB 连上 127.0.0.1:端口即可，无需真机'
  ];
  const guideNote = ios
    ? 'iOS 27.0+ 免签直连；iOS 17.0–26.x 首次需登录免费 Apple ID 安装 WDA，签名约 7 天后到期续签。'
    : '脚本靠截图识别前台画面，手机锁屏 / 切后台 / 黑屏时无法识别，需保持前台亮屏；模拟器也需保持窗口在前台运行。荣耀等机型若无授权弹窗，请重插数据线，并把 USB 用途切为「传输文件」。';
  document.getElementById('guideSteps').innerHTML = guideSteps.map(s => '<li>' + s + '</li>').join('');
  document.getElementById('guideNote').textContent = guideNote;
  if(ios){
    const wda = document.getElementById('cfWda');
    const bundle = document.getElementById('cfBundle');
    if(!wda.value) wda.value = 'http://127.0.0.1:8100';
    if(!bundle.value) bundle.value = 'com.soda.music';
    wdaCard.classList.add('show');
    refreshWda();
  }else{
    wdaCard.classList.remove('show');
  }
  document.getElementById('cfgHint').textContent = ios
    ? 'iPhone：iOS 27+ 免签直连；iOS 17–26.x 点兼容卡片，一键安装并启动 WDA。'
    : 'Android：插 USB → 点「读取 Android 手机」→「保存参数」，坐标按比例算。';
  document.getElementById('cfgPlatformLabel').textContent = ios ? 'iPhone · USB' : 'Android · ADB';
  document.getElementById('cfRead').textContent = ios ? '读取 iPhone' : '读取 Android 手机';
  document.getElementById('heroRead').textContent = ios ? '读取 iPhone' : '读取 Android 手机';
  const mute = document.getElementById('mute');
  mute.disabled = ios;
  const muteRow = mute.closest('.switch');
  if(muteRow){
    muteRow.style.opacity = ios ? '.45' : '1';
    muteRow.title = ios ? 'iOS 需要手动调节手机音量' : '';
  }
}
async function loadProfile(){
  try{
    const p = await j('/api/profile');
    document.getElementById('cfPlatform').value = p.platform || 'android';
    document.getElementById('cfName').value = p.name || '';
    document.getElementById('cfW').value    = p.width  || '';
    document.getElementById('cfH').value    = p.height || '';
    document.getElementById('cfOcr').value  = p.ocr_width || 720;
    document.getElementById('cfAdb').value  = p.adb || '';
    document.getElementById('cfSn').value   = p.serial || '';
    document.getElementById('cfWda').value  = p.ios_wda || '';
    document.getElementById('cfBundle').value = p.ios_bundle || '';
    setPlatformUI(p.platform || 'android');
    return p;
  }catch(e){ return null; }
}
function profileBody(){
  return {
    platform: document.getElementById('cfPlatform').value,
    name: document.getElementById('cfName').value.trim(),
    width: parseInt(document.getElementById('cfW').value)||0,
    height: parseInt(document.getElementById('cfH').value)||0,
    ocr_width: parseInt(document.getElementById('cfOcr').value)||720,
    adb: document.getElementById('cfAdb').value.trim(),
    serial: document.getElementById('cfSn').value.trim(),
    ios_wda: document.getElementById('cfWda').value.trim(),
    ios_bundle: document.getElementById('cfBundle').value.trim()
  };
}
function cfgMsg(text, level){
  const el = document.getElementById('cfmsg');
  el.textContent = text || '';
  el.className = 'cfmsg' + (level ? ' ' + level : '');
}
function deviceLine(p){
  if(!p || !p.connected) return (p && p.error) ? p.error : '未读取设备信息';
  const mask = s => {
    s = String(s || '');
    return s.length > 4 ? '****' + s.slice(-4) : s;
  };
  const lines = [];
  if(p.platform === 'ios' || p.ios){
    lines.push((p.name || p.model || 'iPhone') + ' · iOS ' + (p.ios || '?'));
    const second = [];
    if(p.width && p.height) second.push(p.width + '×' + p.height);
    if(p.points_width && p.points_height &&
       (p.points_width !== p.width || p.points_height !== p.height))
      second.push('逻辑 ' + p.points_width + '×' + p.points_height);
    if(p.scale) second.push(p.scale + 'x');
    if(p.build) second.push('Build ' + p.build);
    if(second.length) lines.push(second.join(' · '));
    const third = [];
    if(p.model && p.model !== p.name) third.push(p.model);
    if(p.driver) third.push(p.driver);
    if(p.developer_mode === false) third.push('开发者模式未开启');
    if(p.serial) third.push('UDID ' + mask(p.serial));
    if(third.length) lines.push(third.join(' · '));
  }else{
    lines.push((p.name || p.model || 'Android 设备') + ' · Android ' + (p.android || '?'));
    const second = [];
    if(p.width && p.height) second.push(p.width + '×' + p.height);
    if(p.sdk) second.push('SDK ' + p.sdk);
    if(p.build) second.push('Build ' + p.build);
    if(second.length) lines.push(second.join(' · '));
    const third = [];
    if(p.model && p.model !== p.name) third.push(p.model);
    if(p.density) third.push('DPI ' + p.density);
    if(p.serial) third.push('序列号 ' + mask(p.serial));
    if(third.length) lines.push(third.join(' · '));
  }
  return lines.join('\n');
}
async function readDevice(auto){
  const btn = document.getElementById('cfRead');
  const old = btn.textContent;
  if(!auto){ btn.disabled = true; btn.textContent = '读取中…'; cfgMsg('正在读取手机信息…'); }
  try{
    const qs = new URLSearchParams({
      read: '1',
      platform: document.getElementById('cfPlatform').value,
      wda: document.getElementById('cfWda').value.trim(),
      bundle: document.getElementById('cfBundle').value.trim()
    });
    const p = await j('/api/profile?' + qs.toString());
    if(!p || !p.connected) throw new Error((p && p.error) || '未检测到已授权设备');
    document.getElementById('cfName').value = p.name || p.model || '';
    document.getElementById('cfW').value = p.width || '';
    document.getElementById('cfH').value = p.height || '';
    if(p.platform === 'ios'){
      if(p.wda) document.getElementById('cfWda').value = p.wda;
      if(p.bundle) document.getElementById('cfBundle').value = p.bundle;
      if(p.serial) document.getElementById('cfSn').value = p.serial;
      setPlatformUI('ios');
    }
    const meta = document.getElementById('devmeta');
    meta.textContent = deviceLine(p);
    meta.title = meta.textContent;
    cfgMsg(auto ? '设备信息已自动刷新' : '已读取；换机或修改后请点「保存参数」', 'ok');
    refresh();
  }catch(e){
    document.getElementById('devmeta').textContent = '读取失败';
    document.getElementById('devmeta').title = '';
    cfgMsg(e.message || '读取失败', 'error');
  }finally{
    if(!auto){ btn.disabled = false; btn.textContent = old; }
  }
}
document.getElementById('cfSave').onclick = async () => {
  try{
    await j('/api/profile', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(profileBody())});
    await loadProfile(); cfgMsg('参数已保存', 'ok'); refresh();
  }catch(e){ cfgMsg(e.message || '保存失败', 'error'); }
};
document.getElementById('cfRead').onclick = () => readDevice(false);
document.getElementById('heroRead').onclick = () => readDevice(false);
async function choosePlatform(platform){
  const changed = platform !== currentPlatform;
  setPlatformUI(platform);
  if(!changed) return;
  cfgMsg(platform === 'ios' ? '正在切换到 iPhone…' : '正在切换到 Android…');
  try{
    const d = await j('/api/profile', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        select_only: true,
        platform: platform,
        ios_wda: document.getElementById('cfWda').value.trim(),
        ios_bundle: document.getElementById('cfBundle').value.trim()
      })
    });
    const p = d.profile || {};
    document.getElementById('cfName').value = p.name || '';
    document.getElementById('cfW').value = p.width || '';
    document.getElementById('cfH').value = p.height || '';
    document.getElementById('cfOcr').value = p.ocr_width || 720;
    document.getElementById('cfAdb').value = p.adb || '';
    document.getElementById('cfSn').value = p.serial || '';
    document.getElementById('cfWda').value = p.ios_wda || 'http://127.0.0.1:8100';
    document.getElementById('cfBundle').value = p.ios_bundle || 'com.soda.music';
    document.getElementById('devmeta').textContent = '未读取设备信息';
    document.getElementById('devmeta').title = '';
    cfgMsg(platform === 'ios'
      ? '已切换到 iPhone，正在读取 USB 设备…'
      : '已切换到 Android，正在读取 USB 设备…');
    await readDevice(true);
  }catch(e){ cfgMsg(e.message || '平台切换失败', 'error'); }
}
document.querySelectorAll('.plat-btn').forEach(btn => {
  btn.addEventListener('click', () => choosePlatform(btn.dataset.platform));
});
loadProfile().then(p => {
  if(p && p.ocr_width) knobFromWidth(p.ocr_width);
  if(p && (p.width || p.height || p.serial || (p.platform === 'ios' && p.ios_wda)))
    setTimeout(() => readDevice(true), 650);
});

/* ================= 无线调试 / 模拟器 / 作者群 / 推广 ================= */
const OCR_LEVELS = [
  {w:600, label:'省流', rot:-120},
  {w:720, label:'标准', rot:0},
  {w:900, label:'精细', rot:120}
];
let ocrLevel = 1;

function applyKnob(i){
  ocrLevel = Math.max(0, Math.min(OCR_LEVELS.length - 1, i));
  const lv = OCR_LEVELS[ocrLevel];
  const knob = document.getElementById('ocrKnob');
  document.getElementById('ocrKnobVal').textContent = lv.w;
  document.getElementById('ocrKnobLabel').textContent = lv.label;
  knob.style.setProperty('--knob-rot', lv.rot + 'deg');
  knob.setAttribute('aria-valuenow', ocrLevel);
}
function knobFromWidth(w){
  let best = 1;
  OCR_LEVELS.forEach((lv, i) => {
    if(Math.abs(lv.w - w) < Math.abs(OCR_LEVELS[best].w - w)) best = i;
  });
  applyKnob(best);
}
function commitKnob(){
  const lv = OCR_LEVELS[ocrLevel];
  j('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ocr_width: lv.w})});
}

const knobEl = document.getElementById('ocrKnob');
knobEl.onclick = (e) => {
  const r = knobEl.getBoundingClientRect();
  const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
  const angle = Math.atan2(e.clientY - cy, e.clientX - cx) * 180 / Math.PI;
  const next = angle > 0 ? Math.min(ocrLevel + 1, 2) : Math.max(ocrLevel - 1, 0);
  if(next !== ocrLevel){ applyKnob(next); commitKnob(); }
};
knobEl.onkeydown = (e) => {
  if(e.key === 'ArrowRight' || e.key === 'ArrowUp'){ applyKnob(Math.min(ocrLevel + 1, 2)); commitKnob(); e.preventDefault(); }
  if(e.key === 'ArrowLeft' || e.key === 'ArrowDown'){ applyKnob(Math.max(ocrLevel - 1, 0)); commitKnob(); e.preventDefault(); }
};

document.getElementById('wlPairBtn').onclick = async () => {
  const address = document.getElementById('wlPairAddr').value.trim();
  const code = document.getElementById('wlPairCode').value.trim();
  if(!address || !code){ cfgMsg('请填写配对地址和 6 位配对码', 'error'); return; }
  try{
    const res = await j('/api/wireless/pair', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({address, code})});
    cfgMsg(res.message || '配对完成', res.ok ? 'ok' : 'error');
    if(res.ok){ document.getElementById('wirelessBlock').open = true; readDevice(true); }
  }catch(e){ cfgMsg(e.message || '配对失败', 'error'); }
};

document.getElementById('wlConnectBtn').onclick = async () => {
  const address = document.getElementById('wlAddr').value.trim() ||
                  document.getElementById('wlPairAddr').value.trim();
  try{
    const res = await j('/api/wireless/connect', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({address})});
    cfgMsg(res.message || '已连接', res.ok ? 'ok' : 'error');
    if(res.ok){ document.getElementById('wirelessBlock').open = true; readDevice(true); } else refresh();
  }catch(e){ cfgMsg(e.message || '连接失败', 'error'); }
};

document.getElementById('copyGroupBtn').onclick = async () => {
  const txt = '1070660877';
  try{ await navigator.clipboard.writeText(txt); cfgMsg('交流群号已复制：' + txt, 'ok'); }
  catch(e){ cfgMsg('群号：' + txt, 'ok'); }
};

document.getElementById('clearDebugBtn').onclick = async () => {
  try{
    const res = await j('/api/debug/clear', {method:'POST'});
    cfgMsg(res.ok ? ('已清理 ' + (res.cleared || 0) + ' 张调试截图') : '清理失败', res.ok ? 'ok' : 'error');
  }catch(e){ cfgMsg(e.message || '清理失败', 'error'); }
};

/* 模拟器一键探测 / 连接 */
document.getElementById('emuDetectBtn').onclick = async () => {
  const list = document.getElementById('emuList');
  list.innerHTML = '<div class="emu-empty">正在探测本机回环端口…</div>';
  try{
    const res = await j('/api/emulator');
    renderEmus(res.emulators || []);
  }catch(e){ list.innerHTML = '<div class="emu-empty">探测失败：' + e.message + '</div>'; }
};

function renderEmus(emus){
  const list = document.getElementById('emuList');
  if(!emus.length){
    list.innerHTML = '<div class="emu-empty">未探测到运行中的模拟器，请先启动雷电 / MuMu / 夜神 / WSA 后再检测。</div>';
    return;
  }
  list.innerHTML = emus.map((m,i)=>`
    <div class="emu-row">
      <span class="emu-dot ${m.connected?'on':(m.reachable?'reach':'off')}"></span>
      <div class="emu-meta"><b>${m.name}</b><span>${m.addr} · ${m.connected?'已连接':(m.reachable?'端口可达':'未运行')}</span></div>
      <button class="neu-key ghost sm" data-i="${i}" ${m.connected?'disabled':''}>${m.connected?'已连接':'连接'}</button>
    </div>`).join('');
  list.querySelectorAll('button[data-i]').forEach(btn=>{
    btn.onclick = async () => {
      const m = emus[+btn.dataset.i];
      try{
        const res = await j('/api/emulator/connect', {method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({address:m.addr})});
        cfgMsg(res.message || '已连接', res.ok ? 'ok' : 'error');
        if(res.ok){ readDevice(true); } else { refresh(); }
        document.getElementById('emuDetectBtn').click();
      }catch(e){ cfgMsg(e.message || '连接失败', 'error'); }
    };
  });
}
/* ================= 无线调试 / 模拟器 / 作者群 / 推广 结束 ================= */
/* ================= 机型参数结束 ================= */
/* ================= 旧版 iPhone WDA ================= */
const wdaStateLabels = {
  ready:['已就绪','ok'],
  expired:['需续签','err'],
  no_account:['需登录','warn'],
  not_installed:['需安装','warn'],
  stopped:['待启动',''],
  unsupported:['不支持','err'],
  coredevice:['免签直连','ok'],
  unknown:['待读取','']
};

function wdaStateView(st){
  st = st || {};
  const item = wdaStateLabels[st.state] || ['待检查',''];
  return {label:item[0], level:item[1]};
}

function renderWdaCard(st){
  if(!st || typeof st !== 'object') return;
  wdaStatus = st;
  const ios = currentPlatform === 'ios';
  wdaCard.classList.toggle('show', ios);
  if(!ios) return;

  const mode = st.mode || 'unknown';
  const view = wdaStateView(st);
  wdaCard.classList.toggle('coredevice', mode === 'coredevice');
  const title = document.getElementById('wdaCardTitle');
  const sub = document.getElementById('wdaCardSub');
  const copy = document.getElementById('wdaCardCopy');
  const chip = document.getElementById('wdaCardChip');
  const btn = document.getElementById('wdaCardBtn');

  if(mode === 'coredevice'){
    title.textContent = 'iPhone 免签直连';
    sub.textContent = 'iOS ' + (st.ios || '27+') + ' · 无需安装 WDA';
    copy.textContent = '这台 iPhone 可直接开始任务，不需要 Apple ID、证书或续签。';
    chip.textContent = '免签直连';
    chip.className = 'wda-chip ok';
    btn.textContent = '无需配置';
    return;
  }
  if(mode === 'unsupported'){
    title.textContent = 'iPhone 系统版本过低';
    sub.textContent = 'iOS ' + (st.ios || '?') + ' · 未纳入当前兼容范围';
    copy.textContent = '当前版本支持 iOS 17.0 及以上；请先升级 iPhone 系统。';
    chip.textContent = '不支持';
    chip.className = 'wda-chip err';
    btn.textContent = '查看兼容说明';
    return;
  }
  if(mode === 'wda'){
    title.textContent = '旧版 iPhone 兼容通道';
    sub.textContent = 'iOS ' + (st.ios || '17–26') + ' · 免费签名约 7 天';
    copy.textContent = st.busy
      ? (st.step || '正在处理 WDA，请稍候…')
      : (st.message || '点开后按向导安装并启动 WDA。');
    chip.textContent = st.busy ? '处理中' : view.label;
    chip.className = 'wda-chip ' + (st.busy ? 'warn' : view.level);
    btn.textContent = st.running ? '查看 WDA 状态' : '打开 WDA 配置';
    return;
  }

  title.textContent = 'iPhone 兼容模式';
  sub.textContent = st.ios ? ('iOS ' + st.ios + ' · 等待检测') : '连接并读取 iPhone 后自动判断';
  copy.textContent = st.message || 'iOS 27+ 免签直连；iOS 17–26 可在这里一键安装 WDA。';
  chip.textContent = view.label;
  chip.className = 'wda-chip ' + view.level;
  btn.textContent = '打开兼容配置';
}

function renderWdaModal(st){
  if(!st || typeof st !== 'object') return;
  const locked = !!st.busy || wdaRequestBusy;
  const mode = st.mode || 'unknown';
  const view = wdaStateView(st);
  const account = st.account_logged_in
    ? ('已登录 ' + (st.account_masked || '')) : '未登录';
  document.getElementById('wdaVersion').textContent =
    st.ios ? ('iOS ' + st.ios) : '未读取';
  document.getElementById('wdaAccount').textContent = account;
  document.getElementById('wdaInstalled').textContent =
    st.installed ? '已安装' : (mode === 'coredevice' ? '无需安装' : '未安装');
  document.getElementById('wdaRunning').textContent =
    st.running ? '已就绪' : '未启动';
  document.getElementById('wdaInstalled').title = st.bundle_id || '';
  let days = '尚未安装';
  if(mode === 'coredevice') days = '无需签名';
  else if(st.needs_resign) days = '已过期';
  else if(st.days_left !== null && st.days_left !== undefined) days = '约 ' + st.days_left + ' 天';
  else if(st.installed) days = '待检测';
  document.getElementById('wdaDays').textContent = days;
  document.getElementById('wdaDays').title = st.expires_at || '';
  document.getElementById('wdaStep').textContent =
    locked ? (st.step || '处理中…') : view.label;
  document.getElementById('wdaStep').title = st.message || st.error || '';

  const bar = document.getElementById('wdaProgress');
  const fill = document.getElementById('wdaProgressBar');
  const progress = (typeof st.progress === 'number') ? st.progress : null;
  bar.classList.toggle('show', !!st.busy || progress !== null);
  fill.style.width = Math.max(0, Math.min(100, progress === null ? 0 : progress)) + '%';

  const install = document.getElementById('wdaInstall');
  install.textContent = st.needs_resign ? '续签 WDA'
    : (st.installed ? '重新安装 / 续签 WDA' : '安装 / 续签 WDA');
  install.disabled = locked || mode === 'coredevice' || mode === 'unsupported';
  document.getElementById('wdaLogin').disabled = locked || mode === 'coredevice';
  document.getElementById('wdaCheck').disabled = locked;
  document.getElementById('wdaStart').disabled =
    locked || mode !== 'wda' || !st.installed || !!st.running || !!st.needs_resign;
  document.getElementById('wdaStop').disabled = locked || mode !== 'wda' || !st.running;
  document.getElementById('wdaLogout').disabled = locked;
}

async function refreshWda(force){
  if(wdaFetchBusy) return;
  if(!force && Date.now() - wdaFetchTs < 1600) return;
  wdaFetchBusy = true;
  wdaFetchTs = Date.now();
  try{
    const st = await j('/api/wda/status');
    renderWdaCard(st);
    renderWdaModal(st);
  }catch(e){
    if(wdaModal.classList.contains('show'))
      wdaLogLine('读取 WDA 状态失败：' + (e.message || '未知错误'), 'error');
  }finally{
    wdaFetchBusy = false;
  }
}

function wdaLogLine(text, level){
  if(!wdaLog) return;
  const stick = wdaLog.scrollHeight - wdaLog.scrollTop - wdaLog.clientHeight < 45;
  const line = document.createElement('div');
  if(level) line.className = level;
  line.textContent = '[' + new Date().toLocaleTimeString('zh-CN', {hour12:false}) + '] ' + text;
  wdaLog.appendChild(line);
  while(wdaLog.childElementCount > 240) wdaLog.removeChild(wdaLog.firstChild);
  if(stick) wdaLog.scrollTop = wdaLog.scrollHeight;
}

async function pullWdaLog(){
  if(wdaLogBusy || !wdaModal.classList.contains('show')) return;
  wdaLogBusy = true;
  try{
    const d = await j('/api/wda/log?since=' + wdaLogSince);
    if(d.items && d.items.length){
      for(const it of d.items) wdaLogLine(it[2], it[1]);
    }
    wdaLogSince = d.total;
  }catch(e){
  }finally{
    wdaLogBusy = false;
  }
}

function startWdaPolling(){
  wdaLogSince = 0;
  if(wdaLog) wdaLog.innerHTML = '';
  refreshWda(true);
  pullWdaLog();
}

function openWda(){
  if(wdaStatus.mode === 'coredevice'){
    cfgMsg('这台 iPhone 使用 iOS 27+ 免签直连，不需要安装 WDA', 'ok');
    return;
  }
  wdaModal.classList.add('show');
  document.body.style.overflow = 'hidden';
  renderWdaModal(wdaStatus);
  startWdaPolling();
}

function closeWda(){
  wdaModal.classList.remove('show');
  document.body.style.overflow = '';
}

function pollWda(){
  if(!wdaModal.classList.contains('show')) return;
  refreshWda(false);
  pullWdaLog();
}

async function wdaAction(action){
  if(wdaRequestBusy) return;
  wdaRequestBusy = true;
  renderWdaModal(wdaStatus);
  try{
    const d = await j('/api/wda/action', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action})
    });
    if(d.status){
      wdaStatus = d.status;
      renderWdaCard(d.status);
      renderWdaModal(d.status);
    }
    if(action === 'check'){
      cfgMsg('WDA 状态已刷新', 'ok');
    }else if(action === 'login'){
      cfgMsg('已打开 Impactor；登录完成后回到这里点「检查状态」', 'ok');
    }else if(action === 'stop'){
      cfgMsg('WDA 已停止', 'ok');
    }else if(action === 'logout'){
      cfgMsg('本机 Apple ID 登录信息已清除', 'ok');
    }
    setTimeout(() => refreshWda(true), 350);
  }catch(e){
    wdaLogLine(e.message || 'WDA 操作失败', 'error');
    cfgMsg(e.message || 'WDA 操作失败', 'error');
    setTimeout(() => refreshWda(true), 500);
  }finally{
    wdaRequestBusy = false;
    renderWdaModal(wdaStatus);
  }
}

wdaCard.addEventListener('click', openWda);
wdaCard.addEventListener('keydown', e => {
  if(e.key === 'Enter' || e.key === ' '){
    e.preventDefault();
    openWda();
  }
});
document.getElementById('wdaClose').onclick = closeWda;
document.getElementById('wdaInstall').onclick = () => wdaAction('install');
document.getElementById('wdaLogin').onclick = () => wdaAction('login');
document.getElementById('wdaStart').onclick = () => wdaAction('start');
document.getElementById('wdaCheck').onclick = () => wdaAction('check');
document.getElementById('wdaStop').onclick = () => wdaAction('stop');
document.getElementById('wdaLogout').onclick = () => {
  if(confirm('确定清除保存在本机的 Apple ID 登录信息？')) wdaAction('logout');
};
wdaModal.addEventListener('click', e => {
  if(e.target === wdaModal) closeWda();
});
/* ================= 旧版 iPhone WDA 结束 ================= */

/* 模拟器官网下载弹窗 */
const emuModal = document.getElementById('emuModal');
function openEmu(){ emuModal.classList.add('show'); document.body.style.overflow = 'hidden'; }
function closeEmu(){ emuModal.classList.remove('show'); document.body.style.overflow = ''; }
document.getElementById('emuInstallBtn').onclick = openEmu;
document.getElementById('emuClose').onclick = closeEmu;
emuModal.addEventListener('click', e => { if(e.target === emuModal) closeEmu(); });

document.addEventListener('keydown', e => {
  if(e.key !== 'Escape') return;
  if(wdaModal.classList.contains('show')) closeWda();
  else if(emuModal.classList.contains('show')) closeEmu();
  else if(previewCard.classList.contains('zoomed')) setPreviewZoom(false);
});

/* ================= 明暗主题 ================= */
function applyTheme(t){
  document.body.classList.toggle('dark', t === 'dark');
  const b = document.getElementById('themebtn');
  if (b) b.textContent = (t === 'dark') ? '切换亮色' : '切换暗色';
  try{ localStorage.setItem('qishui_theme2', t); }catch(e){}
}
document.getElementById('themebtn').onclick = () => {
  applyTheme(document.body.classList.contains('dark') ? 'light' : 'dark');
};
let savedTheme = 'light';
try{ savedTheme = localStorage.getItem('qishui_theme2') || 'light'; }catch(e){}
applyTheme(savedTheme);
/* ================= 明暗主题结束 ================= */
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/avatar.png":
            try:
                with open(AVATAR_PATH, "rb") as f:
                    return self._send(200, f.read(), "image/png")
            except OSError:
                return self._send(404, b"", "image/png")

        if path == "/api/status":
            if not S.running and time.time() - S.device_ts > 2.0:
                detect_device()
            return self._send(200, json.dumps({
                "running": S.running,
                "clicks": S.clicks,
                "rounds": S.rounds,
                "device": S.device,
                "wda_prompt": bool(S.wda_prompt),
                "wda": WDA.peek() if q.PLATFORM == "ios" else None,
                "settings": {"mute": bool(q.MUTE_ON_START),
                             "skip": bool(q.ENABLE_SKIP),
                             "fast_ad": bool(q.AD_FAST_MODE),
                             "ocr_width": q.OCR_MAX_WIDTH},
                "vip": {"days": vip_days(), "total": int(S.vip["total"]),
                        "per": int(S.vip["per"]), "cap": int(S.vip["cap"]),
                        "start_days": int(S.vip["start_days"]),
                        "real_days": int(S.vip.get("real_days", -1)),
                        "estimate": vip_estimate()},
            }, ensure_ascii=False))

        if path == "/api/log":
            since = 0
            if "since=" in self.path:
                try:
                    since = int(self.path.split("since=")[1].split("&")[0])
                except Exception:
                    since = 0
            total, items = S.snapshot_logs(since)
            return self._send(200, json.dumps({"total": total, "items": items},
                                              ensure_ascii=False))

        if path == "/api/profile":
            if "read=1" in self.path:
                params = parse_qs(urlparse(self.path).query)
                platform = (params.get("platform") or [""])[0]
                wda = (params.get("wda") or [""])[0]
                bundle = (params.get("bundle") or [""])[0]
                if platform:
                    q.configure_platform(platform, wda, bundle)
                q.screen_cache = None          # 强制重新读 wm size，换手机时不会拿到旧值
                q._auto_serial["ts"] = 0.0     # 顺便重新枚举设备
                info = q.get_device_info(force=True)
                apply_device_info(info)
                return self._send(200, json.dumps(info, ensure_ascii=False))
            params = parse_qs(urlparse(self.path).query)
            platform = (params.get("platform") or [""])[0]
            return self._send(200, json.dumps(q.read_profile(platform or None),
                                              ensure_ascii=False))

        if path == "/api/frame":
            if S.frame:
                return self._send(200, S.frame, "image/jpeg")
            return self._send(204, b"", "image/jpeg")

        if path == "/api/wda/status":
            deep = "deep=1" in self.path
            status = WDA.status(device=dict(S.device or {}), deep=deep)
            return self._send(200, json.dumps(status, ensure_ascii=False))

        if path == "/api/wda/log":
            since = 0
            if "since=" in self.path:
                try:
                    since = int(self.path.split("since=")[1].split("&")[0])
                except Exception:
                    since = 0
            total, items = WDA.snapshot_logs(since)
            return self._send(200, json.dumps({"total": total, "items": items},
                                              ensure_ascii=False))

        if path == "/api/stats":
            return self._send(200, json.dumps(stats_summary(), ensure_ascii=False))

        if path == "/api/emulator":
            try:
                emus = q.detect_emulators()
            except Exception as e:
                emus = [{"name": "探测失败", "addr": "", "reachable": False,
                         "connected": False, "state": str(e)}]
            return self._send(200, json.dumps({"emulators": emus}, ensure_ascii=False))

        if path == "/api/log/download":
            try:
                if S.log_file and os.path.isfile(S.log_file):
                    with open(S.log_file, "rb") as f:
                        body = f.read()
                    fname = os.path.basename(S.log_file)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Disposition",
                                     f"attachment; filename=\"{fname}\"")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            except Exception:
                pass
            return self._send(404, json.dumps({"ok": False}))

        return self._send(404, json.dumps({"ok": False}))

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {}

        if path == "/api/start":
            result = start_run()
            return self._send(200, json.dumps(result, ensure_ascii=False))

        if path == "/api/stop":
            stop_run()
            return self._send(200, json.dumps({"ok": True}))

        if path == "/api/wda/action":
            action = str(data.get("action") or "").strip().lower()
            result = WDA.action(action, dict(S.device or {}))
            if result.get("ok"):
                S.wda_prompt = False
            code = 200 if result.get("ok") else 400
            return self._send(code, json.dumps(result, ensure_ascii=False))

        if path == "/api/wireless/pair":
            addr = str(data.get("address") or "").strip()
            code = str(data.get("code") or "").strip()
            ok, msg = q.adb_pair(addr, code)
            S.log(("无线配对：" if ok else "无线配对失败：") + msg, "ok" if ok else "error")
            return self._send(200 if ok else 400,
                              json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))

        if path == "/api/wireless/connect":
            addr = str(data.get("address") or "").strip()
            ok, msg = q.adb_connect(addr)
            if ok:
                apply_device_info(q.get_device_info(force=True))
            S.log(("无线直连：" if ok else "无线直连失败：") + msg, "ok" if ok else "error")
            return self._send(200 if ok else 400,
                              json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))

        if path == "/api/emulator/connect":
            addr = str(data.get("address") or "").strip()
            ok, msg = q.adb_connect(addr)
            if ok:
                apply_device_info(q.get_device_info(force=True))
            S.log(("模拟器连接：" if ok else "模拟器连接失败：") + msg, "ok" if ok else "error")
            return self._send(200 if ok else 400,
                              json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))

        if path == "/api/debug/clear":
            cleared = 0
            try:
                d = getattr(q, "DEBUG_DIR", "")
                if d and os.path.isdir(d):
                    for f in os.listdir(d):
                        if f.lower().endswith(".png"):
                            try:
                                os.remove(os.path.join(d, f))
                                cleared += 1
                            except Exception:
                                pass
            except Exception as e:
                S.log(f"清理调试截图失败：{e}", "error")
            S.log(f"已清理 {cleared} 张调试截图", "dim")
            return self._send(200, json.dumps({"ok": True, "cleared": cleared}))

        if path == "/api/settings":
            if "mute" in data:
                q.MUTE_ON_START = bool(data["mute"])
                S.log(f"设置：静音 = {'开' if q.MUTE_ON_START else '关'}", "dim")
            if "skip" in data:
                q.ENABLE_SKIP = bool(data["skip"])
                S.log(f"设置：允许跳过 = {'开' if q.ENABLE_SKIP else '关'}", "dim")
            if "fast_ad" in data:
                q.AD_FAST_MODE = bool(data["fast_ad"])
                S.log(f"设置：广告极速 = {'开' if q.AD_FAST_MODE else '关'}", "dim")
            if "ocr_width" in data:
                try:
                    q.OCR_MAX_WIDTH = max(600, min(1200, int(data["ocr_width"])))
                    S.log(f"设置：OCR 宽度 = {q.OCR_MAX_WIDTH}", "dim")
                except Exception:
                    pass
            return self._send(200, json.dumps({"ok": True}))

        if path == "/api/profile":
            if data.get("select_only"):
                platform = str(data.get("platform") or "").strip().lower()
                if platform not in ("android", "ios"):
                    return self._send(400, json.dumps({"ok": False, "error": "未知平台"},
                                                      ensure_ascii=False))
                current = q.read_profile(platform)
                current["platform"] = platform
                if platform == "ios":
                    current["ios_wda"] = str(data.get("ios_wda") or current.get("ios_wda")
                                               or q.IOS_WDA_URL).strip().rstrip("/")
                    current["ios_bundle"] = str(data.get("ios_bundle")
                                                  or current.get("ios_bundle")
                                                  or q.IOS_BUNDLE_ID).strip()
                q.save_profile(current)
                S.log("平台已切换：" + ("iPhone / USB 免签直连" if platform == "ios"
                                         else "Android / ADB"), "dim")
                return self._send(200, json.dumps({"ok": True, "profile": q.read_profile(platform)},
                                                  ensure_ascii=False))
            ok = q.save_profile(data)
            q.screen_cache = None
            try:
                if data.get("ocr_width"):
                    q.OCR_MAX_WIDTH = int(data["ocr_width"])
            except Exception:
                pass
            S.log("⚙️ 机型参数已保存：%s %sx%s，OCR宽 %s" % (
                data.get("name") or "自定义",
                data.get("width") or "?", data.get("height") or "?",
                data.get("ocr_width") or q.OCR_MAX_WIDTH))
            return self._send(200, json.dumps({"ok": ok}))

        if path == "/api/vip":
            try:
                if "start_days" in data:
                    S.vip["start_days"] = max(0, int(data["start_days"]))
                if "per" in data:
                    S.vip["per"] = max(1, int(data["per"]))
                if "cap" in data:
                    S.vip["cap"] = max(1, int(data["cap"]))
                if "total" in data:
                    S.vip["total"] = max(0, int(data["total"]))
                if "real_days" in data:
                    S.vip["real_days"] = int(data["real_days"])
                save_vip()
                S.log(f"设置：起始 {S.vip['start_days']} 天 / 每 {S.vip['per']} 条 1 天 / 上限 {S.vip['cap']} 天", "dim")
            except Exception as e:
                S.log(f"天数设置失败：{e}", "error")
            return self._send(200, json.dumps({"ok": True}))

        return self._send(404, json.dumps({"ok": False}))


def main():
    real_stdout = sys.stdout
    try:
        sys.stdout = Tee(real_stdout)
    except Exception:
        pass

    load_vip()
    load_stats()
    q.load_profile()
    S.log("控制台已启动", "ok")

    # ---- 环境自检：换电脑/换手机时，缺什么直接写在日志里 ----
    if q.PLATFORM == "ios":
        S.log("平台：iPhone / USB 免签直连（iOS 27.0+；低版本使用 WDA）", "dim")
    else:
        try:
            ap = q.adb_path()
            if ap == "adb" or not os.path.exists(ap):
                S.log("没找到 adb.exe：请确认 platform-tools 目录完整，或在右侧「ADB」填绝对路径", "error")
            else:
                S.log(f"adb：{ap}", "dim")
            ver = q.adb(["version"]) or ""
            m = re.search(r"version\s+([\d.]+)", ver)
            if m:
                S.log(f"adb 版本：{m.group(1)}", "dim")
            else:
                S.log("adb 无法执行：检查数据线、驱动，或手机是否点了「允许调试」", "warn")
        except Exception as e:
            S.log(f"环境自检异常：{e}", "warn")

    if detect_device():
        if q.PLATFORM == "ios":
            S.log(f"设备：{S.device.get('name')}  iOS {S.device.get('ios')}"
                  f"  Build {S.device.get('build') or '?'}  {S.device.get('driver') or 'USB'}", "ok")
            if S.device.get("developer_mode") is False:
                S.log("开发者模式未开启：进入「设置 → 隐私与安全性 → 开发者模式」开启并重启", "warn")
            elif S.device.get("needs_wda"):
                S.log(S.device.get("hint") or "iOS 26.x 及以下需要 WebDriverAgent 才能自动点击", "warn")
            elif not S.device.get("ready"):
                S.log("iPhone 参数已读取。点「开始」会自动准备免签直连，首次可能需要几分钟", "info")
        else:
            S.log(f"设备：{S.device.get('model')}  {S.device.get('w')}×{S.device.get('h')}  Android {S.device.get('android')}", "ok")
    else:
        if q.PLATFORM == "ios":
            S.log(S.device.get("error") or "未检测到 iPhone：请插 USB、解锁并点「信任此电脑」", "warn")
        else:
            S.log("未检测到设备，请插好 USB 并允许调试", "warn")
    S.log(f"免费听天数：预计 {vip_days()} 天（累计 {S.vip['total']} 条，上限 {S.vip['cap']} 天）", "info")

    threading.Thread(target=preview_worker, daemon=True).start()
    threading.Thread(target=ocr_prewarm_worker, daemon=True).start()
    threading.Thread(target=days_bootstrap_worker, daemon=True).start()

    port = PORT
    for p in range(PORT, PORT + 12):
        try:
            with socket.socket() as sk:
                sk.bind(("127.0.0.1", p))
            port = p
            break
        except OSError:
            continue
    if port != PORT:
        S.log(f"端口 {PORT} 被占用，已改用 {port}", "warn")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"\n  控制台已就绪 -> {url}")
    print("  关闭这个窗口即退出\n")
    try:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    except Exception:
        pass

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        S.stop_flag.set()
        srv.server_close()


if __name__ == "__main__":
    main()
