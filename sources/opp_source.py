"""
长沙市轨道交通集团在线采购平台（OPP）专用采集器。

    https://opp.hncsmtr.com:9001/platform/notice/noticelist.aspx

这个站不用改通用爬虫，因为它有两处和普通站不一样：

1. 列表不是 HTML，是页面方法返回的 JSON，表格行是拼在字符串里的：
       POST /platform/notice/NoticeList.aspx/GetNotice
       {"NoticeType":"","NOTICETITLE":"","PublishDate":"","ShowSize":20,"PageIndex":0}
   PageIndex 从 0 开始，不是 1。

2. 正文不在详情页里，详情页只是壳，iframe 的 src 还是脚本运行时赋值的，
   所以只能直接请求正文页：
       GET /Platform/Notice/NoticeContent.aspx?NoticeId=<uuid>&NoticeType=<n>

对外只暴露两个函数，供 sources/__init__.py 分派：

    fetch_list(...)    翻页拉列表
    fetch_detail(...)  拉正文 + 抽字段
"""

import json
import re

import requests

from date_utils import in_period, page_is_older

# 这个站的域名，用来认领网址；以后谁再给这个站的链接，自动落到这里
HOSTS = ("opp.hncsmtr.com",)

BASE = "https://opp.hncsmtr.com:9001/platform/notice/"
LIST_PAGE = BASE + "noticelist.aspx"
API = BASE + "NoticeList.aspx/GetNotice"
CONTENT = BASE + "NoticeContent.aspx"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
AJAX_HEADERS = {
    **HEADERS,
    "Content-Type": "application/json; charset=utf-8",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": LIST_PAGE,
}

# 页面顶部那排类型标签，值是平台自己的编码
NOTICE_TYPES = {
    "全部": "",
    "竞争性公告": "2",
    "竞价公告": "3",
    "澄清/补充公告": "4",
    "结果公示/公告": "8",
    "其他公告": "9",
}

# 发布时间快捷选项，同样是平台编码
PUBLISH_DATE = {"全部": "", "今天": "1", "近一周": "2", "近一月": "3", "近半年": "4"}

PAGE_SIZE = 20

ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S)
LINK_RE = re.compile(r"<a[^>]*href='([^']+)'[^>]*>(.*?)</a>", re.S)
TOTAL_RE = re.compile(r"<span[^>]*>(\d+)</span>")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _tags_out(html):
    text = re.sub(r"<[^>]+>", " ", html)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"[ \t\u3000]+", " ", text).strip()


def _session():
    s = requests.Session()
    s.headers.update(HEADERS)
    try:
        s.get(LIST_PAGE, timeout=20, verify=False)   # 先落一次 cookie，后面 POST 才稳
    except Exception:
        pass
    return s


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="近半年",
               session=None, log=print, date_from=None, date_to=None):
    """
    翻页拉列表。

    返回 [{"title","publish_date","detail_url","notice_type","notice_id",
           "type_code","_source"}]。
    url 参数只是为了跟通用那条路对得上（传进来的是列表页地址），实际固定走上面的接口。

    date_from / date_to：只收这段时间内发布的公告；本页公告都早于起始日期就停止翻页，
    免得按时间倒序一路翻到几个月前。
    """
    own = session is None
    session = session or _session()
    items = []

    try:
        page = 0
        printed_total = False

        while True:
            payload = {
                "NoticeType": NOTICE_TYPES.get(notice_type, notice_type),
                "NOTICETITLE": keyword,
                "PublishDate": PUBLISH_DATE.get(publish_date, publish_date),
                "ShowSize": PAGE_SIZE,
                "PageIndex": page,          # 从 0 开始
            }

            try:
                resp = session.post(API, json=payload, headers=AJAX_HEADERS,
                                    timeout=25, verify=False)
                result = json.loads(json.loads(resp.text)["d"])
            except Exception as exc:
                log(f"  * 第 {page + 1} 页失败：{exc}")
                break

            if not result.get("Success") or not result.get("Data"):
                break

            rows_html, tail = result["Data"].split("@")[0], result["Data"].split("@")[-1]

            if not printed_total:
                match = TOTAL_RE.search(tail)
                # 平台报的总数偏小（实测报 52，第 40 页还有数），
                # 所以只当参考，终止条件用「本页 0 条」
                log(f"  * 平台报的参考总数 {match.group(1) if match else '?'} 条（不可靠，按翻到空页为止）")
                printed_total = True

            added = 0
            page_items = []      # 本页抓到的全部公告，用来判断要不要停止翻页
            for block in ROW_RE.findall(rows_html):
                link = LINK_RE.search(block)
                if not link:
                    continue

                href, title = link.group(1), _tags_out(link.group(2))
                if len(title) < 6:
                    continue

                notice_id = ""
                match = re.search(r"Noticeid=([0-9a-f\-]+)", href, re.I)
                if match:
                    notice_id = match.group(1)

                type_code = ""
                match = re.search(r"NoticeType=(\d+)", href)
                if match:
                    type_code = match.group(1)

                # 这一行去掉标题和日期，剩下那个短字段就是公告类型
                rest = _tags_out(block).replace(title, " ")
                date_match = DATE_RE.search(rest)
                publish = date_match.group(0) if date_match else ""
                label = re.sub(r"\d{1,2}:\d{2}", " ", rest.replace(publish, " "))
                label = re.sub(r"\s{2,}", " ", label).strip()[:10]

                if notice_id and any(x["notice_id"] == notice_id for x in items):
                    continue

                item = {
                    "title": title,
                    "publish_date": publish,
                    "notice_type": label,
                    "notice_id": notice_id,
                    "type_code": type_code,
                    "detail_url": href if href.startswith("http") else "https://opp.hncsmtr.com:9001" + href,
                    "_source": "opp_source",
                }
                page_items.append(item)

                # 范围外的公告直接丢掉，省得 main.py 再为它抓详情
                if in_period(publish, date_from, date_to):
                    items.append(item)
                    added += 1

            log(f"  * 第 {page + 1} 页 {added} 条，累计 {len(items)} 条")
            page += 1

            if added == 0 and not page_items:
                break
            if page_is_older(page_items, date_from):
                log(f"  * 本页公告都早于 {date_from}，停止翻页（已收 {len(items)} 条）")
                break
            if max_pages and page >= max_pages:
                break
    finally:
        if own:
            session.close()

    return items


