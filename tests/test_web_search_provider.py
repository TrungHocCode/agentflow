import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend")))

import requests

from app.core.config import settings
from app.execution.tools import web_search_tool
from app.execution.tools.cache import clear_cache
from app.execution.tools.web_search_tool import BRAVE_SEARCH_URL, web_search

DUCKDUCKGO_PAGE = (
    '<div class="result__body"><a class="result__a" href="https://fallback.example/">Fallback</a>'
    '<a class="result__url" href="https://fallback.example/">fallback.example</a>'
    '<a class="result__snippet" href="https://fallback.example/">From DuckDuckGo</a></div>'
)


def brave_response(payload: dict, status_code: int = 200) -> MagicMock:
    response = MagicMock(status_code=status_code)
    response.json.return_value = payload
    return response


class TestBraveProvider(unittest.TestCase):
    def setUp(self) -> None:
        clear_cache()
        self.addCleanup(clear_cache)
        for name, value in (("BRAVE_SEARCH_API_KEY", "test-key"), ("SEARXNG_BASE_URL", "")):
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        post = patch.object(web_search_tool.requests, "post", return_value=MagicMock(
            status_code=200, text=DUCKDUCKGO_PAGE, content=DUCKDUCKGO_PAGE.encode()))
        self.ddg = post.start()
        self.addCleanup(post.stop)

    def search(self, query: str = "notion pricing") -> dict:
        return json.loads(web_search.invoke({"query": query, "max_results": 2}))

    def test_uses_brave_with_the_key_in_a_header_and_cleans_markup(self) -> None:
        payload = {"web": {"results": [
            {"title": "Notion &amp; Pricing", "url": "https://www.notion.com/pricing",
             "description": "Plans for <strong>teams</strong>"},
            {"title": "No scheme", "url": "ftp://notion.com/"},
            {"title": "Second", "url": "https://notion.com/b", "description": "b"},
            {"title": "Over the limit", "url": "https://notion.com/c", "description": "c"},
        ]}}
        with patch.object(web_search_tool.requests, "get", return_value=brave_response(payload)) as get:
            result = self.search()

        self.assertEqual(get.call_args.args[0], BRAVE_SEARCH_URL)
        self.assertEqual(get.call_args.kwargs["headers"]["X-Subscription-Token"], "test-key")
        self.assertEqual(get.call_args.kwargs["params"], {"q": "notion pricing", "count": 2})
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["results"], [
            {"rank": 1, "title": "Notion & Pricing", "url": "https://www.notion.com/pricing",
             "snippet": "Plans for teams"},
            {"rank": 2, "title": "Second", "url": "https://notion.com/b", "snippet": "b"},
        ])
        self.ddg.assert_not_called()
        self.assertNotIn("test-key", json.dumps(result))

    def test_falls_back_to_duckduckgo_when_brave_cannot_answer(self) -> None:
        failures = {
            "rate limited": brave_response({}, 429),
            "bad key": brave_response({}, 401),
            "no results": brave_response({"web": {"results": []}}),
            "no web section": brave_response({}),
            "unexpected shape": brave_response({"web": []}),
        }
        for name, response in failures.items():
            with self.subTest(name), patch.object(web_search_tool.requests, "get", return_value=response):
                clear_cache()
                self.ddg.reset_mock()
                result = self.search()
                self.ddg.assert_called_once()
                self.assertEqual(result["data"]["results"][0]["url"], "https://fallback.example/")

    def test_falls_back_when_brave_is_unreachable(self) -> None:
        with patch.object(web_search_tool.requests, "get", side_effect=requests.ConnectionError("down")):
            self.assertEqual(self.search()["data"]["results"][0]["url"], "https://fallback.example/")

    def test_without_a_key_brave_is_never_called(self) -> None:
        with patch.object(settings, "BRAVE_SEARCH_API_KEY", ""), \
                patch.object(web_search_tool.requests, "get") as get:
            self.search()
        get.assert_not_called()
        self.ddg.assert_called_once()

    def test_brave_results_are_cached_like_any_other_search(self) -> None:
        payload = {"web": {"results": [{"title": "A", "url": "https://a.example/", "description": "a"}]}}
        with patch.dict(os.environ, {"AGENTFLOW_TOOL_CACHE_TTL_SECONDS": "60"}),                 patch.object(web_search_tool.requests, "get", return_value=brave_response(payload)) as get:
            self.search()
            self.search()
        get.assert_called_once()


def searxng_response(payload: object, status_code: int = 200) -> MagicMock:
    response = MagicMock(status_code=status_code)
    response.json.return_value = payload
    return response


