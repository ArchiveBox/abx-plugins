"""Original BEFORE_QUEUE exclusions from api.0009."""

from abx_plugins.plugins.base.django import rule_id

EXCLUSIONS = {
    "GitHub-Actions-job-logs": r"^https?://github\.com/[^/?#]+/[^/?#]+/actions/runs/[0-9]+/job/[0-9]+\b",
    "GitHub-comparisons": r"^https?://github\.com/[^/?#]+/[^/?#]+/compare/[^?#]+\.\.\.[^?#]+",
}
RULE_IDS = {rule_id(f"🚫 Exclude-{label}") for label in EXCLUSIONS}
