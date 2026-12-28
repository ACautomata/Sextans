from __future__ import annotations

from sextans.common.search import CjkBigramTokenizer


class TestCjkBigramTokenizer:
    def setup_method(self) -> None:
        self.tokenizer = CjkBigramTokenizer()

    def test_document_tokens_are_overlapping_cjk_bigrams_and_ascii_words(self) -> None:
        tokens = self.tokenizer.index_tokens("低温电解液 LiFePO4")
        for bigram in ("低温", "温电", "电解", "解液"):
            assert bigram in tokens
        assert "lifepo4" in tokens
        assert "低温电解" not in tokens
        assert self.tokenizer.index_tokens("锂") == ["锂"]

    def test_tsquery_quotes_bigrams_with_or_and_rejects_empty_tokens(self) -> None:
        tsquery = self.tokenizer.tsquery("低温电解液")
        assert tsquery is not None
        assert "'低温'" in tsquery and "'解液'" in tsquery and " | " in tsquery
        assert self.tokenizer.tsquery("!!! ??? ，。") is None
        assert self.tokenizer.tsquery("低温 低温 低温") == "'低温'"
        capped = self.tokenizer.tsquery(" ".join(f"词{i}" for i in range(100)))
        assert capped is not None and capped.count(" | ") <= 39

    def test_document_text_is_bounded(self) -> None:
        tokenizer = CjkBigramTokenizer(max_document_chars=200)
        assert len(tokenizer.document_text("电解液电导率" * 200)) <= 200

    def test_snippet_centers_match_and_marks_truncation(self) -> None:
        text = "前缀内容" * 200 + "关键参数是3.7V高压体系" + "后缀内容" * 200
        snippet, truncated = self.tokenizer.snippet(text, "3.7V高压", 80)
        assert truncated is True
        assert "3.7V" in snippet and "高压" in snippet
        short, short_truncated = self.tokenizer.snippet("简短内容", "简短", 80)
        assert short == "简短内容" and short_truncated is False
        head, head_truncated = self.tokenizer.snippet(text, "", 60)
        assert head.startswith("前缀内容") and head_truncated is True
