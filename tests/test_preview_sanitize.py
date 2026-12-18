"""DOCX preview HTML is sanitised and served with a locking-down CSP."""
import io
import unittest
from unittest.mock import patch

import docx
from fastapi.testclient import TestClient

import translate_server as server
from html_sanitize import sanitize_html

EVIL = "http://evil.invalid"


def _sse(body):
    import json
    return [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ")]


class SanitizerTests(unittest.TestCase):
    def test_strips_scripts_handlers_and_external_urls(self):
        dirty = (
            '<p onclick="x()">Hi <a href="javascript:alert(1)">js</a> '
            f'<a href="{EVIL}/a">ext</a> <a href="#fn1">note</a></p>'
            '<script>alert(1)</script><style>p{background:url(%s/x)}</style>'
            f'<img src="{EVIL}/pix.png"><img src="data:image/svg+xml;base64,PHN2Zz4=">'
            '<img src="data:image/png;base64,iVBORw0KGgo=" alt="ok" onerror="x()">'
            f'<iframe src="{EVIL}"></iframe><svg><script>x</script></svg>'
            f'<form action="{EVIL}"><input name=q></form>'
            f'<table><tr><td colspan="2" style="background:url({EVIL})">c</td></tr></table>'
            '<!-- comment --><p>a &lt;b&gt; <b>bold</b>'
        ) % EVIL
        clean = sanitize_html(dirty)
        for bad in ("evil", "script", "javascript", "onclick", "onerror",
                    "style", "iframe", "svg", "form", "input", "comment"):
            self.assertNotIn(bad, clean.lower(), clean)
        self.assertIn('<a href="#fn1">note</a>', clean)
        self.assertIn('<img src="data:image/png;base64,iVBORw0KGgo=" alt="ok">', clean)
        self.assertIn('<td colspan="2">c</td>', clean)
        self.assertIn("a &lt;b&gt; <b>bold</b>", clean)
        self.assertIn(">js</a>", clean)   # link text kept, href dropped

    def test_attribute_values_are_escaped(self):
        clean = sanitize_html('<img alt="&quot;><script>x</script>" src="data:image/png;base64,AAAA">')
        self.assertNotIn("<script", clean)


class PreviewEndpointTests(unittest.TestCase):
    def _docx_with_external_link(self) -> bytes:
        d = docx.Document()
        p = d.add_paragraph("Reactor ")
        part = d.part
        r_id = part.relate_to(f"{EVIL}/track", docx.opc.constants.RELATIONSHIP_TYPE.HYPERLINK,
                              is_external=True)
        link = docx.oxml.shared.OxmlElement("w:hyperlink")
        link.set(docx.oxml.shared.qn("r:id"), r_id)
        run = docx.oxml.shared.OxmlElement("w:r")
        t = docx.oxml.shared.OxmlElement("w:t")
        t.text = "click"
        run.append(t)
        link.append(run)
        p._p.append(link)
        d.add_paragraph("<script>alert(1)</script>")
        buf = io.BytesIO()
        d.save(buf)
        return buf.getvalue()

    def test_preview_of_document_with_external_link(self):
        client = TestClient(server.app)
        client.get("/limits")
        data = self._docx_with_external_link()

        def fake(content, base_name, lang_from, lang_to, stop_event):
            yield ("done", f"{base_name}_uk.docx",
                   "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                   content)

        with patch.object(server, "translate_docx_bytes", fake):
            resp = client.post("/translate-file",
                               files={"file": ("doc.docx", data, "application/octet-stream")},
                               data={"lang_from": "English", "lang_to": "Ukrainian"})
        events = _sse(resp.text)
        prev = next(e for e in events if e["type"] == "preview")
        page = client.get(prev["url"])
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("evil", page.text)
        self.assertNotIn("<script", page.text)
        self.assertIn("click", page.text)
        self.assertIn("&lt;script&gt;", page.text)  # document text shown as text
        csp = page.headers["content-security-policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("sandbox", csp)
        self.assertNotIn("allow-scripts", csp)
        self.assertEqual(page.headers["x-content-type-options"], "nosniff")

    def test_iframe_sandbox_has_no_scripts(self):
        page = TestClient(server.app).get("/").text
        tag = page[page.index('<iframe id="preview-iframe"'):]
        tag = tag[:tag.index(">")]
        self.assertNotIn("allow-scripts", tag)
        self.assertIn('sandbox="', tag)


if __name__ == "__main__":
    unittest.main()
