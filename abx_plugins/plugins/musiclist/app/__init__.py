MEDIA_FOLDER = {"name": "🎵 Music", "position": 2, "rules": {"viewer": "musiclist"}}


def music_results(results, role_names):
    return results.filter(status="succeeded", plugin="ytdlp")


# Test the audio bytes alone. The snapshot can include a large video.
FILETYPES = {
    "music": {
        "filter": music_results,
        "kind": "audio",
        "exclude_mimetype": "text/%",
        "size_gt": 150_000,
    },
}
