"""
长沙银行官网「公告信息 → 招标公告」栏目专用采集器。

    https://www.cscb.cn/site/col173/list.html

这个站和别的站不一样的地方只有一条：整站挂了瑞数（Riversafe）动态防护，
纯 requests 请求，不管带什么头、拿多少次 cookie，永远返回 412。
412 那个页面里全是混淆的 JS，真正的 cookie 要浏览器跑完 JS 才算出来。

所以这个采集器用 Playwright 开真实 Chrome 去取。两个必须的细节：

1. 必须 headless=False（有窗口）。无头模式下瑞数照样拦，实测 412；
   有窗口的真实 Chrome 能过。
2. 页面第一次打开可能是 412，脚本自己跑完会重载，所以要等 3 秒再读，
   读到 0 条就再等一轮。

对外两个函数，跟 opp_source.py 一致：
    fetch_list(...)    翻页拉列表
    fetch_detail(...)  拉正文 + 抽字段

依赖（只这个站需要，其他站不用）：
    pip install playwright
    playwright install chrome        # 或者它自己下载 chromium 也行
"""

import os
import re

from date_utils import in_period, page_is_older
import threading

from .pw_thread import Runner

HOSTS = ("cscb.cn",)

BASE = "https://www.cscb.cn"
COL = "/site/col173/"           # 招标公告栏目；服务公告是 col145，需要时把 COL 换成它
LIST_URL = BASE + COL + "list.html"

# 站点在瑞数后面，必须真实浏览器；先把可能装着的 Chrome 都试一遍
CHROME_CANDIDATES = [
    "/opt/browser/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
]

PAGE_SIZE = 10
WAIT_MS = 3500          # 等瑞数把 cookie 算出来
MAX_PAGES_SAFE = 60     # 翻页保险丝，防止死循环

DATE_RE = re.compile(r"\d{4}\.\d{2}\.\d{2}")
ITEM_RE = re.compile(r"/site/col173/(\d+)\.html")

# Playwright 的浏览器实例是全进程共用的：main.py 用 8 个线程，
# 但 Chrome 只需要开一个，多个页面共用它。所以这里用一把锁串起来。
_LOCK = threading.RLock()
_STATE = {}


def _new_browser():
    """起一次 Chrome，后面所有请求共用。"""
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()

    last_error = None
    browser = None

    # 先按「用本机装好的 Chrome」试（瑞数最认这个）
    for exe in CHROME_CANDIDATES:
        if not os.path.exists(exe):
            continue
        try:
            browser = pw.chromium.launch(
                headless=False,
                executable_path=exe,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled", "--window-size=1200,860"],
            )
            break
        except Exception as exc:
            last_error = exc

    # 退到 Playwright 自带的 chromium（也是开窗口）
    if browser is None:
        try:
            browser = pw.chromium.launch(
                headless=False,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled", "--window-size=1200,860"],
            )
        except Exception as exc:
            pw.stop()
            raise RuntimeError(
                "起不来浏览器。这个站必须用 Playwright 开窗口访问，"
                "先执行 pip install playwright 和 playwright install chrome。"
                f"最后错误：{last_error or exc}"
            )

    context = browser.new_context(
        locale="zh-CN",
        viewport={"width": 1440, "height": 900},
    )
    context.set_default_timeout(45000)

    _STATE["pw"] = pw
    _STATE["browser"] = browser
    _STATE["context"] = context
    return context


def _context():
    with _LOCK:
        if "context" not in _STATE:
            _new_browser()
        return _STATE["context"]


def _close():
    with _LOCK:
        for key in ("page", "context", "browser"):
            try:
                _STATE[key].close()
            except Exception:
                pass
        try:
            _STATE["pw"].stop()
        except Exception:
            pass
        _STATE.clear()


def _page():
    """整个进程共用同一张页面。不再每条公告开新标签——
    开一个标签浏览器就多一个窗口/标签页，10 条公告能蹦出十几个，太闹。"""
    with _LOCK:
        context = _context()
        if "page" not in _STATE or _STATE["page"].is_closed():
            _STATE["page"] = context.new_page()
        return _STATE["page"]


def _open_page(url, log=print):
    """在同一张 page 上 goto，瑞数没处理完就再等一下。"""
    page = _page()

    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded")
        except Exception as exc:
            log(f"  * 打开失败（第 {attempt + 1} 次）：{url} → {exc}")
            page.wait_for_timeout(1500)
            continue

        page.wait_for_timeout(WAIT_MS)

        # 瑞数拦下时页面是空的，等它跑完 JS 再刷一次
        if page.evaluate("document.body ? document.body.innerText.trim().length : 0") > 50:
            return page

    return page


