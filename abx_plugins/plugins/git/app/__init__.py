"""Crawl scheduling for the snapshot hook."""


def can_start_early(url, plugins):
    return True


MEDIA_FOLDER = {
    "name": "👾 Developer",
    "position": 8,
    "rules": {
        "query": "plugins:git OR plugins:packageregistry OR domain:*.github.com,*.gitlab.com,*.bitbucket.org,*.pypi.org,*.npmjs.com",
    },
}
