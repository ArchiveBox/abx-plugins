# ci-runner: hosted
# Suspending the real helper requires observing its lock before the eight-second
# deadline. On a busy shared disk the wrapper can still be starting at that point.
"""A real suspended helper must retain diagnostics at the hard deadline."""

import json
import re
import subprocess
import os
import signal
import sys
import time
from pathlib import Path

import pytest
import psutil

from websockets.sync.client import connect

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_session,
    fetch_devtools_targets,
)
from abx_plugins.plugins.singlefile.tests.test_singlefile import (
    CHROME_UTILS,
    SINGLEFILE_HELPER,
    SNAPSHOT_HOOK,
)


@pytest.mark.parametrize(
    "directory",
    [None, "", "relative/path", "/absolute/gallery-failure"],
)
def test_singlefile_timeline_requires_gallery_failure_capture(tmp_path, directory):
    check = r"""
import threading, time
from abx_plugins.plugins.singlefile.helper_process import TIMELINE_ENABLED, emit_timeline

if TIMELINE_ENABLED:
    emit_timeline("singlefile_wrapper_begin", time.monotonic_ns())
    # Wait here only to observe the diagnostic; production never joins it.
    for thread in threading.enumerate():
        if thread.name == "singlefile-timeline":
            thread.join(timeout=2)
            assert not thread.is_alive()
"""
    env = dict(os.environ)
    env.pop("SCREENSHOT_FAILURE_DIR", None)
    if directory is not None:
        env["SCREENSHOT_FAILURE_DIR"] = directory
    result = subprocess.run(
        [sys.executable, "-c", check],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [
        line for line in result.stderr.splitlines() if line.startswith("[timeline]")
    ]
    if sys.platform == "linux" and directory and directory.startswith("/"):
        assert len(lines) == 1 and re.fullmatch(
            r"\[timeline\] event=singlefile_wrapper_begin monotonic_ns=\d+",
            lines[0],
        )
    else:
        assert not lines


@pytest.mark.parametrize("stderr_state", ["open", "closed", "full-pipe"])
def test_singlefile_timeline_never_blocks_owned_helper_cleanup(tmp_path, stderr_state):
    # Run in a separate process so a closed or saturated OS stderr descriptor
    # cannot affect pytest. The child is a real process held open by stdin,
    # not a simulated extension or browser.
    check = r"""
import os, signal, subprocess, sys, threading, time
from abx_plugins.plugins.singlefile.helper_process import emit_timeline, wait_for_singlefile_helper

mode = sys.argv[1]
with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as helper:
    reader = threading.Thread(target=helper.stdout.read, daemon=True)
    reader.start()
    if mode == "closed":
        os.close(2)
    elif mode == "full-pipe":
        rfd, wfd = os.pipe()
        os.set_blocking(wfd, False)
        try:
            while True:
                os.write(wfd, b"x")
        except BlockingIOError:
            pass
        os.set_blocking(wfd, True)
        os.dup2(wfd, 2)
        os.close(wfd)
    # Exercise the same writer even on non-Linux, where the hook deliberately
    # does not add cross-runtime timeline events.
    emit_timeline("singlefile_wrapper_begin", time.monotonic_ns())
    try:
        wait_for_singlefile_helper(helper, reader, time.monotonic(), 0)
    except subprocess.TimeoutExpired as error:
        assert error.timeout == 0
    else:
        raise AssertionError("the timeout did not propagate")
    assert helper.returncode == -signal.SIGKILL
    try:
        os.waitpid(helper.pid, os.WNOHANG)
    except ChildProcessError:
        pass
    else:
        raise AssertionError("the helper was not reaped")
    if mode == "full-pipe":
        assert any(t.name == "singlefile-timeline" and t.daemon for t in threading.enumerate())
    elif mode == "open":
        # With a healthy sink, observe the actual writer rather than requiring
        # best-effort stderr delivery at immediate production process exit.
        for thread in threading.enumerate():
            if thread.name == "singlefile-timeline":
                thread.join(timeout=2)
                assert not thread.is_alive()
    print("timeout preserved; helper killed and reaped", flush=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", check, stderr_state],
        cwd=tmp_path,
        env={
            **os.environ,
            "SCREENSHOT_FAILURE_DIR": str(tmp_path / "failure"),
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "timeout preserved; helper killed and reaped"
    assert not (tmp_path / "failure").exists()
    assert str(tmp_path / "failure") not in result.stderr
    if stderr_state == "open":
        timeline = re.findall(
            r"^\[timeline\] event=(singlefile_wrapper_\w+) monotonic_ns=(\d+)$",
            result.stderr,
            re.MULTILINE,
        )
        stamps = {event: int(stamp) for event, stamp in timeline}
        expected = {"singlefile_wrapper_begin"}
        if sys.platform == "linux":
            expected.add("singlefile_wrapper_timeout")
        assert len(timeline) == len(expected) and set(stamps) == expected, result.stderr
        if sys.platform == "linux":
            assert (
                stamps["singlefile_wrapper_begin"]
                <= stamps["singlefile_wrapper_timeout"]
            )


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
@pytest.mark.parametrize(
    "termination",
    ["helper-deadline", "outer-kill", "renderer-crash", "document-reload"],
)
def test_singlefile_outer_timeout_keeps_browser_diagnostics(
    tmp_path,
    httpserver,
    singlefile_install_state,
    termination,
):
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><h1>Busy browser capture</h1>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    url = httpserver.url_for("/")
    state = singlefile_install_state
    with chrome_session(
        tmp_path,
        test_url=url,
        navigate=True,
        timeout=30,
        env_overrides={
            "ABXPKG_CHROMEWEBSTORE_ROOT": str(state["extensions_dir"].parent),
            "CHROMEWEBSTORE_EXTENSIONS_DIR": str(state["extensions_dir"]),
        },
    ) as (_, _, chrome, env):
        output = chrome.parent / "singlefile"
        output.mkdir()
        script = f"""
const chromeUtils = require({json.dumps(str(CHROME_UTILS))});
(async () => {{
  const {{ browser, page, extensions }} = await chromeUtils.connectToPage({{
    chromeSessionDir: {json.dumps(str(chrome))}, requireTargetId: true,
    waitForNavigationComplete: true,
  }});
  try {{
    const extension = chromeUtils.findExtensionMetadataByName(extensions, 'singlefile');
    const configPage = await chromeUtils.openExtensionPage(
      browser, `chrome-extension://${{extension.id}}/src/ui/pages/options.html`,
    );
    await configPage.evaluate(async (tabId) => {{
      const [result] = await chrome.scripting.executeScript({{
        target: {{tabId}}, func: () => chrome.runtime.sendMessage({{method:'bootstrap.init'}}),
      }});
      await chrome.runtime.sendMessage({{method:'config.updateProfile',
        profileName: result.result.options.profileName, profile:{{delayBeforeProcessing:30}}}});
    }}, (await configPage.evaluate(async (url) => (await chrome.tabs.query({{}})).find(tab=>tab.url===url).id, await page.url())));
    console.log(chromeUtils.resolveChromeLaunchOptions().CHROME_DOWNLOADS_DIR);
    await configPage.close();
  }} finally {{ await browser.disconnect(); }}
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        busy = subprocess.run(
            [env["NODE_BINARY"], "-e", script],
            cwd=output,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert busy.returncode == 0, busy.stderr
        lock = Path(busy.stdout.strip()) / ".singlefile.lock"
        with (
            (tmp_path / "hook.stderr.log").open("w") as stderr_log,
            subprocess.Popen(
                [str(SNAPSHOT_HOOK), f"--url={url}"],
                cwd=output,
                env={
                    **env,
                    "SINGLEFILE_TIMEOUT": "30"
                    if termination in {"renderer-crash", "document-reload"}
                    else "10",
                    "SCREENSHOT_FAILURE_DIR": str(tmp_path / "failure"),
                },
                stdout=subprocess.PIPE,
                stderr=stderr_log,
                text=True,
                start_new_session=True,
            ) as hook,
        ):
            deadline = time.monotonic() + 8
            if termination in {"renderer-crash", "document-reload"}:
                # Replace or crash the source document after the extension has
                # accepted the task. Its separate download observer stays alive.
                log = tmp_path / "hook.stderr.log"
                while (
                    "phase=profile-released" not in log.read_text()
                    and hook.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
                assert "phase=profile-released" in log.read_text(), log.read_text()
                # Page.crash never replies. The tab hook already monitors this
                # exact target before navigation and closes it on crash, so a
                # second Puppeteer observer can detach before seeing the error.
                target_id = (chrome / "target_id.txt").read_text().strip()
                cdp_url = (chrome / "cdp_url.txt").read_text().strip()
                target = next(
                    t for t in fetch_devtools_targets(cdp_url) if t["id"] == target_id
                )
                tab_log = chrome / "chrome_tab.stderr.log"
                with connect(
                    target["webSocketDebuggerUrl"],
                    open_timeout=5,
                    close_timeout=1,
                ) as client:
                    if termination == "document-reload":
                        client.send(json.dumps({"id": 1, "method": "Page.reload"}))
                        assert "result" in json.loads(client.recv(timeout=5))
                    else:
                        client.send(json.dumps({"id": 1, "method": "Page.crash"}))
                        deadline = time.monotonic() + 5
                        while (
                            "target_crash status=crashed " not in tab_log.read_text()
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.05)
                        assert "target_crash status=crashed " in tab_log.read_text(), (
                            tab_log.read_text()
                        )
                try:
                    stdout, _ = hook.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(hook.pid, signal.SIGKILL)
                    hook.communicate()
                    pytest.fail(
                        "SingleFile kept waiting for a download after losing the source document",
                    )
                assert hook.returncode == 1, stdout + log.read_text()
                expected = (
                    "crash" if termination == "renderer-crash" else "document replaced"
                )
                assert expected in log.read_text().lower(), log.read_text()
                assert not lock.exists()
                assert not (output / "singlefile.html").exists()
                return
            acquired = "[singlefile] phase=singlefile-lock elapsed_ms="
            # Exclusive creation makes the lock visible before its PID JSON is
            # written. The helper publishes this phase only after acquisition
            # finishes, so suspend it after that boundary, not file existence.
            while (
                acquired not in (tmp_path / "hook.stderr.log").read_text()
                and hook.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            assert acquired in (tmp_path / "hook.stderr.log").read_text(), (
                "Real SingleFile helper did not finish acquiring its download lock"
            )
            assert lock.exists(), (
                "Real SingleFile helper did not acquire its download lock"
            )
            helper_pid = json.loads(lock.read_text())["pid"]
            # Suspend the actual helper only after it has connected to Chrome
            # and acquired its own lock. Its subprocess deadline must kill it.
            os.kill(helper_pid, signal.SIGSTOP)
            if termination == "outer-kill":
                # The runner's deadline can precede the wrapper's helper deadline.
                # Require diagnostics while the real helper is still suspended,
                # then terminate its entire owned group just as the runner does.
                while time.monotonic() < deadline:
                    if (
                        "[singlefile] phase=extension"
                        in (tmp_path / "hook.stderr.log").read_text()
                    ):
                        break
                    time.sleep(0.05)
                os.killpg(hook.pid, signal.SIGKILL)
            cleanup_deadline = time.monotonic() + 15
            stdout, _ = hook.communicate(timeout=15)
            stderr = (tmp_path / "hook.stderr.log").read_text()
            result = subprocess.CompletedProcess(
                hook.args,
                hook.returncode,
                stdout,
                stderr,
            )
        if termination == "helper-deadline":
            with pytest.raises(ProcessLookupError):
                os.kill(helper_pid, 0)
            assert result.returncode == 1, result.stdout + result.stderr
            assert "Timed out after 10 seconds" in result.stderr
        else:
            assert result.returncode == -signal.SIGKILL
            # A killed descendant can briefly remain as an init-owned zombie;
            # it must never remain a live/suspended browser helper.
            try:
                psutil.Process(helper_pid).wait(
                    timeout=max(0, cleanup_deadline - time.monotonic()),
                )
            except psutil.NoSuchProcess:
                pass
        assert "[singlefile] phase=connect" in result.stderr, result.stderr
        assert "[singlefile] phase=extension" in result.stderr, result.stderr
        timeline = re.findall(
            r"^\[timeline\] event=(singlefile_wrapper_\w+) monotonic_ns=(\d+)$",
            result.stderr,
            re.MULTILINE,
        )
        if sys.platform == "linux":
            expected = ["singlefile_wrapper_begin"]
            if termination == "helper-deadline":
                expected.append("singlefile_wrapper_timeout")
            # The diagnostic writer intentionally never joins on process exit.
            stamps = {event: int(stamp) for event, stamp in timeline}
            assert len(stamps) == len(timeline) and stamps.keys() <= set(expected), (
                result.stderr
            )
            if termination == "helper-deadline":
                # The wrapper lived through the entire deadline after startup.
                assert "singlefile_wrapper_begin" in stamps, result.stderr
            times = [stamps[event] for event in expected if event in stamps]
            assert times == sorted(times) and all(
                stamp <= time.monotonic_ns() for stamp in times
            ), result.stderr
        else:
            assert not timeline, result.stderr
        assert not (output / "singlefile.html").exists()


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
@pytest.mark.parametrize(
    "failure",
    ["download-deadline", "protocol-timeout", "paused-target", "closed-helper"],
)
def test_singlefile_timeout_cancels_exact_tab_and_keeps_other_capture(
    tmp_path,
    httpserver,
    singlefile_install_state,
    failure,
):
    _check_singlefile_timeout_cleanup(
        tmp_path,
        httpserver,
        singlefile_install_state,
        failure,
    )


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_singlefile_deadline_survives_paused_renderer_clock(
    tmp_path,
    httpserver,
    singlefile_install_state,
):
    """Wall-clock cancellation must run even when Chrome's timer clock is paused."""
    _check_singlefile_timeout_cleanup(
        tmp_path,
        httpserver,
        singlefile_install_state,
        "paused-clock",
    )


def _check_singlefile_timeout_cleanup(
    tmp_path,
    httpserver,
    singlefile_install_state,
    failure,
):
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><h1>SingleFile cancellation preserves other tabs</h1>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    url = httpserver.url_for("/")
    state = singlefile_install_state
    with chrome_session(
        tmp_path,
        test_url=url,
        navigate=True,
        timeout=30,
        env_overrides={
            "ABXPKG_CHROMEWEBSTORE_ROOT": str(state["extensions_dir"].parent),
            "CHROMEWEBSTORE_EXTENSIONS_DIR": str(state["extensions_dir"]),
        },
    ) as (_, _, chrome, env):
        output = chrome.parent / "singlefile"
        output.mkdir()
        script = f"""
const cu=require({json.dumps(str(CHROME_UTILS))});
(async()=>{{
 const {{browser,page,extensions}}=await cu.connectToPage({{chromeSessionDir:{json.dumps(str(chrome))},requireTargetId:true,waitForNavigationComplete:true}});
 try {{
 const extension=cu.findExtensionMetadataByName(extensions,'singlefile');
 const mode=process.argv[1];
 const pausedClock={json.dumps(failure == "paused-clock")};
 if(pausedClock&&mode==='observe'){{
  for(const observer of (await browser.pages()).filter(candidate=>candidate.url()===`chrome-extension://${{extension.id}}/src/ui/pages/options.html`)){{
   const session=await observer.createCDPSession();
   await session.send('Emulation.setVirtualTimePolicy',{{policy:'advance'}});
   await observer.close();
  }}
 }}
 const helper=await cu.openExtensionPage(
  browser, `chrome-extension://${{extension.id}}/src/ui/pages/options.html`,
 );
 const url=await page.url();
 const info=()=>helper.evaluate(async()=>{{
  const response=await chrome.runtime.sendMessage({{method:'downloads.getInfo'}});
  return Array.isArray(response)?response:response.tasks;
 }});
 if(mode==='configure'||mode==='reset'){{
  await helper.evaluate(async({{url,delay}})=>{{
   const tab=(await chrome.tabs.query({{}})).find(tab=>tab.url===url);
   const [init]=await chrome.scripting.executeScript({{target:{{tabId:tab.id}},func:()=>chrome.runtime.sendMessage({{method:'bootstrap.init'}})}});
   await chrome.runtime.sendMessage({{method:'config.updateProfile',profileName:init.result.options.profileName,profile:{{delayBeforeProcessing:delay}}}});
  }},{{url,delay:mode==='configure'?30:0}});
 }}
 if(mode==='configure'){{
  // Start the independent capture before the owned seven-second deadline.
  const deadline=Date.now()+5000;
  const other=await browser.newPage();await other.goto(url+'?other');
  await other.bringToFront();
  await other.triggerExtensionAction((await browser.extensions()).get(extension.id));
  while(!(await info()).some(task=>task.url===url+'?other')){{
   if(Date.now()>deadline)throw new Error('SingleFile did not start the other capture');
   await new Promise(resolve=>setTimeout(resolve,50));
  }}
 }}
 if(mode==='other'||mode==='other-paused'){{
  const deadline=Date.now()+5000;
  while(!(await info()).some(task=>task.url===url)){{
   if(Date.now()>deadline)throw new Error('SingleFile did not start the owned capture');
   await new Promise(resolve=>setTimeout(resolve,50));
  }}
  const owned=(await info()).find(task=>task.url===url);
  if(!Number.isInteger(owned.id)||owned.id<0)throw new Error(`Invalid native task id: ${{owned.id}}`);
  if(mode==='other-paused'){{
   const observers=(await browser.pages()).filter(candidate=>candidate!==helper && candidate.url()===helper.url());
   if(observers.length!==1)throw new Error(`Expected one capture observer, got ${{observers.length}}: ${{JSON.stringify((await browser.pages()).map(candidate=>candidate.url()))}}`);
   const session=await observers[0].createCDPSession();
   await session.send('Emulation.setVirtualTimePolicy',{{policy:'pause'}});
  }}
 }}
 if(mode==='close-helper'){{
  const observers=(await browser.pages()).filter(candidate=>candidate!==helper && candidate.url()===helper.url());
  if(observers.length!==1)throw new Error(`Expected one capture observer, got ${{observers.length}}: ${{JSON.stringify((await browser.pages()).map(candidate=>candidate.url()))}}`);
  await observers[0].close();
 }}
 if(mode==='cancel-owned'){{
  await helper.evaluate(async(url)=>{{
   const response=await chrome.runtime.sendMessage({{method:'downloads.getInfo'}});
   const tasks=Array.isArray(response)?response:response.tasks;
   for(const task of tasks.filter(task=>task.url===url)){{
    await chrome.runtime.sendMessage({{method:'downloads.cancel',taskId:String(task.id)}});
   }}
  }},url);
 }}
 if(mode==='cleanup'){{
  await helper.evaluate(async(url)=>{{
   const tab=(await chrome.tabs.query({{}})).find(tab=>tab.url===url+'?other');
   await chrome.scripting.executeScript({{target:{{tabId:tab.id}},func:()=>chrome.runtime.sendMessage({{method:'downloads.cancel'}})}});
   await chrome.tabs.remove(tab.id);
  }},url);
 }}
 if(mode==='reset')await page.goto(url+'?next');
 console.log(JSON.stringify(await info()));
 if(mode!=='other-paused')await helper.close();
 }}finally{{await browser.disconnect()}}
}})().catch(e=>{{console.error(e);process.exit(1)}});
"""

        def control(mode):
            result = subprocess.run(
                [env["NODE_BINARY"], "-e", script, mode],
                cwd=output,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            return json.loads(result.stdout)

        initial_tasks = control("configure")
        assert [task["url"] for task in initial_tasks] == [url + "?other"]
        capture_command = [str(SNAPSHOT_HOOK), f"--url={url}"]
        if failure != "download-deadline":
            # Exercise a real CDP timeout before the extension's own deadline,
            # retaining the native delayed task and exact-tab cancellation.
            capture_script = f"""
const cu = require({json.dumps(str(CHROME_UTILS))});
const {{ saveSinglefileWithExtension }} = require({json.dumps(str(SINGLEFILE_HELPER))});
(async () => {{
 const {{browser,page,extensions}} = await cu.connectToPage({{
   chromeSessionDir:{json.dumps(str(chrome))}, requireTargetId:true,
   waitForNavigationComplete:true, timeoutMs:{5000 if failure == "protocol-timeout" else 30000},
 }});
 try {{
   const extension = cu.findExtensionMetadataByName(extensions, 'singlefile');
   extension.version = cu.loadExtensionManifest(extension.unpacked_path).version;
   const target = await cu.waitForExtensionTargetHandle(browser, extension.id, 5000);
   await cu.loadExtensionFromTarget([extension], target);
   await saveSinglefileWithExtension(page, extension, {{timeoutMs:{60000 if failure == "protocol-timeout" else 7000}}});
 }} finally {{ await browser.disconnect(); }}
}})().catch(error => {{ console.log(JSON.stringify({{name:error.name,message:error.message}})); console.error(error); process.exitCode=1; }});
"""
            capture_command = [env["NODE_BINARY"], "-e", capture_script]
        capture_started = time.monotonic()
        paused_target = None
        paused_marker = tmp_path / "target-paused"
        pause_script = ""
        if failure == "paused-target":
            pause_script = f"""
const cu=require({json.dumps(str(CHROME_UTILS))});
(async()=>{{
 const {{browser,page}}=await cu.connectToPage({{chromeSessionDir:{json.dumps(str(chrome))},requireTargetId:true,waitForNavigationComplete:true}});
 try {{
  const session=await page.createCDPSession();
  await session.send('Debugger.enable');
  const paused=new Promise(resolve=>session.once('Debugger.paused',resolve));
  await session.send('Debugger.pause');await paused;
  require('fs').writeFileSync({json.dumps(str(paused_marker))},'paused');
  await new Promise(resolve=>setTimeout(resolve,30000));
 }}finally{{await browser.disconnect();}}
}})().catch(error=>{{console.error(error);process.exitCode=1;}});
"""
        with subprocess.Popen(
            capture_command,
            cwd=output,
            env={
                **env,
                "SINGLEFILE_TIMEOUT": "20",
                "SCREENSHOT_FAILURE_DIR": str(tmp_path / "failure"),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as hook:
            tasks = control("other-paused" if failure == "paused-clock" else "other")
            assert sorted(task["url"] for task in tasks) == [url, url + "?other"]
            # SingleFile 1.36 starts IDs at zero; 1.37 starts at one. Track
            # native task identity rather than depending on its counter seed.
            owned_task, other_task = (
                next(task for task in tasks if task["url"] == target)
                for target in (url, url + "?other")
            )
            assert owned_task["id"] != other_task["id"]
            try:
                if failure == "closed-helper":
                    control("close-helper")
                if failure == "paused-target":
                    paused_target = subprocess.Popen(
                        [env["NODE_BINARY"], "-e", pause_script],
                        cwd=output,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    pause_deadline = time.monotonic() + 5
                    while (
                        not paused_marker.exists() and time.monotonic() < pause_deadline
                    ):
                        time.sleep(0.05)
                    assert paused_marker.exists(), "Native target did not pause"
                stdout, stderr = hook.communicate(timeout=25)
                if paused_target is not None:
                    remaining = control("observe")
                    assert [task["url"] for task in remaining] == [url + "?other"], (
                        remaining
                    )
            finally:
                if paused_target is not None:
                    paused_target.terminate()
                    paused_target.communicate(timeout=5)
        if failure == "paused-clock":
            # Seven seconds for capture plus the existing ten-second cleanup reserve.
            assert time.monotonic() - capture_started < 17, stderr
        assert hook.returncode == 1, stdout + stderr
        expected_error = (
            "did not complete within"
            if failure != "protocol-timeout"
            else "Runtime.callFunctionOn timed out"
        )
        if failure == "closed-helper":
            # Closing the real observer rejects its pending CDP evaluation. The
            # profile is already restored once the native task is registered;
            # cleanup must preserve the original observer-loss exception.
            error = json.loads(stdout)
            assert error["name"] == "TargetCloseError", error
            assert "Runtime.callFunctionOn" in error["message"], error
            assert "Target closed" in error["message"], error
            assert "phase=profile-released" in stderr, stderr
            assert "SingleFile profile restoration failed:" not in stderr, stderr
            # Cancellation cannot execute through the closed observer. Cancel
            # the retained real task explicitly before checking the other tab.
            assert sorted(task["url"] for task in control("observe")) == [
                url,
                url + "?other",
            ]
            control("cancel-owned")
        else:
            assert expected_error in stderr, stderr
        if failure == "download-deadline":
            assert "chrome_utils.js:" in stderr, stderr
            markers = re.findall(
                r"^\[timeline\] event=(singlefile_\w+) monotonic_ns=(\d+)$",
                stderr,
                re.MULTILINE,
            )
            if sys.platform == "linux":
                stamps = {event: int(stamp) for event, stamp in markers}
                assert len(stamps) == len(markers), stderr
                lower = int(capture_started * 1_000_000_000)
                assert (
                    lower
                    <= stamps.get("singlefile_wrapper_begin", lower)
                    <= stamps["singlefile_capture_begin"]
                    <= stamps["singlefile_download_timeout"]
                    <= time.monotonic_ns()
                ), stderr
            else:
                assert not markers, stderr
            phases = [
                "phase=helper-navigation started",
                "phase=helper-profile started",
                "phase=helper-bindings started",
                "phase=capture started",
            ]
            positions = [stderr.index(phase) for phase in phases]
            assert positions == sorted(positions), stderr
        remaining = control("observe")
        assert [task["url"] for task in remaining] == [url + "?other"], remaining
        assert remaining[0]["id"] == other_task["id"]
        assert remaining[0]["tabId"] == other_task["tabId"]
        assert remaining[0]["status"] == "processing"
        assert not (output / "singlefile.html").exists()
        assert control("cleanup") == []
        if failure == "paused-clock":
            # CDP virtual time cannot return to the real clock in this renderer.
            # The unmodified real-clock cases below verify the next capture.
            return
        assert control("reset") == []
        result = subprocess.run(
            [str(SNAPSHOT_HOOK), f"--url={url}?next"],
            cwd=output,
            env={**env, "SINGLEFILE_TIMEOUT": "20"},
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        saved = (output / "singlefile.html").read_text()
        assert "SingleFile cancellation preserves other tabs" in saved
        assert f"url: {url}?next" in saved
        assert control("observe") == []
