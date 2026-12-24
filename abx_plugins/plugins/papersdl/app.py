"""Original BEFORE_QUEUE exclusions from api.0009."""

from abx_plugins.plugins.base.django import rule_id

EXCLUSIONS = {
    "citation-redirects": r"^https?://[^/?#]+/(?:servlet/linkout|action/getFTRLinkout)\?(?:[^#]*&)?[dD][oO][iI]=[^&#]+",
    "Google-Scholar-lookups": r"^https?://scholar\.google\.(?:com|co\.uk)/scholar_lookup\?(?:[^#]*&)?(?:doi|title|pmid)=[^&#]+",
}
RULE_IDS = {rule_id(f"🚫 Exclude-{label}") for label in EXCLUSIONS}
