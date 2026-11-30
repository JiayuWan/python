"""
金采网（中国金融采购网 www.cfcpn.com）专用采集器。

    http://www.cfcpn.com/jcw/sys/index/goUrl?url=modules/sys/login/list&column=cggg

页面本身是空的壳子（6KB，公告一条都没有），列表和详情都是 JS 调接口填进去的。
接口就两个用法，都是同一个地址：

    POST /jcw/noticeinfo/noticeInfo/dataNoticeList
    列表： noticeType / pageNo / pageSize / noticeState=1 / isValid=1
           / orderBy=publish_time desc / beginPublishTime / endPublishTime
    详情： id=<公告id>&isDetail=1

这个采集器能这么轻，是因为两件事都验过了：

1. 接口自己认 beginPublishTime / endPublishTime，按发布时间在服务端就筛掉了
   （实测 2026-11-18~2026-11-20、采购公告 = 693 条），不用像别的站那样
   翻页翻到过期为止，也不会多翻。
2. 本条记录的 noticeContent 就是完整正文（HTML，转义过的），
   isDetail=1 拿一次就够，不用再开详情页。

唯一的坑是：不带 cookie 直接 POST 会被 nginx 挡成 403。
所以第一次请求前先 GET 一次栏目页把 cookie 落到 session 里，之后就能一直用。

栏目编码（就是链接里的 column 参数）：
    qbgg 全部 / cggg 采购公告 / zjgg 征集公告 / jggg 结果公告 / gzgg 更正公告

对外两个函数，跟其他采集器一致。
"""

import html
import os
import re
import threading
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

from date_utils import in_period, parse_day
from detail_spider import parse_announcement

HOSTS = ("cfcpn.com",)

BASE = "http://www.cfcpn.com"
LIST_URL = BASE + "/jcw/sys/index/goUrl?url=modules/sys/login/list&column=cggg"
LIST_API = BASE + "/jcw/noticeinfo/noticeInfo/dataNoticeList"
DETAIL_URL = BASE + "/jcw/sys/index/goUrl?url=modules/sys/login/detail&column={type}&searchVal={id}"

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

# 链接里的 column 参数 → 接口的 noticeType
COLUMN_TYPES = {
    "qbgg": "",      # 全部公告
    "cggg": "1",     # 采购公告
    "zjgg": "2",     # 征集公告
    "jggg": "4",     # 结果公告
    "gzgg": "3",     # 更正公告
}

TYPE_NAMES = {"1": "采购公告", "2": "征集公告", "4": "结果公告", "3": "更正公告"}

PAGE_SIZE = 50
MAX_PAGES_SAFE = 200

# 这站有 IP 级限流：短时间连打 5~6 次就开始 403，歇 1~2 分钟才恢复。
# 实测 9 秒一次，到第 7 次照样被挡；拉成 12 秒一次，连打 12 次全 200。
# 所以默认 12 秒一次（想要更快可以调环境变量 CFCPN_PACE_SECONDS，但很可能被 403）。
PACE_SECONDS = float(os.environ.get("CFCPN_PACE_SECONDS", "12"))
BAN_WAIT = 60          # 撞到 403 后先歇多久再重试
MAX_RETRY = 3          # 403 最多重试几次
EMPTY_RETRY = 2        # 200 但 rows 空（疑似限流空包）重试几次
EMPTY_RETRY_WAIT = 10  # 空包退避间隔（秒）

# 标题末尾的类型词，写进「项目名称」列时剪掉
PROJECT_SUFFIX = re.compile(
    r"(?:中标候选人公示|成交候选人公示|中标结果公示|候选人公示|中标候选人|成交候选人"
    r"|候选人|招标公告|采购公告|征集公告|结果公告|更正公告|变更公告|流标公告|废标公告"
    r"|中止公告|终止公告|二次公告|成交公告|谈判公告|磋商公告|询价公告|比选公告"
    r"|采购|招标|公告|公示)$"
)

# 详情页里「字段名」被当成值抓出来的情况（金采网的变更公告排版很散，会踩到）
LABEL_WORDS = {
    "联系方式", "项目名称", "采购人", "招标人", "采购方式", "项目编号", "预算金额",
    "地址", "联系人", "联系电话", "公告内容", "招标代理机构", "采购代理机构",
    "一、项目基本情况", "项目概况", "采购需求",
}
TYPE_WORDS = set(TYPE_NAMES.values())


def _fix_name(name, title):
    """项目名称：抓成字段名、抓太短、或还带着「…变更公告」尾巴的，都换成标题本体。"""
    text = (name or "").strip(" \t：:、　")
    if not text or text in LABEL_WORDS or len(text) < 6:
        text = (title or "").strip()
    for _ in range(3):
        trimmed = PROJECT_SUFFIX.sub("", text).strip()
        if trimmed == text:
            break
        text = trimmed
    return text or title


