"""BJTU Course Platform weekly homework & lab checker with Playwright + Feishu Webhook.

Flow:
1. Open https://mis.bjtu.edu.cn/home/ using a persistent Chrome/Chromium browser context.
2. If redirected to BJTU SSO (sso.bjtu.edu.cn), detect CAPTCHA (never bypass it);
   otherwise fill credentials from local .env and log in.
3. Open 「交大课程平台」 from MIS (or follow /module/module/104/).
4. Query all courses for the current semester and fetch 「课程考核」 -> 作业 & 实验
   (via authenticated in-page /ve/back/ API calls, with UI navigation fallback).
5. Filter to items that are unsubmitted OR not yet past deadline.
6. Print Markdown summary to stdout, save logs/latest_report.md, and push Feishu card.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from feishu_notifier import send_feishu_alert, send_feishu_card


def load_env_safe(env_path: Path) -> dict[str, str]:
    """Load key=value pairs verbatim without truncating `#` or expanding `$` in passwords."""
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            values[key] = val
    return values

# Ensure UTF-8 console output on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PROJECT_DIR = Path(__file__).resolve().parent
DATA_DIR = PROJECT_DIR / "data"
PROFILE_DIR = DATA_DIR / "browser_profile"
LOGS_DIR = PROJECT_DIR / "logs"

TZ_SHANGHAI = timezone(timedelta(hours=8))
MIS_HOME_URL = "https://mis.bjtu.edu.cn/home/"
MIS_COURSE_MODULE_URL = "https://mis.bjtu.edu.cn/module/module/104/"


@dataclass
class CourseInfo:
    course_id: str
    name: str
    teacher: str = ""
    raw: dict[str, Any] | None = None


@dataclass
class TaskItem:
    course_id: str
    course_name: str
    category: str  # "作业" / "实验" / "课程报告"
    title: str
    open_time: str = ""
    end_time: str = ""
    end_dt_iso: str = ""
    makeup_time: str = ""
    submitted: bool | None = None
    status_label: str = "未知"
    score: str = ""
    submit_time: str = ""
    source: str = "api"


def now_shanghai() -> datetime:
    return datetime.now(TZ_SHANGHAI)


def parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1e11:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=TZ_SHANGHAI)
        except (OSError, OverflowError, ValueError):
            return None

    s = str(value).strip()
    if not s or s.lower() in {"null", "none", "-", "--", "无"}:
        return None

    if s.isdigit():
        return parse_datetime(int(s))

    # Extract standard YYYY-MM-DD HH:MM[:SS] or YYYY/MM/DD HH:MM[:SS]
    m = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[T\s]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", s)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if m.group(4) is not None:
            hour = int(m.group(4))
            minute = int(m.group(5))
            second = int(m.group(6)) if m.group(6) is not None else 0
        else:
            hour, minute, second = 23, 59, 59
        try:
            return datetime(year, month, day, hour, minute, second, tzinfo=TZ_SHANGHAI)
        except ValueError:
            return None
    return None


def format_countdown(end_dt: datetime | None, now: datetime) -> str:
    if end_dt is None:
        return "截止时间未知"
    delta = end_dt - now
    total_seconds = int(delta.total_seconds())
    if total_seconds < 0:
        over = abs(total_seconds)
        days, rem = divmod(over, 86400)
        hours = rem // 3600
        if days > 0:
            return f"已截止 {days}天{hours}小时"
        if hours > 0:
            return f"已截止 {hours}小时"
        return "刚刚截止"
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"剩余 {days}天{hours}小时"
    if hours > 0:
        return f"剩余 {hours}小时{minutes}分"
    return f"剩余 {max(minutes, 1)}分钟"


def first_non_empty(obj: dict[str, Any], keys: list[str]) -> Any:
    for k in keys:
        if k in obj and obj[k] is not None and str(obj[k]).strip() != "":
            return obj[k]
    return None


def infer_submission_status(raw: dict[str, Any]) -> tuple[bool | None, str]:
    """Infer (is_submitted, human_label) from diverse BJTU /ve/back/ JSON schemas."""
    text_candidates = [
        raw.get("subStatus"),
        raw.get("stuStatus"),
        raw.get("submitStatus"),
        raw.get("stu_sub_status"),
        raw.get("sub_status"),
        raw.get("statusName"),
        raw.get("hwStatus"),
        raw.get("answerStatus"),
        raw.get("status"),
    ]
    submit_time = first_non_empty(
        raw,
        ["subTime", "submitTime", "submit_time", "stuSubTime", "sub_date", "answerTime"],
    )
    stu_score = first_non_empty(raw, ["stu_score", "stuScore", "lastScore", "grade", "finalScore"])
    stu_hw_id = first_non_empty(raw, ["snId", "stuHwId", "stu_hw_id", "subId", "answerId"])

    # 1. Explicit text keywords
    for val in text_candidates:
        if val is None:
            continue
        s = str(val).strip()
        if not s:
            continue
        if any(k in s for k in ["已打回", "退回", "重做", "驳回"]):
            return False, s
        if any(k in s for k in ["未提交", "未交", "未做", "未完成", "草稿", "暂存", "待提交"]):
            return False, s
        if any(k in s for k in ["已提交", "已交", "已批阅", "已批改", "已评分", "已完成", "待批阅", "已互评"]):
            return True, s

    # 2. Numeric codes specifically on submission-status fields (not generic task status)
    for key in ["subStatus", "stuStatus", "submitStatus", "stu_sub_status", "sub_status", "isSubmit", "is_submit"]:
        val = raw.get(key)
        if val is None or str(val).strip() == "":
            continue
        if isinstance(val, bool):
            return val, ("已提交" if val else "未提交")
        s = str(val).strip()
        if s in {"0", "-1", "false", "False"}:
            return False, "未提交"
        if s in {"1", "2", "3", "true", "True"}:
            return True, "已提交"

    # 3. Secondary signals: submit_time / stu_hw_id / actual student score (NOT full-points `score`)
    if submit_time and str(submit_time).strip() not in {"0", "-", "--", "null", "None"}:
        return True, "已提交"
    if stu_hw_id is not None and str(stu_hw_id).strip() not in {"", "0", "-1", "null", "None"}:
        return True, "已提交"
    if stu_score is not None and str(stu_score).strip() not in {"", "-", "--", "null", "None", "未公布成绩", "暂未公布"}:
        return True, f"已评分({stu_score})"

    # 4. Fallback: check raw "status" numeric only if nothing else matched
    status_val = raw.get("status")
    if status_val is not None and str(status_val).strip() != "":
        return False, f"状态({status_val})"
    return False, "未提交"


def launch_browser_context(p: Any, *, headless: bool) -> BrowserContext:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    common_kwargs: dict[str, Any] = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": headless,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "viewport": {"width": 1366, "height": 900},
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    try:
        return p.chromium.launch_persistent_context(channel="chrome", **common_kwargs)
    except Exception:
        return p.chromium.launch_persistent_context(**common_kwargs)


def has_visible_captcha(page: Page) -> bool:
    """Detect whether the current login page (or any child iframe) displays an active CAPTCHA."""
    captcha_selectors = [
        'input[name*="captcha" i]',
        'input[id*="captcha" i]',
        'input[placeholder*="验证码"]',
        'img[src*="captcha" i]',
        'img[id*="captcha" i]',
        'img[alt*="验证码"]',
        ".geetest_widget",
        ".geetest_holder",
        "#tcaptcha_iframe",
        ".nc_wrapper",
        ".verify-img-panel",
        'iframe[src*="captcha" i]',
    ]
    for frame in page.frames:
        for sel in captcha_selectors:
            try:
                loc = frame.locator(sel)
                for idx in range(min(loc.count(), 4)):
                    if loc.nth(idx).is_visible():
                        return True
            except Exception:
                continue
    return False


def is_on_mis_home(url: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.netloc.lower().endswith("mis.bjtu.edu.cn")
        and "sso.bjtu.edu.cn" not in url.lower()
        and "/auth/" not in parsed.path.lower()
        and "login" not in parsed.path.lower()
    )


def find_visible_in_frames(page: Page, selectors: list[str], wait_seconds: float = 10.0) -> tuple[Any, Any, str]:
    """Search main frame and all child iframes for the first visible locator matching selectors."""
    deadline = time.time() + wait_seconds
    while True:
        for frame in page.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel)
                    count = loc.count()
                    for idx in range(min(count, 8)):
                        cand = loc.nth(idx)
                        if cand.is_visible():
                            return frame, cand, sel
                except Exception:
                    continue
        if time.time() >= deadline:
            return None, None, ""
        time.sleep(0.3)


def ensure_mis_login(
    page: Page,
    *,
    username: str,
    password: str,
    headless: bool,
    timeout_ms: int,
) -> None:
    """Open MIS home and log in via SSO if needed. Never bypasses CAPTCHAs."""
    page.goto(MIS_HOME_URL, wait_until="domcontentloaded", timeout=timeout_ms)
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except PlaywrightTimeoutError:
        pass

    if is_on_mis_home(page.url):
        print("[INFO] 已复用持久化会话，直接进入北交大 MIS。")
        return

    print(f"[INFO] 当前处于登录页: {page.url}")

    # Check CAPTCHA across frames before attempting automated login
    if has_visible_captcha(page):
        if headless:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            shot = LOGS_DIR / "login_captcha.png"
            page.screenshot(path=str(shot), full_page=True)
            raise RuntimeError(
                f"CAPTCHA_REQUIRED: 北交大统一身份认证出现验证码，无法在无头模式下自动绕过。"
                f"请运行 `--headed` 手动登录一次以刷新本地会话（截图已保存至 {shot}）。"
            )
        print("[ACTION] 检测到验证码，请在弹出的浏览器窗口中手动完成登录（最多等待 180 秒）...")
        page.wait_for_url(lambda u: is_on_mis_home(u), timeout=180_000)
        print("[INFO] 手动登录成功。")
        return

    if not username or not password:
        if headless:
            raise PermissionError(
                "MISSING_CREDENTIALS: 本地会话已失效，且 .env 中尚未填写 BJTU_USERNAME / BJTU_PASSWORD。"
            )
        print("[ACTION] .env 未配置账号密码，请在弹出的浏览器窗口中手动登录（最多等待 180 秒）...")
        page.wait_for_url(lambda u: is_on_mis_home(u), timeout=180_000)
        print("[INFO] 手动登录成功。")
        return

    # Ensure password login tab is active if visible
    _, pwd_tab, _ = find_visible_in_frames(page, ['text="密码登录"', 'text="账号登录"'], wait_seconds=2.0)
    if pwd_tab is not None:
        try:
            pwd_tab.click()
            time.sleep(0.3)
        except Exception:
            pass

    # Locate username and password inputs across main page & iframes
    user_selectors = [
        'input[placeholder*="请输入用户名"]',
        'input[placeholder*="用户名"]',
        'input[name="loginname"]',
        'input#username',
        'input[name="username"]',
        'input[placeholder*="学号"]',
        'input[placeholder*="工号"]',
        'input[placeholder*="账号"]',
        'input[type="text"]',
    ]
    pass_selectors = [
        'input[placeholder*="请输入密码"]',
        'input[placeholder*="密码"]',
        'input[type="password"]',
        'input#password',
        'input[name="password"]',
    ]

    login_frame, user_input, u_sel = find_visible_in_frames(page, user_selectors, wait_seconds=12.0)
    pass_frame, pass_input, p_sel = find_visible_in_frames(page, pass_selectors, wait_seconds=6.0)

    if user_input is None or pass_input is None:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        shot = LOGS_DIR / "login_unknown_form.png"
        page.screenshot(path=str(shot), full_page=True)
        frame_urls = [f.url for f in page.frames]
        raise RuntimeError(
            f"无法识别统一身份认证登录表单（当前 URL: {page.url}，frames: {frame_urls}，截图: {shot}）。"
        )

    print(f"[INFO] 已定位登录表单（user={u_sel}, pass={p_sel}, frame={login_frame.url}）")
    user_input.click()
    user_input.fill(username)
    pass_input.click()
    pass_input.fill(password)

    # Optionally check "记住密码" if visible in the same frame
    try:
        rem = (pass_frame or page).locator('label:has-text("记住密码"), input[type="checkbox"]')
        if rem.count() > 0 and rem.first.is_visible():
            pass  # leave unchecked/default unless needed; persistent cookies handle session
    except Exception:
        pass

    submit_selectors = [
        'button:has-text("立即登录")',
        'button:has-text("登录")',
        'input[type="submit"]',
        'button[type="submit"]',
        'a:has-text("立即登录")',
        'a:has-text("登录")',
        '.login-btn',
        '#loginBtn',
        'text="立即登录"',
    ]
    _, submit_btn, s_sel = find_visible_in_frames(page, submit_selectors, wait_seconds=3.0)
    if submit_btn is not None:
        print(f"[INFO] 点击登录按钮 ({s_sel})...")
        submit_btn.click()
    else:
        pass_input.press("Enter")

    try:
        page.wait_for_url(lambda u: is_on_mis_home(u), wait_until="domcontentloaded", timeout=25_000)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except PlaywrightTimeoutError:
            pass
        time.sleep(1.5)
        print("[INFO] 北交大统一身份认证自动登录成功。")
        return
    except PlaywrightTimeoutError:
        if is_on_mis_home(page.url):
            print("[INFO] 北交大统一身份认证自动登录成功（已到达 MIS 首页）。")
            return
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        shot = LOGS_DIR / "login_failed.png"
        page.screenshot(path=str(shot), full_page=True)

        if has_visible_captcha(page):
            if not headless:
                print("[ACTION] 登录后触发验证码，请在浏览器窗口中手动完成验证（最多等待 180 秒）...")
                page.wait_for_url(lambda u: is_on_mis_home(u), timeout=180_000)
                print("[INFO] 手动验证登录成功。")
                return
            raise RuntimeError(
                f"CAPTCHA_REQUIRED: 登录时触发了验证码，无法无头自动绕过。请运行 `--headed` 手动登录一次（截图: {shot}）。"
            )

        err_text = ""
        for fr in page.frames:
            try:
                loc = fr.locator(
                    ".error, .error-msg, .err-msg, .alert, .el-message, .ant-message, "
                    ".msg, #msg, .el-form-item__error, text=/用户名或密码错误|密码错误|账号|锁定/"
                )
                if loc.count() > 0 and loc.first.is_visible():
                    err_text = loc.first.inner_text(timeout=1500).strip()
                    if err_text:
                        break
            except Exception:
                continue
        raise RuntimeError(
            f"LOGIN_FAILED: 自动登录未能进入 MIS 首页（当前 URL: {page.url}，提示: {err_text or '无'}，截图: {shot}）。"
            "请检查 .env 中的学号与密码是否正确。"
        )


def open_course_platform(context: BrowserContext, mis_page: Page, timeout_ms: int) -> Page:
    """From MIS home, open 「交大课程平台」 and return the settled course platform page."""
    link_selectors = [
        'a:has-text("交大课程平台")',
        'text=/交大课程平台/',
        'a:has-text("课程平台")',
        'a[href*="/module/module/104"]',
        'text="交大课程平台"',
        'text="课程平台"',
    ]

    target_loc = None
    for sel in link_selectors:
        loc = mis_page.locator(sel)
        if loc.count() > 0:
            for idx in range(min(loc.count(), 5)):
                cand = loc.nth(idx)
                try:
                    if cand.is_visible():
                        target_loc = cand
                        break
                except Exception:
                    continue
        if target_loc is not None:
            break

    course_page = mis_page
    if target_loc is not None:
        print("[INFO] 在 MIS 首页找到「交大课程平台」入口，正在进入...")
        existing_pages = list(context.pages)
        try:
            with context.expect_page(timeout=8000) as new_page_info:
                target_loc.click()
            course_page = new_page_info.value
        except PlaywrightTimeoutError:
            # Either navigated in same tab or opened late
            if len(context.pages) > len(existing_pages):
                course_page = context.pages[-1]
            else:
                course_page = mis_page
    else:
        print("[INFO] 未在 MIS 首页直接定位到按钮，尝试通过模块直链进入课程平台...")
        course_page.goto(MIS_COURSE_MODULE_URL, wait_until="domcontentloaded", timeout=timeout_ms)

    # Wait for redirects from mis.bjtu.edu.cn / sso.bjtu.edu.cn to finish
    deadline = time.time() + max(timeout_ms / 1000.0, 20.0)
    while time.time() < deadline:
        try:
            course_page.wait_for_load_state("domcontentloaded", timeout=5000)
        except PlaywrightTimeoutError:
            pass
        cur_url = course_page.url
        host = urlparse(cur_url).netloc.lower()
        if host and "mis.bjtu.edu.cn" not in host and "sso.bjtu.edu.cn" not in host and cur_url != "about:blank":
            break
        # Check if MIS opened another tab during redirect
        for p in context.pages:
            p_host = urlparse(p.url).netloc.lower()
            if p_host and "mis.bjtu.edu.cn" not in p_host and "sso.bjtu.edu.cn" not in p_host and p.url != "about:blank":
                course_page = p
                break
        time.sleep(0.5)

    try:
        course_page.wait_for_load_state("networkidle", timeout=10000)
    except PlaywrightTimeoutError:
        pass

    parsed_cp = urlparse(course_page.url)
    print(f"[INFO] 已进入交大课程平台: {parsed_cp.scheme}://{parsed_cp.netloc}{parsed_cp.path}")
    return course_page


def fetch_json_in_page(page: Page, url: str, *, session_id: str = "") -> Any:
    """Fetch a same-origin URL inside the authenticated Playwright page context."""
    result = page.evaluate(
        """async ({ targetUrl, sid }) => {
            try {
                const headers = { "X-Requested-With": "XMLHttpRequest" };
                if (sid) {
                    headers["sessionid"] = sid;
                }
                const resp = await fetch(targetUrl, {
                    method: "GET",
                    credentials: "include",
                    headers
                });
                const text = await resp.text();
                return { ok: resp.ok, status: resp.status, url: resp.url, text };
            } catch (err) {
                return { ok: false, status: 0, url: targetUrl, error: String(err), text: "" };
            }
        }""",
        {"targetUrl": url, "sid": session_id},
    )
    if not result.get("ok"):
        return None
    text = (result.get("text") or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw_text": text[:1000]}


def extract_xq_code(data: Any) -> str | None:
    if isinstance(data, dict):
        res = data.get("result")
        if isinstance(res, list):
            # Prefer the semester explicitly marked currentFlag == 2
            for item in res:
                if isinstance(item, dict) and str(item.get("currentFlag")) == "2":
                    code = item.get("xqCode") or item.get("xq_code")
                    if code:
                        return str(code)
        for k in ["xqCode", "xq_code", "currentXqCode", "code"]:
            val = data.get(k)
            if isinstance(val, (str, int)) and re.match(r"^\d{4}[-_]?\d{4}[-_]?\d", str(val)):
                return str(val)
        for v in data.values():
            found = extract_xq_code(v)
            if found:
                return found
    elif isinstance(data, list):
        for item in data:
            found = extract_xq_code(item)
            if found:
                return found
    return None


def find_list_in_json(data: Any, preferred_keys: list[str]) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in preferred_keys:
            val = data.get(k)
            if isinstance(val, list) and (not val or isinstance(val[0], dict)):
                return [x for x in val if isinstance(x, dict)]
        # Recurse into nested dicts (e.g. data.result.courseList)
        for v in data.values():
            if isinstance(v, dict):
                found = find_list_in_json(v, preferred_keys)
                if found:
                    return found
        # Fallback: first list of dicts anywhere
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return [x for x in v if isinstance(x, dict)]
    return []


def extract_total_pages(data: Any) -> int:
    if not isinstance(data, dict):
        return 1
    for k in ["totalPage", "totalPages", "pages", "pageCount"]:
        v = data.get(k)
        if isinstance(v, int) and v >= 1:
            return v
        if isinstance(v, str) and v.isdigit():
            return max(1, int(v))
    for v in data.values():
        if isinstance(v, dict):
            tp = extract_total_pages(v)
            if tp > 1:
                return tp
    return 1


def detect_ve_base_url(page_url: str) -> str:
    parsed = urlparse(page_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if "/ve/" in parsed.path or parsed.path.endswith("/ve"):
        return f"{origin}/ve"
    return f"{origin}/ve"


def scrape_via_ve_api(
    page: Page,
    *,
    include_reports: bool = False,
    session_id: str = "",
    prefetched_xq_code: str | None = None,
    prefetched_courses: list[dict[str, Any]] | None = None,
) -> tuple[list[CourseInfo], list[TaskItem], dict[str, Any]]:
    """Query current semester, courses, and homework/labs via /ve/back/ JSON endpoints."""
    ve_base = detect_ve_base_url(page.url)
    debug_info: dict[str, Any] = {"ve_base": ve_base, "has_session_id": bool(session_id)}

    # If session_id wasn't captured passively, try reading it from getArticleList or page globals
    if not session_id:
        art = fetch_json_in_page(page, f"{ve_base}/back/coursePlatform/message.shtml?method=getArticleList")
        if isinstance(art, dict) and art.get("sessionId"):
            session_id = str(art["sessionId"]).strip()
            debug_info["has_session_id"] = True

    xq_code = prefetched_xq_code
    if not xq_code:
        cal_url = f"{ve_base}/back/rp/common/teachCalendar.shtml?method=queryCurrentXq"
        cal_data = fetch_json_in_page(page, cal_url, session_id=session_id)
        debug_info["calendar_sample"] = cal_data
        xq_code = extract_xq_code(cal_data)
    debug_info["xq_code"] = xq_code
    print(f"[INFO] 当前学期 xqCode={xq_code} (sessionid={'已获取' if session_id else '未获取'})")

    raw_courses: list[dict[str, Any]] = list(prefetched_courses or [])
    if not raw_courses:
        course_urls = []
        if xq_code:
            course_urls.append(f"{ve_base}/back/coursePlatform/course.shtml?method=getCourseList&pagesize=100&page=1&xqCode={xq_code}")
        else:
            course_urls.append(f"{ve_base}/back/coursePlatform/course.shtml?method=getCourseList&pagesize=100&page=1")

        for c_url in course_urls:
            c_data = fetch_json_in_page(page, c_url, session_id=session_id)
            if c_data is not None:
                debug_info["course_list_url"] = c_url
                debug_info["course_list_sample"] = (
                    c_data if not isinstance(c_data, dict) else {k: (v[:2] if isinstance(v, list) else v) for k, v in c_data.items()}
                )
                found = find_list_in_json(c_data, ["courseList", "result", "list", "rows", "data"])
                if found:
                    raw_courses = found
                    break

    courses: list[CourseInfo] = []
    seen_ids: set[str] = set()
    for rc in raw_courses:
        cid = first_non_empty(rc, ["id", "cId", "courseId", "course_id", "course_num"])
        cname = first_non_empty(rc, ["name", "courseName", "course_name", "title"])
        teacher = first_non_empty(rc, ["teacher_name", "realname", "teacherName", "teacher"]) or ""
        if cid is None or not cname:
            continue
        cid_str = str(cid).strip()
        if cid_str in seen_ids:
            continue
        seen_ids.add(cid_str)
        courses.append(CourseInfo(course_id=cid_str, name=str(cname).strip(), teacher=str(teacher).strip(), raw=rc))

    print(f"[INFO] 共发现 {len(courses)} 门课程。")
    if not courses:
        return [], [], debug_info

    # Query homework (subType=0), experiments (subType=2), and optionally course reports (subType=1)
    sub_types: list[tuple[int, str]] = [(0, "作业"), (2, "实验")]
    if include_reports:
        sub_types.append((1, "课程报告"))

    items: list[TaskItem] = []
    sample_hw_saved = False
    sample_raw_responses: list[dict[str, Any]] = []

    for course in courses:
        for sub_type, category in sub_types:
            page_no = 1
            total_pages = 1
            fetched_rows: list[dict[str, Any]] = []
            while page_no <= min(total_pages, 10):
                hw_url = (
                    f"{ve_base}/back/coursePlatform/homeWork.shtml"
                    f"?method=getHomeWorkList&cId={course.course_id}"
                    f"&subType={sub_type}&page={page_no}&pagesize=100"
                )
                hw_data = fetch_json_in_page(page, hw_url, session_id=session_id)
                if hw_data is None:
                    break
                if isinstance(hw_data, dict) and "_raw_text" in hw_data:
                    if len(sample_raw_responses) < 3:
                        sample_raw_responses.append({"url": hw_url, "raw": hw_data["_raw_text"][:300]})
                    break
                page_rows = find_list_in_json(
                    hw_data,
                    ["courseNoteList", "homeWorkList", "homeworkList", "result", "list", "rows", "data"],
                )
                if page_rows and not sample_hw_saved:
                    debug_info["homework_api_url"] = hw_url
                    debug_info["homework_item_sample"] = page_rows[:3]
                    sample_hw_saved = True
                fetched_rows.extend(page_rows)
                total_pages = extract_total_pages(hw_data)
                if not page_rows:
                    break
                page_no += 1
                time.sleep(0.15)

            for row in fetched_rows:
                title = first_non_empty(row, ["title", "name", "hwTitle", "homework_name", "sn_title"]) or "(无标题)"
                open_time = str(first_non_empty(row, ["open_date", "openDate", "start_time", "startTime", "begin_time"]) or "")
                end_raw = first_non_empty(
                    row,
                    ["end_time", "endTime", "close_date", "closeDate", "submit_end_time", "deadline", "sn_end_time"],
                )
                end_dt = parse_datetime(end_raw)
                end_str = end_dt.strftime("%Y-%m-%d %H:%M") if end_dt else str(end_raw or "")
                submitted, status_label = infer_submission_status(row)
                stu_score = str(first_non_empty(row, ["stu_score", "stuScore", "lastScore"]) or "")
                submit_time = str(first_non_empty(row, ["subTime", "submitTime", "submit_time", "stuSubTime"]) or "")
                makeup_time = ""
                if str(row.get("makeup_flag") or "") == "1" and row.get("makeup_time"):
                    makeup_time = str(row.get("makeup_time")).strip()

                items.append(
                    TaskItem(
                        course_id=course.course_id,
                        course_name=course.name,
                        category=category,
                        title=str(title).strip(),
                        open_time=open_time,
                        end_time=end_str,
                        end_dt_iso=end_dt.isoformat() if end_dt else "",
                        makeup_time=makeup_time,
                        submitted=submitted,
                        status_label=status_label,
                        score=stu_score,
                        submit_time=submit_time,
                        source="ve_api",
                    )
                )
            time.sleep(0.15)

    if sample_raw_responses:
        debug_info["raw_html_errors"] = sample_raw_responses

    return courses, items, debug_info


def run_inspect_mode(page: Page, captured_xhr: list[dict[str, Any]], ve_debug: dict[str, Any]) -> Path:
    """Dump diagnostic report (URL, visible links, XHR payloads, API probes) for quick debugging."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = LOGS_DIR / "inspect_page.png"
    try:
        page.screenshot(path=str(screenshot_path), full_page=True)
    except Exception:
        pass

    links = []
    try:
        links = page.evaluate(
            """() => Array.from(document.querySelectorAll('a, button, [role="tab"], .course-item, .el-menu-item'))
                .slice(0, 120)
                .map(el => ({
                    tag: el.tagName,
                    text: (el.innerText || '').trim().slice(0, 80),
                    href: el.getAttribute('href') || ''
                }))
                .filter(x => x.text || x.href)"""
        )
    except Exception:
        pass

    report = {
        "captured_at": now_shanghai().isoformat(),
        "current_url": page.url,
        "page_title": page.title(),
        "ve_api_debug": ve_debug,
        "captured_xhr_count": len(captured_xhr),
        "captured_xhr": captured_xhr[:40],
        "visible_elements_sample": links[:80],
        "screenshot": str(screenshot_path),
    }
    out_path = LOGS_DIR / "inspect_report.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def filter_tasks(items: list[TaskItem], *, now: datetime, include_all: bool = False) -> list[TaskItem]:
    """Filter to items that are unsubmitted OR not yet past deadline (unless include_all=True)."""
    if include_all:
        return list(items)

    kept: list[TaskItem] = []
    for item in items:
        end_dt = parse_datetime(item.end_dt_iso or item.end_time)
        is_unsubmitted = item.submitted is not True
        is_not_expired = (end_dt is None) or (end_dt > now)
        if is_unsubmitted or is_not_expired:
            kept.append(item)
    return kept


