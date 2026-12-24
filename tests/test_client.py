"""Unit tests for xhs_cli.client module (no real browser)."""

from __future__ import annotations

import pytest

from xhs_cli.client import XhsClient
from xhs_cli.exceptions import DataFetchError, LoginError


class _FakePage:
    def __init__(self, url: str, evaluate_result):
        self.url = url
        self._evaluate_result = evaluate_result

    def evaluate(self, _script, *_args):
        return self._evaluate_result


class _FakeProfilePage:
    def __init__(self, evaluate_result, url: str = "https://www.xiaohongshu.com/user/profile/u123"):
        self._evaluate_result = evaluate_result
        self.url = url

    def goto(self, *_args, **_kwargs):
        return None

    def evaluate(self, _script, *_args):
        return self._evaluate_result

    def text_content(self, _selector):
        return ""


class _FakeWaitPage:
    def __init__(self, url: str, body: str):
        self.url = url
        self._body = body

    def evaluate(self, _script, *_args):
        return False

    def text_content(self, _selector):
        return self._body


class TestGetNoteComments:
    def test_extracts_note_comments_and_applies_max_limit(self):
        client = XhsClient({})
        client._page = _FakePage(
            "https://www.xiaohongshu.com/explore/note123",
            {"comments": [{"id": "c1"}, {"id": "c2"}]},
        )

        comments = client.get_note_comments("note123", max_comments=1)
        assert comments == [{"id": "c1"}]

    def test_navigates_to_target_note_when_page_mismatch(self, monkeypatch):
        client = XhsClient({})
        client._page = _FakePage(
            "https://www.xiaohongshu.com/explore/other",
            [{"id": "c1"}],
        )
        called = {"value": False}

        def _fake_nav(note_id: str, xsec_token: str):
            called["value"] = True
            assert note_id == "note123"
            assert xsec_token == "tok"
            client._page.url = f"https://www.xiaohongshu.com/explore/{note_id}"

        monkeypatch.setattr(client, "_navigate_to_note", _fake_nav)
        comments = client.get_note_comments("note123", xsec_token="tok", max_comments=10)
        assert called["value"]
        assert comments == [{"id": "c1"}]


class TestPublishResultHeuristic:
    def test_success_indicator_in_page_text(self):
        assert XhsClient._is_publish_success("发布成功", "https://creator.xiaohongshu.com/publish/publish")

    def test_success_when_redirected_away_from_publish_url(self):
        assert XhsClient._is_publish_success(
            "",
            "https://creator.xiaohongshu.com/note/123",
            "123",
        )

    def test_failure_when_no_success_signal_and_still_on_publish_page(self):
        assert not XhsClient._is_publish_success(
            "",
            "https://creator.xiaohongshu.com/publish/publish",
        )

    def test_failure_when_redirected_without_publish_signal_or_note_id(self):
        assert not XhsClient._is_publish_success(
            "",
            "https://creator.xiaohongshu.com/login",
        )

    def test_failure_when_only_generic_success_word_present(self):
        assert not XhsClient._is_publish_success(
            "Operation success",
            "https://creator.xiaohongshu.com/publish/publish",
        )

    def test_extract_note_id_from_explore_url(self):
        note_id = XhsClient._extract_note_id_from_url("https://www.xiaohongshu.com/explore/abc123")
        assert note_id == "abc123"

    def test_extract_note_id_from_query(self):
        note_id = XhsClient._extract_note_id_from_url(
            "https://creator.xiaohongshu.com/publish/success?noteId=xyz987"
        )
        assert note_id == "xyz987"


