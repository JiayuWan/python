"""
湖南省公共资源交易服务平台专用采集器。

    https://hnsggzy.com/#/jygk

为什么又要单起一个模块：
    #/jygk 是「交易公开」总入口，页面是 Vue 单页应用，列表一条都不在 HTML 里，
    通用那条路（list_spider 展开列表）在这里展开出来是空的。真正能用的是它背后的
    /tradeApi 接口，而且这套接口**服务端就支持按发布时间区间筛**：

        noticeSendTimeStart / noticeSendTimeEnd

    这比「翻到整页过期再停」靠谱得多——翻页根本不会越界，也就不会再爬到九月份。

两个栏目两套接口（默认都采，链接里可以用 ?tradeType= 指定单个栏目）：

  工程建设   GET /tradeApi/constructionTender/listByFile
             current / size / descs=noticeSendTime
             + noticeSendTimeStart / noticeSendTimeEnd
             一条记录带：bidSectionId、noticeSendTime（"2026-11-20 17:29:28"）、
             noticeType（ZHAOBIAO_NOTICE 招标公告 / GENGZHENG_NOTICE 更正 /
             ZANTING_NOTICE 暂停 / CHENGQING_NOTICE 澄清 / CHONGXIN_ZHAOBIAO_NOTICE
             重新招标 / REVIEW_NOTICE 评标 …）、tenderProjectType（CONSTRUCTION 住建 /
             WATER_CONSERVANCY 水利 / TRANSPORATATION 交通 …）、name（地市）。
             分页字段 total / pages。
             正文：GET /tradeApi/constructionNotice/getBySectionId?sectionId=<bidSectionId>
             返回 noticeList[]，noticeContent 是公告正文 HTML，noticeName 是标题，
             bulletinName 是公告类型，noticeSendTime 是发布时间。

  政府采购   GET /tradeApi/governmentPurchase/projectInformation/selectAll
             current / size / descs=noticeSendTime
             + noticeSendTimeStart / noticeSendTimeEnd
             注意：这条列表**没有发布时间字段**（noticeSendTime 全是 null），
             所以列表阶段判不了日期，发布时间靠详情页的
             GET /tradeApi/resourcesUrlDetail/getByResourceId?resourceId=<bidSectionId>
             返回的 createTime 兜底（就是它入库/发布的时间）。
             详情：GET /tradeApi/governmentPurchase/projectInformation/getBySectionId?sectionId=
             是结构化项目信息（项目名/编号/采购人/代理/预算/采购方式/包件），
             没有 HTML 正文，这里拼成一段可读文本，供关键词筛选和详情展示用。

对外还是那两个函数：fetch_list / fetch_detail，供 sources/__init__.py 分派。
"""

import os
import re
import time
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

from date_utils import in_period, page_is_older
from detail_spider import parse_announcement

# 认领网址用；以后谁再给这个站的链接，自动落到这里
HOSTS = ("hnsggzy.com",)

BASE = "https://hnsggzy.com"
API = BASE + "/tradeApi"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": BASE + "/",
}

PAGE_SIZE = 50

# 连接 15 秒、读响应 25 秒；这个站线路偶尔抖动，连不上就退避重试 3 次（5/10/15 秒）
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 25
RETRY_TIMES = 3
RETRY_BACKOFF = (5, 10, 15)

# 平台全量：工程建设 6 万多条、政府采购 22 万条。不设日期窗口会一路翻到底，
# 所以没给区间时默认只采最近 30 天（日志里会写明），给了就严格按给的来。
DEFAULT_WINDOW_DAYS = 30

# 单栏目翻页上限，防止接口分页抽风时无限翻（60 页 = 3000 条，远大于一个月量）
MAX_PAGES = 60

TRADE_NAMES = {
    "ENGINEERING": "工程建设",
    "GOVERNMENT_PURCHASE": "政府采购",
}

# 链接里没写栏目时，默认这两个都采
DEFAULT_TRADES = ("ENGINEERING", "GOVERNMENT_PURCHASE")

NOTICE_LABELS = {
    "ZHAOBIAO_NOTICE": "招标公告",
    "CHONGXIN_ZHAOBIAO_NOTICE": "重新招标公告",
    "GENGZHENG_NOTICE": "更正公告",
    "CHENGQING_NOTICE": "澄清公告",
    "ZANTING_NOTICE": "暂停公告",
    "ZHONGZHI_NOTICE": "终止公告",
    "REVIEW_NOTICE": "评标公示",
    "ZHONGBIAO_NOTICE": "中标公告",
    "HEBING_NOTICE": "合并公告",
}

