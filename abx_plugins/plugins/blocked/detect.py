"""Identify the reason the main document was unavailable."""

import re
from http import HTTPStatus

ERROR_PHRASES = r"too many requests|service unavailable|bad gateway|gateway time-?out|internal server error"

# Match the title itself, optionally followed by a site name. Articles about
# CAPTCHAs, login security or Cloudflare are ordinary pages.
TITLES = {
    "Security check": (
        r"just a moment|attention required!?\s*\|\s*cloudflare|vercel security checkpoint",
        r"checking your (browser( before accessing)?|connection)|verifying your browser",
        r"checking if the site connection is secure|performing security verification",
        r"please complete the security check|please enable (js|javascript) and disable any ad blocker",
        r"human verification|security (check( required)?|verification)|making sure you are human",
        r"making sure you['’]re not a bot|are you (a )?human\??|bot verification",
        r"enable javascript and cookies to continue|(please )?verify (that )?you('re| are) (a )?(human|real user)",
        r"let['’]s confirm you are human|(bloomberg - )?are you a robot\??|captcha (check|challenge|verification|required|delivery)",
        r"robot check|pardon our interruption|(incapsula incident id(: [0-9-]+)?|sucuri website firewall)",
        r"(datadome|aws waf) captcha",
    ),
    "Access denied": (
        r"(sorry, )?you have been blocked|the request could not be satisfied",
        r"access (denied|blocked|to this page has been denied)|request (blocked|rejected)|blocked|forbidden",
    ),
    "Sign-in required": (
        r"log ?in|log into facebook|log in or sign up to view|authentication required|login required",
        r"sign in( to (continue|cern|your account)| or create an account)?",
    ),
    "Error page": (
        ERROR_PHRASES,
        r"(page |site |post |file )?not found|page (un|not )available|error: doi not found",
        r"error (400 \(bad request\)|404 \(not found\))!!1?",
        r"(http )?(error )?[45][0-9]{2}(:? ((page )?not found|forbidden|access denied|"
        + ERROR_PHRASES
        + r"))?",
    ),
}
# A query containing a login URL is not itself a redirect to a login page.
AUTH = re.compile(
    r"https?://[^?#\s]+/((log|sign)[-_]?in|signing|auth|authenticate|oauth2?|sso)([/;?#\s]|$)",
    re.I,
)


def detect(url, navigation, headers, title):
    # Only the final main response counts. Failed assets and earlier attempts
    # are common even when the document was eventually saved successfully.
    status = navigation.get("status") or headers.get("status")
    if type(status) is int and 400 <= status < 600:
        try:
            reason = HTTPStatus(status).phrase
        except ValueError:
            reason = "HTTP error"
        result = {"reason": reason, "status": status}
        if status == 429 or (status == 503 and navigation.get("retry_at")):
            result["retry_reason"] = reason
        return result

    final = navigation.get("finalUrl") or headers.get("final_url")
    if isinstance(final, str) and AUTH.match(final) and not AUTH.match(url):
        return {"reason": "Redirected to sign in"}

    for reason, patterns in TITLES.items():
        for pattern in patterns:
            if re.match(rf"(?:{pattern})[.…!]*(?:$|\s+[|•・·–—-]\s+)", title, re.I):
                return {"reason": reason, "title": title}

    error = str(navigation.get("error", ""))
    if "net::ERR_HTTP_RESPONSE_CODE_FAILURE" in error:
        return {"reason": "HTTP error"}
    # A rendered title can confirm that the challenge subsequently cleared.
    if not title and (
        navigation.get("challenge") == "unsolved"
        or "did not settle during challenge" in error
    ):
        return {"reason": "Security check"}
    return None
