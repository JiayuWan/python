"""
广发银行供应商服务平台（gfcg.cgbchina.com.cn）采购公告采集器。

页面地址：
    https://gfcg.cgbchina.com.cn/html/gf/purchasemore.html?type=0&findtype=1

这站是「页面壳 + 接口取数」：页面上一条公告都没有，列表是脚本拼出来的，
所以通用爬虫在这里只能得到一个空列表，必须走接口。

接口（都在同一个入口，用 act 区分，返回 JSON）：
    列表  /gf/Members?act=findGgList&querytype=9&findtype=0|1
                      &search=&page_size=12&pos=0
          findtype=0 总行采购公告，findtype=1 分行及信用卡中心采购公告
          pos 是「已跳过多少条」的偏移量，不是页码（第 N 页 pos=(N-1)*12）
          返回 {sum: 总数, data_list: [{ID, TITLE, TIME, TIMEOLD, ...}], is_load_finish}
    详情  /gf/Members?act=findPurchaseReport&code=<ID>   type=0 采购公告
          /gf/Members?act=findPublic&code=<ID>           type=1 结果公示
          /gf/Members?act=findSingle&code=<ID>           type=2 其他公告（征集类）
          返回 {TITLE, REPORT_CONTENT(正文 HTML), ATTACH_PATH, PR_TYPE, ...}

    注意：详情接口只有正文和标题，「采购人 / 代理机构 / 项目编号 / 预算 /
    截止时间」这些字段全部要靠正文正则抠，所以下面的正则比别站多一些。

参数跟着网址走：type 0 采购公告 / 1 结果公示 / 2 其他公告，
findtype 0 总行 / 1 分行。用户给的那条网址是 type=0&findtype=1。
"""

import html
import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from date_utils import in_period, page_is_older
from detail_spider import parse_announcement

HOSTS = ("gfcg.cgbchina.com.cn",)

BASE = "https://gfcg.cgbchina.com.cn"
DEFAULT_URL = BASE + "/html/gf/purchasemore.html?type=0&findtype=1"
API = BASE + "/gf/Members"

PAGE_SIZE = 12
MAX_PAGES_SAFE = 300

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": DEFAULT_URL,
    "X-Requested-With": "XMLHttpRequest",
}

# type → (列表 act、详情 act、详情页模板、栏目名)
TYPES = {
    "0": ("findGgList", "findPurchaseReport", "/html/gf/purchasereport.html", "采购公告"),
    "1": ("findGsList", "findPublic", "/html/gf/purchasepublic.html", "结果公示"),
    "2": ("findQtList", "findSingle", "/html/gf/purchasesingle.html", "其他公告"),
}

FIND_TYPES = {"0": "总行", "1": "分行及信用卡中心"}

