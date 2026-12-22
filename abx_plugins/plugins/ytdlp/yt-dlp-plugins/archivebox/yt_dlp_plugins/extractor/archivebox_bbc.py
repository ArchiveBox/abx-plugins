"""Let the generic extractor check BBC news articles without a playlist."""

from urllib.parse import urlsplit

from yt_dlp.extractor.bbc import BBCIE as UpstreamBBCIE  # pyright: ignore[reportMissingImports]  # ty: ignore[unresolved-import]
from yt_dlp.utils import RegexNotFoundError  # pyright: ignore[reportMissingImports]  # ty: ignore[unresolved-import]


class BBCIE(UpstreamBBCIE, plugin_name="archivebox"):  # pyright: ignore[reportGeneralTypeIssues, reportCallIssue]
    def _real_extract(self, url):
        try:
            return super()._real_extract(url)
        except RegexNotFoundError as error:
            # BBCIE's final legacy playlist lookup is mandatory even for text
            # articles. Keep native BBC media extraction first, then let yt-dlp
            # check HTML5 media and third-party embeds before reporting no media.
            article = urlsplit(url).path.startswith("/news/articles/")
            if not article or not str(error).startswith(
                "Unable to extract playlist data",
            ):
                raise
            return self.url_result(url, ie="Generic")
