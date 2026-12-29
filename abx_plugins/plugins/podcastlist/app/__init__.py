MEDIA_FOLDER = {"name": "🎙️ Podcasts", "position": 3, "rules": {"viewer": "podcastlist"}}


# Use the same boundaries for page titles and filenames. A bare track
# number or "#" is common on albums, so require an explicit episode marker.
PODCAST_TITLE = r"(?:^|[^a-z])(?:podcasts?|(?:episode|ep)[ ._#-]*[0-9]+)(?:[^a-z]|$)"


def podcast_results(results, role_names):
    return results.filter(status="succeeded", plugin__in=("podcast_archiver", "ytdlp"))


def is_podcast(path):
    from django.db.models import BooleanField, Case, Q, Value, When
    from django.db.models.lookups import IRegex

    # Size and duration overlap for live sets and spoken word. Explicit
    # provider routes win over ambiguous titles (including a song called
    # "Podcast"). Leave mixed playlists to the individual file names.
    spotify = r"^https?://open\.spotify\.com/(?:intl-[^/]+/)?(?:embed/)?"
    return Case(
        When(plugin="podcast_archiver", then=Value(True)),
        When(snapshot__url__iregex=spotify + "(track|album)/", then=Value(False)),
        When(snapshot__url__iregex=spotify + "(episode|show)/", then=Value(True)),
        When(
            Q(
                snapshot__url__iregex=(
                    r"^https?://([^.\/]+\.)*(blubrry\.com|libsyn\.com|simplecast(audio)?\.com|podbean\.com|podtrac\.com|megaphone\.fm|buzzsprout\.com|"
                    r"overcast\.fm|pca\.st|pocketcasts\.com|acast\.com|fireside\.fm|transistor\.fm|anchor\.fm|selfhosted\.show|thewaroncars\.org)/"
                ),
            )
            | Q(snapshot__url__iregex=r"(^|[./_-])(podcasts?|episodes?)([./_?-]|$)")
            | Q(snapshot__title__iregex=PODCAST_TITLE),
            then=Value(True),
        ),
        # A single playlist can contain both songs and episodes.
        default=IRegex(path, Value(PODCAST_TITLE)),
        output_field=BooleanField(),
    )


FILETYPES = {
    "podcast": {
        "filter": podcast_results,
        "kind": "audio",
        "exclude_mimetype": "text/%",
        "match": is_podcast,
        # An episode can share a playlist with songs. Exclude just its
        # matching files without making the Music player depend on Podcasts.
        "exclude_from": ("music",),
    },
}