# 正文里的字段。这站正文是富文本，一个段落一个 <p>，换行还算规整
# 项目名称经常在「：」后面换行，所以这里允许值里带换行，靠下一个「二、」收尾
NAME_RE = re.compile(
    r"(?:采购项目名称|项目名称)\s*[：:]\s*([\s\S]{2,120}?)"
    r"(?=\s*(?:二|三|四|五|六|七|八|九|十)、|\n\n|$)"
)
NO_RE = re.compile(
    r"(?:委托项目编号|采购项目编号|项目编号|采购编号|招标编号)\s*[：:]\s*"
    r"([A-Za-z0-9\-_（）()/#．.]{4,50})"
)
BUDGET_RE = re.compile(
    r"(?:采购预算|预算金额|项目预算|费用预算)\s*[：:]\s*([^\n]{2,60}?)"
    r"(?=\s*(?:三|四|五|六|七|八|九|十)、|供应商|投标|采购内容|\n|$)"
)
# 这站正文换行很碎：常见写法是「八、递交投标文件截止时间⏎：2026年12月10日09时30分」，
# 所以"递交/提交"要允许出现在"投标/响应文件"前面，冒号也可能在下一行
DEADLINE_RE = re.compile(
    r"(?:递交|提交|上传)?\s*(?:投标|响应|报价|申请|比选)?\s*(?:文件)?(?:的)?截止时间"
    r"\s*[：:]?\s*([^\n]{4,60}?)"
    r"(?=(?:在|如|已|，|。|\n|$))"
)
PURCHASER_RE = re.compile(
    r"受\s*([^\n，。；]{2,60}?)\s*[（(]\s*以下简称[“\"']?采购人"
)
PURCHASER_LABEL_RE = re.compile(r"采购人(?:名称)?\s*[：:]\s*([^\n，；。]{2,50})")
# 「广发银行股份有限公司⏎（惠州分行）⏎（以下简称“采购人”）」——分行名单独一行、还带括号，
# 单独一个正则抓不全，这里专门配一条把括号里的分行名并回主体
BRANCH_HEAD_RE = re.compile(
    r"广发银行股份有限公司\s*(?:\n\s*)?[（(]?\s*([\u4e00-\u9fa5]{2,10}?(?:分行|信用卡中心))\s*[）)]?"
    r"\s*(?:\n\s*)?[（(]?\s*以下简称[“\"']?采购人"
)
AGENCY_RE = re.compile(
    r"([^\n，。；]{2,60}?)\s*[（(]\s*以下简称[“\"']?(?:招标)?代理机构"
)
AGENCY_LABEL_RE = re.compile(r"(?:招标)?代理机构(?:名称)?\s*[：:]\s*([^\n，；。]{2,50})")
CGB_PURCHASER = re.compile(r"广发银行股份有限公司(?:[\u4e00-\u9fa5]{2,8}(?:分行|中心))?")
CGB_BRANCH = re.compile(r"广发银行(?:股份有限公司)?([\u4e00-\u9fa5]{2,6}(?:分行|信用卡中心))")

# 截止时间的值必须是「日期」的样子：2026年12月10日 / 2026-12-10 / 2026年【12】月【10】日。
# 正文里「应在递交投标文件截止时间3日前通知采购人」这种句子也会套上同一个短语，
# 不过它的值是「3日前…」，靠这一条过滤掉。
DATE_LIKE = re.compile(
    r"(?:20\d{2}\s*[年\-\/]\s*[〔【\[]?\d{1,2}|20\d{2}\s*年\s*[〔【\[]?\d{1,2})\s*[月\-\/]?"
)

TITLE_MODES = (
    ("公开招标", "公开招标"), ("邀请招标", "邀请招标"),
    ("竞争性磋商", "竞争性磋商"), ("磋商", "竞争性磋商"),
    ("竞争性谈判", "竞争性谈判"), ("谈判", "竞争性谈判"),
    ("询比", "询比采购"), ("询价", "询价"),
    ("单一来源", "单一来源"), ("比选", "比选"),
)

PROJECT_SUFFIX = re.compile(
    r"(?:的)?(?:采购公告|招标公告|结果公示|结果公告|中选结果公示|中标候选人公示"
    r"|成交结果公告|采购结果公示|征集公告|供应商征集公告|公告|公示)(?:[（(]第[二次]+[)）])?$"
)

_HEADERS_CACHE = {}


def _headers(url):
    """Referer 换成当前栏目页，接口偶尔会校验来源。"""
    cached = _HEADERS_CACHE.get(url)
    if cached is None:
        cached = dict(HEADERS, Referer=url or DEFAULT_URL)
        _HEADERS_CACHE[url] = cached
    return cached


def _session(session):
    if session is None:
        import requests
        session = requests.Session()
    session.headers.update(HEADERS)
    return session


def _origin(url):
    """从网址里取出 type / findtype，缺省就用用户给的那条（采购公告·分行）。"""
    query = parse_qs(urlparse(url or "").query)
    type_no = (query.get("type") or ["0"])[0] or "0"
    find_type = (query.get("findtype") or ["1"])[0]
    if type_no not in TYPES:
        type_no = "0"
    if find_type not in FIND_TYPES:
        find_type = "1"
    return type_no, find_type


def _get_json(session, url, params, log=print):
    resp = session.get(url, params=params, headers=_headers(DEFAULT_URL), timeout=(10, 30))
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}：{url}")
    try:
        data = resp.json()
    except Exception:
        raise RuntimeError(f"返回的不是 JSON（可能被拦了）：{resp.text[:80]}")
    return data


