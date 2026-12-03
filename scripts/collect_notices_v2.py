#!/usr/bin/env python3
"""Collect an independent v2 snapshot of public USST notices."""

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unicodedata import category, normalize
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SHANGHAI = timezone(timedelta(hours=8))
WINDOW_DAYS = 120
MAX_PAGES = 16
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_FEED_BYTES = 1024 * 1024
MAX_ROWS = 160
LEGACY_URL = "https://cao150702.github.io/like-downloads/notices/v1/feed.json"
ARTICLE_PATH = r"/(?:_[st][0-9]+/)?[0-9]{4}/[0-9]{4}/c[0-9]+a[0-9]+/page\.(?:htm|psp)"
DAY = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
TIMESTAMP = (
    rf"{DAY}T[0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}"
    r"(?:\.[0-9]{1,3})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
DATE_FORMS = (
    re.compile(
        r"(?<![0-9])(20[0-9]{2})\s*[-/.年]\s*([0-9]{1,2})\s*[-/.月]\s*([0-9]{1,2})(?![0-9])"
    ),
    re.compile(r"(?<![0-9])([0-9]{1,2})\s+(20[0-9]{2})\s*[-/.]\s*([0-9]{1,2})(?![0-9\-/.])"),
)
PAGING_COUNTS = re.compile(r"每页\s*([0-9]+)\s*记录\s*总共\s*([0-9]+)\s*记录")
PAGING_POSITION = re.compile(r"页码\s*([0-9]+)\s*/\s*([0-9]+)")
CMS_RELAY = re.compile(r"siteId=[0-9]+&columnId=[0-9]+&articleId=[0-9]+")
EXCLUDED = {"script", "style", "template", "noscript"}
VOID_TAGS = set("area base br col embed hr img input link meta param source track wbr".split())


@dataclass(frozen=True)
class Source:
    host: str
    listing_folder: str
    publisher: str

    def page(self, number):
        suffix = "" if number == 1 else str(number)
        return f"https://{self.host}.usst.edu.cn{self.listing_folder}/list{suffix}.htm"

    def is_article(self, link):
        return isinstance(link, str) and bool(
            re.fullmatch(rf"https://{re.escape(self.host)}\.usst\.edu\.cn{ARTICLE_PATH}", link)
        )


SOURCES = {
    "school": Source("www", "/xw", "上海理工大学"),
    "teaching": Source("jwc", "/10239", "教务处"),
    "oece": Source("oece", "/xs", "光电信息与计算机工程学院"),
    "mechanical": Source("me", "/tzgg_12289", "机械工程学院"),
    "cxcy": Source("cxcy", "/tzgg", "创新创业学院"),
}
LEGACY_SOURCES = ("school", "teaching", "oece", "mechanical")
PUBLISHERS = {key: source.publisher for key, source in SOURCES.items()} | {"saist": "智能科技学院"}
VERIFIABLE_SOURCES = SOURCES | {"saist": Source("saist", "/xssw", PUBLISHERS["saist"])}


@dataclass(eq=False)
class Element:
    tag: str
    attrs: dict
    contents: list = field(default_factory=list)

    def text(self, omit=None):
        return " ".join(
            value.text(omit) if isinstance(value, Element) else value
            for value in self.contents
            if value is not omit
        )


class PublicPage(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = Element("", {})
        self.stack = [self.root]
        self.elements = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if len(self.stack) > 80 or len(self.elements) >= 40_000:
            raise ValueError("栏目 HTML 结构超过安全上限")
        node = Element(tag, dict(attrs))
        self.stack[-1].contents.append(node)
        self.elements.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        if not any(node.tag in EXCLUDED for node in self.stack):
            self.stack[-1].contents.append(data)


def plain(text):
    return " ".join(text.split())


def valid_text(value, low, high):
    return (
        isinstance(value, str)
        and low <= len(value) <= high
        and value == value.strip()
        and not any(category(char) in {"Cc", "Cf", "Cs"} for char in value)
    )


def visible_dates(text):
    """Read displayed dates, including the split day/year-month tiles on 校务."""
    value = normalize("NFKC", text)
    found = set()
    for index, pattern in enumerate(DATE_FORMS):
        for match in pattern.finditer(value):
            first, second, third = map(int, match.groups())
            parts = (first, second, third) if index == 0 else (second, third, first)
            try:
                found.add(date(*parts))
            except ValueError:
                continue
    return found


def classes(node):
    return set((node.attrs.get("class") or "").split())


def elements(node):
    for child in node.contents:
        if isinstance(child, Element) and child.tag not in EXCLUDED:
            yield child
            yield from elements(child)


def original_source(url):
    return next((key for key, source in VERIFIABLE_SOURCES.items() if source.is_article(url)), None)


def declared_link(raw, base, source):
    url = urljoin(base, raw)
    parsed = urlsplit(url)
    if parsed.scheme in {"https", "http"} and not any(
        (parsed.username, parsed.password, parsed.port)
    ):
        if parsed.scheme == "http":
            url = "https://" + url[len("http://") :]
        if re.fullmatch(rf"https://[a-z0-9]+(?:-[a-z0-9]+)*\.usst\.edu\.cn{ARTICLE_PATH}", url):
            return url
        if (
            parsed.netloc == f"{source.host}.usst.edu.cn"
            and parsed.path == "/_redirect"
            and not parsed.fragment
            and CMS_RELAY.fullmatch(parsed.query)
        ):
            return url
    raise ValueError("栏目行含未登记的原文链接")


def landing_rows(page, source, base, expected):
    is_innovation = source.host == "cxcy"
    container_class = {"column-news-list"} if is_innovation else {"news_list", "list2"}
    containers = [node for node in elements(page.root) if container_class <= classes(node)]
    if len(containers) != 1:
        raise ValueError("栏目缺少唯一的公告主列表")
    rows = [
        node
        for node in containers[0].contents
        if isinstance(node, Element)
        and (
            (is_innovation and "column-news-item" in classes(node))
            or (not is_innovation and node.tag == "li")
        )
    ]
    if len(rows) != expected:
        raise ValueError(f"页面原文条数 {len(rows)}，栏目声明应有 {expected}")

    title_class = "column-news-title" if is_innovation else "news_title"
    date_classes = {"column-news-date"} if is_innovation else {"news_date", "news_meta"}
    result = []
    seen = set()
    for node in rows:
        titles = [item for item in elements(node) if title_class in classes(item)]
        dates = [item.text() for item in elements(node) if date_classes & classes(item)]
        anchors = [item for title in titles for item in elements(title) if item.tag == "a"]
        if len(anchors) != 1 or not anchors[0].attrs.get("href"):
            raise ValueError("公告主列表缺少唯一的原文链接")
        anchor = anchors[0]
        title = plain(anchor.attrs.get("title") or anchor.text())
        days = visible_dates(" ".join(dates))
        if len(days) != 1 or not valid_text(title, 4, 320):
            raise ValueError("公告主列表含无效标题或日期")
        url = declared_link(anchor.attrs["href"], base, source)
        if url in seen:
            raise ValueError("栏目同一页重复原文")
        seen.add(url)
        key = original_source(url)
        result.append(
            {
                "title": title,
                "date": days.pop().isoformat(),
                "url": url,
                "publisher": PUBLISHERS[key] if key else source.publisher,
            }
        )
    return result


def read_listing(html, source, number):
    page = PublicPage(html)
    visible = plain(page.root.text())
    counts = set(PAGING_COUNTS.findall(visible))
    positions = set(PAGING_POSITION.findall(visible))
    if len(counts) != 1 or len(positions) != 1:
        raise ValueError("栏目缺少唯一的分页记录数或页码")
    size, total = map(int, counts.pop())
    current, last = map(int, positions.pop())
    if (
        not 1 <= size <= 100
        or last != max(1, (total + size - 1) // size)
        or current != number
        or not 1 <= current <= last
    ):
        raise ValueError("栏目页码或总记录数不一致")
    base = source.page(number)
    expected = min(size, total - (number - 1) * size)
    rows = landing_rows(page, source, base, expected)
    if current < last:
        expected_next = source.page(number + 1)
        links = [
            urljoin(base, node.attrs["href"])
            for node in page.elements
            if node.tag == "a"
            and node.attrs.get("href")
            and "下一页" in plain(node.text() + " " + (node.attrs.get("title") or ""))
        ]
        if set(links) != {expected_next}:
            raise ValueError("栏目缺少与原域名及页码相符的下一页")
    return rows, size, total, last


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url, content_type, limit):
    request = Request(
        url, headers={"User-Agent": "LikePublicNoticeCollector/2.0", "Accept": content_type}
    )
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        if response.geturl() != url or response.headers.get_content_type() != content_type:
            raise ValueError("来源响应不是登记的公开地址和类型")
        body = response.read(limit + 1)
        if not 1 <= len(body) <= limit:
            raise ValueError("来源响应为空或超过大小上限")
        return body.decode(response.headers.get_content_charset() or "utf-8")


Fetch = Callable[[str, str, int], str]


def crawl(source, today, fetcher: Fetch, max_pages=MAX_PAGES):
    start = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    end = today.isoformat()
    seen = set()
    recent = []
    old_pages = 0
    previous_paging = None
    first_rows = None
    for number in range(1, max_pages + 1):
        html = fetcher(source.page(number), "text/html", MAX_PAGE_BYTES)
        rows, size, total, last = read_listing(html, source, number)
        paging = (size, total, last)
        if previous_paging is not None and previous_paging != paging:
            raise ValueError("翻页期间栏目记录数发生变化")
        previous_paging = paging
        if number == 1:
            first_rows = rows
        for row in rows:
            if row["url"] in seen:
                raise ValueError("翻页重复原文，栏目可能已变化")
            seen.add(row["url"])
            if start <= row["date"] <= end:
                recent.append(row)
        if len(recent) > MAX_ROWS:
            raise ValueError("120 天内原文条数超过客户端安全容量")
        old_pages = old_pages + 1 if rows and all(row["date"] < start for row in rows) else 0
        if number == last or old_pages >= 2:
            if number > 1:
                first_again = fetcher(source.page(1), "text/html", MAX_PAGE_BYTES)
                reread = read_listing(first_again, source, 1)
                if reread != (first_rows, *paging):
                    raise ValueError("翻页后首页发生变化，保留上次完整结果")
            return sorted(recent, key=lambda row: (row["date"], row["url"]), reverse=True)
    raise ValueError("达到翻页上限，尚未核实完整的 120 天范围")


def cms_target(url):
    """Get the school-group CMS redirect without following a supplied location."""
    request = Request(url, headers={"User-Agent": "LikePublicNoticeCollector/2.0"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=8):
            raise ValueError("CMS 标记未返回可核对的原文位置")
    except HTTPError as error:
        location = error.headers.get("Location")
        if error.code not in {301, 302, 303, 307, 308} or not location:
            raise ValueError("CMS 转发原文暂不可读") from error
    target = urljoin(url, location)
    if not original_source(target):
        raise ValueError("CMS 转发未指向已登记的 HTTPS 原文")
    return target


def recover_relays(rows, source, today, fetcher, redirector):
    own = []
    forwarded = []
    since = today - timedelta(days=WINDOW_DAYS)
    for row in rows:
        if source.is_article(row["url"]):
            own.append(row)
            continue
        url = row["url"]
        if not original_source(url) and urlsplit(url).path == "/_redirect":
            url = redirector(url)
        key = original_source(url)
        if not key:
            raise ValueError("转发未匹配已登记的来源")
        page = PublicPage(fetcher(url, "text/html", MAX_PAGE_BYTES))
        visible = list(elements(page.root))
        titles = {
            plain(item.text())
            for item in visible
            if item.tag == "h1" and "arti_title" in classes(item)
        }
        dates = {
            day
            for item in visible
            if "arti_update" in classes(item)
            for day in visible_dates(item.text())
        }
        if len(titles) != 1 or len(dates) != 1:
            raise ValueError(f"无法核对转发原文的正式标题和日期：{url}")
        title, day = titles.pop(), dates.pop()
        if not valid_text(title, 4, 320):
            raise ValueError("转发原文标题格式异常")
        if since <= day <= today:
            original = {
                "url": url,
                "date": day.isoformat(),
                "title": title,
                "publisher": PUBLISHERS[key],
            }
            if source.is_article(url):
                own.append(original)
            else:
                forwarded.append((key, original))
    unique = {row["url"]: row for row in own}
    return sorted(
        unique.values(), key=lambda item: (item["date"], item["url"]), reverse=True
    ), forwarded


OECE_RULES = {
    "https://oece.usst.edu.cn/2026/1125/c17671a375621/page.htm": {
        "title": "第一届光电学院“仪电班”招生通知",
        "date": "2026-11-25",
        "audience_checks": ("上海理工大学全日制本科生、硕士研究生", "同时欢迎全校其他专业"),
        "audience": {
            "text": "全校全日制本科生、硕士研究生。"
            "以通知所列理工科专业为主，其他专业可核对兴趣及相关条件。",
            "scope": "all_students",
        },
        "deadline_check": r"报名截止时间:2027年1月4日12:00(?![0-9:])",
        "deadline": {"text": "2027 年 1 月 4 日 12:00", "at": "2027-01-04T12:00:00+08:00"},
    },
    "https://oece.usst.edu.cn/2026/1202/c17671a376003/page.htm": {
        "title": "光电学院第一届“低空技术与工程”特色班招生通知",
        "date": "2026-12-02",
        "audience_checks": ("招生对象:光电学院在校本科生,不限专业",),
        "audience": {
            "text": "光电学院在校本科生，不限专业。",
            "scope": "restricted",
            "colleges": [PUBLISHERS["oece"]],
        },
        "deadline_check": r"报名截止时间:2026年12月7日[。.]",
        "deadline": {"text": "2026 年 12 月 7 日", "at": None},
    },
}


def compact(value):
    return "".join(normalize("NFKC", value).split())


def verified_fields(rows, fetcher: Fetch):
    for row in rows:
        rule = OECE_RULES.get(row["url"])
        if (
            not rule
            or row["date"] != rule["date"]
            or compact(row["title"]) != compact(rule["title"])
        ):
            continue
        try:
            html = fetcher(row["url"], "text/html", MAX_PAGE_BYTES)
            body = compact(PublicPage(html).root.text())
        except (LookupError, OSError, ValueError):
            continue
        proof = {"verified": True, "evidenceUrl": row["url"]}
        if all(compact(part) in body for part in rule["audience_checks"]):
            row["audience"] = rule["audience"] | proof
        if re.search(rule["deadline_check"], body):
            row["deadline"] = rule["deadline"] | proof


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(TIMESTAMP, value):
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    zone = result.utcoffset()
    return result if zone is not None and abs(zone) <= timedelta(hours=14) else None


def json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复 JSON 字段 {key}")
        result[key] = value
    return result


def read_backup(data, now):
    """Read each valid source separately so an invalid cached article can't hide other sources."""
    if len(data.encode("utf-8")) > MAX_FEED_BYTES:
        raise ValueError("上一版通知超过大小上限")
    feed = json.loads(data, object_pairs_hook=json_object)
    if (
        not isinstance(feed, dict)
        or type(feed.get("version")) is not int
        or feed["version"] not in {1, 2}
        or not isinstance(feed.get("sources"), dict)
    ):
        raise ValueError("上一版通知格式异常")
    version = feed["version"]
    states = feed.get("sourceStatus", {})
    generated = timestamp(feed.get("generatedAt"))
    result = {}
    for key, raw_rows in feed["sources"].items():
        source = VERIFIABLE_SOURCES.get(key)
        if not source or (version == 1 and key not in LEGACY_SOURCES):
            continue
        state = states.get(key) if isinstance(states, dict) else None
        checked_at = timestamp(state.get("checkedAt")) if isinstance(state, dict) else generated
        if version == 2 and (
            not isinstance(state, dict)
            or state.get("status") not in {"ok", "stale"}
            or not checked_at
            or not generated
            or not checked_at <= generated <= now
        ):
            continue
        try:
            rows = backup_rows(raw_rows, source, version)
        except ValueError:
            continue
        if not checked_at:
            # A v1 feed can lack a capture time. Its newest publication day is a lower bound.
            last_day = max((row["date"] for row in rows), default="1970-01-01")
            checked_at = datetime.fromisoformat(last_day).replace(tzinfo=SHANGHAI)
        if checked_at <= now:
            precision = "milliseconds" if checked_at.microsecond else "seconds"
            result[key] = (rows, checked_at.isoformat(timespec=precision))
    return result


def backup_rows(items, source, version):
    if not isinstance(items, list) or len(items) > (40 if version == 1 else MAX_ROWS):
        raise ValueError("上一版通知条数异常")
    rows = []
    seen = set()
    for item in items:
        if not isinstance(item, dict) or not valid_text(item.get("title"), 4, 320):
            raise ValueError("上一版含无效的标题")
        url = item.get("url")
        if not source.is_article(url):
            if version == 1 and original_source(url):
                # v1 permitted school-domain forwards. The original publisher's column covers them.
                continue
            raise ValueError("上一版含未登记的原文地址")
        day = item.get("date")
        if not isinstance(day, str) or not re.fullmatch(DAY, day):
            raise ValueError("上一版含无效的发布日期")
        date.fromisoformat(day)
        if url in seen or (version == 2 and item.get("publisher") != source.publisher):
            raise ValueError("上一版来源不唯一或发布者不符")
        seen.add(url)
        row = {"title": item["title"], "date": day, "url": url, "publisher": source.publisher}
        rule = OECE_RULES.get(url)
        if (
            version == 2
            and rule
            and day == rule["date"]
            and compact(item["title"]) == compact(rule["title"])
        ):
            for name in ("audience", "deadline"):
                expected = rule[name] | {"verified": True, "evidenceUrl": url}
                if item.get(name) == expected:
                    row[name] = expected
        rows.append(row)
    return rows


def collect(now, prior, fetcher: Fetch = fetch, redirector=cms_target):
    today = now.astimezone(SHANGHAI).date()
    generated = now.astimezone(UTC).isoformat(timespec="milliseconds")
    result = {"version": 2, "generatedAt": generated, "sources": {}, "sourceStatus": {}}
    issues = {}
    relay_rows = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {key: pool.submit(crawl, source, today, fetcher) for key, source in SOURCES.items()}
        for key, task in tasks.items():
            try:
                rows, forwarded = recover_relays(
                    task.result(), SOURCES[key], today, fetcher, redirector
                )
                if (
                    not rows
                    and prior.get(key)
                    and any(
                        (today - timedelta(days=WINDOW_DAYS)).isoformat()
                        <= row["date"]
                        <= today.isoformat()
                        for row in prior[key][0]
                    )
                ):
                    raise ValueError("栏目本轮为空，但上一版仍含窗口内原文")
                checked_at = generated
                status = "ok"
                if key == "oece":
                    verified_fields(rows, fetcher)
                relay_rows.extend(forwarded)
            except (LookupError, OSError, ValueError) as reason:
                issues[key] = str(reason)
                if key not in prior:
                    continue
                rows, checked_at = prior[key]
                status = "stale"
            result["sources"][key] = rows
            result["sourceStatus"][key] = {"status": status, "checkedAt": checked_at}
    for key, row in relay_rows:
        if result["sourceStatus"].get(key, {}).get("status") != "ok":
            continue
        rows = result["sources"][key]
        if not any(existing["url"] == row["url"] for existing in rows):
            if len(rows) >= MAX_ROWS:
                raise ValueError("原文去重后超过客户端安全容量，保留原发布文件")
            rows.append(row)
            rows.sort(key=lambda item: (item["date"], item["url"]), reverse=True)
    if "saist" in prior:
        rows, checked_at = prior["saist"]
        result["sources"]["saist"] = rows
        result["sourceStatus"]["saist"] = {"status": "stale", "checkedAt": checked_at}
    missing = set(LEGACY_SOURCES).difference(result["sources"])
    if missing:
        detail = ", ".join(f"{key} ({issues.get(key, '无备份')})" for key in sorted(missing))
        raise ValueError(f"核心栏目未齐，保留原发布文件。{detail}")
    return result, issues


def atomic_write(output, contents):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb", dir=output.parent, prefix=".notices-v2-", delete=False
    ) as temp:
        temp_name = temp.name
        try:
            temp.write(contents)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            os.replace(temp_name, output)
        finally:
            Path(temp_name).unlink(missing_ok=True)


def read_file(path):
    with path.open("rb") as source:
        data = source.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("通知备份过大")
    return data.decode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="v2 输出文件")
    parser.add_argument("--previous", type=Path, help="独立备份，默认使用当前 v2 输出")
    parser.add_argument("--legacy", type=Path, help="首轮备用本地 v1 文件，未提供时读当前公开 v1")
    args = parser.parse_args()
    now = datetime.now(UTC).replace(microsecond=0)
    previous = args.previous or args.output
    try:
        if args.output.parent.name == "v1" or (
            args.legacy and args.legacy.resolve() == args.output.resolve()
        ):
            raise ValueError("v2 输出不得覆盖 v1")
        prior = {}
        for path in dict.fromkeys([args.output, previous]):
            if not path.exists():
                continue
            try:
                stored = read_file(path)
                decoded = json.loads(stored, object_pairs_hook=json_object)
            except (OSError, ValueError) as reason:
                print(f"无法读取上次通知：{reason}", file=sys.stderr)
                continue
            if path == args.output and isinstance(decoded, dict) and decoded.get("version") == 1:
                raise ValueError("v2 输出不得覆盖 v1 文件")
            try:
                prior = prior | read_backup(stored, now)
            except ValueError as reason:
                print(f"无法使用上次通知：{reason}", file=sys.stderr)
        if set(LEGACY_SOURCES).difference(prior):
            try:
                legacy = (
                    read_file(args.legacy)
                    if args.legacy
                    else fetch(LEGACY_URL, "application/json", 256 * 1024)
                )
                prior = read_backup(legacy, now) | prior
            except (LookupError, OSError, ValueError) as reason:
                print(f"v1 备份不可用：{reason}", file=sys.stderr)
        result, issues = collect(now, prior)
        payload = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(payload) > MAX_FEED_BYTES:
            raise ValueError("生成的通知超过客户端大小上限")
        atomic_write(args.output, payload)
        for key, detail in issues.items():
            print(f"{key}：{detail}", file=sys.stderr)
    except (OSError, ValueError) as reason:
        parser.exit(1, f"{reason}\n")


if __name__ == "__main__":
    main()
