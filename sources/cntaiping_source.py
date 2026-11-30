"""
中国太平（太平云采购信息公开平台）专用采集器。

    https://eps.cntaiping.com/cms/default/webfile/2ywgg2/index.html

这个站和长沙银行一样，整站挂在瑞数（Riversafe）动态防护后面：

    纯 requests 请求（不管带什么头、先拿多少次 cookie）一律 412，
    412 那个页面里全是混淆 JS，真正的 cookie 要浏览器把 JS 跑完才算出来。
    详情页也是同一个防护，所以详情同样只能走浏览器。

列表页本身的几条特点，决定了这个采集器怎么写：

1. 每页 10 条，按发布时间倒序；页码是页面里 <li data-index="N"> 这种，
   点它才翻页，地址栏不变（翻页走的是加密过的 XHR，抓包看到的是混淆参数，
   没法用 requests 复刻，只能让浏览器自己点）。
2. 发布时间在列表里没有独立文本，但详情链接里带着日期目录
       /cms/default/webfile/2ywgg2/20261120/1308471552982908928.html
   直接从链接里取 20261120，比解析页面文本稳。
3. 瑞数第一次打开常常先返回一次 412 壳子，脚本自己会重载，
   所以打开后要轮询等列表出来，不能只 sleep 一次。

对外两个函数，跟 opp_source.py 一致：
    fetch_list(...)    翻页拉列表
    fetch_detail(...)  读正文 + 抽字段

依赖（和 cscb_source 一样，只有这类站需要）：
    pip install playwright
    playwright install chrome
"""

import os
import re
import threading
import time

from date_utils import in_period, page_is_older

from .pw_thread import Runner

HOSTS = ("cntaiping.com",)

LIST_URL = "https://eps.cntaiping.com/cms/default/webfile/2ywgg2/index.html"

# 站点在瑞数后面，必须真实浏览器；先把可能装着的 Chrome 都试一遍
CHROME_CANDIDATES = [
    "/usr/local/bin/chromium",
    "/opt/browser/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
]

WAIT_MS = 3000           # 等瑞数把 cookie 算出来
PAGE_WAIT_S = 20         # 打开页面后最多等这么多秒，等列表出来
MAX_PAGES_SAFE = 300     # 翻页保险丝，防止死循环

# 从详情链接里取日期：/webfile/2ywgg2/20261120/xxx.html
DATE_IN_HREF = re.compile(r"/webfile/\w+/(\d{4})(\d{2})(\d{2})/(\d+)\.html")
DATE_TEXT = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

# 标题末尾的类型词，写进「项目名称」列时剪掉
PROJECT_SUFFIX = re.compile(r"(?:招标公告|项目公告|采购公告|结果公告|候选人公示|变更公告|通知|公示)$")

# 列表行：只要带日期目录的详情链接，导航栏那些链接自然被过滤掉
ROWS_JS = r"""() => {
    const out = [];
    document.querySelectorAll("a[href*='webfile']").forEach(a => {
        const href = a.getAttribute('href') || '';
        const m = href.match(/webfile\/\w+\/(\d{8})\/(\d+)\.html/);
        if (!m) return;
        const title = a.textContent.replace(/[ \t\r\n]+/g, ' ').trim();
        if (title.length < 6) return;
        out.push({title: title, href: href, date: m[1]});
    });
    return out;
}"""

ACTIVE_INDEX_JS = r"""() => {
    const ul = [...document.querySelectorAll('ul')].find(u => u.querySelector('li[data-index]'));
    if (!ul) return '';
    const active = [...ul.querySelectorAll('li')].find(li => /active/.test(li.className || ''));
    return active ? (active.textContent || '').trim() : '';
}"""

NEXT_JS = r"""() => {
    const ul = [...document.querySelectorAll('ul')].find(u => u.querySelector('li[data-index]'));
    if (!ul) return false;
    const lis = [...ul.querySelectorAll('li')];
    const next = lis.find(li => /next/.test(li.className || ''));
    if (!next) return false;
    if (/disabled/.test(next.className || '')) return false;
    next.click();
    return true;
}"""

# Playwright 的浏览器实例全进程共用一个：main.py 是 8 个线程，
# 但浏览器只能在一个线程里用，所以这里用锁串起来，详情也在单线程里预取。
_LOCK = threading.RLock()
_STATE = {}


def _new_browser():
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()

    last_error = None
    browser = None

    for exe in CHROME_CANDIDATES:
        if not os.path.exists(exe):
            continue
        try:
            browser = pw.chromium.launch(
                headless=False,
                executable_path=exe,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled",
                      "--window-size=1200,860"],
            )
            break
        except Exception as exc:
            last_error = exc

    if browser is None:
        try:
            browser = pw.chromium.launch(
                headless=False,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled",
                      "--window-size=1200,860"],
            )
        except Exception as exc:
            pw.stop()
            raise RuntimeError(
                "起不来浏览器。这个站必须用 Playwright 开窗口访问，"
                "先执行 pip install playwright 和 playwright install chrome。"
                f"最后错误：{last_error or exc}"
            )

    context = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 900})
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