def _rows(data):
    rows = []
    for row in data.get("data_list") or []:
        title = re.sub(r"\s+", " ", (row.get("TITLE") or "")).strip()
        if not title or len(title) < 6:
            continue
        day = (row.get("TIME") or "").strip().replace("/", "-")
        rows.append({
            "id": row.get("ID") or "",
            "title": title,
            "publish_date": day,
        })
    return rows


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """按接口翻页拉列表。pos 是偏移量，整页都早于 date_from 就停。"""
    url = url or DEFAULT_URL
    session = _session(session)
    type_no, find_type = _origin(url)
    list_act, _, detail_page, label = TYPES[type_no]

    list_url = API
    params = {
        "act": list_act,
        "querytype": "9",
        "findtype": find_type,
        "search": "",
        "page_size": PAGE_SIZE,
    }

    items = []
    seen = set()
    total = None
    pos = 0
    page_no = 0

    while True:
        page_no += 1
        if max_pages and page_no > max_pages:
            break
        if page_no > MAX_PAGES_SAFE:
            break

        data = _get_json(session, list_url, dict(params, pos=pos), log=log)
        if total is None:
            try:
                total = int(data.get("sum") or 0)
            except Exception:
                total = 0
            scope = "总行" if find_type == "0" else "分行及信用卡中心"
            log(f"  * {label}·{scope} 共 {total} 条（每页 {PAGE_SIZE} 条）")

        rows = _rows(data)
        if not rows:
            log(f"  * 第 {page_no} 页没有数据，停止翻页")
            break

        added = 0
        for row in rows:
            if not in_period(row["publish_date"], date_from, date_to):
                continue
            if keyword and keyword not in row["title"]:
                continue
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            items.append({
                "title": row["title"],
                "publish_date": row["publish_date"],
                "detail_url": f"{BASE}{detail_page}?code={row['id']}",
                "purchaser": "",
                "notice_type": notice_type or label,
                "_gf_id": row["id"],
                "_gf_type": type_no,
                "_source": "gfbank_source",
            })
            added += 1

        log(f"  * 第 {page_no} 页 {len(rows)} 条（范围内 {added} 条），累计 {len(items)} 条")

        # 这一页整页都早于起始日期 → 后面只会更早，停
        if page_is_older(rows, date_from):
            log(f"  * 第 {page_no} 页整页都早于 {date_from}，停止翻页")
            break

        pos += PAGE_SIZE
        if total and pos >= total:
            break
        if str(data.get("is_load_finish")) == "1" and not rows:
            break

    return items