def build_report(
    courses: list[CourseInfo],
    all_items: list[TaskItem],
    filtered_items: list[TaskItem],
    *,
    now: datetime,
    include_all: bool = False,
) -> tuple[str, list[str], str, str]:
    """Build (plain_markdown, feishu_sections, card_title, header_template)."""
    # Partition items into clear buckets
    urgent_unsubmitted: list[tuple[datetime | None, TaskItem]] = []
    normal_unsubmitted: list[tuple[datetime | None, TaskItem]] = []
    overdue_unsubmitted: list[tuple[datetime | None, TaskItem]] = []
    submitted_open: list[tuple[datetime | None, TaskItem]] = []
    other_items: list[tuple[datetime | None, TaskItem]] = []

    for item in filtered_items:
        end_dt = parse_datetime(item.end_dt_iso or item.end_time)
        if item.submitted is True:
            if end_dt is None or end_dt > now:
                submitted_open.append((end_dt, item))
            else:
                other_items.append((end_dt, item))
        else:
            if end_dt is not None and end_dt <= now:
                overdue_unsubmitted.append((end_dt, item))
            elif end_dt is not None and (end_dt - now) <= timedelta(hours=72):
                urgent_unsubmitted.append((end_dt, item))
            else:
                normal_unsubmitted.append((end_dt, item))

    max_dt = datetime(9999, 12, 31, tzinfo=TZ_SHANGHAI)
    urgent_unsubmitted.sort(key=lambda x: x[0] or max_dt)
    normal_unsubmitted.sort(key=lambda x: x[0] or max_dt)
    overdue_unsubmitted.sort(key=lambda x: x[0] or max_dt, reverse=True)
    submitted_open.sort(key=lambda x: x[0] or max_dt)

    date_label = now.strftime("%Y-%m-%d %H:%M")
    pending_count = len(urgent_unsubmitted) + len(normal_unsubmitted)
    title = f"📚 北交大课程平台每周作业与实验汇总 ({now.strftime('%m-%d')})"

    if urgent_unsubmitted:
        header_template = "red"
    elif pending_count > 0 or overdue_unsubmitted:
        header_template = "orange"
    else:
        header_template = "green"

    summary_lines = [
        f"**统计时间**：{date_label}（北京时间）",
        f"**扫描范围**：共 {len(courses)} 门课程，累计抓取 {len(all_items)} 项考核任务",
        f"**待办统计**：🔥 72小时内截止未交 **{len(urgent_unsubmitted)}** 项 ｜ "
        f"⏳ 其余未交未截止 **{len(normal_unsubmitted)}** 项 ｜ "
        f"⚠️ 已截止未交 **{len(overdue_unsubmitted)}** 项 ｜ "
        f"✅ 已交未截止 **{len(submitted_open)}** 项",
    ]
    if not include_all:
        summary_lines.append("（已按设置仅展示「未提交」或「尚未截止」的作业与实验）")

    def format_group(heading: str, rows: list[tuple[datetime | None, TaskItem]]) -> str:
        if not rows:
            return ""
        lines = [f"**{heading}（{len(rows)}）**"]
        for end_dt, it in rows:
            countdown = format_countdown(end_dt, now)
            deadline_txt = it.end_time or "未注明截止时间"
            extra = f" ｜ 补交截止：`{it.makeup_time}`" if (it.makeup_time and it.submitted is not True) else ""
            lines.append(
                f"- **[{it.category}] {it.course_name}** — {it.title}\n"
                f"  状态：`{it.status_label}` ｜ 截止：`{deadline_txt}`（{countdown}）{extra}"
            )
        return "\n".join(lines)

    sections: list[str] = ["\n".join(summary_lines)]
    for heading, rows in [
        ("🔥 即将截止（72小时内，未提交）", urgent_unsubmitted),
        ("⏳ 待完成（未提交且未截止）", normal_unsubmitted),
        ("⚠️ 已过截止但显示未提交", overdue_unsubmitted),
        ("✅ 已提交（尚未截止，可按需修改）", submitted_open),
    ]:
        sec = format_group(heading, rows)
        if sec:
            sections.append(sec)

    if include_all and other_items:
        sec = format_group("📦 已提交且已截止", other_items)
        if sec:
            sections.append(sec)

    if len(sections) == 1:
        sections.append("🎉 太棒了！当前所有课程均没有未提交或未截止的作业与实验。")

    plain_md = f"# {title}\n\n" + "\n\n---\n\n".join(sections) + "\n"
    return plain_md, sections, title, header_template


