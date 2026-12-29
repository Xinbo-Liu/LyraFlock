"""在离线镜像构建时载入 PDF 管线，将它延迟使用的依赖编译为校验哈希的字节码。"""

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption

from .verify_docling_build_inputs import _MODEL_ROOT, _precompile_converter_dependencies


def main() -> None:
    """沿用已核对的模型目录与字节码编译器，只初始化正式解析器使用的本地管线。"""

    pdf = InputFormat.PDF
    options = PdfPipelineOptions(artifacts_path=_MODEL_ROOT, do_ocr=False, do_table_structure=True)
    converter = DocumentConverter(
        allowed_formats=[pdf], format_options={pdf: PdfFormatOption(pipeline_options=options)},
    )
    converter.initialize_pipeline(pdf)
    _precompile_converter_dependencies()


if __name__ == "__main__":
    main()
