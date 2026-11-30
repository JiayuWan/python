"""
中国政府采购网湖南分网专用采集器。

    http://www.ccgp-hunan.gov.cn/luban/front/category?parentId=622707&childrenCode=160-396330

这个站就是政采云（zcygov）那套 luban 的 Vue 单页应用，通用爬虫在这里是死的：

1. 列表页 HTML 只有 49KB 的壳子，公告一条都不在里头（全文只有一处
   "luban/front/detail" 的路由字符串），list_spider 展开完是空的。
2. 正文也不在详情页 HTML 里，同样是脚本起来后渲染的。

好在它背后就是两个普通 JSON 接口，不用 cookie、不用 token、不用上浏览器：

    列表  POST /portal/category
          {"pageNo":1,"pageSize":50,"categoryCode":"160-396330","_t":<毫秒时间戳>}
          返回 result.data.data[]，按发布时间倒序；publishDate 是毫秒时间戳

    详情  GET  /portal/detail?articleId=<urlencode>&parentId=622707
          返回 result.data，正文在 content 字段（HTML 片段，约 3.5KB）

栏目码就在清单页链接里：childrenCode=160-396330，parentId=622707。
换个栏目只管换链接，这个采集器不用改。

对外只暴露两个函数，供 sources/__init__.py 分派：

    fetch_list(...)    翻页拉列表
    fetch_detail(...)  拉正文 + 抽字段
"""

import json
import re
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote, urlparse

import requests
from bs4 import BeautifulSoup

from date_utils import in_period, page_is_older
from detail_spider import parse_announcement

# 这个站的域名，用来认领网址；以后谁再给这个站的链接，自动落到这里
HOSTS = ("ccgp-hunan.gov.cn",)

BASE = "http://www.ccgp-hunan.gov.cn"
LIST_API = BASE + "/portal/category"
DETAIL_API = BASE + "/portal/detail"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": BASE + "/luban/front/category",
}
AJAX_HEADERS = {**HEADERS, "Content-Type": "application/json; charset=utf-8"}

# 用户给的那个栏目（项目信息下全部公告），链接里没带参数时用它兜底
DEFAULT_PARENT = "622707"
DEFAULT_CATEGORY = "160-396330"

# ---- 长沙市子站（changs.ccgp-hunan.gov.cn）是同一套系统的另一个壳子 ----
# 它不走 /portal/category，而是 /gp/ 下那套「公告搜索」接口：
#   列表  POST /gp/gpcategory/getNotice   表单参数，分页用 page/limit
#   详情  POST /gp/gpcategory/showNew/<basicId>   正文在 new.new.articleContent
# 日期参数 basicDatetime / basicDatetimes 是「起始 + 结束（不含当天）」，
# 结束日要 +1 天再传，多出来的一天靠本地 in_period 筛掉。
CS_BASE = "http://changs.ccgp-hunan.gov.cn"
CS_LIST_API = CS_BASE + "/gp/gpcategory/getNotice"
CS_DETAIL_API = CS_BASE + "/gp/gpcategory/showNew/%s"
CS_SEARCH_URL = CS_BASE + "/gp/noticeSerach.html?basicTitle=&basicArea=%s"
CS_PAGE_SIZE = 50
CS_HEADERS = {
    **HEADERS,
    "X-Requested-With": "XMLHttpRequest",
    "Referer": CS_BASE + "/gp/noticeSerach.html",
}

PAGE_SIZE = 50

CHARSET = "utf-8"


def _session():
    session = requests.Session()
    session.headers.update(HEADERS)
    session.verify = False          # 这个站的证书链偶尔不全，别让请求直接失败
    return session


def _query(url, key, default=""):
    """从栏目链接里取参数，取不到给默认值。"""
    try:
        values = parse_qs(urlparse(url or "").query).get(key)
    except Exception:
        values = None
    return values[0] if values else default


def _day(ms):
    """接口给的是毫秒时间戳，转成 YYYY-MM-DD；异常值一律给空串。"""
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _is_changs(url):
    """changs. 开头的子站走另一套 /gp/ 接口。"""
    return "changs." in (url or "").lower()