_DATE_RE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")



_NO_RE = re.compile(r"(?:招标|采购|项目)(?:项目)?(?:编号|编码)[：:\s]*([^\s，。；、]{4,40})")
_BUDGET_RE = re.compile(
    r"(?:项目总投资|总投资|预算金额|采购预算|招标控制价|最高投标限价|单项合同额)"
    r"[为是约：:\s]*([0-9][0-9,.]*\s*(?:万元|元))"
)


def _normalize(text):
    """
    这个站工程公告的正文是 Word 粘进来的一词一段（一个字一个 <p>），
    直接 get_text("\n") 会变成「招标\n人\n资格」，关键词「招标人」就匹配不上了。
    这里只合并「汉字 + 空白 + 汉字」，数字两边不动 —— 否则
    2606-430211 这种编号会和后面的字粘成一串（地质博物馆那站踩过这个坑）。
    """
    text = (text or "").replace("\u3000", " ")
    text = re.sub(r"[ \t\r\n]+", " ", text)
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"([\u4e00-\u9fa5]) ([\u4e00-\u9fa5])", r"\1\2", text)
    return text.strip()


def _from_text(text, pattern, default=""):
    match = pattern.search(text or "")
    return match.group(1).strip() if match else default


def _stop_requested():
    """看板上点了「停止采集」时，api.py 会建这个标记文件，列表翻页也别傻翻到底。"""
    path = os.environ.get("CRAWL_STOP_FILE", "")
    return bool(path) and os.path.exists(path)


def _session():
    session = requests.Session()
    session.headers.update(HEADERS)
    session.verify = False
    return session


def _query(url, key, default=""):
    """从链接里取参数（query 部分，hash 里的也算）。"""
    try:
        text = url or ""
        values = parse_qs(urlparse(text).query).get(key)
        if not values and "#" in text:
            values = parse_qs(urlparse(text.split("#", 1)[1]).query).get(key)
    except Exception:
        values = None
    return values[0] if values else default


def _trades_from_url(url):
    """链接里指了栏目就只采那个，没指就采默认两个栏目。"""
    raw = (_query(url, "tradeType") or _query(url, "type") or "").upper()
    if raw:
        # 兼容前端那种小写写法：government_purchase / governmentPurchase
        key = re.sub(r"[^A-Z]", "_", raw)
        key = key.replace("GOVERNMENTPURCHASE", "GOVERNMENT_PURCHASE")
        if key in TRADE_NAMES:
            return [key]
    return list(DEFAULT_TRADES)


def _day(text):
    """把 "2026-11-20 17:29:28" / "2026/11/20" 这类文本转成 YYYY-MM-DD。"""
    match = _DATE_RE.search(str(text or ""))
    if not match:
        return ""
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _as_text(value):
    value = "" if value is None else str(value).strip()
    return "" if value in ("None", "null") else value


def _window(date_from, date_to, log):
    """算出要传给接口的发布时间区间；都没给就用最近 30 天。"""
    begin = _day(date_from) or (date_from.strftime("%Y-%m-%d") if hasattr(date_from, "strftime") else "")
    end = _day(date_to) or (date_to.strftime("%Y-%m-%d") if hasattr(date_to, "strftime") else "")
    if not begin and not end:
        today = date.today()
        begin = (today - timedelta(days=DEFAULT_WINDOW_DAYS)).strftime("%Y-%m-%d")
        end = today.strftime("%Y-%m-%d")
        log(f"  * 没指定发布时间区间，按默认最近 {DEFAULT_WINDOW_DAYS} 天采：{begin} ~ {end}")
    else:
        begin = begin or "2000-01-01"     # 只给结束日时补一个足够早的起点
        end = end or date.today().strftime("%Y-%m-%d")
    return begin, end


def _detail_url(trade, section_id, project_type=""):
    """给人看的详情页地址（前端路由，采集本身不用它）。"""
    if trade == "GOVERNMENT_PURCHASE":
        return (f"{BASE}/#/resources/projectDetail/governmentPurchase"
                f"?bidSectionId={section_id}&default=projectInfo")
    kind = (project_type or "construction").lower()
    return (f"{BASE}/#/resources/transactionDetail/{kind}"
            f"?bidSectionId={section_id}&default=projectInfo")


