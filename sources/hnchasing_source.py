"""
湖南财信金控采购管理系统（pms.hnchasing.com）专用采集器。

    https://pms.hnchasing.com/cggg/index.jhtml     采购公告
    https://pms.hnchasing.com/yushen/index.jhtml   变更公告
    https://pms.hnchasing.com/cqgg/index.jhtml     中标/成交公示
    https://pms.hnchasing.com/pingbiao/index.jhtml 流标/终止公告

这个站不怪在技术上（静态 HTML，requests 直接 200），问题在「结构判断」上：

    它的详情链接长得和栏目链接一模一样，都是 /cggg/xxx.jhtml，
    列表页又同时挂着导航链接和「下一页」这种同构地址。
    通用那条路（list_spider 的 probe）把栏目页当成了详情页，
    最后只收回一条标题为空的记录——所以这里单独写一版，按它自己的 DOM 结构来。

页面结构（很规整，不用浏览器）：

    列表  div.List2 下每个 li：
          <a href=".../cggg/15195.jhtml">标题</a>
          <p>... 发布时间：2026-11-20 16:37:17</p>
          分页：共1375条记录 1/138页，下一页是 index_2.jhtml（第一页叫 index.jhtml）
          每页 10 条，按发布时间倒序

    详情  h1 是标题，div.Content 是正文（里面通常是一整段 Word 转出来的 HTML）
          正文.html 里带「采购人：」「项目名称：」这种标签，直接交给
          detail_spider 的 parse_announcement 抽字段就行。

对外两个函数，跟其他采集器一致：
    fetch_list(...)    翻页拉列表
    fetch_detail(...)  读正文 + 抽字段
"""

import re
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from date_utils import in_period, page_is_older
from detail_spider import parse_announcement

HOSTS = ("pms.hnchasing.com",)

DEFAULT_URL = "https://pms.hnchasing.com/cggg/index.jhtml"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

PAGE_SIZE = 10
MAX_PAGES_SAFE = 200

DATE_IN_TEXT = re.compile(r"发布时间\s*[：:]\s*(\d{4}-\d{2}-\d{2})")
TOTAL_RE = re.compile(r"共\s*(\d+)\s*条记录")

# 标题末尾的类型词，写进「项目名称」列时剪掉
PROJECT_SUFFIX = re.compile(r"(?:招标公告|采购公告|项目公告|结果公告|成交公告|候选人公示|变更公告|单一来源公示|通知|公示)$")
PAGE_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s*页")


def _session():
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


def _section(url):
    """从栏目地址里取栏目名：/cggg/index.jhtml → cggg。"""
    path = urlparse(url or DEFAULT_URL).path
    match = re.match(r"/([a-zA-Z0-9_]+)/", path)
    return match.group(1) if match else "cggg"


def _get(session, url):
    """这个站的详情是 http→https 301，必须跟着跳。"""
    resp = session.get(url, timeout=25, allow_redirects=True)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    return BeautifulSoup(resp.text, "lxml")


def _page_url(base_url, page_no):
    if page_no <= 1:
        return base_url
    # 站点自己的命名：第一页 index.jhtml，后面 index_2.jhtml、index_3.jhtml…
    return re.sub(r"index(_\d+)?\.jhtml", f"index_{page_no}.jhtml", base_url)


def _parse_rows(soup, section):
    """从列表页抠出这一页的公告：标题、发布时间、详情地址。"""
    link_re = re.compile(rf"/{section}/(\d+)\.jhtml")

    items = []
    for li in soup.select("div.List2 li"):
        link = li.find("a", href=True)
        if not link:
            continue
        href = link["href"]
        if not link_re.search(href):
            continue

        title = link.get_text(" ", strip=True)
        if len(title) < 6:
            continue

        text = li.get_text(" ", strip=True)
        match = DATE_IN_TEXT.search(text)
        publish = match.group(1) if match else ""

        items.append({
            "title": title,
            "publish_date": publish,
            # 列表里的 href 带 http://…:80，实际会 301 到 https，直接存干净的 https
            "detail_url": urljoin("https://pms.hnchasing.com", href).replace(
                "http://pms.hnchasing.com:80", "https://pms.hnchasing.com"),
            "article_id": link_re.search(href).group(1),
            "_source": "hnchasing_source",
        })

    return items