class TestSearxngProvider(unittest.TestCase):
    def setUp(self) -> None:
        clear_cache()
        self.addCleanup(clear_cache)
        for name, value in (("SEARXNG_BASE_URL", "http://searxng.test:8080"), ("BRAVE_SEARCH_API_KEY", "")):
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        post = patch.object(web_search_tool.requests, "post", return_value=MagicMock(
            status_code=200, text=DUCKDUCKGO_PAGE, content=DUCKDUCKGO_PAGE.encode()))
        self.ddg = post.start()
        self.addCleanup(post.stop)

    def search(self, query: str = "notion pricing") -> dict:
        return json.loads(web_search.invoke({"query": query, "max_results": 2}))

    def test_uses_searxng_with_json_format_and_drops_bad_schemes(self) -> None:
        payload = {"results": [
            {"title": "Notion &amp; Pricing", "url": "https://www.notion.com/pricing",
             "content": "Plans for <strong>teams</strong>"},
            {"title": "Bad scheme", "url": "ftp://notion.com/", "content": "x"},
            {"title": "Second", "url": "https://notion.com/b", "content": "b"},
            {"title": "Over the limit", "url": "https://notion.com/c", "content": "c"},
        ]}
        with patch.object(web_search_tool.requests, "get", return_value=searxng_response(payload)) as get:
            result = self.search()

        self.assertEqual(get.call_args.args[0], "http://searxng.test:8080/search")
        self.assertEqual(get.call_args.kwargs["params"], {"q": "notion pricing", "format": "json"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["results"], [
            {"rank": 1, "title": "Notion & Pricing", "url": "https://www.notion.com/pricing",
             "snippet": "Plans for teams"},
            {"rank": 2, "title": "Second", "url": "https://notion.com/b", "snippet": "b"},
        ])
        self.assertEqual(result["metadata"]["parser"], "agentflow_searxng_v1")
        self.ddg.assert_not_called()

    def test_tolerates_a_trailing_slash_in_the_base_url(self) -> None:
        payload = {"results": [{"title": "A", "url": "https://a.example/", "content": "a"}]}
        with patch.object(settings, "SEARXNG_BASE_URL", "http://searxng.test:8080/"), \
                patch.object(web_search_tool.requests, "get", return_value=searxng_response(payload)) as get:
            result = self.search()
        self.assertEqual(get.call_args.args[0], "http://searxng.test:8080/search")
        self.assertEqual(result["data"]["results"][0]["url"], "https://a.example/")

    def test_searxng_is_preferred_over_brave_when_both_are_configured(self) -> None:
        payload = {"results": [{"title": "From SearXNG", "url": "https://searxng.example/", "content": "x"}]}
        with patch.object(settings, "BRAVE_SEARCH_API_KEY", "brave-key"), \
                patch.object(web_search_tool.requests, "get", return_value=searxng_response(payload)) as get:
            result = self.search()
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], "http://searxng.test:8080/search")
        self.assertEqual(result["metadata"]["parser"], "agentflow_searxng_v1")
        self.assertEqual(result["data"]["results"][0]["url"], "https://searxng.example/")
        self.ddg.assert_not_called()

    def test_falls_back_to_duckduckgo_when_searxng_cannot_answer(self) -> None:
        failures = {
            "rate limited": searxng_response({}, 429),
            "empty results": searxng_response({"results": []}),
            "no results key": searxng_response({}),
            "unexpected shape": searxng_response({"results": "not-a-list"}),
        }
        for name, response in failures.items():
            with self.subTest(name), patch.object(web_search_tool.requests, "get", return_value=response):
                clear_cache()
                self.ddg.reset_mock()
                with self.assertLogs(web_search_tool.logger, level="WARNING") as logs:
                    result = self.search("hidden query terms")
                self.ddg.assert_called_once()
                self.assertEqual(result["data"]["results"][0]["url"], "https://fallback.example/")
                warning = "\n".join(logs.output)
                self.assertIn("agentflow_searxng_v1", warning)
                self.assertNotIn("hidden query terms", warning)

    def test_falls_back_when_searxng_is_unreachable(self) -> None:
        with patch.object(web_search_tool.requests, "get", side_effect=requests.ConnectionError("down")), \
                self.assertLogs(web_search_tool.logger, level="WARNING") as logs:
            result = self.search("hidden query terms")
        self.assertEqual(result["data"]["results"][0]["url"], "https://fallback.example/")
        self.ddg.assert_called_once()
        self.assertNotIn("hidden query terms", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