def _parse_items(page, col="col173"):
    """从列表页抠出这一页的公告。col 是栏目号：col173 招标公告、col145 服务公告。"""
    rows = page.evaluate(
        r"""(col) => {
            const pre = '/site/' + col + '/';
            const out = [];
            document.querySelectorAll("a[href*='" + pre + "']").forEach(a => {
                const href = a.getAttribute('href') || '';
                if (href.indexOf(pre) < 0) return;
                const name = href.split('/').pop() || '';
                if (!name.endsWith('.html')) return;
                if (isNaN(parseInt(name, 10))) return;
                const box = a.closest('li') || a.parentElement;
                out.push({
                    href: href,
                    title: a.textContent.trim(),
                    raw: (box ? box.innerText : a.textContent).replace(/[ \t\r\n]+/g, ' ').trim(),
                });
            });
            return out;
        }""",
        col,
    )

    items = []
    for row in rows:
        title = row["title"].lstrip("·").strip()
        if len(title) < 6:
            continue

        match = DATE_RE.search(row["raw"])
        publish = match.group(0).replace(".", "-") if match else ""

        href = row["href"]
        detail_url = href if href.startswith("http") else BASE + href

        items.append({
            "title": title,
            "publish_date": publish,
            "detail_url": detail_url,
            "_source": "cscb_source",
        })

    return items


def _fetch_list_impl(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
                     session=None, log=print, date_from=None, date_to=None):
    """
    翻页拉列表。url 传的是栏目页地址，不传就用招标公告栏目。

    notice_type / publish_date 这个站没有筛选框，传了也只是本地按标题过滤。
    date_from / date_to：只收这段时间的公告；整页都早于起始日期就停止翻页。
    """
    start_url = url or LIST_URL
    # 传进来的可能是 list_3.html，第一页统一从 list.html 开始
    start_url = re.sub(r"list_\d+\.html", "list.html", start_url)

    # 栏目号跟着 url 走：col173 招标公告、col145 服务公告
    match = re.search(r"/site/(col\d+)/", start_url)
    col = match.group(1) if match else "col173"

    items = []
    seen = set()
    stop_paging = False

    with _LOCK:
        page = _open_page(start_url, log=log)

        rows = _parse_items(page, col)
        page_items = []          # 本页原始公告，判断停止翻页用
        for item in rows:
            page_items.append(item)
            if keyword and keyword not in item["title"]:
                continue
            if not in_period(item.get("publish_date"), date_from, date_to):
                continue
            seen.add(item["detail_url"])
            items.append(item)
        log(f"  * 第 1 页 {len(items)} 条")
        if page_is_older(page_items, date_from):
            log(f"  * 第 1 页公告都早于 {date_from}，不再翻页")
            stop_paging = True

        page_no = 2
        while not stop_paging:
            if max_pages and page_no > max_pages:
                break
            if page_no > MAX_PAGES_SAFE:
                break

            next_url = BASE + f"/site/{col}/" + f"list_{page_no}.html"
            page = _open_page(next_url, log=log)
            rows = _parse_items(page, col)

            if not rows:
                log(f"  * 第 {page_no} 页没有数据，停止")
                break

            added = 0
            page_items = rows
            for item in rows:
                if item["detail_url"] in seen:
                    continue
                if keyword and keyword not in item["title"]:
                    continue
                if not in_period(item.get("publish_date"), date_from, date_to):
                    continue
                seen.add(item["detail_url"])
                items.append(item)
                added += 1

            log(f"  * 第 {page_no} 页 {added} 条，累计 {len(items)} 条")

            # 这一页整体都早于起始日期 → 再往后只会更早，停止翻页（也避免白跑详情预取）
            if page_is_older(page_items, date_from):
                log(f"  * 本页公告都早于 {date_from}，停止翻页")
                break
            page_no += 1

    # 详情在这里一次性预取完。
    # 原因：Playwright 只能在一个线程里用，而 main.py 是 8 个线程分别取详情。
    # 与其让它们抢浏览器，不如这里（单线程）先取完，fetch_detail 直接返回缓存。
    _prefetch(items, log=log)

    return items


def _prefetch(items, log=print):
    """把每条公告的正文先抓好，挂在 item["_prefetched"] 上。"""
    if not items:
        return

    with _LOCK:
        page = _page()
        if True:
            for index, item in enumerate(items, 1):
                try:
                    item["_prefetched"] = _detail_with_page(page, item)
                except Exception as exc:
                    log(f"  * 详情失败 {index}/{len(items)}：{exc}")
                    item["_prefetched"] = None

                if index % 5 == 0:
                    log(f"  * 正文 {index}/{len(items)}")