def _cs_payload(basic_area, page=1, limit=CS_PAGE_SIZE, keyword="", date_from=None, date_to=None):
    """拼 getNotice 的表单参数。"""
    if hasattr(date_from, "strftime"):
        begin = date_from.strftime("%Y-%m-%d")
    else:
        begin = date_from or "2015-01-01"      # 只给结束日时给个足够早的起点

    if hasattr(date_to, "strftime"):
        end = (date_to + timedelta(days=1)).strftime("%Y-%m-%d")   # 结束日不含当天
    else:
        end = "2099-12-31"

    return {
        "page": page,
        "limit": limit,
        "sidx": "",
        "order": "",
        "categoryId": "",
        "articleType": "2",
        "projid": "",
        "name": keyword or "",
        "cgType": "",
        "buyerNm": "",
        "buyerOrgNm": "",
        "supplyNm": "",
        "basicType": "1",
        "basicDatetime": begin,
        "basicDatetimes": end,
        "type": "",
        "basicArea": basic_area,
        "categoryType": "",
    }


def _cs_day(text):
    return (text or "").split(" ")[0]


def _fetch_list_changs(url=None, max_pages=None, keyword="", notice_type="",
                       session=None, log=print, date_from=None, date_to=None):
    """长沙市子站的列表：服务端按发布时间筛，翻页到总数就停。"""
    own = session is None
    session = session or requests.Session()
    session.verify = False

    basic_area = _query(url, "basicArea", "changsha") or "changsha"
    session.headers.update(HEADERS)
    try:
        session.get(CS_SEARCH_URL % basic_area, timeout=25)     # 落 cookie，别裸奔
    except Exception:
        pass

    items = []
    page = 1
    total = None
    while True:
        payload = _cs_payload(basic_area, page=page, keyword=keyword,
                              date_from=date_from, date_to=date_to)
        try:
            resp = session.post(CS_LIST_API, data=payload, headers=CS_HEADERS, timeout=30)
            data = resp.json()
        except Exception as exc:
            log(f"  * 第 {page} 页失败：{exc}")
            break

        if data.get("code") != 0:
            log(f"  * 接口返回异常：{data.get('msg')}")
            break

        block = data.get("list") or {}
        rows = block.get("list") or []
        if total is None:
            total = block.get("totalCount") or 0
            pages = (int(total) + CS_PAGE_SIZE - 1) // CS_PAGE_SIZE
            log(f"  * 长沙市公告按发布时间 {payload['basicDatetime']} ~ {payload['basicDatetimes']}"
                f"（结束日不含）共 {total} 条 / {pages} 页")

        if not rows:
            log(f"  * 第 {page} 页没有数据，停止翻页")
            break

        added = 0
        page_items = []
        for row in rows:
            title = (row.get("basicTitle") or "").strip()
            if len(title) < 6:
                continue
            publish = _cs_day(row.get("basicDatetime"))
            basic_id = row.get("basicId")
            if not basic_id:
                continue

            area = row.get("area") or basic_area
            article_type = row.get("articleType") or "2"
            detail_url = (f"{CS_BASE}/gp/showNotice.html?basicId={basic_id}"
                          f"&articleType={article_type}&basicArea={area}")
            item = {
                "title": title,
                "publish_date": publish,
                "detail_url": detail_url,
                "purchaser": row.get("purchaser") or "",
                "region": "长沙",
                "budget": row.get("budget"),
                "notice_type": notice_type or "政府采购公告",
                "_basic_id": basic_id,
                "_basic_area": area,
                "_source": "ccgp_source",
            }
            page_items.append(item)
            if in_period(publish, date_from, date_to):
                items.append(item)
                added += 1

        log(f"  * 第 {page} 页 {len(rows)} 条（范围内 {added} 条），累计 {len(items)} 条")

        if not rows or (total and page * CS_PAGE_SIZE >= int(total)):
            break
        if max_pages and page >= max_pages:
            break
        page += 1

    if own:
        session.close()
    return items


