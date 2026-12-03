
import re
import time
import logging
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from feedgen.feed import FeedGenerator
from playwright.sync_api import sync_playwright

CATEGORY_URL = "https://www.jiji.com/jc/c?g=int"
FEED_URL = "https://raw.githubusercontent.com/alcaid77/jiji-international-rss/refs/heads/main/feed.xml"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()

def get_article_links(html):
    soup = BeautifulSoup(html, "html.parser")
    links = set()

    for a in soup.select("a[href]"):
        href = urljoin(CATEGORY_URL, a.get("href", ""))
        p = urlparse(href)

        if p.netloc not in ("www.jiji.com", "jiji.com"):
            continue

        if "/jc/article" not in p.path:
            continue

        params = parse_qs(p.query)
        if "k" not in params:
            continue

        if params.get("g") and "int" not in params["g"]:
            continue

        links.add(href)

    return links

def parse_date(soup):
    candidates = [
        soup.select_one('meta[property="article:published_time"]'),
        soup.select_one('meta[name="date"]'),
        soup.select_one('meta[itemprop="datePublished"]'),
        soup.select_one("time[datetime]")
    ]

    for node in candidates:
        if not node:
            continue
        value = node.get("content") or node.get("datetime")
        if value:
            try:
                dt = date_parser.parse(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                pass

    text = soup.get_text(" ", strip=True)
    match = re.search(
        r"20\d{2}年\d{1,2}月\d{1,2}日\s*\d{1,2}時\d{1,2}分",
        text
    )
    if match:
        try:
            return date_parser.parse(match.group(0))
        except Exception:
            pass

    return datetime.now(timezone.utc)

def extract_article(page, url):
    try:
        response = page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=30000
        )
        if not response or response.status >= 400:
            logging.warning("文章访问失败：%s", url)
            return None

        page.wait_for_timeout(1000)
        html = page.content()
        soup = BeautifulSoup(html, "html.parser")

        title = ""
        for selector in [
            "h1",
            "meta[property='og:title']",
            "meta[name='twitter:title']"
        ]:
            node = soup.select_one(selector)
            if node:
                title = clean(
                    node.get("content") or node.get_text(" ", strip=True)
                )
                if title:
                    break

        if not title:
            return None

        # 优先使用网页自身提供的摘要
        summary = ""
        for selector in [
            'meta[property="og:description"]',
            'meta[name="description"]',
            'meta[name="twitter:description"]'
        ]:
            node = soup.select_one(selector)
            if node:
                candidate = clean(node.get("content", ""))
                if candidate and candidate != title:
                    summary = candidate
                    break

        # 提取新闻正文
        body_selectors = [
            "#article_body",
            ".article-body",
            ".article_body",
            ".news-body",
            ".articleText",
            "article",
            "main"
        ]

        paragraphs = []
        for selector in body_selectors:
            node = soup.select_one(selector)
            if node:
                found = [
                    clean(p.get_text(" ", strip=True))
                    for p in node.select("p")
                ]
                found = [
                    p for p in found
                    if len(p) >= 25
                    and not any(
                        x in p for x in [
                            "関連記事", "広告", "会員登録",
                            "ログイン", "写真を見る"
                        ]
                    )
                ]
                if len(found) >= 2:
                    paragraphs = found
                    break

        # 没有网页原生摘要时，从全文不同位置提取内容概括
        if not summary and paragraphs:
            if len(paragraphs) <= 4:
                selected = paragraphs
            else:
                selected = [
                    paragraphs[0],
                    paragraphs[len(paragraphs) // 2],
                    paragraphs[-1]
                ]

            summary = " ".join(selected)

        if not summary:
            summary = title

        summary = summary[:1200]

        published = parse_date(soup)

        logging.info("成功提取：%s", title)

        return {
            "title": title,
            "link": url,
            "summary": summary,
            "published": published
        }

    except Exception as e:
        logging.warning("文章提取失败 %s：%s", url, e)
        return None

def main():
    articles = {}
    browser = None

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox"]
        )

        context = browser.new_context(
            locale="ja-JP",
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
            )
        )

        page = context.new_page()

        logging.info("开始抓取时事通信国际新闻栏目")

        # 读取栏目页面并滚动加载更多新闻
        for page_no in range(1, 7):
            if page_no == 1:
                target = CATEGORY_URL
            else:
                parsed = urlparse(CATEGORY_URL)
                params = parse_qs(parsed.query)
                params["p"] = [str(page_no)]
                target = urlunparse(
                    parsed._replace(
                        query=urlencode(params, doseq=True)
                    )
                )

            logging.info("读取栏目第 %s 页：%s", page_no, target)

            try:
                page.goto(
                    target,
                    wait_until="domcontentloaded",
                    timeout=40000
                )
                page.wait_for_timeout(1500)

                for _ in range(5):
                    page.evaluate(
                        "window.scrollTo(0, document.body.scrollHeight)"
                    )
                    page.wait_for_timeout(800)

                found = get_article_links(page.content())
                logging.info("本页找到 %s 篇新闻链接", len(found))

                for link in found:
                    articles[link] = link

            except Exception as e:
                logging.warning("栏目页读取失败：%s", e)

        logging.info("总共发现 %s 个新闻链接", len(articles))

        results = []

        for index, url in enumerate(list(articles.keys())[:100], 1):
            logging.info("处理文章 %s/%s", index, min(len(articles), 100))
            item = extract_article(page, url)
            if item:
                results.append(item)
            time.sleep(0.3)

        browser.close()

    # 按发布时间倒序
    results.sort(
        key=lambda x: x["published"],
        reverse=True
    )

    fg = FeedGenerator()
    fg.title("时事通信国际新闻 RSS")
    fg.link(href=CATEGORY_URL, rel="alternate")
    fg.link(href=FEED_URL, rel="self")
    fg.description("时事通信（時事ドットコム）国际新闻栏目")
    fg.language("ja")
    fg.id(CATEGORY_URL)

    for item in results[:100]:
        fe = fg.add_entry()
        fe.id(item["link"])
        fe.title(item["title"])
        fe.link(href=item["link"])
        fe.description(item["summary"])
        fe.pubDate(item["published"])

    fg.rss_file("feed.xml", pretty=True, encoding="UTF-8")

    logging.info("RSS 生成成功，共 %s 篇新闻", len(results))
    logging.info("feed.xml 已保存")

if __name__ == "__main__":
    main()
