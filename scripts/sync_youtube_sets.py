#!/usr/bin/env python3
"""Owner: normal. Status: active. Scope: add public playlist videos to the DJ sets list."""
import argparse
from datetime import datetime
import html
import json
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

NS = {'a': 'http://www.w3.org/2005/Atom', 'yt': 'http://www.youtube.com/xml/schemas/2015'}
BUTTONS = ('<!-- youtube-set-buttons:start -->', '<!-- youtube-set-buttons:end -->')
PANELS = ('<!-- youtube-set-panels:start -->', '<!-- youtube-set-panels:end -->')
RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}


def parse_feed(xml, playlist_id):
    root = ET.fromstring(xml)
    if root.findtext('yt:playlistId', namespaces=NS) != playlist_id:
        raise ValueError('Unexpected YouTube playlist; keeping the current website')
    videos = []
    seen = set()
    for entry in root.findall('a:entry', NS):
        video_id = entry.findtext('yt:videoId', namespaces=NS) or ''
        title = (entry.findtext('a:title', namespaces=NS) or '').strip()
        published = entry.findtext('a:published', namespaces=NS) or ''
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id) or not title:
            raise ValueError('Invalid playlist entry; keeping the current website')
        datetime.fromisoformat(published.replace('Z', '+00:00'))
        if video_id not in seen:
            videos.append({'id': video_id, 'title': title, 'published': published})
            seen.add(video_id)
    if not videos:
        raise ValueError('Empty playlist feed; keeping the current website')
    return videos


def fetch_feed(playlist_id):
    if not re.fullmatch(r'PL[A-Za-z0-9_-]+', playlist_id):
        raise ValueError('Invalid playlist ID')
    url = 'https://www.youtube.com/feeds/videos.xml?playlist_id=' + playlist_id
    request = urllib.request.Request(url, headers={'User-Agent': 'normalshouse-playlist-sync/1.0'})
    for retry_delay in (15, 45, 120, None):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except OSError as error:
            if retry_delay is None:
                raise
            if isinstance(error, urllib.error.HTTPError) and error.code not in RETRYABLE_HTTP_CODES:
                raise
            print(f'YouTube playlist fetch failed ({error}). Retrying in {retry_delay}s.',
                  file=sys.stderr, flush=True)
            time.sleep(retry_delay)


def merge_videos(current, previous):
    # The public feed is bounded. Retain older imported entries when it fills up;
    # this is an additions sync, not an instruction to delete playlist history.
    result = []
    seen = set()
    for video in current + previous:
        if video['id'] not in seen:
            result.append(video)
            seen.add(video['id'])
    return result


def replace_region(page, markers, content):
    start, end = markers
    if page.count(start) != 1 or page.count(end) != 1:
        raise ValueError('Missing or repeated playlist markers')
    before, rest = page.split(start, 1)
    _, after = rest.split(end, 1)
    return before + start + '\n' + content + '\n' + end + after


def render(page, config):
    manual = replace_region(replace_region(page, BUTTONS, ''), PANELS, '')
    existing = set(re.findall(r'youtube\.com/embed/([A-Za-z0-9_-]{11})(?:[?"&])', manual))
    videos = [v for v in config['videos'] if v['id'] not in existing]
    pinned_video_id = config.get('pinned_video_id')
    videos.sort(key=lambda video: video['id'] != pinned_video_id)
    if not videos:
        raise ValueError('No additional playlist videos; keeping current website')
    buttons, panels = [], []
    escape = html.escape
    for index, video in enumerate(videos):
        video_id = video['id']
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
            raise ValueError('Invalid cached video ID')
        override = config.get('overrides', {}).get(video_id, {})
        title = override.get('title', video['title'])
        date = datetime.fromisoformat(video['published'].replace('Z', '+00:00'))
        description = override.get('description', 'published ' + f'{date.day} {date:%B %Y}')
        panel_id = 'set-yt-' + video_id
        title_id = panel_id + '-title'
        embed = f'https://www.youtube.com/embed/{video_id}?playsinline=1&rel=0'
        active = index == 0
        buttons.append(f'<button type="button" aria-pressed="{str(active).lower()}" aria-controls="{panel_id}">{escape(title)}</button>')
        hidden = '' if active else ' hidden'
        src = f' src="{escape(embed, quote=True)}"' if active else ''
        panels.append(f'''      <section class="set-panel" id="{panel_id}" aria-labelledby="{title_id}" data-youtube-video="{video_id}"{hidden}>
        <header class="set-panel-header">
          <div><h3 id="{title_id}">{escape(title)}</h3><p class="set-description">{escape(description)}</p></div>
          <img class="set-art" src="https://i.ytimg.com/vi/{video_id}/hqdefault.jpg" alt="{escape(title, quote=True)} video thumbnail" width="480" height="360" loading="lazy">
        </header>
        <div class="set-player set-media" data-set-media>
          <iframe width="560" height="315"{src} data-player-src="{escape(embed, quote=True)}" title="{escape(title, quote=True)}" loading="lazy" allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" referrerpolicy="strict-origin-when-cross-origin" allowfullscreen></iframe>
        </div>
        <nav class="set-links" aria-label="Listen to or watch this DJ set">
          <a href="https://www.youtube.com/watch?v={video_id}" target="_blank" rel="noopener">Watch on YouTube</a>
        </nav>
      </section>''')
    return replace_region(replace_region(page, BUTTONS, '\n'.join(buttons)), PANELS, '\n'.join(panels))


def sync(index, data, feed=None):
    page = index.read_text()
    config = json.loads(data.read_text())
    xml = feed.read_bytes() if feed else fetch_feed(config['playlist_id'])
    current = parse_feed(xml, config['playlist_id'])
    config['videos'] = merge_videos(current, config.get('videos', []))
    updated = render(page, config)
    encoded = json.dumps(config, ensure_ascii=False, indent=2) + '\n'
    # Validate and render fully before touching either live file.
    changed = updated != page or encoded != data.read_text()
    if updated != page:
        index.write_text(updated)
    if encoded != data.read_text():
        data.write_text(encoded)
    return changed


def main():
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--index', type=Path, default=root / 'index.html')
    parser.add_argument('--data', type=Path, default=root / 'data/youtube-sets.json')
    parser.add_argument('--feed', type=Path, help='Local public feed fixture for isolated checks')
    args = parser.parse_args()
    changed = sync(args.index, args.data, args.feed)
    print('Updated DJ set list' if changed else 'DJ set list already current')


if __name__ == '__main__':
    main()