def fetch_list(url=None, max_pages=None, notice_type="", keyword="", publish_date="",
               session=None, log=print, date_from=None, date_to=None):
    """
    翻页拉列表。

    date_from / date_to：只收这段时间发布的公告；整页都早于起始日期就停止翻页。
    这个栏目一共 138 页，没有这条规则会一路翻到底。
    """
    own = session is None
    session = session or _session()

    base_url = url or DEFAULT_URL
    base_url = re.sub(r"index_\d+\.jhtml", "index.jhtml", base_url)
    section = _section(base_url)

    items = []
    seen = set()
    try:
        page_no = 1
        total_pages = None

        while True:
            soup = _get(session, _page_url(base_url, page_no))

            if total_pages is None:
                text = soup.get_text(" ", strip=True)
                total = TOTAL_RE.search(text)
                pages = PAGE_RE.search(text)
                total_pages = int(pages.group(2)) if pages else None
                log(f"  * 平台报的参考总数 {total.group(1) if total else '?'} 条 / "
                    f"共 {total_pages if total_pages else '?'} 页（按发布时间倒序，只收范围内的）")

            rows = _parse_rows(soup, section)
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
            if total_pages and page_no >= total_pages:
                break
            if page_no >= MAX_PAGES_SAFE:
                break

            page_no += 1
    finally:
        if own:
            session.close()

    return items


def _polish(announcement, text):
    """
    这个站有几处「标签离值很远」的写法，通用正则容易抓串：
        2、采购项目编号：SZFR-010000C002-GK001-2026001   （抓对了）
        ...使用“项目名称”或“项目编号”进行筛选，查询到…（网址：https://…）  （会抓成 https）
        预算金额（万元/年）  （表头，值在下面的表格单元格里，抓成 "01" 这种）
    所以这里对编号、预算、截止时间再收一道：明显不对的丢掉，按更严的写法重找。
    """
    no = announcement.get("procurement_no") or ""
    if no.startswith(("http", "www", "https")) or len(no) < 6:
        match = re.search(
            r"(?:采购项目编号|项目编号|采购编号|招标编号)\s*[：:]\s*"
            r"([A-Za-z0-9][A-Za-z0-9\-_/]{5,40})", text)
        announcement["procurement_no"] = match.group(1) if match else ""

    budget = announcement.get("budget") or ""
    # 纯数字（200000.00 这种）就当它是对的；只有「01」这种连单位都没有的短值才重找
    keep_budget = bool(re.fullmatch(r"[0-9][0-9,\.]*", budget)) and len(budget) >= 4
    if not keep_budget and (not re.search(r"万|元", budget)
                            or not re.search(r"[0-9]", budget) or len(budget) <= 3):
        match = re.search(
            r"(?:预算金额|采购预算|项目预算|最高限价|控制价)"
            r"(?:[（(][^）)]{0,12}[）)])?\s*[：:]?\s*"
            r"([0-9][0-9,\.]*\s*万?元)", text)
        announcement["budget"] = match.group(1).strip() if match else ""

    if not announcement.get("deadline"):
        match = re.search(
            r"(?:递交|提交|投标|响应文件)[^\n]{0,10}截止时间[：:]\s*"
            r"([0-9]{4}[年\-][^\n，；。]{4,30})", text)
        if not match:
            match = re.search(r"截止时间[：:]\s*([0-9]{4}[年\-][^\n，；。]{4,30})", text)
        if match:
            announcement["deadline"] = match.group(1).strip()

    return announcement


def fetch_detail(item, session=None):
    """
    读正文并抽字段。

    div.Content 里是一整段 Word 转出来的 HTML，包一层正文容器后交给
    和别的站共用的 parse_announcement，字段口径就一致了。
    """
    own = session is None
    session = session or _session()

    url = item.get("detail_url", "")
    if not url:
        return None

    try:
        soup = _get(session, url)
    except Exception:
        return None
    finally:
        if own:
            session.close()

    title_tag = soup.find("h1")
    title = title_tag.get_text(" ", strip=True) if title_tag else ""

    content_tag = soup.select_one("div.Content") or soup.select_one("div.content")
    content_html = str(content_tag) if content_tag else ""

    if content_html:
        content_soup = BeautifulSoup(
            f'<div class="article-content">{content_html}</div>', "lxml"
        )
    else:
        content_soup = soup

    for tag in content_soup(["style", "script"]):
        tag.decompose()

    announcement = parse_announcement(content_soup, url)

    # 正文用整段文本：Word 导出的 HTML 里字段常常贴在同一行，
    # 只看 <p> 会漏，关键词筛选也更需要全文
    text = content_soup.get_text("\n", strip=True)
    if text:
        announcement["content"] = text

    page_text = soup.get_text(" ", strip=True)
    match = re.search(r"发布时间\s*[：:]\s*(\d{4}-\d{2}-\d{2})", page_text)
    publish = match.group(1) if match else item.get("publish_date", "")

    announcement["title"] = title or item.get("title", "")
    announcement["publish_date"] = publish
    # 「项目名称」列剪掉末尾的类型词，和别的站口径一致
    name = (announcement.get("project_name") or announcement["title"]).strip()
    announcement["project_name"] = PROJECT_SUFFIX.sub("", name).strip() or name
    _polish(announcement, text)

    announcement["detail_url"] = url
    announcement["_source"] = "hnchasing_source"
    return announcement
