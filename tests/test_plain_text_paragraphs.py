import json
import threading
import unittest
from unittest.mock import Mock, patch

import translate_server as server


def ollama_reply(content):
    resp = Mock(status_code=200)
    resp.json.return_value = {"message": {"content": content}}
    return resp


class PlainTextParagraphTests(unittest.TestCase):
    def test_single_paragraph_uses_direct_translation(self):
        with patch.object(server.req_lib, "post", return_value=ollama_reply("Привіт.")) as post:
            out = server._translate_plain_text("Hello.", "English", "Ukrainian", threading.Event())
        self.assertEqual(out, "Привіт.")
        self.assertIn("Translate to Ukrainian", post.call_args.kwargs["json"]["messages"][0]["content"])

    def test_paragraph_breaks_are_kept_even_if_model_merges_them(self):
        def fake_post(url, json, timeout):
            prompt = json["messages"][0]["content"]
            batch = __import__("json").loads(prompt.split("\n\n", 1)[1])
            return ollama_reply(__import__("json").dumps(
                {k: f"UK[{v}]" for k, v in batch.items()}, ensure_ascii=False))

        text = "First para.\nSecond line.\n\nSecond para.\n\n\nThird para."
        with patch.object(server.req_lib, "post", side_effect=fake_post) as post:
            out = server._translate_plain_text(text, "English", "Ukrainian", threading.Event())
        self.assertEqual(post.call_count, 1)  # one batch keeps cross-paragraph context
        self.assertEqual(out, "UK[First para.\nSecond line.]\n\nUK[Second para.]\n\n\nUK[Third para.]")

    def test_falls_back_to_per_paragraph_when_json_fails(self):
        replies = [ollama_reply("not json")] * server._retry_count() + [
            ollama_reply("Один."), ollama_reply("Два.")]
        with patch.object(server.req_lib, "post", side_effect=replies):
            out = server._translate_plain_text("One.\n\nTwo.", "English", "Ukrainian", threading.Event())
        self.assertEqual(out, "Один.\n\nДва.")

    def test_batches_respect_chunk_size(self):
        calls = []

        def fake_post(url, json, timeout):
            batch = __import__("json").loads(json["messages"][0]["content"].split("\n\n", 1)[1])
            calls.append(batch)
            return ollama_reply(__import__("json").dumps(batch))

        text = "\n\n".join(["x" * 400] * 5)
        with patch.dict(server.CFG, {"chunk_size": 1000}), \
                patch.object(server.req_lib, "post", side_effect=fake_post):
            out = server._translate_plain_text(text, "English", "Ukrainian", threading.Event())
        self.assertEqual([len(c) for c in calls], [2, 2, 1])
        self.assertEqual(out, text)


    def test_markdown_mode_drops_emphasis_added_by_model(self):
        def fake_post(url, json, timeout):
            prompt = json["messages"][0]["content"]
            batch = __import__("json").loads(prompt[prompt.index("{"):])
            out = {k: ("огляд *захисної оболонки*" if "containment" in v else "**жирний** текст")
                   for k, v in batch.items()}
            return ollama_reply(__import__("json").dumps(out, ensure_ascii=False))

        text = "Inspect the containment.\n\nThe **bold** text."
        with patch.object(server.req_lib, "post", side_effect=fake_post):
            out = server._translate_plain_text(text, "English", "Ukrainian",
                                               threading.Event(), markdown=True)
        self.assertEqual(out, "огляд захисної оболонки\n\n**жирний** текст")


class HtmlEndpointParagraphTests(unittest.TestCase):
    def test_ui_html_endpoint_keeps_paragraphs(self):
        from fastapi.testclient import TestClient

        def fake_post(url, json, timeout, **kw):
            batch = __import__("json").loads(json["messages"][0]["content"].split("\n\n", 1)[1])
            return ollama_reply(__import__("json").dumps(
                {k: f"UK {v}" for k, v in batch.items()}, ensure_ascii=False))

        client = TestClient(server.app)
        with patch.object(server.req_lib, "post", side_effect=fake_post):
            resp = client.post("/translate-html", json={
                "html": "<p>One.</p><p>Two.</p><p>Three.</p>",
                "lang_from": "English", "lang_to": "Ukrainian"})
        events = [__import__("json").loads(l[6:]) for l in resp.text.splitlines() if l.startswith("data: ")]
        result = next(e for e in events if e["type"] == "result")["text"]
        self.assertEqual(result, "UK One.\n\nUK Two.\n\nUK Three.")


if __name__ == "__main__":
    unittest.main()