def _plain(html_text):
    """正文 HTML → 纯文本。保留换行（正则要按行边界截断），清掉富文本里的大量空格。"""
    soup = BeautifulSoup(html.unescape(html_text or ""), "lxml")
    for tag in soup(["style", "script"]):
        tag.decompose()
    text = soup.get_text("\n")
    text = text.replace("\u00a0", " ").replace("\u3000", " ").replace("\r", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def _fill_branch(value, content, title):
    """只有主体、没有分行时，先看正文开头，再从标题里补「XX分行」。"""
    value = value.replace("股份有限公司股份有限公司", "股份有限公司")
    if "分行" in value or "中心" in value:
        return value
    head = re.search(
        r"广发银行股份有限公司([\u4e00-\u9fa5]{2,10}?(?:分行|信用卡中心))", content[:600]
    )
    if not head:
        head = re.search(r"广发银行([\u4e00-\u9fa5]{2,8}?(?:分行|信用卡中心))", title)
    if head:
        # 正文偶尔写成「广发银行股份有限公司股份有限公司阳江分行」，把重复的主体削掉
        branch = re.sub(r"^(?:股份有限公司|有限公司)", "", head.group(1))
        return "广发银行股份有限公司" + branch
    return value


def _pick_purchaser(content, title):
    """
    采购人统一成「广发银行股份有限公司 + 分行/信用卡中心」。

    三种写法都要吃得下：
      1. 广发银行股份有限公司⏎（惠州分行）⏎（以下简称“采购人”）
      2. 采购人：⏎广发银行股份有限公司信用卡中心
      3. 受广发银行股份有限公司xx分行（以下简称“采购人”）委托
    抓不到具体分行就退回「广发银行股份有限公司」。
    """
    match = BRANCH_HEAD_RE.search(content)
    if match:
        branch = re.sub(r"^(?:股份有限公司|有限公司)", "", match.group(1))
        return "广发银行股份有限公司" + branch

    for pattern in (PURCHASER_RE, PURCHASER_LABEL_RE):
        match = pattern.search(content)
        if match:
            value = match.group(1).strip(" ：:，,。\n")
            # 下一行可能单独写着「（惠州分行）」
            tail = content[match.end():match.end() + 24]
            branch = re.match(r"\s*[（(]\s*([\u4e00-\u9fa5]{2,10}?(?:分行|信用卡中心))\s*[）)]", tail)
            if branch and "分行" not in value and "中心" not in value:
                value = "广发银行股份有限公司" + branch.group(1)
            value = re.sub(r"^广发银行(?!股份有限公司)", "广发银行股份有限公司", value)
            value = value.replace("（", "").replace("）", "").replace("(", "").replace(")", "")
            return _fill_branch(value, content, title)

    return _fill_branch("广发银行股份有限公司", content, title)


def fetch_detail(item, session=None):
    """详情接口只给标题和正文，其余字段从正文抠。"""
    url = item.get("detail_url") or ""
    gf_id = item.get("_gf_id") or (parse_qs(urlparse(url).query).get("code") or [""])[0]
    type_no = item.get("_gf_type") or "0"
    if not gf_id:
        return None

    _, detail_act, _, label = TYPES.get(type_no, TYPES["0"])
    session = _session(session)

    try:
        data = _get_json(session, API, {"act": detail_act, "code": gf_id})
    except Exception:
        return None

    if str(data.get("type")) == "1":
        # 已过有效期 / 公告被撤，正文拿不到，就直接放弃这条
        return None

    title = re.sub(r"\s+", " ", (data.get("TITLE") or "")).strip() or item.get("title", "")
    content = _plain(data.get("REPORT_CONTENT") or "")
    if not content:
        return None

    # 先把正文包成别的采集器一样的结构，交给通用解析兜底
    holder = BeautifulSoup(
        f'<div class="article-content">{data.get("REPORT_CONTENT") or ""}</div>', "lxml"
    )
    for tag in holder(["style", "script"]):
        tag.decompose()
    announcement = parse_announcement(holder, url) or {}

    announcement["content"] = content
    announcement["title"] = title
    announcement["detail_url"] = url
    announcement["publish_date"] = item.get("publish_date", "")
    announcement["announcement_type"] = item.get("notice_type", label)

    for pattern, field in ((NO_RE, "procurement_no"),
                           (BUDGET_RE, "budget")):
        match = pattern.search(content)
        if match:
            value = match.group(1).strip()
            if value and not announcement.get(field):
                announcement[field] = value

    # 截止时间：正文里同一个「截止时间」会出现好几次（异议截止、递交截止…），
    # 这里逐个看，只认后面跟真实日期的那个，别把「3日前通知采购人」当时间
    if not announcement.get("deadline"):
        for match in DEADLINE_RE.finditer(content):
            value = match.group(1).strip(" ：:，,。\n")
            if DATE_LIKE.match(value):
                announcement["deadline"] = value
                break

    name_match = NAME_RE.search(content)
    project_name = ""
    if name_match:
        project_name = re.sub(r"\s+", "", name_match.group(1))
        project_name = project_name.strip("：:，,。 ")
    if not project_name:
        project_name = PROJECT_SUFFIX.sub("", title).strip() or title
    announcement["project_name"] = project_name

    # 采购人：优先正文「受 XXX（以下简称“采购人”）委托」，其次「采购人：XXX」，
    # 都抓不到就退回「广发银行股份有限公司 + 分行/信用卡中心」
    announcement["purchaser"] = _pick_purchaser(content, title)

    agency = ""
    for pattern in (AGENCY_RE, AGENCY_LABEL_RE):
        match = pattern.search(content)
        if match:
            agency = match.group(1).strip(" ：:，,。")
            break
    if agency:
        announcement["agency"] = agency

    if not announcement.get("procurement_method"):
        for word, mode in TITLE_MODES:
            if word in title or word in content[:400]:
                announcement["procurement_method"] = mode
                break

    branch = CGB_BRANCH.search(title)
    if branch and not announcement.get("region"):
        announcement["region"] = branch.group(1).replace("分行", "").replace("信用卡中心", "")

    return announcement
