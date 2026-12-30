import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from abx_plugins.plugins.base.django import rule_id

# Apply the same discovery policy on every marketplace the hook supports.
urls = json.loads(Path(__file__).parents[1].joinpath("config.json").read_bytes())[
    "urls"
]
hosts = (
    "(?:"
    + "|".join(re.escape(urlsplit(url).netloc.removeprefix("*.")) for url in urls)
    + ")"
)

# Keep ad clicks and recommendations separate. A product reached through a
# recommendation may be the only link to it, even with no ads on the page.
EXCLUSIONS = {
    "Amazon-ads": rf"^https?://(?:(?:www\.)?{hosts}/sspa/click(?:[?#]|$)|aax-[\w-]+\.{hosts}/x/c/|sponsored-ads\.{hosts}/clk[/?])",
    "Amazon-recommendations": (
        rf"^https?://(?:www\.)?{hosts}/(?:[^/?#]+/)?(?:dp|gp/product)/[A-Z0-9]{{10}}"
        r"(?:/ref=(?:pd_|emc_)|(?:/ref=[^/?#]*)?/?\?(?:[^#]*&)?(?:pd_rd_[a-z]+|pf_rd_[a-z]+)=)"
    ),
}
RULE_IDS = {rule_id(f"🚫 Exclude-{label}") for label in EXCLUSIONS}