def _detail_with_page(page, item):
    """同一张 page 反复 goto，比每条开新页快不少。"""
    url = item.get("detail_url", "")
    if not url:
        return None

    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(WAIT_MS)

    text = page.evaluate("document.body ? document.body.innerText : ''")
    text = _clean_body(text, item.get("title", ""))

    def grab(label, limit=80):
        for pattern in (
            label + r"(?:名称)?\s*[：:]\s*([^\n，；。]{2," + str(limit) + r"})",
            label + r"为\s*([^\n，；。]{2," + str(limit) + r"})",
        ):
            for match in re.finditer(pattern, text):
                value = re.sub(r"[ \t\u3000]", "", match.group(1)).strip()
                if value[:1] in ("将", "是", "的", "有", "可", "应", "须", "按"):
                    continue
                return value
        return ""

    method = grab("采购方式", 30)
    if not method:
        for word in ("单一来源", "竞争性磋商", "竞争性谈判", "公开招标", "邀请招标", "询价"):
            if word in item.get("title", ""):
                method = word
                break

    return {
        "title": item.get("title", ""),
        "publish_date": item.get("publish_date", ""),
        "project_name": item.get("title", ""),
        "purchaser": grab("采购人") or grab("招标人") or "长沙银行股份有限公司",
        "agency": grab("采购代理机构", 60) or grab("招标代理机构", 60),
        "procurement_method": method,
        "procurement_no": grab("采购编号", 40) or grab("项目编号", 40),
        "budget": grab("预算金额", 40) or grab("采购预算", 40),
        "deadline": grab("递交截止时间", 40) or grab("响应文件递交截止", 40) or grab("报名截止时间", 40),
        "project_scope": grab("采购范围", 120) or grab("项目内容", 120),
        "detail_url": url,
        "content": text,
        "_source": "cscb_source",
    }


def _fetch_detail_impl(item, session=None):
    """
    main.py 的线程会调这个。正文在 fetch_list 阶段已经抓好了，
    这里直接返回缓存，不再碰浏览器——Playwright 实例不能跨线程用。
    """
    prefetched = item.get("_prefetched")
    if prefetched:
        return prefetched

    # 兜底：万一被单独调用（没有走 fetch_list），用共用的那张 page 补上
    with _LOCK:
        return _detail_with_page(_page(), item)


def _clean_body(text, title):
    """去掉导航和页脚，只留公告正文。"""
    text = text.replace("\r\n", "\n")

    lines = [line.strip() for line in text.split("\n")]
    lines = [line for line in lines if line]

    # 页脚从这里开始，后面全丢
    for marker in ("联系我们", "地 址：湖南省长沙市岳麓区滨江路53号", "Copyright ©"):
        index = next((i for i, line in enumerate(lines) if marker in line), None)
        if index is not None:
            lines = lines[:index]
            break

    # 页面里会把发布日期渲染成 "2026.1.0" 这种残渣，单独成行的丢掉
    lines = [line for line in lines if not re.fullmatch(r"\d{4}\.\d+(\.\d+)?", line)]

    # 正文从标题所在那一行开始（标题前是导航和面包屑）
    if title:
        head = title[:12]
        index = next((i for i, line in enumerate(lines) if head and head in line.replace(" ", "")), None)
        if index is not None:
            lines = lines[index:]

    return "\n".join(lines)


if __name__ == "__main__":
    import sys

    pages = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 1

    rows = fetch_list(max_pages=pages)
    print(f"\n共 {len(rows)} 条")
    for row in rows[:5]:
        print(f"  {row['publish_date']}  {row['title'][:48]}")

    if rows:
        detail = fetch_detail(rows[0])
        print(f"\n第一条详情：{detail['title'][:40]}")
        print("采购人：", detail["purchaser"])
        print("采购方式：", detail["procurement_method"])
        print("预算：", detail["budget"])
        print("正文长度：", len(detail["content"]))
        print("正文前 120 字：", detail["content"][:120].replace("\n", " "))

    _close()

# ======================== 对外入口 ========================
# 和 cntaiping_source 一样：浏览器操作全部交给本模块专用的 Playwright 线程，
# 既避免在 asyncio 事件循环线程里启动同步 API，也避免跨线程用浏览器。

_RUNNER = Runner("pw-cscb")


def fetch_list(*args, **kwargs):
    return _RUNNER.run(lambda: _fetch_list_impl(*args, **kwargs))


def fetch_detail(*args, **kwargs):
    return _RUNNER.run(lambda: _fetch_detail_impl(*args, **kwargs))
