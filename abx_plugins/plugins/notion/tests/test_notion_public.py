# ci-environment: provider-public
"""Save a genuine public Notion page through the shared Chrome lifecycle."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

URL = "https://notion.notion.site/Notion-Cookie-Tables-c38abeb47f8e420a94ade9ac053d90fd"
HOOK = Path(__file__).resolve().parents[1] / "on_Snapshot__53_notion.js"


@pytest.fixture(scope="module")
def public_notion_page(tmp_path_factory, ensure_chrome_test_prereqs):
    # All three cases exercise the same public document, not navigation. Reuse
    # its real loaded page instead of downloading Notion's application again.
    with chrome_session(
        tmp_path_factory.mktemp("notion-public-page"),
        test_url=URL,
        timeout=60,
        env_overrides={"CHROME_RESOLUTION": "1440,600"},
    ) as (_, _, chrome, env):
        yield chrome, env


@pytest.mark.parametrize(
    ("pnpm_converter", "scrolled"),
    [(False, False), (True, False), (False, True)],
    ids=["default", "configured-pnpm", "scrolled-page"],
)
def test_public_page_html_and_markdown(
    public_notion_page,
    pnpm_converter,
    scrolled,
):
    assert HOOK.is_file(), "Notion capture hook is missing"
    chrome, page_env = public_notion_page
    env = page_env.copy()
    output = chrome.parent / "notion"
    assert not output.exists(), "Each case must produce fresh artifacts"
    if scrolled:
        scroll = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                r"""
