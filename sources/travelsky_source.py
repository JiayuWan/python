"""
中国航信采购与招标网（gys.travelsky.com.cn）专用采集器。

    http://gys.travelsky.com.cn/travelsky/noticeTendering/noticeTenderingHtml

这个站也不用浏览器，但通用爬虫同样抓不到东西：列表页的表格是前端模板拼的，
HTML 里只有 {notice_type}{notice_name} 这种占位符，一条公告都没有。

数据全在一个 JSON 接口里（游客态就能调，不用登录）：

    列表  POST /travelsky/noticeTendering/findAllPage
          currPage / pageSize / notice_name / start_time / end_time / dept_name
          返回分页对象：total、pages、list[]

特点（决定了这个采集器怎么写）：

1. 每条记录里直接带着正文 notice_content（HTML，但是被转义过的 &lt;p&gt;），
   所以详情不用再开一次请求，从列表里取就行，速度很快。
2. 列表按录入顺序（id 倒序）排，不是严格按发布时间：同一页里会出现
   11-18、11-18、11-20 这样交错的日期。所以「整页过期就停止翻页」这条规则
   在这里要放宽成「连续两页都过期才停」，否则可能漏掉后面插进来的新公告。
3. 页面上有个 start_time / end_time 的筛选框，但实测语义不稳（传
   2026-11-18~2026-11-20 返回 0 条，传 2026-11-01~2026-11-30 才正常），
   所以日期筛选不交给接口，自己按 start_time 逐条判，稳。
4. 发布时间就是记录里的 start_time（格式 2026-11-19，后面带空格）。

对外两个函数，跟其他采集器一致：
    fetch_list(...)    翻页拉列表
    fetch_detail(...)  取正文 + 抽字段
"""

import html
import re

import requests
from bs4 import BeautifulSoup

from date_utils import in_period, parse_day
from detail_spider import parse_announcement

HOSTS = ("gys.travelsky.com.cn",)

BASE = "http://gys.travelsky.com.cn"
LIST_URL = BASE + "/travelsky/noticeTendering/noticeTenderingHtml"
LIST_API = BASE + "/travelsky/noticeTendering/findAllPage"
DETAIL_PAGE = BASE + "/travelsky/noticeTendering/selectHtml/"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": LIST_URL,
}

PAGE_SIZE = 50          # 实测支持，比页面默认的 15 条省一半请求
MAX_PAGES_SAFE = 200

# 公告类型编码，取自页面里的 switch
NOTICE_TYPES = {
    1: "招标公告",
    2: "非招标公告",
    3: "单一来源采购信息公告",
    4: "框架采购公告",
    5: "候选人公告",
}

# 标题末尾的类型词，写进「项目名称」列时剪掉
PROJECT_SUFFIX = re.compile(
    r"(?:招标公告|采购公告|项目公告|结果公告|成交公告|候选人公告|候选人公示"
    r"|变更公告|单一来源采购信息公告|框架采购公告|非招标公告|通知|公示)$"
)


def _session():
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


def _post_page(session, page_no, notice_name="", dept_name=""):
    payload = {
        "currPage": page_no,
        "pageSize": PAGE_SIZE,
        "notice_name": notice_name,
        "start_time": "",          # 接口的日期筛选语义不可靠，留空，自己按 start_time 判
        "end_time": "",
        "dept_name": dept_name,
    }
    resp = session.post(LIST_API, data=payload, timeout=25)
    resp.raise_for_status()
    return resp.json()


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """
    翻页拉列表。

    date_from / date_to：只收这段时间发布的公告。
    停止翻页的规则是「连续两页都早于起始日期」——这个站的列表按 id 倒序，
    日期会交错，一页就停会漏。
    """
    own = session is None
    session = session or _session()

    items = []
    seen = set()
    older_pages = 0

    try:
        page_no = 1
        total_pages = None

        while True:
            data = _post_page(session, page_no, notice_name=keyword)

            if total_pages is None:
                total_pages = data.get("pages") or None
                log(f"  * 平台报的总数 {data.get('total', '?')} 条 / 共 "
                    f"{total_pages if total_pages else '?'} 页"
                    f"（按录入顺序倒序，只收范围内的）")

            rows = data.get("list") or []
            if not rows:
                log(f"  * 第 {page_no} 页没有数据，停止翻页")
                break

            added = 0
            page_items = []
            for row in rows:
                title = (row.get("notice_name") or "").strip()
                if len(title) < 4:
                    continue

                publish = (row.get("start_time") or "").strip()
                publish = parse_day(publish).strftime("%Y-%m-%d") if parse_day(publish) else publish

                notice_id = row.get("id")
                if notice_id is None:
                    continue

                item = {
                    "title": title,
                    "publish_date": publish,
                    "detail_url": f"{DETAIL_PAGE}{notice_id}",
                    "notice_id": str(notice_id),
                    "notice_type": NOTICE_TYPES.get(row.get("notice_type"),
                                                    str(row.get("notice_type") or "")),
                    "dept": row.get("dept_name") or "",
                    # 正文就在列表里，顺手存下来，详情阶段不用再请求
                    "_content": row.get("notice_content") or "",
                    "_source": "travelsky_source",
                }
                page_items.append(item)

                if item["notice_id"] in seen:
                    continue
                if not in_period(publish, date_from, date_to):
                    continue
                seen.add(item["notice_id"])
                items.append(item)
                added += 1

            if added:
                log(f"  * 第 {page_no} 页 {added} 条，累计 {len(items)} 条")
            else:
                log(f"  * 第 {page_no} 页 整页都不在范围内，累计 {len(items)} 条")

            # 这个站日期会交错，连续两页都整页过期才敢停
            from date_utils import page_is_older
            if page_is_older(page_items, date_from):
                older_pages += 1
                if older_pages >= 2:
                    log(f"  * 连续 {older_pages} 页公告都早于 {date_from}，停止翻页"
                        f"（已收 {len(items)} 条）")
                    break
            else:
                older_pages = 0

            if max_pages and page_no >= max_pages:
                break
            if total_pages and page_no >= total_pages:
                break
            if page_no >= MAX_PAGES_SAFE:
                break

            page_no += 1
    finally:
        if own:
            session.close()

    return items