class TestGetUserInfoFallback:
    def test_returns_unwrapped_user_object_when_key_fields_missing(self, monkeypatch):
        client = XhsClient({})
        client._page = _FakeProfilePage({"nickname": "TestUser", "userId": "u123"})
        monkeypatch.setattr(client, "_human_wait", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(client, "_wait_for_data", lambda *_args, **_kwargs: None)

        info = client.get_user_info("u123")
        assert info["nickname"] == "TestUser"

    def test_returns_minimal_fallback_when_state_missing(self, monkeypatch):
        client = XhsClient({})
        client._page = _FakeProfilePage(None)
        monkeypatch.setattr(client, "_human_wait", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(client, "_wait_for_data", lambda *_args, **_kwargs: None)

        info = client.get_user_info("u123")
        assert info == {"userInfo": {"userId": "u123"}}


class TestWaitForData:
    def test_raises_login_error_when_verification_page_detected(self, monkeypatch):
        client = XhsClient({})
        client._page = _FakeWaitPage(
            "https://www.xiaohongshu.com/website-login/captcha?verifyUuid=abc",
            "Security Verification",
        )
        monkeypatch.setattr("xhs_cli.client.time.sleep", lambda *_args, **_kwargs: None)

        with pytest.raises(LoginError, match="security verification"):
            client._wait_for_data(
                "() => false",
                timeout=0.01,
                desc="user profile",
                raise_on_timeout=True,
            )

    def test_raises_data_fetch_error_when_not_blocked(self, monkeypatch):
        client = XhsClient({})
        client._page = _FakeWaitPage(
            "https://www.xiaohongshu.com/user/profile/u123",
            "normal page body",
        )
        monkeypatch.setattr("xhs_cli.client.time.sleep", lambda *_args, **_kwargs: None)

        with pytest.raises(DataFetchError, match="user profile"):
            client._wait_for_data(
                "() => false",
                timeout=0.01,
                desc="user profile",
                raise_on_timeout=True,
            )


class _CountingGotoPage:
    """Fake page that counts goto() calls; block-detection is injected separately."""

    def __init__(self):
        self.url = "https://www.rednote.com/explore/x"
        self.goto_calls = 0

    def goto(self, *_args, **_kwargs):
        self.goto_calls += 1


class TestGotoSelfHeal:
    """_goto retries the TRANSIENT security-verification wall (verified 2026-07-20:
    a logged-in read walled on attempt 1 then a retry cleared it)."""

    def _client(self, monkeypatch, reasons):
        client = XhsClient({})
        client._page = _CountingGotoPage()
        monkeypatch.setattr(client, "_human_wait", lambda *a, **k: None)
        seq = list(reasons)
        monkeypatch.setattr(
            client, "_detect_block_reason",
            lambda include_body=False: (seq.pop(0) if seq else ""),
        )
        return client

    def test_wall_then_clear_self_heals(self, monkeypatch):
        monkeypatch.setenv("XHS_VERIFY_RETRIES", "3")
        client = self._client(
            monkeypatch, ["redirected to verification URL: …/captcha", ""])
        client._goto("https://x/explore/1")  # must NOT raise
        assert client._page.goto_calls == 2

    def test_persistent_wall_raises_after_attempts(self, monkeypatch):
        monkeypatch.setenv("XHS_VERIFY_RETRIES", "3")
        client = self._client(monkeypatch, ["wall"] * 5)
        with pytest.raises(LoginError, match="persisted across 3 attempts"):
            client._goto("https://x/explore/2")
        assert client._page.goto_calls == 3

    def test_retries_1_disables_self_heal(self, monkeypatch):
        monkeypatch.setenv("XHS_VERIFY_RETRIES", "1")
        client = self._client(monkeypatch, ["wall", ""])
        with pytest.raises(LoginError):
            client._goto("https://x/explore/3")
        assert client._page.goto_calls == 1

    def test_happy_path_single_goto(self, monkeypatch):
        monkeypatch.setenv("XHS_VERIFY_RETRIES", "3")
        client = self._client(monkeypatch, [""])
        client._goto("https://x/explore/4")
        assert client._page.goto_calls == 1


def test_extract_note_id_from_rednote_profile_and_search_hrefs():
    """2026-12 起 rednote 卡片链接是 /user/profile/<uid>/<note_id> 与 /search_result/<note_id>(user-posts 因此返回 [])。"""
    from xhs_cli.client import XhsClient
    f = XhsClient._extract_note_id_from_url
    assert f("/user/profile/697711020000000021009e62/6b23d7a40000000026010563?xsec_token=AB1&xsec_source=pc_user") == "6b23d7a40000000026010563"
    assert f("/search_result/6b241e340000000025038c2b?xsec_token=AB") == "6b241e340000000025038c2b"
    assert f("/explore/6b241e340000000025038c2b") == "6b241e340000000025038c2b"
    assert f("/user/profile/697711020000000021009e62?channel_type=web_user_page") == ""


class _StatePage:
    """Answers the script that reads the note's streams from the page state."""

    def __init__(self, streams):
        self.streams, self.asked = streams, []

    def evaluate(self, script, *args):
        self.asked.append((script, args))
        if isinstance(self.streams, Exception):
            raise self.streams
        return self.streams


# The shape of note 6b2a75d0… on 2026-12-22: `h264` empty, one stream under the key EF4.
EF4 = {"url": "http://sns-video/stream/1/114/ef4.mp4", "backupUrls": [], "codec": "EF4", "format": "mp4",
       "width": 720, "height": 1280, "size": 9, "durationMs": 61000, "audioCodec": "aac"}


def _reader(streams):
    client = XhsClient.__new__(XhsClient)
    client._page = _StatePage(streams)
    return client


def test_a_video_without_a_player_is_read_from_the_page_state():
    client = _reader([EF4])
    video = client._note_video([], "n1", [])
    assert video["url"] == "https://sns-video/stream/1/114/ef4.mp4" and video["duration"] == 61.0
    assert "elementSrc" not in video
    script, args = client._page.asked[0]
    assert args == ("n1",) and "noteDetailMap" in script and "Object.keys(stream)" in script      # every codec key, not h264 alone


def test_a_note_without_a_video_stays_one():
    assert _reader([])._note_video([], "n1", []) == {}
    assert _reader(None)._note_video([], "n1", []) == {}
    assert _reader(RuntimeError("page gone"))._note_video([], "n1", []) == {}


def test_a_player_whose_streams_cannot_be_read_still_gives_what_it_fetched():
    video = _reader(RuntimeError("page gone"))._note_video(["blob:x"], "n1", ["https://cdn/fetched.mp4"])
    assert video["url"] == "https://cdn/fetched.mp4" and video["elementSrc"] == "blob:x"