def _fetch_detail_changs(item, session=None):
    """长沙市子站详情：POST showNew/<basicId>，正文在 new.new.articleContent。"""
    own = session is None
    session = session or requests.Session()
    session.verify = False

    basic_id = item.get("_basic_id") or _query(item.get("detail_url", ""), "basicId")
    if not basic_id:
        return None

    try:
        resp = session.post(CS_DETAIL_API % basic_id, headers=CS_HEADERS, timeout=30)
        rec = resp.json()["new"]["new"]
    except Exception:
        return None
    finally:
        if own:
            session.close()

    html = rec.get("articleContent") or ""
    soup = BeautifulSoup(f'<div class="article-content">{html}</div>', "lxml")
    for tag in soup(["style", "script"]):
        tag.decompose()

    announcement = parse_announcement(soup, item.get("detail_url", ""))
    text = soup.get_text("\n", strip=True)
    if text:
        announcement["content"] = text

    title = (rec.get("noticeTitle") or item.get("title") or "").strip()
    announcement["title"] = title
    # 「…项目第1次中标（成交）公告」这种标题，剪完类型词还会剩「第1次中标」
    cleaned = re.sub(r"第\s*\d+\s*次", "", title)
    cleaned = _strip_type_suffix(cleaned)
    cleaned = re.sub(r"(?:中标|成交|结果|开标)$", "", cleaned).strip() or cleaned
    announcement["project_name"] = cleaned
    announcement["publish_date"] = _cs_day(rec.get("basicDatetime")) or item.get("publish_date", "")
    announcement["purchaser"] = (announcement.get("purchaser")
                                 or item.get("purchaser") or "")
    announcement["region"] = announcement.get("region") or item.get("region", "长沙")

    budget = item.get("budget")
    if budget not in (None, "", 0) and not announcement.get("budget"):
        try:
            announcement["budget"] = f"{float(budget):.2f}元"
        except (TypeError, ValueError):
            announcement["budget"] = str(budget)

    announcement["announcement_type"] = rec.get("name") or item.get("notice_type", "")
    announcement["detail_url"] = item.get("detail_url", "")
    announcement["_source"] = "ccgp_source"
    return announcement


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """
    翻页拉列表。

    返回 [{"title","publish_date","detail_url","article_id","notice_type",
           "district","_source","_parent_id"}]。

    url 传进来的是栏目页地址，childrenCode / parentId 从里面读；
    直接传接口地址或者不传，就用内置的「项目信息全部公告」栏目。

    date_from / date_to：只收这段时间内发布的公告；本页公告都早于起始日期就停止翻页。
    这个栏目一共上百万条、按发布时间倒序，不设范围会一路翻下去，所以停止条件很重要。
    """
    if _is_changs(url):
        return _fetch_list_changs(url=url, max_pages=max_pages, keyword=keyword,
                                  notice_type=notice_type, session=session,
                                  log=log, date_from=date_from, date_to=date_to)

    own = session is None
    session = session or _session()

    parent_id = _query(url, "parentId", DEFAULT_PARENT)
    category_code = _query(url, "childrenCode", "") or _query(url, "categoryCode", "") \
        or DEFAULT_CATEGORY

    items = []
    try:
        page = 1
        printed_total = False

        while True:
            payload = {
                "pageNo": page,
                "pageSize": PAGE_SIZE,
                "categoryCode": category_code,
                "_t": int(time.time() * 1000),
            }

            try:
                resp = session.post(LIST_API, json=payload, headers=AJAX_HEADERS,
                                    timeout=25)
                result = resp.json()["result"]["data"]
            except Exception as exc:
                log(f"  * 第 {page} 页失败：{exc}")
                break

            rows = result.get("data") or []

            if not printed_total:
                log(f"  * 栏目 {category_code} 平台报的总数 {result.get('total', '?')} 条"
                    f"（按发布时间倒序，只收范围内的）")
                printed_total = True

            added = 0
            page_items = []          # 本页抓到的全部公告，用来判断要不要停止翻页

            for row in rows:
                title = (row.get("title") or "").strip()
                if len(title) < 6:
                    continue

                publish = _day(row.get("publishDate"))
                article_id = row.get("articleId") or ""
                if not article_id:
                    continue

                detail_url = (
                    f"{BASE}/luban/front/detail?parentId={parent_id}"
                    f"&articleId={quote(article_id, safe='')}"
                )

                item = {
                    "title": title,
                    "publish_date": publish,
                    "detail_url": detail_url,
                    "article_id": article_id,
                    "notice_type": row.get("pathName") or "",
                    "district": row.get("districtName") or "",
                    "_parent_id": parent_id,
                    "_source": "ccgp_source",
                }
                page_items.append(item)

                # 范围外的直接丢掉，省得 main.py 再为它抓详情
                if in_period(publish, date_from, date_to):
                    items.append(item)
                    added += 1

            if added:
                log(f"  * 第 {page} 页 {added} 条，累计 {len(items)} 条")
            elif page_items:
                log(f"  * 第 {page} 页 整页都不在范围内，累计 {len(items)} 条")
            else:
                log(f"  * 第 {page} 页 0 条，累计 {len(items)} 条")

            if not rows:
                break
            if page_is_older(page_items, date_from):
                log(f"  * 本页公告都早于 {date_from}，停止翻页（已收 {len(items)} 条）")
                break
            if added == 0 and not page_items:
                break
            if max_pages and page >= max_pages:
                break

            page += 1
    finally:
        if own:
            session.close()

    return items


