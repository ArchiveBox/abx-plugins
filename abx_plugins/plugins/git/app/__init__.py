"""Crawl scheduling for the snapshot hook."""

from .fixtures import PK

RULE_IDS = {PK}


def can_start_early(url, plugins):
    return True


MEDIA_FOLDER = {
    "name": "👾 Developer",
    "position": 8,
    "rules": {
        "query": "plugins:git OR plugins:packageregistry OR domain:*.github.com,*.gitlab.com,*.bitbucket.org,*.pypi.org,*.npmjs.com",
    },
}