def _paged(session, api, params, page, log):
    """打一页列表接口，返回 (records, total, pages)；失败返回 (None, 0, 0)。"""
    query = {"current": page, "size": PAGE_SIZE, "descs": "noticeSendTime"}
    query.update(params)
    last_exc = None
    for attempt in range(RETRY_TIMES + 1):
        try:
            resp = session.get(API + api, params=query, headers=HEADERS,
                                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
            data = (resp.json() or {}).get("data") or {}
            return data.get("records") or [], data.get("total") or 0, data.get("pages") or 0
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError,
                requests.exceptions.ProxyError, requests.exceptions.Timeout) as exc:
            last_exc = exc
            if attempt < RETRY_TIMES:
                wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
                log(f"  * 第 {page} 页连接不上，{wait} 秒后重试（第 {attempt + 1}/{RETRY_TIMES} 次）……")
                time.sleep(wait)
        except Exception as exc:
            last_exc = exc
            break

    # 连不上和接口报错分开说，方便定位是网络问题还是站点问题
    if isinstance(last_exc, (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError,
                             requests.exceptions.ProxyError, requests.exceptions.Timeout)):
        log(f"  * 第 {page} 页连接失败：{last_exc}")
        log("  * 提示：这是本机到 hnsggzy.com 的网络不通（不是网址表问题）。"
            "先在浏览器打开 https://hnsggzy.com/ 验证；若本机走公司代理/VPN 或有防火墙、杀毒软件，"
            "检查是否放行该站点；代理环境变量（HTTP_PROXY/HTTPS_PROXY）也可能导致连不上。")
    else:
        log(f"  * 第 {page} 页失败：{last_exc}")
    return None, 0, 0


def _fetch_engineering(session, begin, end, max_pages, log, date_from, date_to):
    """工程建设栏目：列表自带发布时间，翻页有分页信息，服务端已按区间筛过。"""
    items = []
    page = 1
    printed = False
    limit = max_pages or MAX_PAGES

    while page <= limit:
        if _stop_requested():
            log("  * 收到停止请求，工程建设列表就地停止")
            break
        rows, total, pages = _paged(
            session, "/constructionTender/listByFile",
            {"noticeSendTimeStart": begin, "noticeSendTimeEnd": end}, page, log)
        if rows is None:
            break
        if not rows:
            break

        if not printed:
            log(f"  * 平台报的 {begin} ~ {end} 招标公告共 {total} 条，{pages} 页")
            printed = True

        page_items = []
        added = 0
        for row in rows:
            section_id = _as_text(row.get("bidSectionId"))
            if not section_id:
                continue
            title = _as_text(row.get("bidSectionName")) or _as_text(row.get("tenderProjectName"))
            if len(title) < 6:
                continue

            publish = _day(row.get("noticeSendTime"))
            notice_type = _as_text(row.get("noticeType"))
            project_type = _as_text(row.get("tenderProjectType"))
            item = {
                "title": title,
                "publish_date": publish,
                "detail_url": _detail_url("ENGINEERING", section_id, project_type),
                "notice_type": NOTICE_LABELS.get(notice_type, notice_type),
                "district": _as_text(row.get("name")),
                "industry": project_type,
                "_source": "hnsggzy_source",
                "_trade": "ENGINEERING",
                "_section_id": section_id,
                "_notice_type": notice_type,
                "_project_type": project_type,
                "_project_name": _as_text(row.get("tenderProjectName")),
            }
            page_items.append(item)
            if in_period(publish, date_from, date_to):
                items.append(item)
                added += 1

        if added:
            log(f"  * 工程建设第 {page} 页 {added} 条，累计 {len(items)} 条")
        if pages and page >= pages:
            break
        if page_is_older(page_items, date_from):
            log(f"  * 工程建设第 {page} 页已整页早于 {begin}，停止翻页")
            break
        page += 1

    return items


