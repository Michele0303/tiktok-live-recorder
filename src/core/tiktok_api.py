import html
import json
import re
import time
from urllib.parse import urlparse

from http_utils.http_client import HttpClient
from utils.enums import StatusCode, TikTokError
from utils.logger_manager import logger
from utils.custom_exceptions import (
    UserLiveError,
    TikTokRecorderError,
    LiveNotFound,
    TikRecUnavailableError,
)


class TikTokAPI:
    ACTIVE_ROOM_STATUSES = {"2", "3"}
    TIKREC_MAX_ATTEMPTS = 3
    TIKREC_BACKOFF_SECONDS = 1

    # "aid" query parameter: identifies the TikTok web app as the caller.
    WEB_APP_ID = "1988"
    # "sourceType" query parameter: the room API answers "params_error" without it,
    # but accepted any value when tested ("1", "abc"). What 54 stands for is not
    # documented; it is kept because TikRec's signed URLs send it.
    ROOM_API_SOURCE_TYPE = "54"

    # "statusCode" values that mean the username does not exist.
    ROOM_API_USER_NOT_FOUND = 19881007
    PROFILE_USER_NOT_FOUND = 10221

    # Where the profile page embeds the user's data as JSON.
    PROFILE_DATA_PATTERN = re.compile(
        r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
        re.DOTALL,
    )
    PROFILE_DATA_ROOT_KEY = "__DEFAULT_SCOPE__"
    PROFILE_DATA_USER_KEY = "webapp.user-detail"

    def __init__(self, proxy, cookies):
        self.BASE_URL = "https://www.tiktok.com"
        self.WEBCAST_URL = "https://webcast.tiktok.com"
        self.API_URL = "https://www.tiktok.com/api-live/user/room/"
        self.TIKREC_API = "https://tikrec.com"

        self.http_client = HttpClient(proxy, cookies).req
        self._http_client_stream = HttpClient(proxy, cookies).req_stream

    def _is_authenticated(self) -> bool:
        response = self.http_client.get(f"{self.BASE_URL}/foryou")
        response.raise_for_status()

        content = response.text
        return "login-title" not in content

    def is_country_blacklisted(self) -> bool:
        """
        Checks if the user is in a blacklisted country that requires login
        """
        response = self.http_client.get(f"{self.BASE_URL}/live", allow_redirects=False)

        return response.status_code == StatusCode.REDIRECT

    def is_room_alive(self, room_id: str) -> bool:
        """
        Checking whether the user is live.
        """
        if not room_id:
            raise UserLiveError(TikTokError.USER_NOT_CURRENTLY_LIVE)

        alive_data = self.http_client.get(
            f"{self.WEBCAST_URL}/webcast/room/check_alive/"
            f"?aid={self.WEB_APP_ID}&region=CH&room_ids={room_id}&user_is_login=true"
        ).json()

        data_list = alive_data.get("data")
        if (
            not isinstance(data_list, list)
            or not data_list
            or not isinstance(data_list[0], dict)
            or not data_list[0].get("alive", False)
        ):
            return False

        room_info = self.http_client.get(
            f"{self.WEBCAST_URL}/webcast/room/info/?aid={self.WEB_APP_ID}&room_id={room_id}"
        ).json()

        status_code = room_info.get("status_code", 0)
        if status_code == 4003110:
            return True

        if status_code != 0:
            return False

        room_data = room_info.get("data") or {}
        room_status = room_data.get("status")
        if (
            room_status is not None
            and str(room_status) not in self.ACTIVE_ROOM_STATUSES
        ):
            return False

        stream_url = room_data.get("stream_url") or {}
        sdk_stream_data = (
            (stream_url.get("live_core_sdk_data") or {})
            .get("pull_data", {})
            .get("stream_data")
        )

        return bool(
            sdk_stream_data
            or stream_url.get("flv_pull_url")
            or stream_url.get("hls_pull_url")
            or stream_url.get("hls_pull_url_map")
            or stream_url.get("rtmp_pull_url")
        )

    def get_sec_uid(self):
        """
        Returns the sec_uid of the authenticated user.
        """
        response = self.http_client.get(f"{self.BASE_URL}/foryou")

        sec_uid = re.search('"secUid":"(.*?)",', response.text)
        if sec_uid:
            sec_uid = sec_uid.group(1)

        return sec_uid

    def get_user_from_room_id(self, room_id) -> str:
        """
        Given a room_id, I get the username
        """
        data = self.http_client.get(
            f"{self.WEBCAST_URL}/webcast/room/info/?aid={self.WEB_APP_ID}&room_id={room_id}"
        ).json()

        if "Follow the creator to watch their LIVE" in json.dumps(data):
            raise UserLiveError(TikTokError.ACCOUNT_PRIVATE_FOLLOW)

        if "This account is private" in data:
            raise UserLiveError(TikTokError.ACCOUNT_PRIVATE)

        display_id = data.get("data", {}).get("owner", {}).get("display_id")
        if display_id is None:
            raise TikTokRecorderError(TikTokError.USERNAME_ERROR)

        return display_id

    def get_room_and_user_from_url(self, live_url: str):
        """
        Given a url, get user and room_id.
        """
        response = self.http_client.get(live_url, allow_redirects=False)
        content = response.text

        if response.status_code == StatusCode.REDIRECT:
            raise UserLiveError(TikTokError.COUNTRY_BLACKLISTED)

        if response.status_code == StatusCode.MOVED:  # MOBILE URL
            matches = re.findall("com/@(.*?)/live", content)
            if len(matches) < 1:
                raise LiveNotFound(TikTokError.INVALID_TIKTOK_LIVE_URL)

            user = matches[0]

        # https://www.tiktok.com/@<username>/live
        match = re.match(r"https?://(?:www\.)?tiktok\.com/@([^/]+)/live", live_url)
        if match:
            user = match.group(1)

        room_id = self.get_room_id_from_user(user)

        return user, room_id

    def _tikrec_get_room_id_signed_url(self, user: str) -> str:
        last_error = None

        for attempt in range(1, self.TIKREC_MAX_ATTEMPTS + 1):
            try:
                response = self.http_client.get(
                    f"{self.TIKREC_API}/tiktok/room/api/sign",
                    params={"unique_id": user},
                    timeout=10,
                )
                response.raise_for_status()
                data = response.json()

                signed_path = data.get("signed_path")
                if not signed_path:
                    raise ValueError("response does not include signed_path")

                return f"{self.BASE_URL}{signed_path}"
            except Exception as error:
                last_error = error
                if attempt == self.TIKREC_MAX_ATTEMPTS:
                    break

                delay = self.TIKREC_BACKOFF_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    f"TikRec request failed ({attempt}/{self.TIKREC_MAX_ATTEMPTS}). "
                    f"Retrying in {delay} second(s)."
                )
                time.sleep(delay)

        raise TikRecUnavailableError(
            "TikRec could not resolve the RoomID after "
            f"{self.TIKREC_MAX_ATTEMPTS} attempts. Retry later or pass "
            f"-room_id <ROOM_ID>. Last error: {last_error}"
        ) from last_error

    @staticmethod
    def _parse_room_id(user_data: dict) -> str | None:
        """Return the room ID, or None when TikTok reports no room for the user."""
        room_id = str(user_data.get("roomId") or "")
        return room_id if room_id.isdigit() and room_id != "0" else None

    def _get_room_id_from_api(self, url: str, params: dict | None = None) -> str | None:
        """
        Read the room ID from TikTok's room API.

        Raises WAF_BLOCKED when TikTok does not really answer: a throttled IP gets
        a 403 with an empty body, a challenged one gets an HTML page.
        """
        response = self.http_client.get(url, params=params)
        try:
            data = response.json()
        except ValueError:
            data = None

        if isinstance(data, dict):
            user_data = (data.get("data") or {}).get("user")
            if user_data:
                return self._parse_room_id(user_data)
            if data.get("statusCode") == self.ROOM_API_USER_NOT_FOUND:
                return None

        raise UserLiveError(TikTokError.WAF_BLOCKED)

    def _get_room_id_from_profile(self, user: str) -> str | None:
        """
        Read the room ID from the user's profile page.

        The ID is empty unless the user is live. Raises WAF_BLOCKED when the page
        comes back without its data.
        """
        response = self.http_client.get(f"{self.BASE_URL}/@{user}")
        match = self.PROFILE_DATA_PATTERN.search(response.text)
        try:
            page_data = json.loads(match.group(1))[self.PROFILE_DATA_ROOT_KEY]
            detail = page_data[self.PROFILE_DATA_USER_KEY]
        except (AttributeError, KeyError, TypeError, ValueError):
            detail = {}

        user_data = (detail.get("userInfo") or {}).get("user")
        if user_data:
            return self._parse_room_id(user_data)
        if detail.get("statusCode") == self.PROFILE_USER_NOT_FOUND:
            return None

        raise UserLiveError(TikTokError.WAF_BLOCKED)

    def get_room_id_from_user(self, user: str) -> str | None:
        """
        Given a username, get the room_id.

        TikTok throttles its room API per IP, signed or not, while the profile page
        keeps working. A blocked lookup moves on to the next source; None means
        TikTok answered and the user has no room.
        """
        try:
            return self._get_room_id_from_api(
                self.API_URL,
                params={
                    "aid": self.WEB_APP_ID,
                    "sourceType": self.ROOM_API_SOURCE_TYPE,
                    "uniqueId": user,
                },
            )
        except UserLiveError:
            logger.debug("TikTok room API blocked. Trying the profile page.")

        try:
            return self._get_room_id_from_profile(user)
        except UserLiveError:
            logger.debug("TikTok profile page blocked. Trying TikRec.")

        return self._get_room_id_from_api(self._tikrec_get_room_id_signed_url(user))

    def get_followers_list(self, sec_uid) -> list:
        """
        Returns all followers for the authenticated user by paginating
        """
        followers = []
        cursor = 0
        has_more = True

        ms_token = self.http_client.get(
            f"{self.BASE_URL}/api/user/list/?"
            "WebIdLastTime=1747672102&aid=1988&app_language=it-IT&app_name=tiktok_web&"
            "browser_language=it-IT&browser_name=Mozilla&browser_online=true&"
            "browser_platform=Linux%20x86_64&"
            "browser_version=5.0%20%28X11%3B%20Linux%20x86_64%29%20AppleWebKit%2F537.36%20%28KHTML%2C%20like%20Gecko%29%20Chrome%2F140.0.0.0%20Safari%2F537.36&"
            "channel=tiktok_web&cookie_enabled=true&count=5&data_collection_enabled=true&"
            "device_id=7506194516308166166&device_platform=web_pc&focus_state=true&"
            "from_page=user&history_len=3&is_fullscreen=false&is_page_visible=true&"
            "maxCursor=0&minCursor=0&odinId=7246312836442604570&os=linux&priority_region=IT&"
            "referer=&region=IT&root_referer=https%3A%2F%2Fwww.tiktok.com%2Flive&scene=21&"
            "screen_height=1080&screen_width=1920&tz_name=Europe%2FRome&user_is_login=true&"
            "verifyFp=verify_mh4yf0uq_rdjp1Xwt_OoTk_4Jrf_AS8H_sp31opbnJFre&webcast_language=it-IT&"
            "msToken=GphHoLvRR4QxA5AWVwDkrs3AbumoK5H8toE8LVHtj6cce3ToGdXhMfvDWzOXG-0GXUWoaGVHrwGNA4k_NnjuFFnHgv2S5eMjsvtkAhwMPa13xLmvP7tumx0KreFjPwTNnOj-BvAkPdO5Zrev3hoFBD9lHVo=&X-Bogus=&X-Gnarly="
        ).cookies["msToken"]

        while has_more:
            url = (
                "https://www.tiktok.com/api/user/list/?"
                "WebIdLastTime=1747672102&aid=1988&app_language=it-IT&app_name=tiktok_web"
                "&browser_language=it-IT&browser_name=Mozilla&browser_online=true"
                "&browser_platform=Linux%20x86_64&browser_version=5.0%20%28X11%3B%20Linux%20x86_64%29%20AppleWebKit%2F537.36%20%28KHTML%2C%20like%20Gecko%29%20Chrome%2F140.0.0.0%20Safari%2F537.36&channel=tiktok_web&"
                "cookie_enabled=true&count=5&data_collection_enabled=true&device_id=7506194516308166166"
                "&device_platform=web_pc&focus_state=true&from_page=user&history_len=3&"
                f"is_fullscreen=false&is_page_visible=true&maxCursor={cursor}&minCursor={cursor}&"
                "odinId=7246312836442604570&os=linux&priority_region=IT&referer=&"
                "region=IT&scene=21&screen_height=1080&screen_width=1920"
                "&tz_name=Europe%2FRome&user_is_login=true&"
                f"secUid={sec_uid}&verifyFp=verify_mh4yf0uq_rdjp1Xwt_OoTk_4Jrf_AS8H_sp31opbnJFre&"
                f"webcast_language=it-IT&msToken={ms_token}&X-Bogus=&X-Gnarly="
            )

            response = self.http_client.get(url)

            if response.status_code != StatusCode.OK:
                raise TikTokRecorderError("Failed to retrieve followers list.")

            if not response.content:
                raise TikTokRecorderError("Empty response from TikTok followers API.")

            data = response.json()
            user_list = data.get("userList", [])

            for user in user_list:
                username = user.get("user", {}).get("uniqueId")
                if username:
                    followers.append(username)

            has_more = data.get("hasMore", False)
            new_cursor = data.get("minCursor", 0)

            if new_cursor == cursor:
                break

            cursor = new_cursor

        if not followers:
            raise TikTokRecorderError("Followers list is empty.")

        return followers

    def _get_stream_url_from_page(self, user: str) -> str | None:
        """
        Fallback: fetch the live page HTML and extract the stream URL directly.
        Used when the webcast API returns status code 4003110 (WAF/access restriction).
        """
        try:
            live_page_url = f"{self.BASE_URL}/@{user}/live"
            response = self.http_client.get(live_page_url)
            content = response.text

            flv_matches = re.findall(r'https?://[^\s"\'<>]+\.flv[^\s"\'<>]*', content)
            if flv_matches:
                # Prefer original (_or4) or SD quality
                for url in flv_matches:
                    url = html.unescape(url.rstrip("\\"))
                    if "_or4" in url or "_sd" in url:
                        logger.info(f"Found stream URL from page: {url[:80]}...")
                        return url
                return html.unescape(flv_matches[0].rstrip("\\"))

            hls_matches = re.findall(r'https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*', content)
            if hls_matches:
                return html.unescape(hls_matches[0].rstrip("\\"))

            return None
        except Exception as e:
            logger.warning(f"Failed to extract stream URL from page: {e}")
            return None

    def _add_live_url_candidate(self, candidates: list[str], url: str | None) -> None:
        if url and url not in candidates:
            candidates.append(url)

    def get_live_urls(self, room_id: str, user: str = None) -> list[str]:
        """
        Return candidate CDN URLs (flv or m3u8) for the streaming.
        If the API returns status code 4003110 and a username is provided,
        falls back to scraping the live page directly.
        """
        data = self.http_client.get(
            f"{self.WEBCAST_URL}/webcast/room/info/?aid={self.WEB_APP_ID}&room_id={room_id}"
        ).json()

        if "This account is private" in data:
            raise UserLiveError(TikTokError.ACCOUNT_PRIVATE)

        status_code = data.get("status_code", 0)

        if status_code == 4003110:
            if user:
                logger.info(
                    "API blocked by WAF (4003110). Trying fallback: extract stream URL from live page..."
                )
                fallback_url = self._get_stream_url_from_page(user)
                if fallback_url:
                    return [fallback_url]

            raise UserLiveError(TikTokError.LIVE_RESTRICTION)

        room_data = data.get("data") or {}
        room_status = room_data.get("status")
        if (
            room_status is not None
            and str(room_status) not in self.ACTIVE_ROOM_STATUSES
        ):
            raise UserLiveError(TikTokError.USER_NOT_CURRENTLY_LIVE)

        stream_url = room_data.get("stream_url", {})

        sdk_data_str = (
            stream_url.get("live_core_sdk_data", {})
            .get("pull_data", {})
            .get("stream_data")
        )
        candidates = []
        if not sdk_data_str:
            logger.warning(
                "No SDK stream data found. Falling back to legacy URLs. Consider contacting the developer to update the code."
            )
            flv_pull_url = stream_url.get("flv_pull_url", {})
            for key in ("FULL_HD1", "HD1", "SD2", "SD1"):
                self._add_live_url_candidate(candidates, flv_pull_url.get(key))
            self._add_live_url_candidate(candidates, stream_url.get("hls_pull_url"))
            self._add_live_url_candidate(candidates, stream_url.get("rtmp_pull_url"))
            return candidates

        # Extract stream options
        sdk_data = json.loads(sdk_data_str).get("data", {})
        qualities = (
            stream_url.get("live_core_sdk_data", {})
            .get("pull_data", {})
            .get("options", {})
            .get("qualities", [])
        )
        if not qualities:
            logger.warning("No qualities found in the stream data. Returning None.")
            return candidates
        level_map = {q["sdk_key"]: q["level"] for q in qualities}

        ordered_sdk_keys = sorted(
            sdk_data.keys(), key=lambda key: level_map.get(key, -1), reverse=True
        )
        for sdk_key in ordered_sdk_keys:
            entry = sdk_data[sdk_key]
            stream_main = entry.get("main", {})
            self._add_live_url_candidate(candidates, stream_main.get("flv"))
            self._add_live_url_candidate(
                candidates, stream_main.get("hls") or stream_main.get("m3u8")
            )

        flv_pull_url = stream_url.get("flv_pull_url", {})
        for key in ("FULL_HD1", "HD1", "SD2", "SD1"):
            self._add_live_url_candidate(candidates, flv_pull_url.get(key))
        self._add_live_url_candidate(candidates, stream_url.get("hls_pull_url"))
        self._add_live_url_candidate(candidates, stream_url.get("rtmp_pull_url"))

        return candidates

    def get_live_url(self, room_id: str, user: str = None) -> str | None:
        """Return the first candidate CDN URL for the streaming."""
        live_urls = self.get_live_urls(room_id, user=user)
        if live_urls:
            return live_urls[0]
        return None

    def get_live_url_candidates(self, room_id: str, user: str = None) -> list[str]:
        """Return candidate CDN URLs for the streaming."""
        return self.get_live_urls(room_id, user=user)

    @staticmethod
    def is_hls_url(live_url: str) -> bool:
        """Return whether a stream URL points to an HLS playlist."""
        return urlparse(live_url).path.lower().endswith((".m3u8", ".m3u"))

    def get_stream_headers(self) -> dict[str, str]:
        """Return HTTP headers used for direct stream requests."""
        session_headers = self._http_client_stream.headers
        headers = {
            name: session_headers[name]
            for name in ("User-Agent", "Referer", "Origin", "Accept-Language")
            if name in session_headers
        }
        cookie_header = "; ".join(
            f"{cookie.name}={cookie.value}"
            for cookie in self._http_client_stream.cookies
        )
        if cookie_header:
            headers["Cookie"] = cookie_header
        return headers

    def download_flv_stream(self, live_url: str):
        """Yield FLV stream bytes from a direct HTTP response."""
        with self._http_client_stream.get(
            live_url,
            stream=True,
            timeout=(10, 30),
        ) as stream:
            stream.raise_for_status()
            for chunk in stream.iter_content(chunk_size=4096):
                if chunk:
                    yield chunk

    def download_live_stream(self, live_url: str):
        """Backward-compatible alias for FLV stream downloads."""
        yield from self.download_flv_stream(live_url)
