from __future__ import annotations

from knowledge.application.knowledge.chunker import Chunker, TokenCounter
from knowledge.application.knowledge.model import Locator
from knowledge.application.knowledge.parser import ParsedBlock


class TestKnowledgeChunker:
    def make_blocks(
        self, section: str, paragraphs: int, sentences_per_paragraph: int = 4
    ) -> list[ParsedBlock]:
        blocks = [
            ParsedBlock(text=section, locator=Locator(page=1, section=section), kind="heading")
        ]
        for index in range(paragraphs):
            text = "".join(
                f"第{index + 1}段第{sentence_index + 1}句：碳酸亚乙烯酯在正极表面优先氧化"
                "并形成致密的正极电解质界面膜，从而抑制电解液持续分解。"
                for sentence_index in range(sentences_per_paragraph)
            )
            blocks.append(
                ParsedBlock(
                    text=text,
                    locator=Locator(page=1 + index // 3, section=section, paragraph=index + 1),
                )
            )
        return blocks

    def test_token_counter_counts_cjk_chars_and_ascii_words(self) -> None:
        counter = TokenCounter()
        assert counter.count("成膜添加剂") == 5
        assert counter.count("vinylene carbonate") == 5
        assert counter.count("") == 0

    def test_chunks_stay_within_500_to_800_tokens_with_10_to_15_percent_overlap(self) -> None:
        blocks = self.make_blocks("2 成膜添加剂作用机理", paragraphs=12)
        drafts = Chunker().chunk(blocks)
        assert len(drafts) >= 3
        for draft in drafts:
            assert 500 <= draft.token_count <= 800, draft.token_count
        for previous, current in zip(drafts, drafts[1:], strict=False):
            shared = 0
            for length in range(1, min(len(previous.content), len(current.content)) + 1):
                if previous.content.endswith(current.content[:length]):
                    shared = length
            shared_tokens = TokenCounter().count(current.content[:shared])
            ratio = shared_tokens / previous.token_count
            assert 0.10 <= ratio <= 0.15, ratio

    def test_chunks_preserve_locator_page_and_section(self) -> None:
        blocks = self.make_blocks("3 结论", paragraphs=10)
        drafts = Chunker().chunk(blocks)
        assert drafts[0].locator.section == "3 结论"
        assert drafts[0].locator.page == 1
        assert any(draft.locator.page and draft.locator.page > 1 for draft in drafts)

    def test_section_boundaries_start_new_chunks(self) -> None:
        blocks = self.make_blocks("1 引言", paragraphs=4) + self.make_blocks("2 机理", paragraphs=4)
        drafts = Chunker().chunk(blocks)
        sections = [draft.locator.section for draft in drafts]
        assert "1 引言" in sections and "2 机理" in sections
        first_mechanism = next(draft for draft in drafts if draft.locator.section == "2 机理")
        assert first_mechanism.content.startswith("2 机理")

    def test_small_document_produces_single_chunk_without_overlap(self) -> None:
        blocks = [
            ParsedBlock(text="简短说明", locator=Locator(page=1, section="摘要"), kind="heading"),
            ParsedBlock(
                text="这是一段很短的内部报告说明。", locator=Locator(page=1, section="摘要")
            ),
        ]
        drafts = Chunker().chunk(blocks)
        assert len(drafts) == 1
        assert drafts[0].token_count < 500
        assert drafts[0].locator.section == "摘要"