# 公告类型后缀，出现在项目名称末尾就剪掉
_TYPE_SUFFIX = re.compile(
    r"(?:公开招标|邀请招标|竞争性磋商|竞争性谈判|询价采购|询价|询比采购|单一来源采购|"
    r"框架协议采购)?(?:招标|采购)?"
    r"(?:中标[（(]成交[）)]公告|中标结果公告|中标公告|成交公告|结果公告|合同公告"
    r"|采购意向公开|邀请公告|邀请函|公告|公示)$"
)


def _strip_type_suffix(name):
    """剪掉末尾的「公开招标公告」这类类型词，剪完是空就保留原样。"""
    original = (name or "").strip()
    return _TYPE_SUFFIX.sub("", original).strip() or original


def _grab_block(text, label, limit=60):
    """
    在「采购人信息 / 采购代理机构信息」这种段落里取名称。

    政采云的正文结尾是分段的：
        采购人信息
        名称：娄底市医疗保障局
    没有「采购人：XXX」这种一行写完的写法，所以按标签定位后取后面的第一个「名称：」
    """
    match = re.search(
        label + r"[\s\S]{0,20}?名称\s*[：:]\s*([^\n，；。]{2," + str(limit) + r"})",
        text
    )
    if not match:
        return ""
    return re.sub(r"[ \t\u3000]", "", match.group(1)).strip()


def fetch_detail(item, session=None):
    """
    拉正文，抽字段。

    content 是 HTML 片段，喂给 detail_spider 的 parse_announcement 就能拿到
    和其他站同一套字段（采购人、预算、截止时间、项目编号…）。
    标题和发布时间用接口的权威值覆盖：正文里第一眼看到的日期往往是开标时间，
    不能拿来当发布时间。
    """
    if _is_changs(item.get("detail_url", "")):
        return _fetch_detail_changs(item, session=session)

    own = session is None
    session = session or _session()

    detail_url = item.get("detail_url", "")
    article_id = item.get("article_id") or _query(detail_url, "articleId")
    parent_id = item.get("_parent_id") or _query(detail_url, "parentId", DEFAULT_PARENT)

    if not article_id:
        return None

    try:
        resp = session.get(DETAIL_API, params={"articleId": article_id, "parentId": parent_id},
                           headers=HEADERS, timeout=25)
        data = resp.json()["result"]["data"]
    except Exception:
        return None
    finally:
        if own:
            session.close()

    html = data.get("content") or ""

    # 包一层常见的正文容器，pick_content 才认；顺手去掉内联样式，免得样式文本混进正文
    soup = BeautifulSoup(f'<div class="article-content">{html}</div>', "lxml")
    for tag in soup(["style", "script"]):
        tag.decompose()

    announcement = parse_announcement(soup, detail_url)

    # 正文用整段文本，不用 parse_announcement 那版：
    # 那版只收 <p> 和表格单元格，「采购人信息 / 名称：…」这类直接挂在 div 里的行会漏掉，
    # 而关键词筛选要看全，漏一行就可能漏掉一条该命中的公告。
    text = soup.get_text("\n", strip=True)
    if text:
        announcement["content"] = text

    announcement["title"] = (data.get("title") or "").strip() or announcement["title"]
    announcement["publish_date"] = _day(data.get("publishDate")) or item.get("publish_date", "")
    announcement["project_name"] = _strip_type_suffix(
        (data.get("projectName") or "").strip()
        or announcement["project_name"]
        or announcement["title"]
    )
    announcement["procurement_no"] = (
        (data.get("projectCode") or "").strip() or announcement["procurement_no"]
    )
    announcement["announcement_type"] = (
        data.get("announcementType") or item.get("notice_type") or ""
    )
    announcement["region"] = item.get("district") or announcement["region"]

    if not announcement["purchaser"]:
        announcement["purchaser"] = _grab_block(text, "采购人信息", 60)
    if not announcement["agency"]:
        announcement["agency"] = _grab_block(text, "采购代理机构信息", 60)
    if not announcement["deadline"]:
        match = re.search(
            r"(?:提交|递交)(?:投标|响应)?文件截止时间[：:]\s*([^\n，；。]{4,40})", text
        )
        if match:
            announcement["deadline"] = match.group(1).strip()

    announcement["detail_url"] = detail_url
    announcement["_source"] = "ccgp_source"
    return announcement
