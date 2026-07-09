#!/usr/bin/env python3
"""tweet2md - export one X/Twitter status to Markdown with local images.

MVP goals:
- Input: a single https://x.com/<user>/status/<id> URL (analytics suffix is tolerated)
- Extract: author, handle, datetime, tweet text, media images
- Output: portable Markdown + local image files
- Browser: Playwright Chromium with a persistent profile, or attach to a manually launched Chrome over CDP
- Diagnostics: screenshot + HTML are saved on extraction failure
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from urllib.request import urlopen

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Locator, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

STATUS_RE = re.compile(
    r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/(?P<user>[A-Za-z0-9_]+)/status/(?P<id>\d+)(?:/.*)?(?:\?.*)?$",
    re.IGNORECASE,
)
HANDLE_RE = re.compile(r"@[A-Za-z0-9_]+")
DEFAULT_OUTPUT_DIR = Path("/Users/anqi.liu/data/work/obsidian/tweets")
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_CHROME_PROFILE_DIR = Path.home() / ".tweet2md-chrome"


class Tweet2MdError(RuntimeError):
    """Expected user-facing error."""


@dataclass
class TweetData:
    tweet_id: str
    username: str
    url: str
    author: str = ""
    handle: str = ""
    published_at: str = ""
    text: str = ""
    title: str = ""
    image_urls: list[str] = field(default_factory=list)
    image_files: list[Path] = field(default_factory=list)
    image_files_by_key: dict[str, Path] = field(default_factory=dict)


def normalize_tweet_url(raw_url: str) -> tuple[str, str, str]:
    """Return canonical x.com status URL, username, tweet id."""
    raw_url = raw_url.strip()
    match = STATUS_RE.match(raw_url)
    if not match:
        raise Tweet2MdError(
            "只支持单条 X/Twitter 状态链接，例如："
            "https://x.com/username/status/1234567890"
        )
    username = match.group("user")
    tweet_id = match.group("id")
    return f"https://x.com/{username}/status/{tweet_id}", username, tweet_id


def _first_nonempty(values: Iterable[str]) -> str:
    for value in values:
        value = value.strip()
        if value:
            return value
    return ""


def _find_target_article(page: Page, tweet_id: str, timeout_ms: int) -> Locator:
    """Find the article whose timestamp link points to the requested status id."""
    selector = f'article:has(a[href*="/status/{tweet_id}"] time)'
    target = page.locator(selector).first
    try:
        target.wait_for(state="visible", timeout=timeout_ms)
        return target
    except PlaywrightTimeoutError:
        # Some X variants can delay the time element. Fall back to an article
        # containing any status link for this tweet id.
        fallback = page.locator(f'article:has(a[href*="/status/{tweet_id}"])').first
        try:
            fallback.wait_for(state="visible", timeout=5_000)
            return fallback
        except PlaywrightTimeoutError as exc:
            raise Tweet2MdError(
                "没有定位到目标推文。可能是 X 要求登录、页面被风控，或 DOM 已变化。"
            ) from exc


def _click_show_more(article: Locator) -> None:
    selectors = [
        '[data-testid="tweet-text-show-more-link"]',
        'text="Show more"',
        'text="显示更多"',
    ]
    for selector in selectors:
        locator = article.locator(selector).first
        try:
            if locator.count() and locator.is_visible(timeout=1_000):
                locator.click(timeout=2_000)
                return
        except Exception:
            # Expansion is a best-effort enhancement; extraction still continues.
            pass


def _extract_user(article: Locator, fallback_username: str) -> tuple[str, str]:
    user_name = article.locator('[data-testid="User-Name"]').first
    lines: list[str] = []
    if user_name.count():
        try:
            lines = [line.strip() for line in user_name.inner_text(timeout=5_000).splitlines()]
        except Exception:
            lines = []

    handle = _first_nonempty(line for line in lines if HANDLE_RE.fullmatch(line))
    if not handle:
        handle = f"@{fallback_username}"

    author = _first_nonempty(
        line
        for line in lines
        if line
        and not HANDLE_RE.fullmatch(line)
        and line not in {"·", "•"}
        and not line.startswith("http")
    )
    return author or fallback_username, handle


def _extract_time(article: Locator) -> str:
    time_locator = article.locator("time").first
    if not time_locator.count():
        return ""
    try:
        return (time_locator.get_attribute("datetime", timeout=5_000) or "").strip()
    except Exception:
        return ""


def _extract_visible_article_title(page: Page, tweet_id: str) -> str:
    """Extract the visible X Article title from the rendered page.

    The article body DOM and the large visible title are not always in the same
    X container.  In the real WorkBuddy page, the rich-body serializer saw the
    section heading ``一、任务管理`` and the intro subtitle, while the actual
    large title lived higher in the primary column.  Prefer the rendered title
    before deriving a title from body Markdown.

    The extractor is deliberately presentation-based rather than tied to one X
    CSS class: visible heading/text nodes are scored by font size, weight and
    vertical position.  Short X chrome labels and section headings are excluded.
    """
    try:
        candidates = page.evaluate(
            r"""tweetId => {
                const normalize = value => (value || '')
                    .replace(/\u00a0/g, ' ')
                    .replace(/\s+/g, ' ')
                    .trim();
                const meaningfulCount = value =>
                    (value.match(/[A-Za-z0-9\u4e00-\u9fff]/g) || []).length;
                const sectionRe = /^(?:[一二三四五六七八九十百]+、|\d{1,3}[.、])\s*\S+/;
                const ignored = new Set([
                    '文章', 'Post', 'Article', '查看', '查看引用', 'Show more',
                    '显示更多', 'Translate post', '翻译帖子'
                ]);

                const primary = document.querySelector('[data-testid="primaryColumn"]')
                    || document.querySelector('main')
                    || document.body;
                const targetArticle = [...document.querySelectorAll('article')].find(node =>
                    node.querySelector(`a[href*="/status/${tweetId}"]`)
                );
                const articleTop = targetArticle
                    ? targetArticle.getBoundingClientRect().top + window.scrollY
                    : null;

                const selectors = 'h1,h2,h3,[role="heading"],div,span';
                const nodes = [...primary.querySelectorAll(selectors)];
                const results = [];

                for (const el of nodes) {
                    const text = normalize(el.textContent || el.innerText || '');
                    if (!text || ignored.has(text) || sectionRe.test(text)) continue;
                    const meaningful = meaningfulCount(text);
                    if (meaningful < 8 || meaningful > 120) continue;
                    if (/^[·•\d.万千KMB\s]+(?:查看|Views?)$/i.test(text)) continue;
                    if (text.startsWith('目录 ·') || text.startsWith('用法：')) continue;

                    const rect = el.getBoundingClientRect();
                    const style = window.getComputedStyle(el);
                    const fontSize = Number.parseFloat(style.fontSize || '0');
                    const fontWeightRaw = Number.parseInt(style.fontWeight || '400', 10);
                    const fontWeight = Number.isFinite(fontWeightRaw) ? fontWeightRaw : 400;
                    const visible = rect.width > 0 && rect.height > 0
                        && style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && Number.parseFloat(style.opacity || '1') > 0;
                    if (!visible || fontSize < 20) continue;

                    const absoluteTop = rect.top + window.scrollY;
                    // X Article titles are in the opening part of the article page.
                    // Ignore deep body headings while keeping enough room for the
                    // cover image and engagement row above the title/body.
                    const openingLimit = articleTop === null
                        ? window.scrollY + 1800
                        : Math.max(articleTop + 1400, window.scrollY + 1800);
                    if (absoluteTop > openingLimit) continue;

                    // Avoid scoring React wrapper nodes when a child already owns
                    // exactly the same visible text. A multi-span title is kept
                    // because no individual child contains the whole title.
                    const duplicateChild = [...el.children].some(child =>
                        normalize(child.textContent || child.innerText || '') === text
                    );
                    if (duplicateChild) continue;

                    const semanticHeading = /^(H1|H2|H3)$/.test(el.tagName)
                        || el.getAttribute('role') === 'heading';
                    const h1Bonus = el.tagName === 'H1'
                        || el.getAttribute('aria-level') === '1' ? 700 : 0;
                    const semanticBonus = semanticHeading ? 300 : 0;
                    const positionPenalty = Math.max(absoluteTop - window.scrollY, 0) * 0.08;
                    const score = fontSize * 100
                        + Math.min(fontWeight, 900) * 0.08
                        + h1Bonus
                        + semanticBonus
                        + Math.min(meaningful, 80) * 0.5
                        - positionPenalty;
                    results.push({ text, score, fontSize, fontWeight, absoluteTop });
                }

                const bestByText = new Map();
                for (const item of results) {
                    const previous = bestByText.get(item.text);
                    if (!previous || item.score > previous.score) bestByText.set(item.text, item);
                }
                return [...bestByText.values()]
                    .sort((a, b) => b.score - a.score || a.absoluteTop - b.absoluteTop)
                    .slice(0, 20);
            }""",
            tweet_id,
        )
    except Exception:
        return ""

    if not candidates:
        return ""
    title = str(candidates[0].get("text", "")).strip()
    return _plain_markdown_text(title) if title else ""


def _extract_text_from_dom(article: Locator) -> str:
    text_locator = article.locator('[data-testid="tweetText"]').first
    if not text_locator.count():
        return ""
    try:
        return text_locator.inner_text(timeout=10_000).strip()
    except Exception:
        return ""


def _extract_text_from_article_fallback(article: Locator, author: str, handle: str) -> str:
    """Extract long-form/X Article content as Markdown while preserving structure.

    X long-form pages can expose rich content without a ``tweetText`` node.  The
    previous MVP used ``innerText`` and then tried to rebuild structure with
    regexes.  That loses code fences and turns a code-block language label such
    as ``text`` into ordinary body text.  This version serializes the live DOM
    into Markdown first, preserving headings, paragraphs, lists, blockquotes,
    links and ``pre/code`` blocks.
    """
    try:
        candidates: list[dict[str, object]] = article.evaluate(
            r"""root => {
                const candidateSelectors = [
                    '[data-testid="twitterArticleReadView"]',
                    '[data-testid*="article" i]',
                    '[role="article"]',
                    'div[lang]',
                    'div[dir="auto"]'
                ];

                const skipSelectors = [
                    '[data-testid="User-Name"]',
                    '[data-testid="reply"]',
                    '[data-testid="retweet"]',
                    '[data-testid="like"]',
                    '[data-testid="bookmark"]',
                    '[data-testid="caret"]',
                    '[data-testid="socialContext"]',
                    '[role="group"]',
                    'time', 'button', 'svg', 'video'
                ];

                const knownLanguages = new Set([
                    'text', 'txt', 'plain', 'plaintext', 'bash', 'sh', 'shell',
                    'zsh', 'python', 'py', 'javascript', 'js', 'typescript', 'ts',
                    'java', 'kotlin', 'go', 'rust', 'ruby', 'php', 'sql', 'json',
                    'yaml', 'yml', 'xml', 'html', 'css', 'scss', 'markdown', 'md',
                    'dockerfile', 'nginx', 'toml', 'ini', 'c', 'cpp', 'csharp'
                ]);

                const normalizeText = value => (value || '')
                    .replace(/\u00a0/g, ' ')
                    .replace(/\r\n?/g, '\n');

                function directText(node) {
                    return [...node.childNodes]
                        .filter(child => child.nodeType === Node.TEXT_NODE)
                        .map(child => normalizeText(child.textContent))
                        .join('')
                        .trim();
                }

                function detectLanguage(pre) {
                    const code = pre.querySelector('code');
                    const classText = `${pre.className || ''} ${code?.className || ''}`;
                    const classMatch = classText.match(/(?:language|lang)-([A-Za-z0-9_+#.-]+)/i);
                    if (classMatch) return classMatch[1].toLowerCase();

                    for (const attrName of ['data-language', 'data-lang', 'lang']) {
                        const value = pre.getAttribute(attrName) || code?.getAttribute(attrName);
                        if (value && /^[A-Za-z0-9_+#.-]{1,20}$/.test(value.trim())) {
                            return value.trim().toLowerCase();
                        }
                    }

                    // X Articles currently shows a small language label above code
                    // blocks (the screenshot for the target article shows "text").
                    let container = pre.parentElement;
                    for (let depth = 0; container && depth < 4; depth++, container = container.parentElement) {
                        if (container.querySelectorAll('pre').length !== 1) continue;
                        const possible = [...container.children]
                            .filter(child => child !== pre && !child.contains(pre))
                            .map(child => (child.innerText || child.textContent || '').trim().toLowerCase())
                            .filter(value => /^[A-Za-z0-9_+#.-]{1,20}$/.test(value));
                        const match = possible.find(value => knownLanguages.has(value));
                        if (match) return match;
                    }
                    return '';
                }

                const languageLabelNodes = new Set();
                for (const pre of root.querySelectorAll('pre')) {
                    let container = pre.parentElement;
                    for (let depth = 0; container && depth < 4; depth++, container = container.parentElement) {
                        if (container.querySelectorAll('pre').length !== 1) continue;
                        for (const child of container.children) {
                            if (child === pre || child.contains(pre)) continue;
                            const value = (child.innerText || child.textContent || '').trim().toLowerCase();
                            if (/^[A-Za-z0-9_+#.-]{1,20}$/.test(value) && knownLanguages.has(value)) {
                                languageLabelNodes.add(child);
                            }
                        }
                    }
                }

                function fenceFor(code) {
                    const runs = code.match(/`+/g) || [];
                    const longest = runs.reduce((max, run) => Math.max(max, run.length), 0);
                    return '`'.repeat(Math.max(3, longest + 1));
                }

                function childrenToMarkdown(node, state = {}) {
                    return [...node.childNodes].map(child => toMarkdown(child, state)).join('');
                }

                function toMarkdown(node, state = {}) {
                    if (node.nodeType === Node.TEXT_NODE) {
                        return normalizeText(node.textContent);
                    }
                    if (node.nodeType !== Node.ELEMENT_NODE) return '';
                    const el = node;

                    if (skipSelectors.some(selector => el.matches?.(selector))) return '';
                    if (languageLabelNodes.has(el)) return '';
                    if (el.getAttribute('aria-hidden') === 'true') return '';

                    const tag = el.tagName.toLowerCase();
                    if (tag === 'br') return '\n';

                    if (tag === 'img') {
                        const src = el.currentSrc || el.src || el.getAttribute('src') || '';
                        try {
                            const url = new URL(src, location.href);
                            if (url.hostname === 'pbs.twimg.com' && url.pathname.includes('/media/')) {
                                return `\n\n[[TWEET2MD_IMAGE:${url.pathname}]]\n\n`;
                            }
                        } catch (_) {}
                        return '';
                    }

                    if (tag === 'pre') {
                        const codeNode = el.querySelector('code');
                        const code = normalizeText(codeNode?.innerText || codeNode?.textContent || el.innerText || el.textContent || '')
                            .replace(/\n+$/, '');
                        const language = detectLanguage(el);
                        const fence = fenceFor(code);
                        return `\n\n${fence}${language}\n${code}\n${fence}\n\n`;
                    }

                    if (tag === 'code') {
                        if (el.closest('pre')) return '';
                        const code = normalizeText(el.innerText || el.textContent || '').trim();
                        if (!code) return '';
                        const delimiter = code.includes('`') ? '``' : '`';
                        return `${delimiter}${code}${delimiter}`;
                    }

                    if (/^h[1-6]$/.test(tag)) {
                        const level = Number(tag.slice(1));
                        const value = childrenToMarkdown(el, state).trim();
                        return value ? `\n\n${'#'.repeat(level)} ${value}\n\n` : '';
                    }

                    if (tag === 'p') {
                        const value = childrenToMarkdown(el, state).trim();
                        return value ? `\n\n${value}\n\n` : '';
                    }

                    if (tag === 'blockquote') {
                        const value = childrenToMarkdown(el, state).trim();
                        if (!value) return '';
                        return `\n\n${value.split('\n').map(line => `> ${line}`).join('\n')}\n\n`;
                    }

                    if (tag === 'a') {
                        const value = childrenToMarkdown(el, state).trim();
                        const href = el.href || el.getAttribute('href') || '';
                        if (!value) return '';

                        // X Articles wrap inline media in clickable anchors such as
                        // /<user>/article/<article_id>/media/<media_id>.  The child
                        // image has already been converted to a local-media placeholder.
                        // Do not turn it into [image](x.com/.../media/...), otherwise
                        // the remote X media URL leaks into the final Markdown.
                        if (value.includes('[[TWEET2MD_IMAGE:')) return value;

                        if (!href || href.startsWith('javascript:') || value === href) return value;
                        return `[${value}](${href})`;
                    }

                    if (tag === 'ul' || tag === 'ol') {
                        const items = [...el.children].filter(child => child.tagName?.toLowerCase() === 'li');
                        const start = tag === 'ol' ? Number(el.getAttribute('start') || '1') : 1;
                        const rendered = items.map((item, index) => {
                            const value = childrenToMarkdown(item, { ...state, insideListItem: true })
                                .replace(/\n{3,}/g, '\n\n')
                                .trim();
                            const marker = tag === 'ol' ? `${start + index}.` : '-';
                            const lines = value.split('\n');
                            return `${marker} ${lines[0]}${lines.slice(1).map(line => `\n   ${line}`).join('')}`;
                        }).filter(Boolean);
                        return rendered.length ? `\n\n${rendered.join('\n')}\n\n` : '';
                    }

                    if (tag === 'li') return childrenToMarkdown(el, state);

                    const value = childrenToMarkdown(el, state);
                    const display = getComputedStyle(el).display;
                    const blockLike = display === 'block' || display === 'flex' || display === 'grid' || display === 'list-item';
                    if (!blockLike || state.insideListItem) return value;

                    // Only add a boundary for block containers that carry direct
                    // text or multiple semantic children. This avoids a blank line
                    // for every nested React wrapper.
                    const semanticChildCount = [...el.children].filter(child =>
                        /^(P|PRE|BLOCKQUOTE|UL|OL|H[1-6])$/.test(child.tagName)
                    ).length;
                    if (directText(el) || semanticChildCount > 1) return `\n${value}\n`;
                    return value;
                }

                const nodes = [root];
                for (const selector of candidateSelectors) {
                    for (const node of root.querySelectorAll(selector)) nodes.push(node);
                }
                for (const pre of root.querySelectorAll('pre')) {
                    let parent = pre.parentElement;
                    for (let depth = 0; parent && depth < 4; depth++, parent = parent.parentElement) nodes.push(parent);
                }

                const unique = [...new Set(nodes)];
                return unique.map(node => {
                    let markdown = toMarkdown(node)
                        .replace(/[ \t]+\n/g, '\n')
                        .replace(/\n{3,}/g, '\n\n')
                        .trim();
                    const meaningful = (markdown.match(/[A-Za-z0-9\u4e00-\u9fff]/g) || []).length;
                    const codeBlocks = (markdown.match(/```/g) || []).length / 2;
                    const headings = (markdown.match(/^#{1,6}\s+/gm) || []).length;
                    const listItems = (markdown.match(/^\s*(?:[-*]|\d+\.)\s+/gm) || []).length;
                    const inlineImages = (markdown.match(/\[\[TWEET2MD_IMAGE:/g) || []).length;
                    return { markdown, meaningful, codeBlocks, headings, listItems, inlineImages };
                }).filter(item => item.meaningful >= 40 && item.markdown);
            }"""
        )
    except Exception:
        return ""

    ignored_exact = {
        author.strip(),
        handle.strip(),
        "Show more",
        "显示更多",
        "Translate post",
        "翻译帖子",
        "·",
    }

    cleaned_candidates: list[tuple[float, str]] = []
    for candidate in candidates:
        markdown = str(candidate.get("markdown", "")).strip()
        if not markdown:
            continue
        lines = [line for line in markdown.splitlines() if line.strip() not in ignored_exact]
        markdown = "\n".join(lines).strip()
        meaningful_chars = len(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]", markdown))
        if meaningful_chars < 40:
            continue
        structural_bonus = (
            float(candidate.get("codeBlocks", 0) or 0) * 120
            + float(candidate.get("headings", 0) or 0) * 15
            + float(candidate.get("listItems", 0) or 0) * 3
            + float(candidate.get("inlineImages", 0) or 0) * 30
        )
        cleaned_candidates.append((meaningful_chars + structural_bonus, markdown))

    if not cleaned_candidates:
        return ""
    return max(cleaned_candidates, key=lambda item: item[0])[1]

def _strip_tags(fragment: str) -> str:
    """Tiny HTML-to-text helper for X oEmbed fallback; avoids extra dependencies."""
    fragment = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.IGNORECASE)
    fragment = re.sub(r"</p\s*>", "\n", fragment, flags=re.IGNORECASE)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(fragment).strip()


def _extract_text_from_oembed(page: Page, url: str) -> str:
    """Best-effort fallback using X's publish oEmbed endpoint."""
    endpoint = "https://publish.twitter.com/oembed?" + urlencode(
        {"url": url, "omit_script": "true", "dnt": "true"}
    )
    try:
        response = page.request.get(endpoint, timeout=15_000)
        if not response.ok:
            return ""
        payload = response.json()
        embedded_html = payload.get("html", "")
        match = re.search(r"<p[^>]*>(.*?)</p>", embedded_html, flags=re.IGNORECASE | re.DOTALL)
        return _strip_tags(match.group(1)) if match else ""
    except Exception:
        return ""


def _normalize_text_for_markdown(text: str) -> str:
    """Normalize X/Article text into readable Markdown without site chrome.

    X long-form content can arrive as one flattened ``innerText`` string.  This
    keeps ordinary tweet text intact while recovering common Chinese section
    headings and ordered-list boundaries such as ``一、任务管理1. 创建任务2. ...``.
    It also removes a small set of X UI fragments that can leak into the reader
    container.
    """
    if not text:
        return ""

    text = html.unescape(text).replace("\u00a0", " ")
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    # Remove X metrics / quoted-post chrome that occasionally leaks into the
    # largest long-form container, e.g. ``·7.2万 查看查看引用``.
    text = re.sub(
        r"\s*[·•]\s*[\d.]+\s*(?:万|千|K|M)?\s*查看\s*查看引用\s*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\s*[·•]\s*[\d.]+\s*(?:K|M)?\s*Views?\s*View quote(?: post)?\s*$",
        "",
        text,
        flags=re.IGNORECASE,
    )

    # Recover section boundaries that were flattened by X's Article DOM.
    text = re.sub(r"(?<!\n)([一二三四五六七八九十百]+、)", r"\n\1", text)
    text = re.sub(r"(?<!\n)(往期精彩文章)", r"\n\1\n", text)

    # Recover ordered-list items.  The real target article exposes list items as
    # adjacent text in some DOM variants: ``1. 创建任务2. 拆解任务``.
    text = re.sub(
        r"(?<!\n)(?<!\d)(\d{1,3}\.\s+[A-Za-z\u4e00-\u9fff])",
        r"\n\1",
        text,
    )

    raw_lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    ignored_exact = {
        "查看",
        "查看引用",
        "Show more",
        "显示更多",
        "Translate post",
        "翻译帖子",
    }

    output: list[str] = []
    in_ordered_list = False

    def add_blank() -> None:
        if output and output[-1] != "":
            output.append("")

    for line in raw_lines:
        if not line or line in ignored_exact:
            if not in_ordered_list:
                add_blank()
            continue

        is_heading = bool(re.fullmatch(r"[一二三四五六七八九十百]+、.{1,40}", line))
        is_past_articles = line == "往期精彩文章"
        is_ordered_item = bool(re.match(r"^\d{1,3}\.\s+\S", line))

        if is_heading or is_past_articles:
            add_blank()
            output.append(f"## {line}")
            output.append("")
            in_ordered_list = False
            continue

        if is_ordered_item:
            # Keep consecutive Markdown list items adjacent; blank lines between
            # every item would turn them into separate lists in some renderers.
            output.append(line)
            in_ordered_list = True
            continue

        if in_ordered_list:
            add_blank()
            in_ordered_list = False
        elif output and output[-1] != "":
            output.append("")
        output.append(line)

    while output and output[-1] == "":
        output.pop()

    normalized = "\n".join(output)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()



def _cleanup_structured_markdown(text: str) -> str:
    """Clean Markdown already serialized from rich DOM without flattening code."""
    if not text:
        return ""

    text = html.unescape(text).replace("\u00a0", " ")
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    # Remove X metrics / quoted-post chrome that can leak into the outer article
    # candidate. Do this only outside fenced code blocks.
    parts = re.split(r"(`{3,}[^\n]*\n.*?\n`{3,})", text, flags=re.DOTALL)
    for index in range(0, len(parts), 2):
        part = parts[index]
        part = re.sub(
            r"\s*[·•]\s*[\d.]+\s*(?:万|千|K|M)?\s*查看\s*查看引用\s*$",
            "",
            part,
            flags=re.IGNORECASE,
        )
        part = re.sub(
            r"\s*[·•]\s*[\d.]+\s*(?:K|M)?\s*Views?\s*View quote(?: post)?\s*$",
            "",
            part,
            flags=re.IGNORECASE,
        )
        parts[index] = part

    text = "".join(parts)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

def _canonical_media_url(src: str) -> str:
    """Ask pbs.twimg.com for original image quality while preserving its format."""
    parsed = urlparse(src)
    query = parse_qs(parsed.query)
    query["name"] = ["orig"]
    normalized_query = urlencode({key: values[-1] for key, values in query.items()})
    return urlunparse(parsed._replace(query=normalized_query))


def _media_key(url: str) -> str:
    """Return a stable key shared by X DOM placeholders and downloaded media."""
    return urlparse(url).path


def _extract_image_urls(article: Locator) -> list[str]:
    image_locators = article.locator('img[src*="pbs.twimg.com/media/"]')
    urls: list[str] = []
    seen_media_keys: set[str] = set()

    # locator.all() does not auto-wait, but the target article has already been visible
    # and we allow X a short media hydration window before this function is called.
    for image in image_locators.all():
        try:
            src = image.get_attribute("src") or ""
        except Exception:
            continue
        if not src:
            continue
        media_key = _media_key(src)
        if media_key in seen_media_keys:
            continue
        seen_media_keys.add(media_key)
        urls.append(_canonical_media_url(src))
    return urls


def _raise_if_x_login_blocked(page: Page) -> None:
    """Detect X's generic login-risk page and provide an actionable error."""
    try:
        body_text = page.locator("body").inner_text(timeout=5_000)
    except Exception:
        return

    blocked_markers = (
        "抱歉，目前不允许你登录",
        "Sorry, we could not log you in at this time",
        "We cannot log you in at this time",
    )
    if any(marker in body_text for marker in blocked_markers):
        raise Tweet2MdError(
            "X 拒绝了当前自动化浏览器里的登录流程。不要继续在 Playwright Chromium 里反复登录；"
            "请手动启动带 remote-debugging-port 的 Google Chrome，先在该 Chrome 中登录 X，"
            "再用 --cdp http://127.0.0.1:9222 运行本脚本。"
        )


def extract_tweet(page: Page, url: str, username: str, tweet_id: str, timeout_ms: int) -> TweetData:
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    _raise_if_x_login_blocked(page)

    article = _find_target_article(page, tweet_id, timeout_ms)
    article.scroll_into_view_if_needed(timeout=5_000)
    _click_show_more(article)
    page.wait_for_timeout(1_500)  # media nodes often hydrate just after the article appears

    author, handle = _extract_user(article, username)
    text = _extract_text_from_dom(article)
    rich_markdown = False
    if not text:
        text = _extract_text_from_article_fallback(article, author, handle)
        rich_markdown = bool(text)
    if not text:
        text = _extract_text_from_oembed(page, url)

    text = (
        _cleanup_structured_markdown(text)
        if rich_markdown
        else _normalize_text_for_markdown(text)
    )
    visible_title = _extract_visible_article_title(page, tweet_id)
    markdown_title = _extract_title_from_markdown(text, fallback=f"{author} 的 X 推文")
    title = visible_title or markdown_title
    text = _strip_leading_title_heading(text, title)

    data = TweetData(
        tweet_id=tweet_id,
        username=username,
        url=url,
        author=author,
        handle=handle,
        published_at=_extract_time(article),
        text=text,
        title=title,
        image_urls=_extract_image_urls(article),
    )

    if not data.text:
        raise Tweet2MdError(
            "找到了目标推文，但正文为空。已尝试 tweetText、长文容器和 X oEmbed 三种正文来源。"
        )
    return data


def _guess_extension(url: str, content_type: str) -> str:
    query_format = parse_qs(urlparse(url).query).get("format", [""])[-1].lower()
    if query_format in {"jpg", "jpeg", "png", "webp", "gif"}:
        return ".jpg" if query_format == "jpeg" else f".{query_format}"

    content_type = content_type.lower().split(";", 1)[0].strip()
    return {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }.get(content_type, ".jpg")


def _is_image_payload(body: bytes, content_type: str) -> bool:
    """Reject HTML/login/error bodies accidentally returned for media URLs."""
    if not body:
        return False
    content_type = content_type.lower().split(";", 1)[0].strip()
    if content_type.startswith("image/"):
        return True
    return (
        body.startswith(b"\xff\xd8\xff")  # jpeg
        or body.startswith(b"\x89PNG\r\n\x1a\n")
        or body.startswith(b"GIF87a")
        or body.startswith(b"GIF89a")
        or (len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP")
    )


def _download_image_via_browser(context: BrowserContext, image_url: str) -> tuple[bytes, str] | None:
    """Fallback through the real browser network stack.

    This matters in CDP mode when Chrome can reach X through its own proxy/VPN
    setup but Playwright's APIRequestContext cannot reach pbs.twimg.com directly.
    """
    image_page: Page | None = None
    try:
        image_page = context.new_page()
        response = image_page.goto(image_url, wait_until="commit", timeout=30_000)
        if response is None or not response.ok:
            return None
        body = response.body()
        content_type = response.headers.get("content-type", "")
        if not _is_image_payload(body, content_type):
            return None
        return body, content_type
    except Exception:
        return None
    finally:
        if image_page is not None:
            try:
                image_page.close()
            except Exception:
                pass


def download_images(context: BrowserContext, data: TweetData, assets_dir: Path) -> None:
    assets_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[Path] = []
    downloaded_by_key: dict[str, Path] = {}

    for source_index, image_url in enumerate(data.image_urls, start=1):
        body: bytes | None = None
        content_type = ""
        attempted_url = image_url

        # First use the BrowserContext-associated request client. Playwright
        # documents that context.request shares the BrowserContext cookie jar.
        for candidate_url in (
            image_url,
            re.sub(r"([?&])name=orig(?:&|$)", r"\1name=large&", image_url).rstrip("&"),
        ):
            try:
                response = context.request.get(candidate_url, timeout=30_000)
                if not response.ok:
                    continue
                candidate_body = response.body()
                candidate_type = response.headers.get("content-type", "")
                if not _is_image_payload(candidate_body, candidate_type):
                    print(
                        f"[warn] 图片响应不是有效图片，改走浏览器下载: {candidate_url}",
                        file=sys.stderr,
                    )
                    continue
                body = candidate_body
                content_type = candidate_type
                attempted_url = candidate_url
                break
            except Exception as exc:
                print(
                    f"[warn] APIRequest 图片下载失败，准备走浏览器: {candidate_url} ({exc})",
                    file=sys.stderr,
                )

        if body is None:
            browser_result = _download_image_via_browser(context, image_url)
            if browser_result is not None:
                body, content_type = browser_result
                attempted_url = image_url

        if body is None:
            print(f"[warn] 图片最终下载失败 [{source_index}]: {image_url}", file=sys.stderr)
            continue

        extension = _guess_extension(attempted_url, content_type)
        # Each tweet owns its asset directory in v5, so short numeric names are
        # sufficient and keep the Obsidian tree readable.
        output_index = len(downloaded) + 1
        file_path = assets_dir / f"{output_index:02d}{extension}"
        try:
            file_path.write_bytes(body)
        except OSError as exc:
            print(f"[warn] 图片写入失败: {file_path} ({exc})", file=sys.stderr)
            continue

        if not file_path.exists() or file_path.stat().st_size == 0:
            print(f"[warn] 图片写入后校验失败: {file_path}", file=sys.stderr)
            continue

        downloaded.append(file_path)
        downloaded_by_key[_media_key(image_url)] = file_path
        print(f"[image {output_index:02d}] {file_path} ({file_path.stat().st_size} bytes)")

    data.image_files = downloaded
    data.image_files_by_key = downloaded_by_key


def _plain_markdown_text(value: str) -> str:
    """Return a filename/title friendly representation of a Markdown line."""
    value = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"[`*_~]", "", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


SECTION_TITLE_RE = re.compile(
    r"^(?:[一二三四五六七八九十百]+、|\d{1,3}[.、])\s*\S+"
)


def _looks_like_section_title(value: str) -> bool:
    return bool(SECTION_TITLE_RE.match(_plain_markdown_text(value)))


def _extract_title_from_markdown(text: str, fallback: str) -> str:
    """Extract the long-form X Article title from structured Markdown.

    Prefer the first H1 emitted by the rich-DOM serializer.  When X exposes a
    flattened text variant, fall back to the first meaningful non-list line.
    """
    if not text:
        return fallback

    in_fence = False
    plain_candidates: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue

        h1 = re.match(r"^#\s+(.+?)\s*$", line)
        if h1:
            title = _plain_markdown_text(h1.group(1))
            # X Article can expose a section H1 before the real visible article
            # title.  The user's real page produced ``# 一、任务管理`` first, so
            # section-like headings must not be promoted to the note title.
            if title and not _looks_like_section_title(title):
                return title
            continue

        if re.match(r"^#{2,6}\s+", line):
            continue
        if re.match(r"^(?:[-*+]\s+|\d{1,3}\.\s+|>\s*)", line):
            continue
        if line.startswith("[[TWEET2MD_IMAGE:"):
            continue
        if line in {"查看", "查看引用", "Show more", "显示更多"}:
            continue
        candidate = _plain_markdown_text(line)
        meaningful = len(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]", candidate))
        if (
            4 <= meaningful <= 120
            and not _looks_like_section_title(candidate)
            and not candidate.startswith(("用法：", "请根据", "目录 ·"))
        ):
            plain_candidates.append(candidate)

    return plain_candidates[0] if plain_candidates else fallback


def _strip_leading_title_heading(text: str, title: str) -> str:
    """Remove the promoted title near the start and fix leaked section H1 order."""
    lines = text.splitlines()
    in_fence = False
    meaningful_seen = 0
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not line:
            continue
        meaningful_seen += 1
        match = re.match(r"^#\s+(.+?)\s*$", line)
        candidate = _plain_markdown_text(match.group(1) if match else line)
        if candidate == title:
            del lines[index]
            break
        if meaningful_seen >= 12:
            break

    # The target X Article exposed ``# 一、任务管理`` at the very beginning and
    # then emitted the same section heading again at its correct location after
    # the intro.  Remove only that early duplicate.
    first_nonempty_index = next((i for i, value in enumerate(lines) if value.strip()), None)
    if first_nonempty_index is not None:
        first = lines[first_nonempty_index].strip()
        first_heading = re.match(r"^#\s+(.+?)\s*$", first)
        if first_heading and _looks_like_section_title(first_heading.group(1)):
            normalized_first = _plain_markdown_text(first_heading.group(1))
            repeated_later = any(
                _plain_markdown_text(match.group(1)) == normalized_first
                for value in lines[first_nonempty_index + 1 :]
                if (match := re.match(r"^#{1,6}\s+(.+?)\s*$", value.strip()))
            )
            if repeated_later:
                del lines[first_nonempty_index]

    return "\n".join(lines).strip()


def _truncate_utf8(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    encoded = encoded[:max_bytes]
    while encoded:
        try:
            return encoded.decode("utf-8").rstrip()
        except UnicodeDecodeError:
            encoded = encoded[:-1]
    return ""


def _safe_note_filename(title: str, tweet_id: str, max_bytes: int = 180) -> str:
    """Create a macOS/Obsidian friendly filename primarily based on article title."""
    name = html.unescape(title or "")
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "-", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = _truncate_utf8(name, max_bytes).strip(" .")
    return name or tweet_id


def _resolve_md_path(output_dir: Path, title: str, tweet_id: str) -> Path:
    """Use <article title>.md; append tweet id only on a true filename collision."""
    base = _safe_note_filename(title, tweet_id)
    candidate = output_dir / f"{base}.md"
    if not candidate.exists():
        return candidate
    try:
        existing = candidate.read_text(encoding="utf-8", errors="ignore")
        if re.search(rf'^tweet_id:\s*["\']?{re.escape(tweet_id)}["\']?\s*$', existing, re.MULTILINE):
            return candidate
    except OSError:
        pass
    return output_dir / f"{base}_{tweet_id}.md"


def _find_existing_note_by_tweet_id(output_dir: Path, tweet_id: str) -> Path | None:
    """Find an older note for the same tweet so a corrected title can rename it."""
    pattern = re.compile(
        rf'^tweet_id:\s*["\']?{re.escape(tweet_id)}["\']?\s*$',
        re.MULTILINE,
    )
    for candidate in output_dir.glob("*.md"):
        try:
            content = candidate.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if pattern.search(content):
            return candidate
    return None


def _format_local_time(iso_datetime: str) -> str:
    if not iso_datetime:
        return ""
    try:
        parsed = datetime.fromisoformat(iso_datetime.replace("Z", "+00:00"))
        return parsed.astimezone().isoformat(timespec="seconds")
    except ValueError:
        return iso_datetime


def _date_for_filename(iso_datetime: str) -> str:
    if not iso_datetime:
        return datetime.now(timezone.utc).date().isoformat()
    try:
        return datetime.fromisoformat(iso_datetime.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return datetime.now(timezone.utc).date().isoformat()


def _published_year_month(iso_datetime: str) -> tuple[str, str]:
    """Return local publication year/month for scalable Vault bucketing."""
    try:
        parsed = datetime.fromisoformat(iso_datetime.replace("Z", "+00:00"))
        local = parsed.astimezone()
    except (ValueError, AttributeError):
        local = datetime.now().astimezone()
    return f"{local.year:04d}", f"{local.month:02d}"


def _note_and_asset_dirs(output_root: Path, data: TweetData) -> tuple[Path, Path]:
    """Group notes by publication month and isolate each tweet's media files."""
    year, month = _published_year_month(data.published_at)
    note_dir = output_root / year / month
    assets_dir = note_dir / "_assets" / data.tweet_id
    return note_dir, assets_dir


def _yaml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


INLINE_IMAGE_RE = re.compile(r"\[\[TWEET2MD_IMAGE:(?P<key>/[^\]]+)\]\]")


def _image_embed(image_file: Path, md_path: Path, obsidian_wikilinks: bool) -> str:
    if obsidian_wikilinks:
        vault_root = _find_vault_root(md_path.parent)
        if vault_root is not None:
            vault_relative = image_file.relative_to(vault_root).as_posix()
            return f"![[{vault_relative}]]"
        return f"![[{image_file.name}]]"
    relative = image_file.relative_to(md_path.parent).as_posix()
    return f"![]({relative})"


def _render_body_with_inline_images(
    data: TweetData,
    md_path: Path,
    obsidian_wikilinks: bool,
) -> tuple[str, set[Path]]:
    """Replace DOM image placeholders exactly where images appeared in the article."""
    used: set[Path] = set()
    seen_keys: set[str] = set()
    def replace(match: re.Match[str]) -> str:
        key = match.group("key")
        if key in seen_keys:
            return ""
        seen_keys.add(key)
        image_file = data.image_files_by_key.get(key)
        if image_file is not None:
            used.add(image_file)
            return _image_embed(image_file, md_path, obsidian_wikilinks)
        # Never leak the remote pbs.twimg.com media URL into the note.
        # If a local image download failed, omit that image from Markdown and
        # rely on the terminal warning/debug artifacts for diagnosis.
        return ""

    body = INLINE_IMAGE_RE.sub(replace, data.text)

    # Defensive cleanup for DOM variants where X wraps Article media in an
    # anchor and a legacy/external extractor has already serialized that anchor
    # around the image placeholder.  Keep the local image embed, discard the
    # clickable X media-page URL.
    body = re.sub(
        r"\[(!\[\[[^\]]+\]\])\]\(https?://[^)]+\)",
        r"\1",
        body,
    )
    body = re.sub(
        r"\[(!\[[^\]]*\]\([^)]+\))\]\(https?://[^)]+\)",
        r"\1",
        body,
    )
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body, used


def render_markdown(data: TweetData, md_path: Path, obsidian_wikilinks: bool = False) -> str:
    title = data.title or _extract_title_from_markdown(
        data.text, fallback=f"{data.author} 的 X 推文"
    )
    body, inline_files = _render_body_with_inline_images(
        data, md_path, obsidian_wikilinks
    )
    lines = [
        "---",
        f"title: {_yaml_quote(title)}",
        f"author: {_yaml_quote(data.author)}",
        f"handle: {_yaml_quote(data.handle)}",
        f"date: {_yaml_quote(_format_local_time(data.published_at))}",
        f"source: {_yaml_quote(data.url)}",
        f"tweet_id: {_yaml_quote(data.tweet_id)}",
        "tags:",
        "  - x",
        "  - tweet",
        "---",
        "",
        f"# {title}",
        "",
        body,
        "",
    ]

    # Ordinary tweets often expose media as siblings of tweetText rather than as
    # nodes inside the rich content tree. Keep only genuinely unplaced media in
    # a fallback attachment section; X Article images stay inline at DOM order.
    orphan_images = [path for path in data.image_files if path not in inline_files]
    if orphan_images:
        lines.extend(["## 附件图片", ""])
        for image_file in orphan_images:
            lines.append(_image_embed(image_file, md_path, obsidian_wikilinks))
            lines.append("")

    lines.extend(["## Original Tweet", "", data.url, ""])
    return "\n".join(lines)


def save_diagnostics(page: Page, debug_dir: Path, tweet_id: str) -> None:
    debug_dir.mkdir(parents=True, exist_ok=True)
    try:
        page.screenshot(path=str(debug_dir / f"{tweet_id}_debug.png"), full_page=True)
    except Exception:
        pass
    try:
        (debug_dir / f"{tweet_id}_debug.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass


def _find_system_chromium() -> str | None:
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def launch_context(playwright, profile_dir: Path, headless: bool) -> BrowserContext:
    options = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        viewport={"width": 1440, "height": 1200},
        locale="zh-CN",
    )
    try:
        return playwright.chromium.launch_persistent_context(**options)
    except PlaywrightError as exc:
        if "Executable doesn't exist" not in str(exc):
            raise
        system_browser = _find_system_chromium()
        if not system_browser:
            raise Tweet2MdError(
                "Playwright 浏览器未安装。请执行: playwright install chromium"
            ) from exc
        print(f"[info] Playwright Chromium 未安装，改用系统浏览器: {system_browser}")
        return playwright.chromium.launch_persistent_context(
            executable_path=system_browser,
            **options,
        )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Export one X/Twitter status to Obsidian Markdown. "
            "The default usage is simply: python tweet2md.py <url>"
        )
    )
    parser.add_argument("url", help="X/Twitter status URL")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Markdown output root (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=DEFAULT_CHROME_PROFILE_DIR,
        help=f"Chrome profile directory (default: {DEFAULT_CHROME_PROFILE_DIR})",
    )
    parser.add_argument("--headless", action="store_true", help="Run browser headless when not using CDP")
    parser.add_argument(
        "--cdp",
        default=DEFAULT_CDP_URL,
        help=(
            "Chrome CDP endpoint. Defaults to http://127.0.0.1:9222. "
            "If the local endpoint is unavailable on macOS, tweet2md launches "
            "Google Chrome with the configured profile and waits for CDP."
        ),
    )
    parser.add_argument(
        "--no-cdp",
        action="store_true",
        help="Do not use/auto-start Chrome CDP; launch a Playwright browser context instead",
    )
    parser.add_argument(
        "--obsidian",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Use Obsidian ![[...]] image embeds (default: enabled)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Save full-page screenshot and HTML even when extraction succeeds",
    )
    parser.add_argument("--timeout", type=int, default=45, help="Navigation/extraction timeout in seconds")
    return parser


def _cdp_ready(cdp_url: str, timeout_seconds: float = 1.0) -> bool:
    version_url = cdp_url.rstrip("/") + "/json/version"
    try:
        with urlopen(version_url, timeout=timeout_seconds) as response:
            return 200 <= int(response.status) < 300
    except (OSError, URLError, ValueError):
        return False


def _auto_start_chrome_for_cdp(cdp_url: str, profile_dir: Path, timeout_seconds: int = 15) -> None:
    """Start a dedicated Google Chrome on macOS when local CDP is not ready."""
    if _cdp_ready(cdp_url):
        return

    parsed = urlparse(cdp_url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise Tweet2MdError(
            f"无法连接 Chrome CDP: {cdp_url}。非本地 CDP 地址不会自动启动浏览器。"
        )
    if sys.platform != "darwin":
        raise Tweet2MdError(
            f"无法连接 Chrome CDP: {cdp_url}。自动启动目前仅针对 macOS；请手动启动 Chrome。"
        )

    chrome_app = Path("/Applications/Google Chrome.app")
    if not chrome_app.exists():
        raise Tweet2MdError("没有找到 /Applications/Google Chrome.app，无法自动启动 CDP Chrome。")

    port = parsed.port or 9222
    profile_dir.mkdir(parents=True, exist_ok=True)
    print(f"[info] Chrome CDP 未运行，自动启动 Google Chrome: 127.0.0.1:{port}")
    try:
        subprocess.run(
            [
                "open", "-na", "Google Chrome", "--args",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile_dir}",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise Tweet2MdError(f"自动启动 Google Chrome 失败: {exc}") from exc

    deadline = time.monotonic() + max(timeout_seconds, 3)
    while time.monotonic() < deadline:
        if _cdp_ready(cdp_url):
            print(f"[info] Chrome CDP 已就绪: {cdp_url}")
            return
        time.sleep(0.25)

    raise Tweet2MdError(
        f"Google Chrome 已尝试启动，但 {cdp_url} 在 {timeout_seconds} 秒内未就绪。"
    )



def _find_vault_root(path: Path) -> Path | None:
    current = path.resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".obsidian").is_dir():
            return candidate
    return None

def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        url, username, tweet_id = normalize_tweet_url(args.url)
    except Tweet2MdError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2

    output_dir: Path = args.output.expanduser().resolve()
    debug_dir = output_dir / ".tweet2md-debug"
    profile_dir: Path = args.profile_dir.expanduser().resolve()
    timeout_ms = max(args.timeout, 5) * 1_000
    output_dir.mkdir(parents=True, exist_ok=True)

    if args.obsidian and _find_vault_root(output_dir) is None:
        print(
            "[warn] --obsidian 只会生成 Obsidian wikilink；当前 --output 不在可识别的 Vault 内。"
            "图片会下载到 output/YYYY/MM/_assets/<tweet_id>/，但 Obsidian 不会索引 Vault 外文件。",
            file=sys.stderr,
        )

    with sync_playwright() as playwright:
        context: BrowserContext | None = None
        page: Page | None = None
        attached_over_cdp = False
        cdp_browser = None
        try:
            if not args.no_cdp:
                _auto_start_chrome_for_cdp(
                    args.cdp, profile_dir, timeout_seconds=min(max(args.timeout, 5), 30)
                )
                print(f"[info] 连接 Chrome: {args.cdp}")
                try:
                    cdp_browser = playwright.chromium.connect_over_cdp(
                        args.cdp, timeout=timeout_ms
                    )
                except PlaywrightError as exc:
                    raise Tweet2MdError(
                        f"无法连接 Chrome CDP: {args.cdp}。"
                        "请确认 Google Chrome 正常运行，或使用 --no-cdp。"
                    ) from exc
                if not cdp_browser.contexts:
                    raise Tweet2MdError("已连接 Chrome，但没有可用的浏览器上下文。")
                context = cdp_browser.contexts[0]
                attached_over_cdp = True
            else:
                context = launch_context(playwright, profile_dir, args.headless)

            context.set_default_timeout(timeout_ms)
            page = context.new_page() if attached_over_cdp else (
                context.pages[0] if context.pages else context.new_page()
            )

            print(f"[1/4] 打开: {url}")
            data = extract_tweet(page, url, username, tweet_id, timeout_ms)
            note_dir, assets_dir = _note_and_asset_dirs(output_dir, data)
            note_dir.mkdir(parents=True, exist_ok=True)
            if args.debug:
                save_diagnostics(page, debug_dir, tweet_id)
                print(f"[debug] 已保存成功页 HTML/PNG 到: {debug_dir}")
            print(f"[2/4] 正文: {len(data.text)} 字符；发现图片: {len(data.image_urls)} 张")

            download_images(context, data, assets_dir)
            print(f"[3/4] 已下载图片: {len(data.image_files)} 张")

            previous_md_path = _find_existing_note_by_tweet_id(note_dir, tweet_id)
            md_path = _resolve_md_path(note_dir, data.title, tweet_id)
            print(f"[title] {data.title}")
            print(f"[folder] {note_dir}")
            markdown = render_markdown(data, md_path, obsidian_wikilinks=args.obsidian)
            md_path.write_text(markdown, encoding="utf-8")
            if previous_md_path is not None and previous_md_path != md_path:
                try:
                    previous_md_path.unlink()
                    print(f"[rename] 已移除旧标题文件: {previous_md_path.name}")
                except OSError as exc:
                    print(
                        f"[warn] 新文件已写入，但旧标题文件删除失败: {previous_md_path} ({exc})",
                        file=sys.stderr,
                    )
            print(f"[4/4] 完成: {md_path}")
            return 0
        except (Tweet2MdError, PlaywrightTimeoutError) as exc:
            if page is not None:
                save_diagnostics(page, debug_dir, tweet_id)
                print(f"[debug] 已保存诊断文件到: {debug_dir}", file=sys.stderr)
            print(f"[error] {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            if page is not None:
                save_diagnostics(page, debug_dir, tweet_id)
                print(f"[debug] 已保存诊断文件到: {debug_dir}", file=sys.stderr)
            print(f"[error] 未预期错误: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        finally:
            # In CDP mode Chrome is owned by the user. Disconnect by leaving the
            # Playwright scope; do not close the user's browser context/window.
            if context is not None and not attached_over_cdp:
                context.close()


if __name__ == "__main__":
    raise SystemExit(main())