def _fetch_purchase(session, begin, end, max_pages, log, date_from, date_to):
    """政府采购栏目：列表没有发布时间，服务端按区间筛，日期留给详情补。"""
    items = []
    page = 1
    printed = False
    limit = max_pages or MAX_PAGES

    while page <= limit:
        if _stop_requested():
            log("  * 收到停止请求，政府采购列表就地停止")
            break
        rows, total, pages = _paged(
            session, "/governmentPurchase/projectInformation/selectAll",
            {"noticeSendTimeStart": begin, "noticeSendTimeEnd": end}, page, log)
        if rows is None:
            break
        if not rows:
            break

        if not printed:
            log(f"  * 平台报的 {begin} ~ {end} 政府采购公告共 {total} 条，{pages} 页")
            printed = True

        added = 0
        for row in rows:
            section_id = _as_text(row.get("bidSectionId"))
            if not section_id:
                continue
            title = _as_text(row.get("noticeName")) or _as_text(row.get("purchaseProjectName"))
            if len(title) < 6:
                continue

            notice_type = _as_text(row.get("noticeType"))
            item = {
                "title": title,
                "publish_date": "",          # 列表没有，详情兜底
                "detail_url": _detail_url("GOVERNMENT_PURCHASE", section_id),
                "notice_type": NOTICE_LABELS.get(notice_type, notice_type),
                "district": _as_text(row.get("regionName")),
                "industry": "GOVERNMENT_PURCHASE",
                "_source": "hnsggzy_source",
                "_trade": "GOVERNMENT_PURCHASE",
                "_section_id": section_id,
                "_notice_type": notice_type,
                "_project_name": _as_text(row.get("purchaseProjectName")),
                "_purchaser_mode": _as_text(row.get("purchaserMode")),
            }
            items.append(item)               # 服务端已按区间筛过，先全收，详情再判
            added += 1

        if added:
            log(f"  * 政府采购第 {page} 页 {added} 条，累计 {len(items)} 条")
        if pages and page >= pages:
            break
        page += 1

    return items


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """
    拉列表。

    返回 [{"title","publish_date","detail_url","notice_type","district",
           "_source","_trade","_section_id",...}]。

    url 里可以带 ?tradeType=GOVERNMENT_PURCHASE 只采政府采购；不带就工程 + 政采都采。
    date_from / date_to 直接传给接口（服务端筛），翻页不会越界；
    本地再过一遍 in_period，双保险。
    """
    own = session is None
    session = session or _session()

    trades = _trades_from_url(url)
    begin, end = _window(date_from, date_to, log)

    items = []
    try:
        for trade in trades:
            log(f"  * 栏目：{TRADE_NAMES.get(trade, trade)}（服务端发布时间 {begin} ~ {end}）")
            if trade == "GOVERNMENT_PURCHASE":
                items.extend(_fetch_purchase(session, begin, end, max_pages, log,
                                             date_from, date_to))
            else:
                items.extend(_fetch_engineering(session, begin, end, max_pages, log,
                                                date_from, date_to))
    finally:
        if own:
            session.close()

    # 同一个包件可能有多条公告（招标 + 更正 + 暂停），按「包件 + 公告类型 + 发布时间」去重，
    # 别把正常的更正公告当成重复记录杀掉了
    seen = set()
    unique = []
    for item in items:
        key = (item.get("_section_id"), item.get("_notice_type"), item.get("publish_date"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)

    return unique


def _detail_engineering(item, session):
    """工程建设：正文走 constructionNotice/getBySectionId，直接给 HTML。"""
    section_id = item.get("_section_id", "")
    if not section_id:
        return None

    try:
        resp = session.get(API + "/constructionNotice/getBySectionId",
                           params={"sectionId": section_id}, headers=HEADERS,
                           timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        data = (resp.json() or {}).get("data") or {}
    except Exception:
        return None

    notices = data.get("noticeList") or []
    if not notices:
        return None

    # 一个包件下会挂好几条公告（招标/更正/暂停…），优先挑类型和列表对上、且有正文的那条
    wanted = item.get("_notice_type", "")
    picked = None
    for notice in notices:
        if _as_text(notice.get("bulletinType")) == wanted and _as_text(notice.get("noticeContent")):
            picked = notice
            break
    if picked is None:
        for notice in notices:
            if _as_text(notice.get("noticeContent")):
                picked = notice
                break
    if picked is None:
        picked = notices[0]

    html = _as_text(picked.get("noticeContent"))
    soup = BeautifulSoup(f'<div class="article-content">{html}</div>', "lxml")
    for tag in soup(["style", "script"]):
        tag.decompose()

    announcement = parse_announcement(soup, item.get("detail_url", ""))

    text = _normalize(soup.get_text(" ", strip=True))
    if text:
        announcement["content"] = text

    # 这种 Word 模板正文的字段常常抓不全，编号和投资额在正文里补一把
    if not announcement.get("procurement_no"):
        announcement["procurement_no"] = _from_text(text, _NO_RE)
    if not announcement.get("budget"):
        announcement["budget"] = _from_text(text, _BUDGET_RE)

    announcement["title"] = _as_text(picked.get("noticeName")) or item.get("title", "")
    announcement["publish_date"] = _day(picked.get("noticeSendTime")) or item.get("publish_date", "")
    announcement["announcement_type"] = (
        _as_text(picked.get("bulletinName"))
        or item.get("notice_type", "")
    )
    # 正文第一行往往是「招标公告（适用于未进行资格预审的公开招标项目）」这种模板句，
    # parse_announcement 会把它当项目名，这里用接口的项目名覆盖回去
    announcement["project_name"] = (
        item.get("_project_name")
        or announcement.get("project_name")
        or announcement.get("title", "")
    )
    announcement["region"] = announcement.get("region") or item.get("district", "")
    announcement["agency"] = announcement.get("agency") or _as_text(picked.get("bulletinDuty"))
    # 投标截止/开标时间接口里是权威值，正文里抽不到就用它
    deadline = _as_text(picked.get("bidDocReferEndTime"))
    if deadline:
        announcement["deadline"] = deadline
    return announcement


def _detail_purchase(item, session):
    """政府采购：结构化信息拼正文，发布时间用 resource 的 createTime 兜底。"""
    section_id = item.get("_section_id", "")
    if not section_id:
        return None

    data = {}
    try:
        resp = session.get(API + "/governmentPurchase/projectInformation/getBySectionId",
                           params={"sectionId": section_id}, headers=HEADERS,
                           timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        data = (resp.json() or {}).get("data") or {}
    except Exception:
        data = {}

    project = data.get("governmentProcurementProjectInformation") or {}
    sections = data.get("GovernmentProcureSectionInformationList") or []

    section = {}
    for row in sections:
        if _as_text(row.get("id")) == section_id:
            section = row
            break
    if not section and sections:
        section = sections[0]

    # 列表接口不带发布日期，这条 resource 的 createTime 就是它的入库/发布时间
    publish = ""
    try:
        resp = session.get(API + "/resourcesUrlDetail/getByResourceId",
                           params={"resourceId": section_id}, headers=HEADERS,
                           timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        resource = (resp.json() or {}).get("data") or {}
        publish = _day(resource.get("createTime"))
    except Exception:
        publish = ""

    project_name = _as_text(project.get("purchaseProjectName")) or item.get("_project_name", "")
    project_code = _as_text(project.get("purchaseProjectCode"))
    purchaser = _as_text(project.get("purchaserName"))
    agency = _as_text(project.get("purchaserAgencyName"))
    budget = _as_text(project.get("programBudget"))
    mode = _as_text(project.get("purchaserMode")) or item.get("_purchaser_mode", "")
    section_name = _as_text(section.get("purchaseSectionName"))
    section_code = _as_text(section.get("purchaseSectionCode"))
    section_budget = _as_text(section.get("sectionBudget"))
    qualification = _as_text(section.get("purchaseQualification"))

    # 这个站政府采购没有 HTML 正文，把接口里的字段拼成一段可读文本：
    # 关键词筛选要有东西可匹配，详情页也得看得懂
    lines = [
        f"项目名称：{project_name}",
        f"项目编号：{project_code}" if project_code else "",
        f"采购人：{purchaser}" if purchaser else "",
        f"代理机构：{agency}" if agency else "",
        f"采购方式：{mode}" if mode else "",
        f"预算金额：{budget} 元" if budget else "",
        f"包件名称：{section_name}" if section_name else "",
        f"包件编号：{section_code}" if section_code else "",
        f"包件预算：{section_budget} 元" if section_budget else "",
        f"资格要求：{qualification}" if qualification else "",
        f"公告类型：{item.get('notice_type', '')}" if item.get("notice_type") else "",
        f"发布时间：{publish}" if publish else "",
    ]

    content = "\n".join(line for line in lines if line)

    return {
        "title": item.get("title", "") or project_name,
        "announcement_type": item.get("notice_type", ""),
        "publish_date": publish or item.get("publish_date", ""),
        "project_name": project_name,
        "purchaser": purchaser,
        "agency": agency,
        "region": item.get("district", ""),
        "procurement_method": mode,
        "procurement_no": project_code,
        "budget": budget,
        "deadline": "",
        "project_scope": qualification,
        "content": content,
        "detail_url": item.get("detail_url", ""),
    }


def fetch_detail(item, session=None):
    """按栏目分派到各自的详情逻辑。"""
    own = session is None
    session = session or _session()
    try:
        if item.get("_trade") == "GOVERNMENT_PURCHASE":
            return _detail_purchase(item, session)
        return _detail_engineering(item, session)
    finally:
        if own:
            session.close()
