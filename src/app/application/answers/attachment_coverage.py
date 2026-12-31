"""按附件及其内容版本汇总实际阅读范围，并披露采用的内容与缺口。"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import groupby

from pydantic import JsonValue

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from agent_contracts.tasks.models import ReadingCoverage, TaskObservation
from agent_contracts.tasks.sources import AttachmentSourceBinding


@dataclass(frozen=True, slots=True)
class AttachmentCoverage:
    observations: tuple[TaskObservation, ...]
    windows: tuple[ReadingCoverage, ...]
    located: bool
    complete_text: bool
    has_images: bool
    unread_images: bool

    def unique_text_characters(self) -> int | None:
        """按同一原生单元内的区间求并集。跨多个单元且无分项字数的回执无法精确计数。"""
        intervals: dict[int, list[tuple[int, int]]] = {}
        for window in self.windows:
            if (window.end_unit != window.start_unit
                    and (window.end_unit != window.start_unit + 1 or window.end_character)):
                return None
            start = window.start_character
            intervals.setdefault(window.start_unit, []).append((start, start + window.read_characters))
        characters = 0
        for ranges in intervals.values():
            end = 0
            for left, right in sorted(ranges):
                characters += max(0, right - max(left, end))
                end = max(end, right)
        return characters

    def next_text_read(self, reference: str) -> dict[str, JsonValue] | None:
        """沿同版已读范围寻找第一处可续读位置。字符边界不能当作读取工具的片段偏移。"""
        if not self.windows or self.complete_text:
            return None
        unit, character = _continuous_end(self.windows)
        if unit >= self.windows[0].total_units:
            return None
        page = unit + 1
        if character == 0:
            return {"attachment_ref": reference, "page": page, "offset": 0}
        for item in self.observations:
            continuation = item.data.get("next_read")
            if (item.status == "success" and len(item.source_bindings) == 1 and isinstance(continuation, dict)
                    and continuation.get("attachment_ref") == reference and continuation.get("page") == page
                    and any((window.end_unit, window.end_character) == (unit, character)
                            for window in item.reading_coverage)):
                return continuation
        return None

    def next_image_read(self, reference: str) -> dict[str, JsonValue] | None:
        """正文读完后，已登记且普通 OCR 未读完的图片可各补一次定向视觉读取。"""
        totals, read, attempted = _image_positions(self.observations)
        for page, total in sorted(totals.items()):
            for image in range(1, total + 1):
                if (page, image) not in read and (page, image) not in attempted:
                    return {"attachment_ref": reference, "page": page, "image": image,
                            "question": "请说明本图中可核实且与文档摘要有关的信息。无法辨认之处请说明。"}
        return None


type AttachmentCoverages = Mapping[tuple[str, str], AttachmentCoverage]


def _continuous_end(coverage: Sequence[ReadingCoverage]) -> tuple[int, int]:
    """取同一阅读对象从起点连续到达的位置；中途跳读不会越过缺口。"""
    if len({(window.reading_ref, window.total_units) for window in coverage}) != 1:
        raise ValueError("attachment_reading_coverage_identity_conflict")
    cursor = (0, 0)
    for start, end in sorted(((window.start_unit, window.start_character),
                             (window.end_unit, window.end_character)) for window in coverage):
        if start > cursor:
            break
        cursor = max(cursor, end)
    return cursor


def _read_position_covered(observation: TaskObservation, page: int, offset: int) -> bool:
    """成功原生窗口须覆盖请求位置或从其前方读至单元末尾；图片与空尾窗不计。"""
    start = observation.data.get("offset")
    if observation.data.get("page") != page or type(start) is not int or not 0 <= start <= offset:
        return False
    for window in observation.reading_coverage:
        if (window.start_unit != page - 1 or page - 1 in window.unreadable_units
                or not window.read_characters and (start != 0 or window.start_character != 0)):
            continue
        if window.end_unit >= page:
            return True
        continuation = observation.data.get("next_read")
        if (isinstance(continuation, dict) and type(end := continuation.get("offset")) is int
                and offset < end):
            return True
    return False


def _image_positions(source: Iterable[TaskObservation]) -> tuple[dict[int, int], set[tuple[int, int]],
                                                               set[tuple[int, int]]]:
    image_totals: dict[int, int] = {}
    images_read: set[tuple[int, int]] = set()
    attempted: set[tuple[int, int]] = set()
    for item in source:
        page, images = item.data.get("page"), item.data.get("images")
        if type(page) is not int:
            continue
        visual = item.data.get("visual_attempt")
        if type(visual) is int:
            attempted.add((page, visual))
        if not isinstance(images, dict):
            continue
        total, image = images.get("total"), images.get("read")
        if type(total) is not int or total < 1:
            continue
        image_totals[page] = max(image_totals.get(page, 0), total)
        if type(image) is int and 1 <= image <= total:
            images_read.add((page, image))
    return image_totals, images_read, attempted


def attachment_image_counts(source: Iterable[TaskObservation]) -> tuple[int, int]:
    """按页和图号分别统计已读取图片与已登记图片，重复读取同图只计一次。"""
    totals, read, _ = _image_positions(source)
    return len(read), sum(totals.values())


def attachment_coverage(observations: Iterable[TaskObservation]) -> dict[tuple[str, str], AttachmentCoverage]:
    """引用随绑定归组。仅归属明确的成功窗口参与连续性计算，缺图仍需披露。"""
    grouped: dict[tuple[str, str], list[TaskObservation]] = {}
    for observation in observations:
        for binding in observation.source_bindings:
            if isinstance(binding, AttachmentSourceBinding):
                grouped.setdefault((binding.attachment_ref, binding.content_digest), []).append(observation)

    result: dict[tuple[str, str], AttachmentCoverage] = {}
    for identity, source in grouped.items():
        bound = [item for item in source if len(item.source_bindings) == 1]
        reads = [item for item in bound if item.status == "success"]
        windows = tuple(window for item in reads for window in item.reading_coverage)
        images_read, images_total = attachment_image_counts(bound)
        complete = bool(windows) and _continuous_end(windows) == (windows[0].total_units, 0) and not any(
            window.unreadable_units for window in windows)
        result[identity] = AttachmentCoverage(tuple(source), windows, bool(reads), complete,
                                               bool(images_total), images_read < images_total)
    return result


def _reading_unit(coverage: AttachmentCoverage, reference: str, digest: str) -> str:
    """由实际引用位置区分工作表、Word 部件与 PDF 页，不将部件数当作排版页数。"""
    for observation in coverage.observations:
        for citation in observation.citations:
            if citation.source_ref != reference or citation.source_version_ref != digest:
                continue
            try:
                location = loads_strict_json(citation.locator)
            except StrictJsonError:
                continue
            if not isinstance(location, dict) or location.get("locator_kind") != "attachment":
                continue
            if isinstance(location.get("sheet"), str):
                return "工作表"
            if isinstance(location.get("part"), str):
                return "Word 部件"
            if type(location.get("page")) is int:
                return "PDF 页"
    return "阅读单元"


def unavailable_visual_binding(item: TaskObservation) -> AttachmentSourceBinding | None:
    """只接受已绑定原件且没有任何图像内容的视觉能力回执，排除权限变化及读取中断。"""
    if (item.tool_ref != "attachment.read" or item.status != "unavailable"
            or item.data.get("reason_code") != "visual_model_unavailable"
            or item.data.get("images") != {"total": 1, "read": None}
            or type(attempt := item.data.get("visual_attempt")) is not int or attempt != 1
            or len(item.source_bindings) != 1 or item.citations or item.calculations or item.reading_coverage
            or item.source_refs or item.artifacts or item.result_payload is not None or item.reread_of):
        return None
    binding, = item.source_bindings
    if isinstance(binding, AttachmentSourceBinding) and binding.attachment_ref == item.data.get("attachment_ref"):
        return binding
    return None


def attachment_disclosures(
    observations: Sequence[TaskObservation], selected: tuple[str, ...], grouped: AttachmentCoverages, *,
    attachment_refs: tuple[str, ...] = (),
    attachment_labels: Mapping[str, str] | None = None,
    document: bool = False,
) -> tuple[str, ...]:
    """按附件身份核对实际读取与正文采用。文档另按本轮选件列出尚未核验的原件。"""
    adopted = set(selected)
    required = dict.fromkeys(attachment_refs)
    labels = dict(attachment_labels or {})
    # 文件名只用于展示，重名不影响按选件生成回执。
    unread = set(attachment_refs) if document else set()
    for (reference, digest), coverage in grouped.items():
        for observation in coverage.observations:
            citations = [item for item in observation.citations if item.source_ref == reference
                         and item.source_version_ref == digest]
            cited = any(item.citation_id in adopted for item in citations)
            if cited or observation.tool_ref == "attachment.read":
                required[reference] = None
                # 多件绑定表明关联范围，不能仅凭范围认定每个原件都已读取。
                if cited or len(observation.source_bindings) == 1:
                    unread.discard(reference)
            if citations and citations[0].source_label:
                labels.setdefault(reference, f"“{citations[0].source_label}”")
    for observation in observations:
        observed_ref = observation.data.get("attachment_ref")
        if observation.tool_ref == "attachment.read" and isinstance(observed_ref, str):
            required[observed_ref] = None
            unread.discard(observed_ref)
            if isinstance(name := observation.data.get("filename"), str):
                labels.setdefault(observed_ref, f"“{name}”")
    if document and len(attachment_refs) > 1:
        # 无显示标签或重名时，按原始选择顺序区分，避免最终的文案去重合并了不同附件。
        selected_labels = {labels.get(reference) for reference in attachment_refs}
        if None in selected_labels or len(selected_labels) != len(attachment_refs):
            labels.update((ref, f"本轮附件 {index}") for index, ref in enumerate(attachment_refs, 1))
    disclosures: list[str] = []
    explained: set[str] = set()
    successful: dict[tuple[str, str], list[TaskObservation]] = {}
    unknown_failure = False
    for observation in reversed(observations):
        if observation.tool_ref != "attachment.read":
            continue
        if observation.status == "success":
            if observation.citations or observation.reading_coverage:
                for binding in observation.source_bindings:
                    if isinstance(binding, AttachmentSourceBinding):
                        later_reads = successful.setdefault((binding.attachment_ref, binding.content_digest), [])
                        if len(observation.source_bindings) == 1:
                            later_reads.append(observation)
            continue
        failed_ref = observation.data.get("attachment_ref")
        failed_binding = observation.source_bindings[0] if len(observation.source_bindings) == 1 else None
        page = observation.data.get("page")
        offset = observation.data.get("offset")
        if (isinstance(failed_binding, AttachmentSourceBinding) and failed_binding.attachment_ref == failed_ref
                and type(page) is int and page >= 1 and type(offset) is int and offset >= 0
                and not isinstance(observation.data.get("images"), dict)
                and any(page <= window.total_units for window in grouped[
                    (failed_binding.attachment_ref, failed_binding.content_digest)].windows)):
            identity = (failed_binding.attachment_ref, failed_binding.content_digest)
            # 原生读取到非空部件的结尾后，再请求片段只会得到空尾窗。此前同版成功读到
            # 该部件末尾已能解释这个位置；真正的解析失败仍须由后续成功读取解除。
            if (any(window.start_unit == page - 1 and window.end_unit == page and window.start_character > 0
                    and not window.read_characters and not window.unreadable_units
                    for window in observation.reading_coverage)
                    and any(item.status == "success" and len(item.source_bindings) == 1
                            and _read_position_covered(item, page, offset) for item in grouped[identity].observations)):
                continue
            if not any(_read_position_covered(item, page, offset) for item in successful.get(identity, ())):
                label = labels.get(failed_binding.attachment_ref, "附件")
                unit = _reading_unit(grouped[identity], *identity)
                disclosures.append(f"{label}：所请求的{unit}序号 {page} 曾未取得可读材料，尚未完成补读。")
            continue
        if visual := unavailable_visual_binding(observation):
            identity = (visual.attachment_ref, visual.content_digest)
            if not any(later.data.get("visual_attempt") == 1 and later.data.get("images") == {"total": 1, "read": 1}
                       and later.citations and later.source_bindings == (visual,)
                       for later in successful.get(identity, ())):
                label = labels.get(visual.attachment_ref, "附件")
                disclosures.append(f"{label}：提问时没有可用的视觉模型，未取得图像证据。")
                explained.add(visual.attachment_ref)
            continue
        if (isinstance(failed_ref, str) and failed_ref in required
                and not any(reference == failed_ref for reference, _ in successful)):
            label = labels.get(failed_ref, "附件")
            disclosures.append(f"{label}：最近一次读取未取得可读材料，不能据此确认该文件的当前内容。")
            explained.add(failed_ref)
        elif not isinstance(failed_ref, str) and not successful:
            directory = observation.data.get("available_attachments")
            names = [str(item["filename"]) for item in directory
                     if isinstance(item, dict) and isinstance(item.get("filename"), str)] \
                if isinstance(directory, list) else []
            label = "、".join(f"“{name}”" for name in names) or "当前可选附件"
            disclosures.append(f"附件编号校验失败后尚未读到{label}的内容，不能据此确认文件结论。")
            unknown_failure = True
    disclosures.reverse()
    for (reference, digest), file in grouped.items():
        if reference not in required or reference in unread:
            continue
        citations = [citation for item in file.observations for citation in item.citations
                     if citation.citation_id in adopted and citation.source_ref == reference
                     and citation.source_version_ref == digest]
        windows = file.windows
        if citations or (file.complete_text and not file.has_images
                         and all(window.read_characters == 0 for window in windows)
                         and not any(item.citations for item in file.observations)):
            explained.add(reference)
        label = labels.get(reference, "附件")
        for citation in citations:
            try:
                location = loads_strict_json(citation.locator)
            except StrictJsonError:
                continue
            if (isinstance(location, dict) and location.get("locator_kind") == "attachment"
                    and location.get("display_status") == "unverified"):
                disclosures.append(f"{label}：采用的单元格中存在未核实的显示文字；"
                                   "这些位置仅提供底层值和格式，不能据此确认 Excel 显示原文。")
                break
        if windows:
            unit = _reading_unit(file, reference, digest)
            if not file.complete_text:
                continuation = any(window.start_unit == window.end_unit and not any(
                    other.start_unit <= window.start_unit < other.end_unit for other in windows
                ) for window in windows)
                scope = f"同一{unit}内仍有后续材料尚未覆盖" if continuation else "仍有内容尚未覆盖"
                conclusion = "；结论仅适用于已读且实际采用的部分" if citations else ""
                disclosures.append(f"{label}：共 {windows[0].total_units} 个{unit}，{scope}{conclusion}。")
            unreadable = sorted({index + 1 for window in windows for index in window.unreadable_units})
            positions = []
            for _, group in groupby(enumerate(unreadable), key=lambda item: item[1] - item[0]):
                indexes = [index for _, index in group]
                positions.append(str(indexes[0]) if len(indexes) == 1 else f"{indexes[0]}–{indexes[-1]}")
            if positions:
                disclosures.append(f"{label}：不可读的 {unit} 序号：{'、'.join(positions)}。")
        elif citations and not file.has_images:
            disclosures.append(f"{label}：仅能确认已返回的引用片段，未记录完整阅读范围。")
        if file.unread_images:
            disclosures.append(f"{label}：仍有图片内容未完成读取，不能确认未读图片中的信息。")
    for reference in required:
        label = labels.get(reference, "所附文件")
        if reference in unread:
            disclosures.append(f"{label}：已随附，尚未核验。")
        elif reference not in explained and not unknown_failure:
            disclosures.append(f"{label}：本次回答未采用其内容依据，未形成基于该附件的结论。")
    return tuple(dict.fromkeys(disclosures))
