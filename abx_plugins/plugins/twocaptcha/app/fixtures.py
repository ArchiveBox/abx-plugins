"""Initial CAPTURE_COMPLETED rules for the 2Captcha observer."""

import json

from abx_plugins.plugins.base.django import rule_id

SEEN = r"(^|[^0-9])[1-9][0-9]* captchas? (detected|solved)"
SOLVED = r"(^|[^0-9])[1-9][0-9]* captchas? solved"
# Only the extension's solver error state reports upstream failures. A failed
# observer, HTTP error, navigation timeout or crashed tab is inconclusive.
MARKER = "2Captcha extension failed: "
FAILURE = (
    MARKER
    + r"([^;\r\n]+; )*(ERROR_ZERO_BALANCE|ERROR_CAPTCHA_UNSOLVABLE|ERROR_WRONG_GOOGLEKEY|"
    r"ERROR_SITEKEY|ERROR_NO_SLOT_AVAILABLE|ERROR_RECAPTCHA_TIMEOUT|ERROR_TASK_TIMEOUT|"
    r"ERROR_CAPTCHA_TIMEOUT|ERROR_BAD_DUPLICATES|EXPIRED|TIMEOUT|TIMED_OUT|"
    r"[Ss]olve timed out|[Ss]olving timed out|[Tt]imed out)(;|\s|$)"
)


def search(**patterns):
    # Progress can record a success before a different widget fails. Preserve
    # both outcomes even if only the final error made it to output_str.
    return " OR\n".join(
        f"archiveresult__twocaptcha__{field}__regex:{json.dumps(pattern)}"
        for field, pattern in patterns.items()
    )


QUERIES = {
    "captcha": search(
        output_str=SEEN + "|" + MARKER,
        process__stdout=SEEN,
        process__stderr=MARKER,
    ),
    "captcha-solved": search(output_str=SOLVED, process__stdout=SOLVED),
    "captcha-failed": search(output_str=FAILURE, process__stderr=FAILURE),
}

TAG_RULES = {
    rule_id(f"🏷️ Tag-{tag}-snapshots"): {
        "name": f"🏷️ Tag-{tag}-snapshots",
        "ref": "archivebox.core.models.Snapshot",
        "signal": "CAPTURE_COMPLETED",
        "enabled": True,
        "actions": [
            {"type": "search", "query": query},
            {"type": "add_tags", "add_tags": tag},
        ],
    }
    for tag, query in QUERIES.items()
}
