from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sys
import threading

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tweet2md import (  # noqa: E402
    TweetData,
    _find_target_article,
    _find_system_chromium,
    _extract_image_urls,
    _extract_text_from_article_fallback,
    _extract_text_from_dom,
    download_images,
    _extract_time,
    _extract_user,
    normalize_tweet_url,
    render_markdown,
)

TWEET_ID = "2074055523024945321"


def launch_test_browser(playwright):
    executable_path = _find_system_chromium()
    options = {"headless": True, "args": ["--no-sandbox"]}
    if executable_path:
        options["executable_path"] = executable_path
    return playwright.chromium.launch(**options)


def main() -> None:
    canonical, username, tweet_id = normalize_tweet_url(
        f"https://x.com/ai_suxiaole/status/{TWEET_ID}/analytics"
    )
    assert canonical == f"https://x.com/ai_suxiaole/status/{TWEET_ID}"
    assert username == "ai_suxiaole"
    assert tweet_id == TWEET_ID

    fixture_html = (ROOT / "tests" / "fixture.html").read_text(encoding="utf-8")
    with sync_playwright() as p:
        browser = launch_test_browser(p)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.set_content(fixture_html, wait_until="domcontentloaded")
        article = _find_target_article(page, TWEET_ID, 5_000)

        author, handle = _extract_user(article, username)
        text = _extract_text_from_dom(article)
        published_at = _extract_time(article)
        images = _extract_image_urls(article)

        assert author == "苏乐", author
        assert handle == "@ai_suxiaole", handle
        assert "MVP 测试正文" in text, text
        assert published_at == "2026-07-06T08:59:00.000Z", published_at
        assert len(images) == 11, len(images)
        assert all("name=orig" in url for url in images)

        # Simulate an X Article/long-form reader that has no tweetText node.
        article_body = (
            "长文标题\n"
            "这是第一段长文内容，用于验证 X Article 没有 tweetText 时仍然可以提取。\n"
            "这是第二段内容。文章可以包含很多图片、链接和格式化文字，因此 MVP 需要长文容器兜底。"
        )
        article.locator('[data-testid="tweetText"]').evaluate(
            "(node, bodyText) => { "
            "const root = node.closest('article'); node.remove(); "
            "const body = document.createElement('div'); "
            "body.setAttribute('data-testid', 'twitterArticleReadView'); "
            "body.innerText = bodyText; root.appendChild(body); }",
            article_body,
        )
        article_text = _extract_text_from_article_fallback(article, author, handle)
        assert "长文标题" in article_text, article_text
        assert "第二段内容" in article_text, article_text
        browser.close()

    output = ROOT / "tests" / "out"
    output.mkdir(exist_ok=True)
    md_path = output / "sample.md"
    data = TweetData(
        tweet_id=TWEET_ID,
        username=username,
        url=canonical,
        author=author,
        handle=handle,
        published_at=published_at,
        text=text,
        image_files=[output / "assets" / f"{TWEET_ID}_01.jpg"],
    )
    markdown = render_markdown(data, md_path, obsidian_wikilinks=False)
    assert "author: \"苏乐\"" in markdown
    assert "这是 MVP 测试正文" in markdown
    assert f"![](assets/{TWEET_ID}_01.jpg)" in markdown
    assert canonical in markdown
    md_path.write_text(markdown, encoding="utf-8")

    # Verify binary image download/write using a local HTTP server.
    class ImageHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.end_headers()
            self.wfile.write(b"\xff\xd8\xffFAKEJPEG\xff\xd9")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), ImageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            request = p.request.new_context()
            # Minimal adapter: download_images only needs context.request.get().
            class ContextAdapter:
                pass
            adapter = ContextAdapter()
            adapter.request = request
            download_data = TweetData(
                tweet_id=TWEET_ID,
                username=username,
                url=canonical,
                image_urls=[
                    f"http://127.0.0.1:{server.server_port}/1?format=jpg&name=orig",
                    f"http://127.0.0.1:{server.server_port}/2?format=jpg&name=orig",
                ],
            )
            download_dir = output / "download-assets"
            download_images(adapter, download_data, download_dir)
            assert len(download_data.image_files) == 2
            assert all(path.exists() and path.stat().st_size > 0 for path in download_data.image_files)
            request.dispose()
    finally:
        server.shutdown()
        server.server_close()

    print("PASS: URL normalization")
    print("PASS: target article selection by tweet id")
    print("PASS: author/handle/time/text extraction")
    print("PASS: 11 media images extracted and deduplicated")
    print("PASS: long-form/X Article fallback extraction")
    print("PASS: binary image download and local write")
    print("PASS: Markdown rendered with relative image path")
    print(f"OUTPUT: {md_path}")


if __name__ == "__main__":
    main()
