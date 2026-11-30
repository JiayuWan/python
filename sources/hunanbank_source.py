"""
湖南银行（www.hunan-bank.com）招标投标栏目专用采集器。

    https://www.hunan-bank.com/96599/gywx/zbtb/index.shtml

这站有两个坑，都跟「能不能连上」有关，跟页面结构无关：

1. TLS 老协议。服务器不允许安全重协商，Python 默认的 SSL 上下文直接报
   `UNSAFE_LEGACY_RENEGOTIATION_DISABLED`，requests 怎么试都连不上
   （curl 能过是因为 curl 自己会重试）。解决办法：SSLContext 打开
   OP_LEGACY_SERVER_CONNECT 再握手。所以这里不用 requests，直接 urllib3。

2. 编码是 UTF-8，但 body 里没有 charset 声明，requests/urllib3 会猜错，
   这里一律按 utf-8 解。

页面结构（CMS 生成的静态 shtml，很规整）：

    列表  div.list 下每个 a.listPage：
          <p class="news">标题</p><p class="time">2026-11-20</p>
          分页  /96599/gywx/zbtb/<portlet前8位>-N.shtml（每页 10 条）
          页面右下角写着「第1/625总条数:6246」，按发布时间倒序

    详情  #contentBox 里：div.current-location 是面包屑（要跳过），
          再往下是标题、div.time（发布日期：2026年11月20日）、正文段落。
          正文是从 Word 粘进来的，一个词一个 <p>，直接 get_text 会碎成一列，
          所以这里把中日韩字符之间的空白先合掉再抽字段。

对外两个函数，跟其他采集器一致。
"""

import re
import ssl

import urllib3
from bs4 import BeautifulSoup

from date_utils import in_period, page_is_older
from detail_spider import parse_announcement

HOSTS = ("hunan-bank.com",)

DEFAULT_URL = "https://www.hunan-bank.com/96599/gywx/zbtb/index.shtml"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

PAGE_SIZE = 10
MAX_PAGES_SAFE = 400

TOTAL_RE = re.compile(r"第\s*\d+\s*/\s*(\d+)\s*总条数")
NEXT_RE = re.compile(r"queryArticleByCondition\(this,'([^']+)'\)")
DETAIL_DATE = re.compile(r"发布日期\s*[：:]\s*(\d{4})年(\d{1,2})月(\d{1,2})日")
CJK_GAP = re.compile(r"\s+(?=[\u4e00-\u9fa5\u3001-\u303f\uff01-\uff65])|(?<=[\u4e00-\u9fa5\u3001-\u303f\uff01-\uff65])\s+")

# 正文里这些标签比通用解析靠谱（这站正文是 Word 粘的，标签写法固定）
NAME_RE = re.compile(r"(?:采购项目名称|项目名称)\s*[：:]\s*([^\n]{2,60}?)(?=\s*(?:二|三|四|五|六|七|八|九|十)、|\n|$)")
NO_RE = re.compile(r"(?:招标代理编号|招标编号|项目编号|采购编号|采购项目编号)\s*[：:]\s*([A-Za-z0-9\-_（）()#]{4,40})")
BUDGET_RE = re.compile(r"(?:费用预算|预算金额|采购预算|项目预算)\s*[：:]\s*([^\n]{2,40}?)"
                        r"(?=\s*(?:四|五|六|七|八|九|十)、|招标内容|采购内容|供应商|\n|$)")
DEADLINE_RE = re.compile(r"(?:投标文件(?:的)?(?:提交|递交)?截止时间|投标截止时间|响应文件提交截止时间)"
                         r"\s*[：:]\s*([^\n]{4,40}?)(?=投标文件|响应文件|开启时间|开标时间|地点|$)")
BANK_PURCHASER = re.compile(r"湖南银行股份有限公司([\u4e00-\u9fa5]{0,6}分行)?")
BRANCH_RE = re.compile(r"湖南银行([\u4e00-\u9fa5]{2,4})(?:分行|支行)")

# 标题里的类型词 → 采购方式
TITLE_MODES = (
    ("公开招标", "公开招标"), ("邀请招标", "邀请招标"),
    ("竞争性磋商", "竞争性磋商"), ("磋商", "竞争性磋商"),
    ("竞争性谈判", "竞争性谈判"), ("谈判", "竞争性谈判"),
    ("询比", "询比采购"), ("询价", "询价"),
    ("单一来源", "单一来源"), ("比选", "比选"),
)

PROJECT_SUFFIX = re.compile(
    r"(?:公开招标公告|邀请招标公告|招标公告|采购公告|竞争性磋商公告|竞争性谈判公告"
    r"|询比采购公告|询价公告|成交公告|结果公告|中标候选人公示|中标结果公告|中标公告"
    r"|采购结果公示|单一来源采购公示|单一来源采购公告|更正公告|变更公告|流标公告"
    r"|废标公告|终止公告|二次公告|公告|公示)$"
)

_POOL = [None]


def _pool():
    """带老协议兼容的 urllib3 连接池（这站不支持安全重协商，默认上下文握手直接失败）。"""
    if _POOL[0] is None:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        _POOL[0] = urllib3.PoolManager(
            ssl_context=ctx,
            cert_reqs="CERT_NONE",
            assert_hostname=False,
            headers=HEADERS,
            timeout=urllib3.Timeout(connect=15, read=40),
        )
    return _POOL[0]


def _get(url):
    resp = _pool().request("GET", url, redirect=True)
    if resp.status != 200:
        raise RuntimeError(f"HTTP {resp.status}：{url}")
    return BeautifulSoup(resp.data.decode("utf-8", "ignore"), "lxml")


