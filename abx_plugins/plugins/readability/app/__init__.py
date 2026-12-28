# Keep the initial searches editable like any other saved search. A wildcard
# includes the apex and its subdomains, without matching lookalike hostnames.
NEWS = """
apnews.com reuters.com afp.com bbc.com bbc.co.uk cnn.com npr.org pbs.org cbsnews.com nbcnews.com
abcnews.go.com foxnews.com cnbc.com washingtonpost.com nytimes.com wsj.com bloomberg.com ft.com economist.com theguardian.com
theatlantic.com theintercept.com time.com politico.com axios.com vox.com slate.com propublica.org forbes.com fortune.com
usatoday.com latimes.com bostonglobe.com sfchronicle.com chicagotribune.com seattletimes.com miamiherald.com denverpost.com nypost.com thehill.com
aljazeera.com dw.com france24.com euronews.com independent.co.uk telegraph.co.uk sky.com irishtimes.com spiegel.de lemonde.fr
lefigaro.fr elpais.com corriere.it repubblica.it faz.net sueddeutsche.de nzz.ch svt.se nrk.no yle.fi
cbc.ca ctvnews.ca theglobeandmail.com thestar.com abc.net.au smh.com.au theage.com.au rnz.co.nz nzherald.co.nz scmp.com
japantimes.co.jp nhk.or.jp nikkei.com straitstimes.com channelnewsasia.com thehindu.com indianexpress.com ndtv.com hindustantimes.com dawn.com
news24.com dailymaverick.co.za nation.africa globo.com folha.uol.com.br clarin.com lanacion.com.ar eluniversal.com.mx buenosairesherald.com riotimesonline.com
arstechnica.com theverge.com wired.com techcrunch.com theregister.com engadget.com scientificamerican.com nature.com science.org newscientist.com
"""

MEDIA_FOLDER = {
    "name": "📰 News",
    "position": 0,
    "rules": {
        "query": "domain:news,journal,times OR plugins:readability OR domain:"
        + ",".join(f"*.{host}" for host in NEWS.split()),
    },
}