def _page():
    with _LOCK:
        context = _context()
        if "page" not in _STATE or _STATE["page"].is_closed():
            _STATE["page"] = context.new_page()
        return _STATE["page"]


def _rows(page):
    """取当前页的公告行；瑞数重载时会抛出「执行上下文被销毁」，当作暂时没数据。"""
    try:
        rows = page.evaluate(ROWS_JS)
    except Exception:
        return []

    items = []
    for row in rows:
        match = DATE_IN_HREF.search(row["href"])
        if not match:
            continue
        items.append({
            "title": row["title"].lstrip("·").strip(),
            "publish_date": f"{match.group(1)}-{match.group(2)}-{match.group(3)}",
            "detail_url": ("https://eps.cntaiping.com" + row["href"])
                          if row["href"].startswith("/") else row["href"],
            # 这个标记决定 main.py 把详情交给谁取：没有它就会落到 detail_spider，
            # 然后用 requests 请求这个瑞数站，必 412
            "_source": "cntaiping_source",
        })
    return items


def _open_list(url, log=print):
    """打开列表页并等列表真的出来（瑞数会先顶着 412 壳子跑一段 JS）。"""
    page = _page()

    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded")
        except Exception as exc:
            log(f"  * 打开失败（第 {attempt + 1} 次）：{exc}")

        deadline = time.time() + PAGE_WAIT_S
        while time.time() < deadline:
            if _rows(page):
                return page
            page.wait_for_timeout(500)

        log(f"  * 列表还没出来，重试（第 {attempt + 1} 次）：{url}")

    return page


def _click_next(page):
    """点「下一页」。返回 True 表示点到了，False 表示已经在最后一页。"""
    try:
        return bool(page.evaluate(NEXT_JS))
    except Exception:
        return False


def _fetch_list_impl(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
                     session=None, log=print, date_from=None, date_to=None):
    """
    翻页拉列表。

    返回 [{"title","publish_date","detail_url","_source","_prefetched"}]。

    date_from / date_to：只收这段时间发布的公告；整页都早于起始日期就停止翻页，
    后面更早的页没必要再点（这个栏目一共几百页，全靠这条规则才不会一路翻到底）。
    """
    start_url = url or LIST_URL

    items = []
    seen = set()

    with _LOCK:
        page = _open_list(start_url, log=log)

        page_no = 1
        while True:
            rows = _rows(page)
            if not rows:
                log(f"  * 第 {page_no} 页没有数据，停止翻页")
                break

            added = 0
            for item in rows:
                if item["detail_url"] in seen:
                    continue
                if keyword and keyword not in item["title"]:
                    continue
                if not in_period(item["publish_date"], date_from, date_to):
                    continue
                seen.add(item["detail_url"])
                items.append(item)
                added += 1

            if added:
                log(f"  * 第 {page_no} 页 {added} 条，累计 {len(items)} 条")
            else:
                log(f"  * 第 {page_no} 页 整页都不在范围内，累计 {len(items)} 条")

            if page_is_older(rows, date_from):
                log(f"  * 本页公告都早于 {date_from}，停止翻页（已收 {len(items)} 条）")
                break
            if max_pages and page_no >= max_pages:
                break
            if page_no >= MAX_PAGES_SAFE:
                break

            before_index = page.evaluate(ACTIVE_INDEX_JS) if rows else ""
            before_first = rows[0]["title"] if rows else ""

            if not _click_next(page):
                log(f"  * 第 {page_no} 页已是最后一页")
                break

            # 等翻页生效：页码高亮变了，或者首条换了
            deadline = time.time() + 12
            changed = False
            while time.time() < deadline:
                page.wait_for_timeout(500)
                if page.evaluate(ACTIVE_INDEX_JS) != before_index:
                    changed = True
                    break
                new_rows = _rows(page)
                if new_rows and new_rows[0]["title"] != before_first:
                    changed = True
                    break

            if not changed:
                log(f"  * 第 {page_no} 页点下一页没反应，停止翻页")
                break

            page_no += 1

    # 详情在这里一次性预取完：Playwright 只能在一个线程里用，
    # 而 main.py 是 8 个线程分别取详情，与其让它们抢浏览器，不如这里先抓好。
    _prefetch(items, log=log)

    return items


def _prefetch(items, log=print):
    if not items:
        return

    with _LOCK:
        page = _page()
        for index, item in enumerate(items, 1):
            try:
                item["_prefetched"] = _detail_with_page(page, item)
            except Exception as exc:
                log(f"  * 详情失败 {index}/{len(items)}：{exc}")
                item["_prefetched"] = None

            if index % 5 == 0:
                log(f"  * 正文 {index}/{len(items)}")