def _normalize(text):
    """把「一个词一个 <p>」的碎片合成正常句子：中日韩字符之间的空白全部去掉。"""
    flat = re.sub(r"\s+", " ", text or "").strip()
    return CJK_GAP.sub("", flat)


def _list_items(soup):
    items = []
    for a in soup.select("div.list a.listPage"):
        news = a.select_one("p.news")
        time_tag = a.select_one("p.time")
        if not news:
            continue
        title = re.sub(r"\s+", " ", news.get_text(strip=True))
        day = time_tag.get_text(strip=True) if time_tag else ""
        day = day.replace("/", "-")
        href = a.get("href") or ""
        if not title or len(title) < 6 or not href:
            continue
        items.append({"title": title, "publish_date": day, "detail_url": _abs(href)})
    return items


def _abs(href):
    if href.startswith("http"):
        return href
    return "https://www.hunan-bank.com" + href


def _series(url):
    """从栏目页取分页前缀：/96599/gywx/zbtb/15acd84e-N.shtml 里的 15acd84e 及目录。"""
    soup = _get(url)
    last = soup.select_one("div.page-main a.page-last")
    if last:
        match = NEXT_RE.search(last.get("onclick") or "")
        if match:
            target = match.group(1)
            prefix, _, page_part = target.rpartition("-")
            number = re.sub(r"\.shtml.*$", "", page_part)
            if prefix and number.isdigit():
                return prefix, int(number)
    # 没有尾页链接（只有一页）就返回空前缀
    return "", 1


def _page_url(series_prefix, page_no):
    if not series_prefix:
        return ""
    return f"https://www.hunan-bank.com{series_prefix}-{page_no}.shtml"


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """翻列表。整页早于 date_from 就停，不会一路翻到几个月前。"""
    url = url or DEFAULT_URL
    first = _get(url)

    total_match = TOTAL_RE.search(first.get_text(" ", strip=True))
    prefix, total_pages = _series(url)
    if total_match:
        total_pages = int(total_match.group(1))
    log(f"  * 招标投标共 {total_pages} 页（每页 {PAGE_SIZE} 条），按发布时间倒序")

    items = []
    seen = set()
    prev_sign = None
    page_no = 1

    while True:
        soup = first if page_no == 1 else _get(_page_url(prefix, page_no))
        rows = _list_items(soup)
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
                "purchaser": "湖南银行",
                "notice_type": notice_type or "招标投标",
                "_source": "hunanbank_source",
            })
            added += 1

        log(f"  * 第 {page_no} 页 {len(rows)} 条（范围内 {added} 条），累计 {len(items)} 条")

        if page_is_older(rows, date_from):
            log(f"  * 第 {page_no} 页整页都早于 {date_from}，停止翻页")
            break

        if page_no >= total_pages:
            break
        if max_pages and page_no >= max_pages:
            break
        if page_no >= MAX_PAGES_SAFE:
            break
        page_no += 1

    return items


def fetch_detail(item, session=None):
    """#contentBox 里取标题、发布日期、正文，再按正文标签抠字段。"""
    url = item.get("detail_url") or ""
    if not url:
        return None

    try:
        soup = _get(url)
    except Exception:
        return None

    box = soup.select_one("#contentBox")
    if box is None:
        return None

    # 面包屑只用来定位，不参与正文
    crumb = box.select_one("div.current-location")
    if crumb is not None:
        crumb.decompose()

    # 页面 <title> 后面带「_湖南银行欢迎您」
    page_title = re.sub(r"[_\-]湖南银行欢迎您.*$", "", soup.title.get_text(strip=True) if soup.title else "").strip()
    title = page_title or item.get("title", "")

    day = ""
    time_tag = box.select_one("div.time")
    if time_tag:
        match = DETAIL_DATE.search(_normalize(time_tag.get_text(" ", strip=True)))
        if match:
            day = f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
        time_tag.decompose()

    raw_text = _normalize(box.get_text(" ", strip=True))

    # 正文包一层 article-content，复用通用解析（字段口径跟别的站一致）
    holder = BeautifulSoup(f'<div class="article-content">{str(box)}</div>', "lxml")
    for tag in holder(["style", "script"]):
        tag.decompose()
    announcement = parse_announcement(holder, url)

    announcement["content"] = raw_text

    for pattern, field in ((NO_RE, "procurement_no"),
                           (BUDGET_RE, "budget"),
                           (DEADLINE_RE, "deadline")):
        match = pattern.search(raw_text)
        if match:
            value = match.group(1).strip()
            if value:
                announcement[field] = value

    name = (NAME_RE.search(raw_text).group(1).strip() if NAME_RE.search(raw_text) else "")
    if not name:
        name = PROJECT_SUFFIX.sub("", title).strip() or title
    announcement["project_name"] = name

    if not announcement.get("procurement_method"):
        for word, mode in TITLE_MODES:
            if word in title:
                announcement["procurement_method"] = mode
                break

    branch = BRANCH_RE.search(title)
    announcement["region"] = (branch.group(1) if branch else "") or announcement.get("region", "")
    bank = BANK_PURCHASER.search(raw_text)
    announcement["purchaser"] = ("湖南银行股份有限公司" + (bank.group(1) or "")) if bank else "湖南银行"
    announcement["title"] = title
    announcement["publish_date"] = day or item.get("publish_date", "")
    announcement["announcement_type"] = item.get("notice_type", "招标投标")
    announcement["detail_url"] = url
    announcement["_source"] = "hunanbank_source"
    return announcement
