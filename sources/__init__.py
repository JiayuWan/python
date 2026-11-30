"""
站点专用采集器登记处。

为什么要有这一层：
    通用那条路（list_spider 展开列表 + detail_spider 解析详情）只服务
    「正文老老实实写在页面里」的站。碰到接口站、正文在 iframe 的站、
    要签名的站，通用爬虫是解不了的——但也不该去改通用爬虫，一改就是
    所有站一起受影响。

    所以约定：每个怪站单独一个模块，暴露两个函数，其他文件一个字不动。

    模块写法（照着 opp_source.py 抄）：

        fetch_list(url=None, max_pages=None, session=None, log=print)
            返回 [{"title","publish_date","detail_url","_source","_item"}]
            _source 是模块名（本文件自动补，你不用管）

        fetch_detail(item, session=None)
            返回一条详情字典，键名要和 detail_spider 一致：
            title / publish_date / project_name / purchaser / agency /
            procurement_method / procurement_no / budget / deadline /
            project_scope / detail_url / content

    想加新站：sources/ 下新建 xxx_source.py，再往下面 MODULES 里加一行。
"""

import importlib
from urllib.parse import urlparse

# 这几个采购平台里有证书链不全的（opp.hncsmtr.com:9001 就是），
# 请求时必须 verify=False，urllib3 就会往控制台刷一堆 InsecureRequestWarning。
# 这里统一关掉，别让警告把进度日志顶得看不见。
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 已接入的站点模块名，一行一个
MODULES = [
    "opp_source",      # 长沙轨道集团在线采购平台 opp.hncsmtr.com
    "cscb_source",     # 长沙银行公告信息（含招标公告）www.cscb.cn
    "ccgp_source",     # 中国政府采购网湖南分网 www.ccgp-hunan.gov.cn（政采云 luban 接口站）
    "cntaiping_source",  # 中国太平采购信息公开平台 eps.cntaiping.com（瑞数防护，Playwright）
    "hnchasing_source",  # 湖南财信金控采购管理系统 pms.hnchasing.com（静态页，结构特殊）
    "travelsky_source",  # 中国航信采购与招标网 gys.travelsky.com.cn（JSON 接口带正文）
    "cfcpn_source",      # 金采网 www.cfcpn.com（接口需 cookie，服务端支持发布时间筛选）
    "gxxszb_source",     # 招标采购投标服务平台 www.gxxszb.com（GB2312 静态站，免费只放最新 50 条）
    "hunanbank_source",  # 湖南银行招标投标 www.hunan-bank.com（老 TLS，需兼容上下文）
    "hndzbwg_source",    # 湖南省地质博物馆政府采购 www.hndzbwg.com（静态 Vue 站，日期拆成年月+日
    "hnsggzy_source",    # 湖南省公共资源交易服务平台 hnsggzy.com（Vue SPA，接口自带发布时间区间筛选）
    "gfbank_source",     # 广发银行供应商服务平台 gfcg.cgbchina.com.cn（页面壳 + JSON 接口）
]


# 加载失败的模块：{模块名: 异常}，main.py 启动时据此提醒补文件
FAILED_MODULES = {}


def _load_all():
    """把登记过的模块都导进来，返回 {模块名: 模块}。"""
    loaded = {}
    FAILED_MODULES.clear()
    for name in MODULES:
        try:
            loaded[name] = importlib.import_module(f"sources.{name}")
        except Exception as exc:      # 单个模块坏了不影响其他站
            FAILED_MODULES[name] = exc
            if isinstance(exc, ModuleNotFoundError):
                print(f"  * 采集器 {name} 加载失败：缺少 sources/{name}.py 文件，"
                      f"请用完整包把 sources 目录整体覆盖一遍（其余站点不受影响）")
            else:
                print(f"  * 采集器 {name} 加载失败：{exc}")
    return loaded


_MODULES = _load_all()


def get_source(url):
    """按域名找站点采集器；没接入的站返回 None，走通用那条路。"""
    host = urlparse(url).netloc.lower()
    for module in _MODULES.values():
        for keyword in getattr(module, "HOSTS", ()):
            if keyword in host:
                return module
    return None


def get_detail(item, session=None):
    """按 item['_source'] 找到模块，调它的 fetch_detail。"""
    name = item.get("_source", "")
    module = _MODULES.get(name)
    if module is None:
        return None
    return module.fetch_detail(item, session=session)