def _clean_text(text, title=""):
    """去掉导航栏、页脚那些固定文字，只留公告本身。"""
    lines = [line.strip() for line in (text or "").split("\n")]

    # 正文从「发布时间：」那一行之后开始
    start = 0
    for index, line in enumerate(lines):
        if line.startswith("发布时间"):
            start = index + 1
            break

    tail_words = ("网站首页", "供应商征集", "采购信息", "通知公告", "帮助中心",
                  "联系我们", "友情链接", "版权所有", "技术支持")
    body = [line for line in lines[start:] if line and line not in tail_words]

    text = "\n".join(body)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _detail_with_page(page, item):
    url = item.get("detail_url", "")
    if not url:
        return None

    page.goto(url, wait_until="domcontentloaded")

    deadline = time.time() + PAGE_WAIT_S
    text = ""
    while time.time() < deadline:
        try:
            text = page.evaluate("() => document.body ? document.body.innerText : ''")
        except Exception:
            text = ""
        if len(text or "") > 300:
            break
        page.wait_for_timeout(500)

    text = _clean_text(text, item.get("title", ""))

    def grab(label, limit=80):
        """「招标人为 X 公司」「采购人：X」两种写法都认。"""
        for pattern in (
            label + r"(?:名称)?\s*[：:]\s*([^\n，；。]{2," + str(limit) + r"})",
            label + r"为\s*([^\n，；。]{2," + str(limit) + r"})",
        ):
            for match in re.finditer(pattern, text):
                value = re.sub(r"[ \t\u3000]", "", match.group(1)).strip()
                # 括号是上一句带出来的，剪掉：「CP-TPLAH-2026-S2-011）」
                value = value.rstrip("）)】」》;；:：,，。.、")
                if value[:1] in ("将", "是", "的", "有", "可", "应", "须", "按"):
                    continue
                return value
        return ""

    # 列表页没有日期时，从正文的「发布时间：2026-11-20」补
    publish = item.get("publish_date", "")
    if not publish:
        match = DATE_TEXT.search(text)
        publish = match.group(0) if match else ""

    def trim_after_bracket(value, limit=60):
        """截止时间、预算这种，括号里是「（北京时间）」这类补充说明，剪掉；机构名不能剪。"""
        return re.split(r"[（(]", value or "")[0].strip()[:limit]

    method = grab("采购方式", 30) or grab("招标方式", 30)
    if not method:
        for word in ("公开招标", "邀请招标", "竞争性磋商", "竞争性谈判", "询价", "单一来源"):
            if word in item.get("title", ""):
                method = word
                break

    return {
        "title": item.get("title", ""),
        "publish_date": publish,
        "project_name": PROJECT_SUFFIX.sub("", item.get("title", "")).strip()
                        or item.get("title", ""),
        "purchaser": grab("招标人") or grab("采购人"),
        "agency": grab("招标代理机构", 60) or grab("采购代理机构", 60) or grab("代理机构", 60),
        "procurement_method": method,
        "procurement_no": grab("项目编号", 40) or grab("采购编号", 40),
        "budget": trim_after_bracket(grab("项目预算", 40) or grab("预算金额", 40)
                                     or grab("采购预算", 40), 40),
        # 这个站的写法是「5.1递交截止时间：2026年12月11日09时30分」，
        # 所以「递交截止时间」这一条必须带上，光找「投标截止时间」会漏
        "deadline": trim_after_bracket(
            grab("递交截止时间", 40) or grab("投标文件递交截止时间", 40)
            or grab("提交投标文件截止时间", 40) or grab("投标截止时间", 40)
            or grab("响应文件递交截止时间", 40) or grab("报名截止时间", 40), 40),
        "project_scope": grab("项目概况", 120) or grab("招标范围", 120) or grab("采购范围", 120),
        "detail_url": url,
        "content": text,
        "_source": "cntaiping_source",
    }


def _fetch_detail_impl(item, session=None):
    """
    main.py 的线程调这个。正文在 fetch_list 阶段已经抓好，这里直接给缓存，
    没缓存再补抓一次（比如一条详情链接单独贴进网址表的情况）。
    """
    prefetched = item.get("_prefetched")
    if prefetched:
        return prefetched

    with _LOCK:
        return _detail_with_page(_page(), item)

# ======================== 对外入口 ========================
# Playwright 同步 API 不能在 asyncio 事件循环所在的线程里启动，也不能跨线程乱用；
# 而且同一个线程里只能有一个 Playwright 实例。
# 所以本模块独享一个专用线程，对外这两个函数只是把活丢过去。

_RUNNER = Runner("pw-tp")


def fetch_list(*args, **kwargs):
    return _RUNNER.run(lambda: _fetch_list_impl(*args, **kwargs))


def fetch_detail(*args, **kwargs):
    return _RUNNER.run(lambda: _fetch_detail_impl(*args, **kwargs))