def main() -> int:
    parser = argparse.ArgumentParser(description="北交大课程平台每周作业与实验自动汇总工具")
    parser.add_argument("--headed", action="store_true", help="显示浏览器窗口（适合首次登录或排查）")
    parser.add_argument("--inspect", action="store_true", help="导出当前课程平台页面结构与接口诊断信息")
    parser.add_argument("--dry-run", action="store_true", help="仅抓取并输出汇总，不推送到飞书")
    parser.add_argument("--test-feishu", action="store_true", help="发送一条测试卡片以验证飞书 Webhook")
    parser.add_argument("--all", action="store_true", help="输出全部作业与实验（包含已提交且已截止项）")
    parser.add_argument("--quiet", action="store_true", help="静默模式：不在控制台打印课程与作业详情（适合公有仓库 Actions）")
    args = parser.parse_args()

    env_map = load_env_safe(PROJECT_DIR / ".env")
    username = env_map.get("BJTU_USERNAME", os.getenv("BJTU_USERNAME", "")).strip()
    password = env_map.get("BJTU_PASSWORD", os.getenv("BJTU_PASSWORD", ""))
    webhook_url = env_map.get("FEISHU_WEBHOOK_URL", os.getenv("FEISHU_WEBHOOK_URL", "")).strip()
    webhook_secret = env_map.get("FEISHU_WEBHOOK_SECRET", os.getenv("FEISHU_WEBHOOK_SECRET", "")).strip()
    include_reports = env_map.get("INCLUDE_COURSE_REPORTS", os.getenv("INCLUDE_COURSE_REPORTS", "false")).strip().lower() in {"1", "true", "yes"}
    env_headless = env_map.get("HEADLESS", os.getenv("HEADLESS", "true")).strip().lower() not in {"0", "false", "no"}
    env_quiet = env_map.get("QUIET", os.getenv("QUIET", "false")).strip().lower() in {"1", "true", "yes"}
    timeout_ms = int(env_map.get("TIMEOUT_MS", os.getenv("TIMEOUT_MS", "30000")))
    headless = False if args.headed else env_headless
    quiet = args.quiet or env_quiet

    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    if args.test_feishu:
        if not webhook_url:
            print("[ERROR] 请先在 .env 中填写 FEISHU_WEBHOOK_URL。", file=sys.stderr)
            return 2
        now = now_shanghai()
        send_feishu_card(
            webhook_url,
            title="✅ 飞书推送连通性测试（北交大作业汇总）",
            markdown_sections=[
                f"**测试时间**：{now.strftime('%Y-%m-%d %H:%M:%S')}（Asia/Shanghai）\n"
                "如果您看到这条卡片，说明飞书群机器人 Webhook 配置成功！每周五 20:00 的课程考核汇总将推送到此群。"
            ],
            header_template="green",
            footer_note="bjtu-course-checker 测试消息",
            secret=webhook_secret,
        )
        print("[OK] 飞书测试卡片发送成功！")
        return 0

    captured_xhr: list[dict[str, Any]] = []
    try:
        with sync_playwright() as p:
            context = launch_browser_context(p, headless=headless)
            try:
                passive_state: dict[str, Any] = {
                    "session_id": "",
                    "xq_code": None,
                    "courses": [],
                }

                def _attach_passive_capture(pg: Page) -> None:
                    def _on_response(resp: Any) -> None:
                        try:
                            url = resp.url
                            req_headers = resp.request.headers or {}
                            if req_headers.get("sessionid"):
                                passive_state["session_id"] = req_headers["sessionid"]

                            ct = (resp.headers.get("content-type") or "").lower()
                            if "json" in ct or ".shtml" in url or "/api/" in url:
                                txt = ""
                                try:
                                    txt = resp.text()
                                except Exception:
                                    pass
                                if txt:
                                    captured_xhr.append({"url": url, "status": resp.status, "sample": txt[:1200]})
                                    try:
                                        parsed_json = json.loads(txt)
                                    except Exception:
                                        parsed_json = None
                                    if isinstance(parsed_json, dict):
                                        if parsed_json.get("sessionId") and not passive_state["session_id"]:
                                            passive_state["session_id"] = str(parsed_json["sessionId"]).strip()
                                        if "queryCurrentXq" in url:
                                            code = extract_xq_code(parsed_json)
                                            if code:
                                                passive_state["xq_code"] = code
                                        if "getCourseList" in url:
                                            cl = find_list_in_json(parsed_json, ["courseList", "result", "list"])
                                            if cl:
                                                passive_state["courses"] = cl
                        except Exception:
                            pass

                    pg.on("response", _on_response)

                context.on("page", _attach_passive_capture)
                page = context.pages[0] if context.pages else context.new_page()
                _attach_passive_capture(page)
                page.set_default_timeout(timeout_ms)

                ensure_mis_login(
                    page,
                    username=username,
                    password=password,
                    headless=headless,
                    timeout_ms=timeout_ms,
                )

                course_page = open_course_platform(context, page, timeout_ms=timeout_ms)
                # Give index page XHRs (getArticleList + getCourseList) a moment to settle
                wait_deadline = time.time() + 6.0
                while time.time() < wait_deadline:
                    if passive_state["courses"] and passive_state["session_id"]:
                        break
                    time.sleep(0.3)

                courses, all_items, ve_debug = scrape_via_ve_api(
                    course_page,
                    include_reports=include_reports,
                    session_id=passive_state["session_id"],
                    prefetched_xq_code=passive_state["xq_code"],
                    prefetched_courses=passive_state["courses"],
                )

                # Save raw API debug snapshot (no credentials)
                (LOGS_DIR / "last_api_sample.json").write_text(
                    json.dumps(ve_debug, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                if args.inspect or not courses:
                    inspect_file = run_inspect_mode(course_page, captured_xhr, ve_debug)
                    print(f"[INFO] 诊断报告已保存至: {inspect_file}")
                    if not courses and not args.inspect:
                        raise RuntimeError(
                            f"已进入课程平台（{course_page.url}），但未能自动获取课程列表。"
                            f"请查看诊断报告 {inspect_file} 以适配页面接口。"
                        )

                now = now_shanghai()
                filtered_items = filter_tasks(all_items, now=now, include_all=args.all)
                plain_md, feishu_sections, card_title, header_template = build_report(
                    courses,
                    all_items,
                    filtered_items,
                    now=now,
                    include_all=args.all,
                )

                report_file = LOGS_DIR / "latest_report.md"
                report_file.write_text(plain_md, encoding="utf-8")
                (LOGS_DIR / "latest_items.json").write_text(
                    json.dumps([asdict(x) for x in all_items], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                if quiet:
                    print(f"[INFO] 汇总完成：共扫描 {len(courses)} 门课程，筛选出 {len(filtered_items)} 项待关注任务（静默模式已隐藏详情）。")
                else:
                    print("\n" + plain_md)

                if not args.dry_run:
                    if not webhook_url:
                        print("[WARN] FEISHU_WEBHOOK_URL 未配置，跳过飞书推送（仅本地输出）。")
                    else:
                        send_feishu_card(
                            webhook_url,
                            title=card_title,
                            markdown_sections=feishu_sections,
                            header_template=header_template,
                            footer_note=f"已扫描 {len(courses)} 门课程 · 由本地 Playwright 定时脚本生成",
                            secret=webhook_secret,
                        )
                        print("[OK] 已成功推送至飞书群机器人。")
                else:
                    print("[INFO] --dry-run 模式：未推送到飞书。")

                return 0
            finally:
                context.close()

    except PermissionError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        err_msg = str(exc)
        print(f"[ERROR] {err_msg}", file=sys.stderr)
        if not args.dry_run and webhook_url:
            try:
                send_feishu_alert(
                    webhook_url,
                    title="⚠️ 北交大课程平台作业自动检查失败",
                    message=(
                        f"**时间**：{now_shanghai().strftime('%Y-%m-%d %H:%M')}（北京时间）\n\n"
                        f"**原因**：{err_msg}\n\n"
                        "建议在电脑上运行一次 `--headed` 检查登录状态或刷新会话。"
                    ),
                    secret=webhook_secret,
                )
                print("[INFO] 已向飞书发送异常提醒卡片。")
            except Exception as notify_exc:
                print(f"[WARN] 发送飞书异常提醒失败: {notify_exc}", file=sys.stderr)
        return 3 if ("CAPTCHA" in err_msg or "LOGIN_FAILED" in err_msg) else 1


if __name__ == "__main__":
    raise SystemExit(main())
