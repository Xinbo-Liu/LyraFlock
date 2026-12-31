"""从搜索结果筛选可采用的网页快照。只保存正文、来源和有限候选，不把摘要伪装成原文。"""

from dataclasses import dataclass, field
from typing import Any

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginResult
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT
from agent_contracts.plugins.web import (
    WEB_MAX_PAGES,
    WEB_PAGE_CHARS,
    WebSearchBatch,
    validate_web_result,
    validate_web_url,
    web_page_fingerprint,
    web_preview,
    web_sources,
)


@dataclass(slots=True)
class SearchResults:
    """本批已核过范围的资料。来源顺序与页面顺序一致，首次采用词号在跨词去重后保持不变。"""

    batch: WebSearchBatch
    pages: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    fingerprints: set[str] = field(default_factory=set)
    excluded: int = 0
    duplicates: int = 0
    omitted: int = 0

    def collect(self, index: int, response: dict[str, Any], queried_at: str) -> tuple[str, ...]:
        """筛选同词内有序候选，先过滤主机，再按剩余授权给后续词留出正文位置。"""
        rows = response.get("results")
        if (not isinstance(rows, list) or len(rows) > WEB_MAX_PAGES or "error" in response
                or "query" in response and response["query"] != self.batch.queries[index]):
            raise ValueError("web_results_invalid")
        reserve = (self.batch.remaining_requests if self.batch.auto else len(self.batch.queries)) - index - 1
        page_limit = self.batch.remaining_pages - reserve
        added: list[str] = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("url"), str):
                raise ValueError("web_result_invalid")
            try:
                url = validate_web_url(row["url"], self.batch.host)
            except ValueError:
                self.excluded += 1
                continue
            title = row.get("title")
            raw = row.get("raw_content")
            if type(title) is not str or not title.strip() or len(title) > 512:
                self.excluded += 1
                continue
            title = " ".join(title.split())
            if raw is not None and type(raw) is not str:
                raise ValueError("web_result_invalid")
            if not raw or not raw.strip():
                self.candidates.append({"query_index": index, "title": title, "url": url})
                continue
            text = raw[:WEB_PAGE_CHARS]
            if not text.strip() or "\x00" in text or len(text.encode()) > 48 * 1024:
                self.excluded += 1
                continue
            fingerprint = web_page_fingerprint(url, text)
            if fingerprint in self.fingerprints or fingerprint in self.batch.seen:
                self.duplicates += 1
                continue
            if len(self.pages) >= page_limit:
                self.omitted += 1
                continue
            self.pages.append({"title": title, "url": url, "text": text, "query_index": index,
                               "truncated": len(raw) > len(text), "queried_at": queried_at,
                               "extraction": "tavily_raw_content"})
            self.fingerprints.add(fingerprint)
            added.append(fingerprint)
        validate_web_result(self._payload(), self.batch.host)
        return tuple(added)

    def _payload(self) -> dict[str, object]:
        """按最终页面顺序生成整批持久载荷。"""
        return {"data": {"pages": self.pages, "candidates": self.candidates}, "sources": web_sources(self.pages)}

    def finish(self, *, interrupted: bool = False) -> PluginResult:
        """给模型原文地址和读页指引。失败无资料不产生空成功，只有候选时保留受限结果。"""
        if interrupted and not (self.pages or self.candidates):
            return PluginResult("unavailable", "检索未完成，未取得可用网页。", SOURCE_RESULT_CONTRACT)
        if not (self.pages or self.candidates):
            if self.duplicates:
                text = "已有相同快照，本次未发现新正文。"
            elif self.excluded:
                text = "返回页面未通过来源范围或链接检查。"
            else:
                text = "未检索到匹配网页，不能据此断言相关事实不存在。"
            return PluginResult("empty", text, SOURCE_RESULT_CONTRACT, dumps_canonical_json(self._payload()))
        warnings: list[str] = []
        if interrupted:
            warnings.append("部分检索未完成，仅可核对已取得的网页。")
        if self.omitted or any(page["truncated"] for page in self.pages):
            warnings.append("网页正文或页数达到读取上限。")
        if self.candidates:
            warnings.append("部分候选缺少正文，不能作为引用。")
        title = f"已保存 {len(self.pages)} 份网页正文，另有 {len(self.candidates)} 条候选。"
        if self.pages:
            title += ' 用 task.observe 按路径 ["data","pages",序号,"text"] 阅读原文，核对后再引用。'
        else:
            title += " 未取得正文，不能将候选作为引文。"
        return PluginResult(
            "degraded" if warnings else "success", title, SOURCE_RESULT_CONTRACT,
            dumps_canonical_json(self._payload()), dumps_canonical_json(web_preview(self.pages)), tuple(warnings),
        )
