"""Exercise the real agent wrapper with Chromium's native storage failures."""

import json
import os
import re
import subprocess

import pytest


pytestmark = pytest.mark.django_db(transaction=True)


def _server_log_summary(path):
    if not path.is_file():
        return {"log": "missing"}
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 128 * 1024))
            tail = stream.read(128 * 1024).decode("utf-8", errors="replace")
    except OSError:
        return {"log": "unreadable"}
    readiness = re.findall(
        r"OpenCode readiness state=(unavailable|unsecured) stage=(authenticated|anonymous) "
        r"detail=(ReadTimeout|ConnectTimeout|ConnectionError|[1-5][0-9]{2}) "
        r"elapsed_ms=([0-9]+) owned=(True|False)\b",
        tail,
    )
    transport = re.findall(
        r"^(httpx\.(?:ReadTimeout|ConnectTimeout|PoolTimeout|WriteTimeout|ConnectError|"
        r"ReadError|RemoteProtocolError))(?::|$)",
        tail,
        re.MULTILINE,
    )
    return {
        "readiness": readiness[-16:],
        "transportErrors": transport[-16:],
        "readinessRejected": tail.count(
            "The OpenCode listener did not pass the authenticated readiness check.",
        ),
        "workerStartsInTail": len(re.findall(r"Started server process \[\d+\]", tail)),
    }


def _server_failure_summary(data_dir):
    # The foreground command follows the worker log from EOF and can miss
    # startup or teardown lines. Neither raw log belongs in CI diagnostics.
    return "ArchiveBox Agent server: " + json.dumps(
        {
            "uvicorn": _server_log_summary(data_dir / "logs/worker_uvicorn.log"),
            "foreground": _server_log_summary(data_dir / "agent-browser-server.log"),
        },
    )