def _fix_method(method, row):
    """采购方式：抓到「变更公告」这种公告类型词的，不算采购方式。"""
    value = (method or "").strip()
    if value in TYPE_WORDS or value.endswith("公告") or value.endswith("公示"):
        value = (row.get("purchaseTypeName") or "").strip()
        if value in TYPE_WORDS or value.endswith("公告"):
            value = ""
    return value

# 正常采购人一般带单位后缀；抓到的是句子/字段名时，靠后缀和脏词一起判
_PURCHASER_SUFFIX = (
    "公司", "局", "院", "中心", "银行", "集团", "学校", "医院", "政府", "委", "办",
    "厂", "部", "处", "所", "站", "社", "事务所", "分行", "支行", "分公司",
    "协会", "商会", "企业", "工厂", "场", "馆", "事务所", "部",
)


def _fix_purchaser(value, row):
    """采购人：正文里常把「拟引入 1 家供应商…」「发现存在上述情况」这种句子抓成采购人，认出来就回退 userName。"""
    value = (value or "").strip().strip("：:、/　 ")
    fallback = (row.get("userName") or "").strip()
    bad_words = ("拟引入", "拟选", "一家", "开展", "供应商", "服务商", "确认",
                 "团队", "代理机构", "招标代理", "发现", "上述", "情况")
    looks_bad = (not value or len(value) > 20
                 or any(w in value for w in bad_words)
                 or not any(value.endswith(s) for s in _PURCHASER_SUFFIX))
    if looks_bad:
        return fallback or value
    return value


_LOCK = threading.RLock()
_LAST = [0.0]
_SESSION = [None]


def _shared_session():
    """
    全模块共用一个 Session：主流程是多线程各建一个 Session，
    如果每个线程都自己「落一次 cookie」的 GET，就白耗一半限流额度。
    """
    with _LOCK:
        if _SESSION[0] is None:
            session = requests.Session()
            session.headers.update(HEADERS)
            _SESSION[0] = session
        return _SESSION[0]


def _throttle():
    """同一时刻只放一个请求出去，并且和上一次至少隔 PACE_SECONDS 秒。"""
    with _LOCK:
        gap = time.time() - _LAST[0]
        if _LAST[0] and gap < PACE_SECONDS:
            time.sleep(PACE_SECONDS - gap)
        _LAST[0] = time.time()


def _warm(session):
    """先 GET 一次栏目页，把 cookie 落下；没有它 POST 接口直接 403。"""
    if getattr(session, "_cfcpn_warm", False):
        return session
    with _LOCK:
        if not getattr(session, "_cfcpn_warm", False):
            _throttle()
            try:
                session.get(LIST_URL, timeout=25)
            except Exception:
                pass
            session._cfcpn_warm = True
    return session


def _post(session, **params):
    payload = {
        "pageSize": PAGE_SIZE,
        "pageNo": 1,
        "noticeState": "1",
        "isValid": "1",
        "orderBy": "publish_time desc",
    }
    payload.update({key: str(value) for key, value in params.items() if value is not None})

    last_error = None
    for attempt in range(MAX_RETRY + 1):
        with _LOCK:
            _throttle()
            resp = None
            try:
                resp = session.post(LIST_API, data=payload, headers=HEADERS, timeout=25)
            except Exception as exc:
                last_error = exc

        if resp is not None:
            if resp.status_code == 200:
                resp.encoding = "utf-8"
                try:
                    return resp.json()
                except ValueError as exc:
                    last_error = exc
            elif resp.status_code in (403, 429):
                # 限流：歇一会儿、换个 cookie 再试
                last_error = requests.exceptions.HTTPError(
                    f"金采网限流 {resp.status_code}（第 {attempt + 1} 次）")
            else:
                resp.raise_for_status()

        if attempt < MAX_RETRY:
            time.sleep(BAN_WAIT)
            session._cfcpn_warm = False

    raise last_error


