from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import downloaders as media
from config import INSTAGRAM_LINK_PATTERN, TIKTOK_URL_PATTERN


class MediaLinksTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name, value in (("should_skip_message", False), ("is_downloader_enabled", True),
                            ("get_download_mode", True)):
            self.enterContext(patch.object(media, name, return_value=value))

    def update(self, text):
        return SimpleNamespace(message=SimpleNamespace(text=text), effective_user=None,
                               effective_chat=SimpleNamespace(id=1))

    async def test_youtube_bare_domain(self):
        update = self.update("watch youtu.be/jNQXAC9IVRw")
        with patch.object(media, "is_youtube_live", AsyncMock(return_value=True)) as probe:
            await media.handle_youtube_message(update, None)
            probe.assert_awaited_once_with("https://youtu.be/jNQXAC9IVRw")

    async def test_tiktok_paths(self):
        for path in ("vm.tiktok.com/Zab-cD/", "vt.tiktok.com/Z123/",
                     "www.tiktok.com/t/Zab-cD/", "m.tiktok.com/v/123.html",
                     "www.tiktok.com/@some.user/video/123"):
            update = self.update(f"see {path}?tracking=1")
            with patch.object(media, "execute_generic_media_download") as send:
                await media.handle_tiktok_message(update, None)
                send.assert_awaited_once_with(update.message, "https://" + path, "TikTok", None)
        self.assertIsNone(TIKTOK_URL_PATTERN.search("https://www.tiktok.com/explore"))

    async def test_instagram_creator_path(self):
        url = "https://m.instagram.com/some.user/reel/Ab-c_1/"
        self.assertRegex(url, INSTAGRAM_LINK_PATTERN)
        with patch.object(media, "execute_instagram_download") as send:
            await media.handle_instagram_message(self.update(url), None)
            self.assertEqual(media.sanitize_instagram_url(send.await_args.args[1]),
                             "https://www.instagram.com/reel/Ab-c_1/")

    def test_share_code_is_not_a_post_id(self):
        url = "https://www.instagram.com/share/Ab-c_1/"
        self.assertEqual(media.find_instagram_link(url), url)
        self.assertIsNone(media.get_canonical_media_cache_key(url))