def _content_soup(content):
    """接口里的正文是转义过的 HTML（&lt;p&gt;），先还原，再包一层正文容器。"""
    text = html.unescape(content or "")
    soup = BeautifulSoup(f'<div class="article-content">{text}</div>', "lxml")
    for tag in soup(["style", "script"]):
        tag.decompose()
    return soup


def _polish(announcement, text):
    """
    这个站的正文是「标签一行、值一行」的表格排版，通用正则按「标签：值」写，
    所以编号、预算、截止时间这些得按行再补一遍：

        拦标价
        1.2万元
        报名截止时间
        2025年11月25日24:00:00     ← 站点自己的年份就写错过，照原文保留

    采购方式没有单独字段，但正文第一行就是「询价采购公告 / 询比采购公告」，
    从这里取比猜标题靠谱。
    """
    if not announcement.get("budget"):
        for label in ("拦标价", "最高限价", "预算金额", "采购预算", "项目预算", "控制价"):
            match = re.search(label + r"\s*\n\s*([^\n]{1,60})", text)
            if match:
                announcement["budget"] = match.group(1).strip()
                break

    if not announcement.get("deadline"):
        # 有的表格把日期拆成了两个单元格（「202」+「6年11月26日 11:00」），
        # 所以不在标签后一行里取，而是在标签后 80 个字内找日期
        for label in ("报名截止时间", "响应文件递交截止时间", "递交截止时间",
                      "投标截止时间", "提交响应文件截止时间"):
            index = text.find(label)
            if index < 0:
                continue
            # 先把窗口里的换行去掉：日期可能被表格拆成「202」+「6年11月26日」
            window = re.sub(r"\n", "", text[index:index + 80])
            match = re.search(
                r"20\d{2}年\d{1,2}月\d{1,2}日"
                r"(?:\s*\d{1,2}[：:]\d{1,2}(?:[：:]\d{1,2})?)?"
                r"|20\d{2}-\d{1,2}-\d{1,2}(?:\s*\d{1,2}:\d{2})?",
                window)
            if match:
                announcement["deadline"] = match.group(0).strip()
                break

    if not announcement.get("procurement_method"):
        # 正文第一行就是「询价采购公告」「询比采购公告」这种，直接按关键词认
        first_line = next((line.strip() for line in text.split("\n") if line.strip()), "")
        for word in ("公开招标", "邀请招标", "竞争性磋商", "竞争性谈判",
                     "询价采购", "询比采购", "询价", "询比", "单一来源", "框架协议"):
            if word in first_line:
                announcement["procurement_method"] = word
                break

    return announcement


def fetch_detail(item, session=None):
    """
    取正文 + 抽字段。正文优先用列表里带的那份；
    只有单独贴了一条详情链接进来（没走列表）时，才去打开详情页兜底。
    """
    url = item.get("detail_url", "")
    content = item.get("_content") or ""

    if not content and url:
        own = session is None
        session = session or _session()
        try:
            resp = session.get(url, timeout=25)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
            page = resp.text
            # 详情页里的正文同样是转义过的，整页还原后按正文容器取
            content = html.unescape(page)
        except Exception:
            content = ""
        finally:
            if own:
                session.close()

    soup = _content_soup(content)
    announcement = parse_announcement(soup, url)

    text = soup.get_text("\n", strip=True)
    if text:
        announcement["content"] = text

    _polish(announcement, announcement.get("content") or "")

    title = item.get("title", "")
    name = (announcement.get("project_name") or title).strip()
    announcement["title"] = title or announcement["title"]
    announcement["project_name"] = PROJECT_SUFFIX.sub("", name).strip() or name
    announcement["publish_date"] = item.get("publish_date") or announcement["publish_date"]
    announcement["announcement_type"] = (item.get("notice_type")
                                         or announcement.get("announcement_type", ""))
    announcement["region"] = item.get("dept") or announcement.get("region", "")
    announcement["detail_url"] = url
    announcement["_source"] = "travelsky_source"
    return announcement
