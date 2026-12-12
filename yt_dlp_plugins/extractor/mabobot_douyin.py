"""Douyin 403 fix from viking1304/yt-dlp@d5e0f9b.

Remove once https://github.com/yt-dlp/yt-dlp/pull/17826 ships upstream.
"""

import hashlib
import json
import time
import uuid
from urllib.parse import urlencode

from yt_dlp.extractor.tiktok import DouyinIE as UpstreamDouyinIE
from yt_dlp.utils import ExtractorError, traverse_obj


class DouyinIE(UpstreamDouyinIE):
    # Keep the original extractor key and [Douyin] prefix for Summary Plus.
    _AID = 6383
    _SEC_SALT = 'A96D855A08C0A9707F8BEF0D9A527E4E'

    def _ensure_cookies(self):
        cookies = self._get_cookies(self._WEBPAGE_HOST)
        if not cookies.get('passport_csrf_token'):
            self._set_cookie('.douyin.com', 'passport_csrf_token', uuid.uuid4().hex)
        if cookies.get('ttwid'):
            return

        self._request_webpage(
            f'{self._WEBPAGE_HOST}ttwid/register', None,
            data=json.dumps({'aid': self._AID, 'service': 'www.douyin.com'}).encode(),
            headers={'Content-Type': 'application/json'})
        ttwid = self._get_cookies(self._WEBPAGE_HOST).get('ttwid')
        if not ttwid or not ttwid.value:
            raise ExtractorError('Unable to generate required cookies')
        self._set_cookie('.douyin.com', 'ttwid', ttwid.value)

    def _signed_query(self, video_id):
        names = ('uifid', 'uifid_temp', 'uifidtemp', 'UIFID', 'UIFID_TEMP', 'UIFIDTEMP')
        uifid = traverse_obj(self._get_cookies(self._WEBPAGE_HOST), (names, 'value'), get_all=False)
        if not uifid:
            uifid = self._request_webpage(self._WEBPAGE_HOST, None).headers.get('x-tt-trace-host')
        timestamp = str(int(time.time()))
        query = {'aweme_id': video_id, 'aid': self._AID, 'uifid': uifid, 'timestamp': timestamp}
        payload = f'{uifid}_{timestamp}_{self._SEC_SALT}_{urlencode(query)}'
        query['x-secsdk-web-signature'] = hashlib.md5(payload.encode()).hexdigest()
        return query

    def _real_extract(self, url):
        video_id = self._match_id(url)
        self._ensure_cookies()
        response = self._download_json(
            f'{self._WEBPAGE_HOST}aweme/v1/web/aweme/detail/', video_id,
            'Downloading web detail JSON', 'Failed to download web detail JSON',
            query=self._signed_query(video_id), fatal=False)
        detail = traverse_obj(response, ('aweme_detail', {dict}))
        if not detail:
            raise ExtractorError(
                'Fresh cookies (not necessarily logged in) are needed',
                expected=not self._get_cookies(self._WEBPAGE_HOST).get('s_v_web_id'))

        return {**self._parse_aweme_video_app(detail), 'http_headers': {'Referer': self._WEBPAGE_HOST}}
