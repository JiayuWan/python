"""
招标采购投标服务平台（www.gxxszb.com）专用采集器。

    https://www.gxxszb.com/Class/?1-45-1.html     招标公告

这站技术上不难（静态 HTML、GB2312 编码、requests 直接 200），但有两条必须记住：

1. 编码是 GB2312/GB18030，requests 猜出来是 ISO-8859-1，
   不手动设成 gb18030 会拿到一屏乱码。

2. 免费可见的列表只有最新 50 条（5 页 × 10 条），第 6 页往后翻出来的
   还是第 5 页那 10 条，一直重复。所以这站永远不可能"翻到九月份"，
   反过来也采不到几天前的公告——想往前翻得是会员。
   这里用「整页过期就停」+「整页内容与上一页完全相同就停」两道闸。

页面结构：

    列表  table.list 里每个 tr：标题 a.link_title（href=/Html/3468779.html）、
          所属地区（td 第二列）、公布时间（td 最后一列，2026/11/20）
          分页：/Class/?1-45-N.html

    详情  div.detail_title 是标题，div.detail_bz 里带
          「招标采购投标服务平台        云南        发布时间：2026年11月20日」，
          div.detail_txt 是正文（Word 转出来的 HTML，里面常有「项目名称：」这类标签）

栏目编码（链接里的 1-45 这一段）：
    1-45 招标公告 / 2-46 招标预告 / 3-47 招标变更 / 4-48 中标结果 / 9-60 政策法规

对外两个函数，跟其他采集器一致。
"""

import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from date_utils import in_period, page_is_older
from detail_spider import parse_announcement

HOSTS = ("gxxszb.com",)

BASE = "https://www.gxxszb.com"
DEFAULT_URL = BASE + "/Class/?1-45-1.html"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

PAGE_SIZE = 10
MAX_PAGES_SAFE = 60

# 链接里的「1-45」→ 栏目名
COLUMN_NAMES = {
    "1-45": "招标公告",
    "2-46": "招标预告",
    "3-47": "招标变更",
    "4-48": "中标结果",
    "9-60": "政策法规",
}

PAGE_RE = re.compile(r"(\d+)-(\d+)-(\d+)\.html")
DETAIL_DATE = re.compile(r"发布时间\s*[：:]\s*(\d{4})年(\d{1,2})月(\d{1,2})日")

# 免费用户拿到的标题前面会被塞一段站内水印，比如「消息在线公告&xxx」
WATERMARK = re.compile(r"^(?:(?:消息|公告|招标|采购)?在线公告|公告快报|VIP.{0,4}公告|站内公告)[&＆]")

# 正文里这些标签比通用解析靠谱（这站正文是 Word 转的，标签写法很固定）
NO_RE = re.compile(r"(?:招标编号|招标项目编号|项目编号|采购编号|采购项目编号)\s*[：:]\s*([^\n，。；（）()]{4,60})")
PURCHASER_RE = re.compile(r"(?:招标人|采购人|采购单位|招标单位|建设单位)\s*[：:]\s*(?:为)?\s*([^\n，。；]{3,40})")
REGION_RE = re.compile(r"项目所在(?:地区|地)\s*[：:]\s*([^\n]{2,30})")
MODE_RE = re.compile(r"(?:招标方式|采购方式)\s*[：:]\s*([^\n，。；]{2,20})")

# 标题里的类型词 → 采购方式（正文没写招标方式时兜底）
TITLE_MODES = (
    ("公开招标", "公开招标"), ("邀请招标", "邀请招标"),
    ("竞争性磋商", "竞争性磋商"), ("磋商", "竞争性磋商"),
    ("竞争性谈判", "竞争性谈判"), ("谈判", "竞争性谈判"),
    ("询比", "询比采购"), ("询价", "询价"),
    ("比选", "比选"), ("单一来源", "单一来源"),
    ("框架协议", "框架协议"),
)

# 标题末尾的类型词，写进「项目名称」列时剪掉
PROJECT_SUFFIX = re.compile(
    r"(?:公开招标公告|招标公告|采购公告|询比采购公告|竞争性磋商公告|竞争性谈判公告|磋商公告"
    r"|谈判公告|询价公告|比选公告|中标候选人公示|中标结果公示|成交公告|结果公告"
    r"|更正公告|变更公告|流标公告|废标公告|终止公告|二次公告|公告|公示"
    r"|竞争性磋商|竞争性谈判|公开招标|邀请招标|询比采购|询比|比选|询价)$"
)

# 标题前面偶尔被塞「2026招标」这种年份+类型前缀
TITLE_PREFIX = re.compile(r"^(?:20\d{2}\s*年?)?(?:招标|采购|公告|中标)\s*")
# 项目名称里夹的「(项目编号：xxx)」，写进表格时剪掉
NAME_NO_PART = re.compile(r"[（(]\s*(?:项目|招标|采购)?编号[：:][^）)]*[）)]")


def _clean_title(text):
    """去掉免费版标题前面的站内水印，以及「2026招标」这类前缀。"""
    value = (text or "").strip()
    for _ in range(2):
        cleaned = WATERMARK.sub("", value).strip()
        if cleaned == value:
            break
        value = cleaned
    trimmed = TITLE_PREFIX.sub("", value).strip()
    if len(trimmed) >= 8:
        value = trimmed
    return value


def _clean_value(text):
    return (text or "").strip(" \t：:，。；（）()、")


def _session(session=None):
    if session is not None:
        return session
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def _get(session, url):
    resp = session.get(url, timeout=25, headers=HEADERS, verify=False)
    resp.raise_for_status()
    resp.encoding = "gb18030"
    return BeautifulSoup(resp.text, "lxml")


