"""
湖南省地质博物馆（www.hndzbwg.com）政府采购公告专用采集器。

    http://www.hndzbwg.com/xwzx_8252/tzgg/zfcg/

这站是静态 HTML + Vue 编译产物（元素上带 data-v-xxx 属性），
看着像前端渲染，其实内容和分页都在 HTML 里，requests 直接能拿。

结构：

    列表  div.sub-other-news-item，每条三个块：
              a[href] → ./202611/t20261105_842986.html（相对当前栏目）
              div.text  → 标题
              div.sub-text → 摘要（正文开头几十个字，详情页拿不到时能兜底）
              div.time   → 两个 <div>：日（05）、年月（2026-11）
                           日期要拼起来：2026-11 + 05 → 2026-11-05

          分页  index.html 是第一页，index_N.html 是第 N 页（每页 8 条），
          按发布时间倒序；翻过最后一页直接 404，所以 404 就是「到头了」。

    详情  div.cont-body 里：
              div.title-time > div.title 标题、div.time「时间:2026.11.05」
              正文在 div.TRS_Editor 里（TRS 编辑器导出的，一堆 span/font，
              但每个 <p> 是一整句，把中日韩字符之间的空白合掉就正常了）

对外两个函数，跟其他采集器一致。
"""

import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from date_utils import in_period, page_is_older
from detail_spider import parse_announcement

HOSTS = ("hndzbwg.com",)

DEFAULT_URL = "http://www.hndzbwg.com/xwzx_8252/tzgg/zfcg/"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

PAGE_SIZE = 8
MAX_PAGES_SAFE = 80

CJK_GAP = re.compile(r"\s+(?=[\u4e00-\u9fa5\u3001-\u303f\uff01-\uff65])|(?<=[\u4e00-\u9fa5\u3001-\u303f\uff01-\uff65])\s+")
DETAIL_DATE = re.compile(r"时间\s*[：:]\s*(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})")

NAME_RE = re.compile(r"(?:采购)?项目名称\s*[：:]\s*([^\n]{2,60}?)"
                     r"(?=\s*(?:二|三|四|五|六|七|八|九|十)[、：:]|（一）|\(一\)|。|；|$)")
NO_RE = re.compile(r"(?:委托代理编号|采购(?:项目)?编号|项目编号|招标编号)\s*[：:]\s*([A-Za-z0-9\-_（）()#]{4,40})")
BUDGET_RE = re.compile(r"(?:采购项目预算|预算金额|项目预算|成交金额)\s*(?:（\s*(万元)\s*）)?"
                       r"\s*[：:]\s*([^\n（(。，；]{2,30})")

PROJECT_SUFFIX = re.compile(
    r"(?:竞争性磋商(?:邀请)?(?:公告)?|竞争性谈判(?:公告)?|公开招标公告|招标公告|采购公告"
    r"|成交结果公告|中标结果公告|成交公告|结果公告|中标公告|中标（成交）结果公告"
    r"|询价比选邀请公告|询价邀请公告|磋商邀请公告|比选邀请公告|询价邀请|磋商邀请|比选邀请"
    r"|比选公告|询价公告|更正公告|变更公告|流标公告|废标公告|终止公告|公告|公示)|"
    r"\([一二三四五六七八九十]+\)|（[一二三四五六七八九十]+）$"
)

TITLE_MODES = (
    ("竞争性磋商", "竞争性磋商"), ("磋商", "竞争性磋商"),
    ("竞争性谈判", "竞争性谈判"), ("谈判", "竞争性谈判"),
    ("公开招标", "公开招标"), ("邀请招标", "邀请招标"),
    ("询价", "询价"), ("比选", "比选"), ("单一来源", "单一来源"),
)


def _session(session=None):
    if session is not None:
        return session
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def _get(session, url):
    resp = session.get(url, timeout=25, headers=HEADERS)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return BeautifulSoup(resp.text, "lxml")


def _normalize(text):
    flat = re.sub(r"\s+", " ", text or "").strip()
    flat = CJK_GAP.sub("", flat)
    # 只修「150000 .00」这种小数点被拆开的情况；
    # 数字和数字之间的空白不敢乱合，正文里的「3、」「1、」编号会被粘到前面的数字上
    return re.sub(r"(\d)\s+(?=\.)", r"\1", flat)


def _clean_value(value):
    """把数字被 span 拆开、后面又粘着别的段落的情况收拾干净。"""
    text = re.sub(r"(\d)\s+(?=\d)", r"\1", value or "")
    text = re.split(r"(?:第\s*\d+\s*包|支持|预付|含税|大写|比例|供应商)", text)[0]
    return text.strip(" \t：:，。；")


def _page_url(base, page_no):
    if page_no <= 1:
        return base
    return urljoin(base, f"index_{page_no}.html")