@pytest.mark.parametrize(
    "agent_server",
    [
        ("safe-onedomain-nojsreplay", False),
        ("safe-subdomains-fullreplay", True),
        ("danger-onedomain-fullreplay", False),
        ("auto", False),
        ("auto", True),
    ],
    indirect=True,
)
def test_agent_navigation_stays_inside_mount(agent_server, browser_runtime):
    server_url, data_dir, _ = agent_server
    filename = "proxy acceptance #é.txt"
    (data_dir / filename).write_text("Proxy file read: café", encoding="utf-8")
    script = r"""
const assert = require('node:assert/strict');
const puppeteer = require('puppeteer');
const config = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

async function classifyUnavailable(response) {
  // ArchiveBox's fixed optional-service response distinguishes a caught
  // exception from an upstream 503. Never copy response content into CI logs.
  const marker = 'AI service unavailable. See server logs.';
  const headers = response.headers();
  if (!/^text\/plain(?:;|$)/i.test(headers['content-type'] || '') ||
      headers['content-length'] !== String(Buffer.byteLength(marker))) return 'different-response';
  return await response.text() === marker ? 'archivebox-optional-service' : 'different-response';
}
(async () => {
  const browser = await puppeteer.launch({executablePath: config.chrome, headless: true, dumpio: true,
    // Preserve Chrome's own startup error when no DevTools endpoint appears;
    // Puppeteer's timeout alone cannot distinguish contention from a crash.
    dumpio: true,
    args: [...config.chromeArgs, '--no-sandbox']});
  const requestTimings = new Map();
  const sessionDocuments = new Map();
  const networkSends = new Map();
  const browserErrors = [];
  const milestones = {};
  const unavailableChecks = [];
  let page;
  try {
    page = await browser.newPage();
    const cdp = await page.createCDPSession();
    await cdp.send('Network.enable');
    // Puppeteer's request event can precede a network send. Keep only the
    // iframe document's state, with no URLs, credentials, or response bodies.
    const sessionDocumentPath = /^\/admin\/agent\/opencode\/server\/[^/]+\/session(?:\/ses_[A-Za-z0-9]+)?$/;
    cdp.on('Network.requestWillBeSent', ({requestId, request, redirectResponse, type}) => {
      if (type !== 'Document' || !sessionDocumentPath.test(new URL(request.url).pathname)) return;
      sessionDocuments.set(requestId, {redirectStatus: redirectResponse?.status});
    });
    cdp.on('Network.requestWillBeSentExtraInfo', ({requestId}) => {
      networkSends.set(requestId, (networkSends.get(requestId) || 0) + 1);
    });
    cdp.on('Network.responseReceived', ({requestId, response}) => {
      const entry = sessionDocuments.get(requestId);
      if (entry) Object.assign(entry, {status: response.status, reusedConnection: response.connectionReused});
    });
    cdp.on('Network.loadingFailed', ({requestId, errorText, canceled}) => {
      const entry = sessionDocuments.get(requestId);
      if (entry) Object.assign(entry, {error: /^net::ERR_[A-Z0-9_]+$/.test(errorText) ? errorText : undefined, canceled});
    });
    const escapedRequests = [];
    const agentRequests = [];
    page.on('request', request => {
      const url = new URL(request.url());
      requestTimings.set(request, {url: url.pathname, method: request.method(), started: performance.now()});
      if (url.pathname.startsWith('/admin/agent/opencode/')) agentRequests.push(url.pathname);
      if (request.frame()?.parentFrame() && url.origin === config.url &&
          !url.pathname.startsWith('/admin/agent/opencode/')) {
        escapedRequests.push(request.method() + ' ' + url.pathname);
      }
    });
    // Event streams receive headers without finishing; the two events are
    // needed to distinguish a pre-header stall from an open response body.
    page.on('response', response => {
      const timing = requestTimings.get(response.request());
      if (timing) Object.assign(timing, {status: response.status(), headersElapsed: performance.now() - timing.started});
    });
    page.on('requestfinished', request => {
      const timing = requestTimings.get(request);
      if (!timing) return;
      timing.elapsed = performance.now() - timing.started;
      if (timing.status === 503 && timing.url.startsWith('/admin/agent/opencode/')) {
        const response = request.response();
        if (response) unavailableChecks.push(
          classifyUnavailable(response).then(
            signature => { timing.unavailableSignature = signature; },
            () => { timing.unavailableSignature = 'body-unavailable'; },
          ),
        );
      }
    });
    page.on('requestfailed', request => {
      const timing = requestTimings.get(request);
      if (timing) Object.assign(timing, {error: request.failure(), elapsed: performance.now() - timing.started});
    });
    page.on('pageerror', error => browserErrors.push(String(error)));
    await page.setViewport({width: 1440, height: 900});
    await page.goto(config.url + '/admin/login/', {waitUntil: 'domcontentloaded'});
    await page.locator('#login-form input[name="username"]').fill('agent-browser-test');
    await page.locator('#login-form input[name="password"]').fill('test-password');
    await Promise.all([page.waitForNavigation({waitUntil: 'domcontentloaded'}),
      page.locator('#login-form input[type="submit"]').click()]);
    assert.equal((await page.goto(config.url + '/admin/agent', {waitUntil: 'load'})).status(), 200);
    // The welcome dialog must not start a hidden OpenCode app: its cold startup
    // and asset load compete with rendering the very dialog the user must read.
    assert.deepEqual(agentRequests, [], 'OpenCode started before the user dismissed its welcome dialog');
    await page.locator('::-p-aria(Start using Agent[role="button"])').click();
    const frame = await (await page.waitForSelector('iframe')).contentFrame();
    await frame.waitForSelector('a[href*="/session"]');
    const links = await frame.$$eval('a[href*="/session"]', nodes => nodes.map(node => node.getAttribute('href')));
    assert.ok(links.length, 'OpenCode must expose session navigation');
    for (const href of links) assert.ok(href.startsWith('/admin/agent/opencode/'), href);
    const initialSessionUrl = frame.url();
    // The draft editor can appear before OpenCode knows which agent will
    // handle Send. An early click leaves the text in place without a POST.
    const [agents] = await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname === '/admin/agent/opencode/agent'),
      frame.locator('::-p-aria(New session[role="button"])').click(),
    ]);
    assert.ok(agents.ok(), 'Draft agents: ' + agents.status());
    await agents.json();
    await frame.waitForFunction(previous => location.href !== previous, {}, initialSessionUrl);
    await frame.waitForSelector('[contenteditable="true"]');
    let navigation;
    for (const link of await frame.$$('a[href*="/session"]')) {
      if (await link.isVisible() && await link.evaluate(node => node.href) !== frame.url()) {
        navigation = link;
        break;
      }
    }
    assert.ok(navigation, 'A visible link must navigate to another session route');
    await navigation.click();
    await frame.waitForSelector('[contenteditable="true"]');
    assert.ok(new URL(frame.url()).pathname.startsWith('/admin/agent/opencode/'), frame.url());
    const sessionUrl = frame.url();
    assert.equal((await frame.goto(sessionUrl, {waitUntil: 'domcontentloaded'})).status(), 200);
    await frame.waitForSelector('[contenteditable="true"]');
    assert.ok(!(await frame.$eval('body', node => node.innerText)).includes('Something went wrong'));
    // Real JSON methods, encoded file paths, and both SSE subscriptions must
    // work on the admin origin in every routing mode, without installing or
    // authenticating a paid model provider during the test.
    const requests = await frame.evaluate(async filename => {
      const base = location.origin + '/admin/agent/opencode';
      const json = async (path, method = 'GET', body) => {
        const response = await fetch(base + path, {
          method, headers: {'Content-Type': 'application/json'},
          ...(body === undefined ? {} : {body: JSON.stringify(body)}),
        });
        if (!response.ok) throw new Error(method + ' ' + path + ': ' + response.status);
        if (!response.headers.get('Content-Type')?.includes('application/json')) {
          throw new Error('Non-JSON response: ' + path);
        }
        return response.json();
      };
      const providers = await json('/provider');
      const auth = await json('/provider/auth');
      const file = await json('/file/content?path=' + encodeURIComponent(filename));
      const session = await json('/session', 'POST', {title: 'Proxy request verification'});
      let renamed;
      try {
        renamed = await json('/session/' + session.id, 'PATCH', {title: 'Proxy: café & # symbols'});
        const readback = await json('/session/' + session.id);
        if (readback.title !== renamed.title) throw new Error('Session mutation was not persisted');
      } finally { await json('/session/' + session.id, 'DELETE'); }
      const streams = [];
      for (const path of ['/event', '/global/event']) {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 5000);
        try {
          const response = await fetch(base + path, {signal: controller.signal});
          if (!response.ok || !response.headers.get('Content-Type')?.includes('text/event-stream')) {
            throw new Error('Invalid event stream: ' + path);
          }
          const reader = response.body.getReader();
          const first = await reader.read();
          streams.push(new TextDecoder().decode(first.value));
          await reader.cancel();
        } finally { clearTimeout(timeout); controller.abort(); }
      }
      return {providers: providers.all.map(provider => provider.id), auth, file, renamed, streams};
    }, config.filename);
    for (const provider of ['openai', 'anthropic']) assert.ok(requests.providers.includes(provider), provider);
    assert.ok(requests.auth.openai.some(method => method.type === 'oauth'));
    assert.equal(requests.file.content, 'Proxy file read: café');
    assert.equal(requests.renamed.title, 'Proxy: café & # symbols');
    for (const event of requests.streams) assert.ok(event.includes('server.connected'), event);
    for (const provider of ['OpenAI', 'Anthropic']) {
      await frame.locator('[data-action="prompt-model"]').click();
      await frame.locator('::-p-aria(' + provider + '[role="button"])').click();
      if (provider === 'OpenAI') {
        const headless = await frame.waitForSelector('::-p-aria(ChatGPT Pro/Plus Headless[role="button"])');
        const browserLogin = await frame.waitForSelector('::-p-aria(ChatGPT Pro/Plus Browser[role="button"])');
        assert.ok(await headless.evaluate((node, other) =>
          Boolean(node.compareDocumentPosition(other) & Node.DOCUMENT_POSITION_FOLLOWING), browserLogin),
          'Device login should be first; browser login must remain available');
        await frame.locator('::-p-aria(API key Browser[role="button"])').click();
      }
      const input = await frame.waitForSelector('::-p-aria(' + provider + ' API key[role="textbox"])');
      assert.equal(await input.evaluate(node => node.value), '');
      await frame.waitForSelector('::-p-aria(Continue[role="button"])');
      await frame.locator('::-p-aria(Close[role="button"])').click();
    }
    // Submit a real shell command from a fresh draft. This exercises draft
    // promotion and the shell API without needing a paid model or API key.
    await frame.locator('::-p-aria(New session[role="button"])').click();
    await frame.waitForFunction(() => location.pathname.endsWith('/new-session'));
    await (await frame.waitForSelector('[contenteditable="true"]')).focus();
    const modifier = await page.evaluate(() => navigator.platform.includes('Mac') ? 'Meta' : 'Control');
    await page.keyboard.down(modifier);
    await page.keyboard.down('Shift');
    await page.keyboard.press('x');
    await page.keyboard.up('Shift');
    await page.keyboard.up(modifier);
    await page.keyboard.type('printf ABX_DRAFT_SHELL_OK');
    milestones.draftSendStarted = performance.now();
    // Wait for the shell request the browser already made. Polling an async
    // predicate queues more reads even while the previous one is unanswered.
    const [shellResponse] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'POST' &&
        /^\/admin\/agent\/opencode\/session\/ses_[^/]+\/shell$/.test(new URL(response.url()).pathname)),
      (async () => {
        await frame.locator('::-p-aria(Send[role="button"])').click();
        milestones.draftSendClicked = performance.now();
        await frame.waitForFunction(() => /\/session\/ses_/.test(location.pathname));
        milestones.draftPromoted = performance.now();
      })(),
    ]);
    assert.ok(shellResponse.ok(), 'Shell command: ' + shellResponse.status());
    await shellResponse.json();
    const shellSession = new URL(shellResponse.url()).pathname.split('/').at(-2);
    assert.equal(new URL(frame.url()).pathname.split('/').at(-1), shellSession);
    assert.ok(new URL(frame.url()).pathname.startsWith('/admin/agent/opencode/'), frame.url());
    const messages = await frame.evaluate(async sessionID => {
      const response = await fetch('/admin/agent/opencode/session/' + sessionID + '/message');
      if (!response.ok) throw new Error('Shell message readback: ' + response.status);
      return response.json();
    }, shellSession);
    assert.ok(messages.some(message => message.parts.some(part =>
      part.type === 'tool' && part.state.status === 'completed' &&
      part.state.output.trim() === 'ABX_DRAFT_SHELL_OK')), 'The shell output must be saved to the new session');
    // The tabbed layout's own route parser must recognize mounted sessions.
    // Otherwise Home incorrectly appears selected and clicking it does nothing.
    const shellSessionUrl = frame.url();
    const home = await frame.waitForSelector('[aria-label="Home"]');
    assert.equal(await home.evaluate(node => node.getAttribute('aria-pressed')), 'false');
    await home.click();
    await frame.waitForFunction(() => location.pathname.replace(/\/+$/, '') === '/admin/agent/opencode');
    assert.equal(await home.evaluate(node => node.getAttribute('aria-pressed')), 'true');
    await home.click();
    await frame.waitForFunction(expected => location.href === expected, {}, shellSessionUrl);
    // Exercise the actual public PTY API and native browser WebSocket. No
    // intercepted traffic or replacement server: this runs a real shell.
    const terminal = await frame.evaluate(async () => {
      const base = location.origin + '/admin/agent/opencode';
      const created = await fetch(base + '/pty', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({command: '/bin/sh', args: []}),
      });
      if (!created.ok) throw new Error('PTY create: ' + created.status);
      const pty = await created.json();
      try {
        const authorized = await fetch(base + '/pty/' + pty.id + '/connect-token', {
          method: 'POST', headers: {'x-opencode-ticket': '1'},
        });
        if (authorized.status !== 200) throw new Error('PTY ticket: ' + authorized.status);
        const {ticket} = await authorized.json();
        if (!ticket) throw new Error('PTY ticket missing');
        return await new Promise((resolve, reject) => {
          const url = new URL(base + '/pty/' + pty.id + '/connect');
          url.searchParams.set('ticket', ticket);
          url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
          const socket = new WebSocket(url);
          const timer = setTimeout(() => { socket.close(); reject(new Error('PTY output timed out')); }, 10000);
          let output = '';
          socket.onopen = () => socket.send("printf 'ABX_%s\\n' TERMINAL_OK\n");
          socket.onmessage = async event => {
            output += typeof event.data === 'string' ? event.data : await event.data.text();
            if (output.includes('ABX_TERMINAL_OK')) {
              clearTimeout(timer); socket.close(); resolve(output);
            }
          };
          socket.onerror = () => { clearTimeout(timer); reject(new Error('PTY WebSocket failed')); };
        });
      } finally { await fetch(base + '/pty/' + pty.id, {method: 'DELETE'}); }
    });
    assert.ok(terminal.includes('ABX_TERMINAL_OK'), terminal);
    assert.deepEqual(escapedRequests, [], 'OpenCode requests must stay inside its proxy mount');
    assert.equal((await page.goto(config.url + '/add/', {waitUntil: 'domcontentloaded'})).status(), 200);
    // A real click persists the dismissal: returning users load the Agent
    // directly, without another click or seeded browser preferences.
    assert.equal((await page.goto(config.url + '/admin/agent', {waitUntil: 'load'})).status(), 200);
    await page.waitForSelector('::-p-aria(Start using Agent[role="button"])', {hidden: true});
    const returningFrame = await (await page.waitForSelector('iframe[title="OpenCode Agent"]')).contentFrame();
    await returningFrame.waitForSelector('::-p-aria(New session[role="button"])');
    console.log('AGENT_NAVIGATION_OK');
  } catch (error) {
    const frames = await Promise.all((page?.frames() || []).map(async frame => ({
      url: frame.url(), body: await frame.$eval('body', node => node.innerText.slice(0, 4000)).catch(String),
    })));
    await Promise.all(unavailableChecks);
    const documents = [...sessionDocuments].map(([id, entry]) => ({
      ...entry, networkSends: networkSends.get(id) || 0,
    }));
    console.error(JSON.stringify({browserErrors, frames, milestones, sessionDocuments: documents, requests: [...requestTimings.values()]}));
    throw error;
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [str(browser_runtime["node_binary"]), "-e", script],
        input=json.dumps(
            {
                "chrome": str(browser_runtime["chrome_binary"]),
                "chromeArgs": browser_runtime["chrome_args"],
                "url": server_url,
                "filename": filename,
            },
        ),
        env={**os.environ, "NODE_PATH": browser_runtime["node_path"]},
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"{result.stderr or result.stdout}\n{_server_failure_summary(data_dir)}"
    )
    assert "AGENT_NAVIGATION_OK" in result.stdout