def _column(url):
    """从链接里取 column，取不到按采购公告算。"""
    try:
        values = parse_qs(urlparse(url or "").query).get("column")
    except Exception:
        values = None
    column = values[0] if values else "cggg"
    return column if column in COLUMN_TYPES else "cggg"


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """
    拉列表。

    日期范围直接交给接口（beginPublishTime / endPublishTime），服务端筛完再翻页，
    所以不会出现「一直翻到几个月前」的情况；本地再按天判一次，防接口把边界放宽。
    """
    session = _warm(_shared_session())

    column = _column(url)
    type_code = COLUMN_TYPES[column]

    begin_day = parse_day(date_from)
    begin = begin_day.strftime("%Y-%m-%d") if begin_day else (date_from or "")

    # 服务端的 endPublishTime 是不含当天的（实测单日 11-19~11-19 返回 0 条，
    # 改成 11-19~11-20 才有 345 条），所以结束日要多传一天，
    # 多出来的那一天靠下面的本地 in_period 再筛掉。
    end_day = parse_day(date_to)
    end = (end_day + timedelta(days=1)).strftime("%Y-%m-%d") if end_day else (date_to or "")

    items = []
    seen = set()
    page_no = 1
    total_pages = None
    empty_retries = 0

    while True:
        data = _post(session, noticeType=type_code, pageNo=page_no,
                      beginPublishTime=begin, endPublishTime=end)

        rows = data.get("rows") or []
        total = data.get("total") or 0
        if not rows:
            # 200 但 rows 空：要么真没数据，要么限流吐了空包。退避重试几次，
            # 别把限流抖动当成「翻完了」直接收工。
            if empty_retries < EMPTY_RETRY:
                empty_retries += 1
                log(f"  * 第 {page_no} 页返回空包（疑似限流），{EMPTY_RETRY_WAIT} 秒后重试（第 {empty_retries}/{EMPTY_RETRY} 次）……")
                time.sleep(EMPTY_RETRY_WAIT)
                continue
            log(f"  * 第 {page_no} 页没有数据，停止翻页")
            break
        empty_retries = 0

        if total_pages is None:
            total = data.get("total") or 0
            total_pages = max(1, (int(total) + PAGE_SIZE - 1) // PAGE_SIZE)
            log(f"  * {TYPE_NAMES.get(type_code, '全部公告')}按发布时间"
                f"{begin or '不限'} ~ {end or '不限'} 共 {total} 条 / {total_pages} 页")

        added = 0
        for row in rows:
            title = (row.get("noticeTitle") or "").strip()
            if len(title) < 6:
                continue

            publish = (row.get("publishTime") or "").split(" ")[0]
            notice_id = row.get("id") or ""
            if not notice_id:
                continue
            if not in_period(publish, date_from, date_to):
                continue
            if keyword and keyword not in title:
                continue
            if notice_id in seen:
                continue

            seen.add(notice_id)
            row_type = str(row.get("noticeType") or type_code)
            items.append({
                "title": title,
                "publish_date": publish,
                "detail_url": DETAIL_URL.format(type=row_type, id=notice_id),
                "notice_id": notice_id,
                "notice_type": TYPE_NAMES.get(row_type, row_type),
                "area": row.get("area") or "",
                "purchaser": row.get("userName") or "",
                "purchase_type": row.get("purchaseTypeName") or "",
                "bids_no": row.get("bidsNo") or "",
                "_source": "cfcpn_source",
            })
            added += 1

        log(f"  * 第 {page_no} 页 {added} 条，累计 {len(items)} 条")

        if page_no >= total_pages:
            break
        if max_pages and page_no >= max_pages:
            break
        if page_no >= MAX_PAGES_SAFE:
            break
        page_no += 1

    if items:
        minutes = len(items) * PACE_SECONDS / 60.0
        log(f"  * 金采网有限流（约 {int(PACE_SECONDS)} 秒/次），"
            f"逐条取正文 {len(items)} 条约需 {minutes:.0f} 分钟")

    return items


def _content_soup(content):
    text = html.unescape(content or "")
    soup = BeautifulSoup(f'<div class="article-content">{text}</div>', "lxml")
    for tag in soup(["style", "script"]):
        tag.decompose()
    return soup


def fetch_detail(item, session=None):
    """isDetail=1 拿一条完整记录，正文在 noticeContent 里。"""
    session = _warm(_shared_session())

    notice_id = item.get("notice_id") or ""
    if not notice_id:
        return None

    try:
        data = _post(session, id=notice_id, isDetail=1)
    except Exception:
        return None

    rows = data.get("rows") or []
    if not rows:
        return None
    row = rows[0]

    soup = _content_soup(row.get("noticeContent") or "")
    announcement = parse_announcement(soup, item.get("detail_url", ""))

    text = soup.get_text("\n", strip=True)
    if text:
        announcement["content"] = text

    title = (row.get("noticeTitle") or item.get("title") or "").strip()
    announcement["title"] = title
    announcement["project_name"] = _fix_name(announcement.get("project_name"), title)
    announcement["publish_date"] = (row.get("publishTime") or "").split(" ")[0] \
        or item.get("publish_date", "")
    announcement["purchaser"] = _fix_purchaser(announcement.get("purchaser"), row)
    announcement["procurement_method"] = _fix_method(
        announcement.get("procurement_method") or row.get("purchaseTypeName"), row)
    announcement["procurement_no"] = (announcement.get("procurement_no")
                                      or row.get("bidsNo") or "")
    announcement["region"] = row.get("area") or announcement.get("region", "")
    announcement["announcement_type"] = TYPE_NAMES.get(str(row.get("noticeType") or ""),
                                                       item.get("notice_type", ""))
    announcement["detail_url"] = item.get("detail_url", "")
    announcement["_source"] = "cfcpn_source"
    return announcement