def _list_items(soup, base_url):
    items = []
    for box in soup.select("div.sub-other-news-item"):
        link = box.select_one("div.all-text a") or box.select_one("a")
        title_tag = box.select_one("div.text")
        time_tag = box.select_one("div.time")
        if not link or not title_tag:
            continue

        title = re.sub(r"\s+", " ", title_tag.get_text(strip=True))
        href = link.get("href") or ""
        if not title or len(title) < 6 or not href:
            continue

        day = year_month = ""
        if time_tag:
            parts = [d.get_text(strip=True) for d in time_tag.find_all("div")]
            if len(parts) >= 2:
                day, year_month = parts[0], parts[1]
        publish = ""
        match = re.search(r"(\d{4})\s*[-./]\s*(\d{1,2})", year_month or "")
        if match and day.isdigit():
            publish = f"{match.group(1)}-{int(match.group(2)):02d}-{int(day):02d}"

        summary = ""
        sub = box.select_one("div.sub-text")
        if sub:
            summary = _normalize(sub.get_text(" ", strip=True))

        items.append({
            "title": title,
            "publish_date": publish,
            "detail_url": urljoin(base_url, href),
            "summary": summary,
        })
    return items


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """翻列表。整页早于 date_from 就停；翻到 404 说明到头了。"""
    base = url or DEFAULT_URL
    session = _session(session)

    items = []
    seen = set()
    prev_sign = None
    page_no = 1

    while True:
        soup = _get(session, _page_url(base, page_no))
        if soup is None:
            log(f"  * 第 {page_no} 页返回 404，说明已经翻到最后，停止翻页")
            break

        rows = _list_items(soup, base)
        if not rows:
            log(f"  * 第 {page_no} 页没有数据，停止翻页")
            break

        sign = "|".join(x["detail_url"] for x in rows)
        if sign == prev_sign:
            log(f"  * 第 {page_no} 页内容和上一页相同，停止翻页")
            break
        prev_sign = sign

        added = 0
        for row in rows:
            if not in_period(row["publish_date"], date_from, date_to):
                continue
            if keyword and keyword not in row["title"]:
                continue
            if row["detail_url"] in seen:
                continue
            seen.add(row["detail_url"])
            items.append({
                "title": row["title"],
                "publish_date": row["publish_date"],
                "detail_url": row["detail_url"],
                "purchaser": "湖南省地质博物馆",
                "region": "湖南",
                "notice_type": notice_type or "政府采购",
                "_summary": row["summary"],
                "_source": "hndzbwg_source",
            })
            added += 1

        log(f"  * 第 {page_no} 页 {len(rows)} 条（范围内 {added} 条），累计 {len(items)} 条")

        if page_is_older(rows, date_from):
            log(f"  * 第 {page_no} 页整页都早于 {date_from}，停止翻页")
            break

        if max_pages and page_no >= max_pages:
            break
        if page_no >= MAX_PAGES_SAFE:
            break
        page_no += 1

    return items


def fetch_detail(item, session=None):
    """详情页正文在 div.TRS_Editor，日期写成「时间:2026.11.05」。"""
    session = _session(session)
    url = item.get("detail_url") or ""
    if not url:
        return None

    try:
        soup = _get(session, url)
    except Exception:
        return None
    if soup is None:
        return None

    body_box = soup.select_one("div.cont-body") or soup
    title_tag = body_box.select_one("div.title-time div.title")
    title = title_tag.get_text(strip=True) if title_tag else item.get("title", "")

    day = ""
    time_tag = body_box.select_one("div.title-time div.time")
    if time_tag:
        match = DETAIL_DATE.search(time_tag.get_text(" ", strip=True))
        if match:
            day = f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"

    content_tag = body_box.select_one("div.TRS_Editor")
    holder = BeautifulSoup(f'<div class="article-content">{str(content_tag or "")}</div>', "lxml")
    for tag in holder(["style", "script"]):
        tag.decompose()

    announcement = parse_announcement(holder, url)
    text = _normalize(holder.get_text(" ", strip=True))
    if not text:
        text = item.get("_summary", "")
    announcement["content"] = text

    match = NO_RE.search(text)
    if match:
        value = match.group(1).strip(" \t：:，。；")
        if value:
            announcement["procurement_no"] = value

    match = BUDGET_RE.search(text)
    if match:
        value = _clean_value(match.group(2))
        if value:
            unit = match.group(1) or ""
            announcement["budget"] = (value if value.endswith("元") else value + unit)

    name = ""
    match = NAME_RE.search(text)
    if match:
        name = _clean_value(match.group(1))
    if not name:
        name = PROJECT_SUFFIX.sub("", title).strip() or title
    announcement["project_name"] = name

    if not announcement.get("procurement_method"):
        for word, mode in TITLE_MODES:
            if word in title:
                announcement["procurement_method"] = mode
                break

    announcement["title"] = title
    announcement["publish_date"] = day or item.get("publish_date", "")
    announcement["purchaser"] = "湖南省地质博物馆"
    announcement["region"] = "湖南"
    announcement["announcement_type"] = item.get("notice_type", "政府采购")
    announcement["detail_url"] = url
    announcement["_source"] = "hndzbwg_source"
    return announcement