def fetch_detail(item, session=None):
    """
    拉正文，顺便抽采购人、控制价、编号这些字段。

    返回的键名和 detail_spider 对齐，main.py 的筛选和导出就不用改。
    """
    own = session is None
    session = session or _session()

    notice_id = item.get("notice_id") or ""
    type_code = item.get("type_code") or ""

    if not notice_id:
        # 直接粘详情页链接进来的情况，从 URL 里把参数抠出来
        match = re.search(r"Noticeid=([0-9a-f\-]+)", item.get("detail_url", ""), re.I)
        notice_id = match.group(1) if match else ""
        match = re.search(r"NoticeType=(\d+)", item.get("detail_url", ""))
        type_code = match.group(1) if match else type_code

    if not notice_id:
        return None

    try:
        resp = session.get(f"{CONTENT}?NoticeId={notice_id}&NoticeType={type_code}",
                           headers=HEADERS, timeout=25, verify=False)
        html = resp.content.decode(resp.apparent_encoding or "utf-8", "replace")
    except Exception:
        return None
    finally:
        if own:
            session.close()

    # 转纯文本：保留换行，后面按「标签：值」抽字段
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html)
    text = re.sub(r"<br\s*/?>|</p>|</tr>|</div>|</td>", "\n", text)
    text = _tags_out(text)
    text = re.sub(r"\n\s*\n+", "\n", text)

    # 有些站会把「正文内容」这种页面标题当公告标题，正文第一行往往才是真标题
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    real_title = item.get("title", "")
    if len(real_title) < 8 and lines:
        for line in lines[:6]:
            if 8 <= len(line) <= 120:
                real_title = line
                break

    def grab(label, limit=80):
        """
        先找「采购人：XXX」，再退到「采购人为 XXX」。
        正文里有「采购人将确定排名第一…」这种句子，所以以「将/是/的/有/可/应/须/按」
        开头的捕获一律跳过。
        """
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

    return {
        "title": real_title,
        "publish_date": item.get("publish_date", ""),
        "project_name": item.get("title", ""),
        "purchaser": grab("采购人"),
        "agency": grab("采购代理机构", 60),
        "procurement_method": grab("采购方式", 30) or item.get("notice_type", ""),
        "procurement_no": grab("采购编号", 40),
        "budget": grab("项目控制价", 40) or grab("预算金额", 40),
        "deadline": grab("递交截止时间", 40) or grab("响应文件递交截止时间", 40),
        "project_scope": grab("采购范围", 120) or grab("项目内容", 120),
        "detail_url": item.get("detail_url", ""),
        "content": text,
        "_source": "opp_source",
    }