const utils = require(process.argv[1]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  try {
    await page.bringToFront();
    await page.waitForFunction(() => document.querySelector('.notion-page-content')?.innerText.includes('These Cookie Tables provide additional information'), {polling:100});
    await page.evaluate(() => {
      let scroller = document.querySelector('.notion-page-content').parentElement;
      while (scroller && !(scroller.scrollHeight > scroller.clientHeight &&
        ['auto', 'scroll'].includes(getComputedStyle(scroller).overflowY))) scroller = scroller.parentElement;
      if (!scroller) throw new Error('Notion page has no scroll container');
      scroller.scrollTop = scroller.scrollHeight;
    });
    // The first jump mounts the last table, whose loaded rows increase the
    // scroll height. Scroll to its actual final row rather than the old height.
    const lastRow = await page.waitForSelector('::-p-text(MNTN Connected TV)');
    await lastRow.scrollIntoView();
    await lastRow.dispose();
    // Confirm the live public site's virtualizer actually removed earlier content.
    await page.waitForFunction(() => !document.querySelector('.notion-page-content [data-index="0"]'), {polling:100});
  } catch (error) {
    console.error('Notion scroll setup state', JSON.stringify(await page.evaluate(() => {
      const root = document.querySelector('.notion-page-content');
      const ancestors = [];
      for (let node = root; node; node = node.parentElement) {
        if (['auto', 'scroll'].includes(getComputedStyle(node).overflowY))
          ancestors.push({height: node.clientHeight, scrollHeight: node.scrollHeight, scrollTop: node.scrollTop});
      }
      return {url: location.href, readyState: document.readyState,
        viewport: [innerWidth, innerHeight], text: document.body.innerText.slice(0, 1200),
        title: document.title, htmlLength: document.documentElement.outerHTML.length,
        navigation: performance.getEntriesByType('navigation').map(entry => ({
          status: entry.responseStatus, bytes: entry.decodedBodySize, duration: entry.duration,
        })),
        resources: performance.getEntriesByType('resource').map(entry => ({
          path: new URL(entry.name).origin + new URL(entry.name).pathname,
          type: entry.initiatorType, status: entry.responseStatus,
          bytes: entry.decodedBodySize, duration: entry.duration,
        })),
        indexes: [...(root?.querySelectorAll('[data-index]') || [])].map(node => node.dataset.index),
        scrollContainers: ancestors};
    }).catch(diagnosticError => ({error: diagnosticError.message}))));
    throw error;
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
""",
                str(HOOK.parent.parent / "chrome/chrome_utils.js"),
                str(chrome),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        assert scroll.returncode == 0, scroll.stderr
    if pnpm_converter:
        # ArchiveBox supplies the actual installed .bin launcher as an
        # explicit binary override, rather than just its command name.
        converter = subprocess.run(
            [
                "abxpkg",
                "env",
                "--install",
                "--json",
                "--binproviders=pnpm",
                f"--deps-from={HOOK.parent.parent / 'defuddle/config.json'}:required_binaries",
            ],
            env={**env, "DEFUDDLE_BINARY": "defuddle"},
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert converter.returncode == 0, converter.stderr
        installed = json.loads(converter.stdout)
        # PNPM_HOME can belong to another dependency. NODE_PATH includes
        # each package root, so exercise the actual pnpm launcher.
        launcher = next(
            path
            for root in installed["NODE_PATH"].split(os.pathsep)
            if (path := Path(root) / ".bin/defuddle").is_file()
        )
        assert launcher.is_file()
        assert ".pnpm/defuddle@0.19.13" in launcher.read_text()
        env = {**env, "DEFUDDLE_BINARY": str(launcher)}
    result = subprocess.run(
        [str(HOOK), f"--url={URL}"],
        cwd=chrome.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=150,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    output = chrome.parent / "notion"
    manifest = json.loads((output / "downloads.json").read_text())
    assert manifest["title"] == "Notion Cookie Tables"
    files = {item["format"]: output / item["path"] for item in manifest["files"]}
    assert set(files) == {"html"}
    # Capture owns HTML only. Run the ordinary consumer separately and verify
    # the same complete document, including rows absent from the live DOM.
    defuddle_output = chrome.parent / "defuddle"
    assert not defuddle_output.exists()
    converted = subprocess.run(
        [
            str(HOOK.parent.parent / "defuddle/on_Snapshot__66_defuddle.py"),
            f"--url={URL}",
        ],
        cwd=chrome.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert converted.returncode == 0, converted.stderr
    conversion_record = parse_jsonl_output(converted.stdout)
    assert conversion_record and conversion_record["status"] == "succeeded", (
        converted.stdout
    )
    for item in manifest["files"]:
        data = (output / item["path"]).read_bytes()
        assert len(data) == item["size"] > 10000
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
    html = files["html"].read_text()
    markdown = (defuddle_output / "content.md").read_text()
    for text in (html, markdown):
        assert "Notion Cookie Tables" in text
        assert "These Cookie Tables provide additional information" in text
        assert "Strictly Necessary Cookies" in text
        assert "Marketing" in text
        assert "Authenticates your login." in text
        assert "Cloudflare" in text
        assert "Podscribe" in text
        assert "MNTN Connected TV" in text
        assert (
            "https://docs.aws.amazon.com/elasticloadbalancing/latest/application/sticky-sessions.html"
            in text
        )
    assert "<table" in html
    assert "| Cookie Name |" in markdown
    html_tables = re.findall(r"<table\b.*?</table>", html, re.DOTALL)
    markdown_tables = re.findall(
        r"^\| Cookie Name \|[^\n]+\n\| --- \|[^\n]+\n(?:\|[^\n]+\n)+",
        markdown,
        re.MULTILINE,
    )
    assert len(html_tables) == len(markdown_tables) == 4
    for html_table, markdown_table in zip(
        html_tables,
        markdown_tables,
        strict=True,
    ):
        rows = len(re.findall(r"<tr\b", html_table))
        # Header, separator, and every body row must remain contiguous.
        assert len(markdown_table.splitlines()) == rows + 1
    assert "|\n\n|" not in markdown
    assert "### Strictly Necessary Cookies" in markdown
    assert (
        "](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/sticky-sessions.html)"
        in markdown
    )
    output.rename(chrome.parent.parent / f"notion-{pnpm_converter}-{scrolled}")
    defuddle_output.rename(
        chrome.parent.parent / f"defuddle-{pnpm_converter}-{scrolled}",
    )


def test_product_page_returns_noresults(tmp_path, ensure_chrome_test_prereqs):
    url = "https://www.notion.com/product"
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        result = subprocess.run(
            [str(HOOK), f"--url={url}"],
            cwd=chrome.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record is not None, result.stdout
        assert record["status"] == "noresults", result.stdout
        assert not (chrome.parent / "notion").exists()


def test_login_page_returns_noresults_without_waiting_for_capture_timeout(
    tmp_path,
    ensure_chrome_test_prereqs,
):
    url = "https://app.notion.com/p/browserbase/Draft-Stagehand-v4-Launch-Blog-Post-38e3c11b6614803793c0d39ae629cea1"
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        login = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                r"""
const utils = require(process.argv[1]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  try {
    // Capture the foreground surface. Chrome can suspend painting a hidden
    // tab even after the missing-page text has appeared in its DOM.
    await page.bringToFront();
    // Notion presents a login wall or a missing-page notice when a
    // previously shared document is withdrawn. Verify the actual surface
    // independently of the hook, including its specific failure reason.
    const wall = await page.waitForFunction(() => {
      if (document.querySelector('.notion-page-content')) return false;
      if (document.querySelector('.notion-login')?.checkVisibility()) return 'login';
      if (document.body.innerText.includes("This page couldn’t be found") &&
          document.body.innerText.includes("You may not have access")) return 'missing';
      return false;
    });
    console.log(await wall.jsonValue());
    await page.screenshot({path: process.argv[3]});
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
""",
                str(HOOK.parent.parent / "chrome/chrome_utils.js"),
                str(chrome),
                str(tmp_path / "notion-login.png"),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        assert login.returncode == 0, login.stderr
        result = subprocess.run(
            [str(HOOK), f"--url={url}"],
            cwd=chrome.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        code, status, output = {
            "login": (0, "noresults", "Notion page requires login"),
            "missing": (1, "failed", "Notion page not found"),
        }[login.stdout.strip()]
        assert result.returncode == code, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == status, result.stdout
        assert record["output_str"] == output, result.stdout
        assert not (chrome.parent / "notion").exists()