def _split_url(url):
    """拆出栏目编码和当前页号：/Class/?1-45-1.html → ("1-45", 1)。"""
    match = PAGE_RE.search(url or "")
    if not match:
        return "1-45", 1, DEFAULT_URL
    column = f"{match.group(1)}-{match.group(2)}"
    return column, int(match.group(3)), url


def _page_url(column, page_no):
    return f"{BASE}/Class/?{column}-{page_no}.html"


def _norm_day(text):
    """2026/11/20 → 2026-11-20。"""
    match = re.search(r"(20\d{2})[/\-.](\d{1,2})[/\-.](\d{1,2})", str(text or ""))
    if not match:
        return ""
    return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"


def _rows(soup):
    """从列表页取每行：标题、链接、地区、日期。"""
    items = []
    for tr in soup.select("table.list tr"):
        link = tr.find("a", class_="link_title") or tr.find("a")
        if not link:
            continue
        cells = tr.find_all("td")
        if len(cells) < 3:
            continue
        title = _clean_title(link.get("title") or link.get_text(strip=True) or "")
        href = urljoin(BASE, link.get("href") or "")
        area = cells[1].get_text(strip=True) if len(cells) >= 3 else ""
        day = _norm_day(cells[-1].get_text(strip=True))
        if not title or len(title) < 6:
            continue
        items.append({"title": title, "detail_url": href, "publish_date": day, "area": area})
    return items


def _signature(soup):
    """整页指纹：拿这一页所有详情链接拼起来，用来发现「翻页被夹住、一直返回同一页」。"""
    return "|".join(a.get("href") or "" for a in soup.select("table.list a.link_title"))


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """翻列表。翻到整页早于 date_from、或整页与上一页一模一样，就停。"""
    session = _session(session)
    column, first_page, _ = _split_url(url)

    items = []
    seen = set()
    prev_sign = None

    page_no = first_page
    while page_no < first_page + MAX_PAGES_SAFE:
        soup = _get(session, _page_url(column, page_no))

        rows = _rows(soup)
        if not rows:
            log(f"  * 第 {page_no} 页没有数据，停止翻页")
            break

        sign = _signature(soup)
        if sign and sign == prev_sign:
            log(f"  * 第 {page_no} 页内容和上一页完全相同（这站免费只放最新 50 条），停止翻页")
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
                "area": row["area"],
                "notice_type": notice_type or COLUMN_NAMES.get(column, "招标公告"),
                "_source": "gxxszb_source",
            })
            added += 1

        log(f"  * 第 {page_no} 页 {len(rows)} 条（范围内 {added} 条），累计 {len(items)} 条")

        if page_is_older(rows, date_from):
            log(f"  * 第 {page_no} 页整页都早于 {date_from}，停止翻页")
            break

        if max_pages and page_no - first_page + 1 >= max_pages:
            break
        page_no += 1

    if items:
        days = sorted({x["publish_date"] for x in items if x["publish_date"]})
        span = f"{days[0]}~{days[-1]}" if len(days) > 1 else (days[0] if days else "")
        log(f"  * 这站免费列表只到最新 50 条，本次拿到 {len(items)} 条（日期 {span}）")

    return items


def fetch_detail(item, session=None):
    """详情页正文在 div.detail_txt，标题在 div.detail_title。"""
    session = _session(session)
    url = item.get("detail_url") or ""
    if not url:
        return None

    try:
        soup = _get(session, url)
    except Exception:
        return None

    body = soup.find("div", class_="detail_txt")
    title_tag = soup.find("div", class_="detail_title")
    bz_tag = soup.find("div", class_="detail_bz")

    title = (title_tag.get_text(strip=True) if title_tag else "") or item.get("title", "")

    # 正文包一层 article-content，复用通用解析（和其他采集器同一套字段口径）
    html = str(body) if body else ""
    holder = BeautifulSoup(f'<div class="article-content">{html}</div>', "lxml")
    for tag in holder(["style", "script"]):
        tag.decompose()

    announcement = parse_announcement(holder, url)

    text = holder.get_text("\n", strip=True)
    if text:
        announcement["content"] = text

    # 标题头里的「发布时间：2026年11月20日」比列表页可靠
    day = ""
    if bz_tag:
        match = DETAIL_DATE.search(bz_tag.get_text(" ", strip=True))
        if match:
            day = f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"

    title = _clean_title(title)

    # 正文里的固定标签，逐个抠出来覆盖通用解析的结果
    for pattern, field in ((NO_RE, "procurement_no"),
                           (PURCHASER_RE, "purchaser"),
                           (REGION_RE, "region"),
                           (MODE_RE, "procurement_method")):
        match = pattern.search(text)
        if match:
            value = _clean_value(match.group(1))
            if value:
                announcement[field] = value

    # 正文没写采购方式的，按标题里的类型词兜底
    if not announcement.get("procurement_method"):
        for word, mode in TITLE_MODES:
            if word in title:
                announcement["procurement_method"] = mode
                break

    announcement["title"] = title
    announcement["publish_date"] = day or item.get("publish_date", "")
    announcement["region"] = (announcement.get("region")
                              or (item.get("area", "") if len(item.get("area", "")) <= 6 else ""))
    announcement["announcement_type"] = item.get("notice_type", "")
    announcement["detail_url"] = url
    announcement["_source"] = "gxxszb_source"

    name = NAME_NO_PART.sub("", (announcement.get("project_name") or title or "")).strip()
    for _ in range(3):
        trimmed = PROJECT_SUFFIX.sub("", name).strip()
        if trimmed == name:
            break
        name = trimmed
    if not name or len(name) < 6 or name in ("联系方式", "项目名称", "项目概况"):
        name = title
    announcement["project_name"] = name

    return announcement
