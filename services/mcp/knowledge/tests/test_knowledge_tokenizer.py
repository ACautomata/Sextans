from __future__ import annotations

from knowledge.application.knowledge.tokenizer import SearchTokenizer


class TestKnowledgeTokenizer:
    def test_chinese_query_tokenizes_into_bigrams_and_single_char_unigram(self) -> None:
        assert SearchTokenizer.tokenize("成膜添加剂") == ["成膜", "膜添", "添加", "加剂"]
        assert SearchTokenizer.tokenize("膜") == ["膜"]
        assert SearchTokenizer.tokenize("锂离子 电池") == ["锂离", "离子", "电池"]

    def test_english_words_are_lowercased_and_deduplicated(self) -> None:
        assert SearchTokenizer.tokenize("SEI film, SEI film") == ["sei", "film"]

    def test_index_tokens_include_cjk_unigrams_and_bigrams(self) -> None:
        tokens = SearchTokenizer.index_tokens("成膜膜")
        assert "成" in tokens and "膜" in tokens
        assert "成膜" in tokens and "膜膜" in tokens

    def test_document_text_and_tsquery_are_safe_for_simple_config(self) -> None:
        document_text = SearchTokenizer.document_text("Vinylene carbonate 成膜")
        assert "vinylene" in document_text and "成膜" in document_text
        assert SearchTokenizer.tsquery("成膜添加剂") == "成膜 | 膜添 | 添加 | 加剂"
        assert SearchTokenizer.tsquery("   ") is None
