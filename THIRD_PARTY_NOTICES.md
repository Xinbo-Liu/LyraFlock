# 第三方依赖与素材

查阅第三方组件的许可和随附声明时，请先确认你使用的是哪个版本。源码中的依赖锁定文件、构建清单和安装目录可以帮助你识别实际使用的组件。

LyraFlock 自有的代码、文档和随附的自有视觉素材均采用 [MIT 许可](LICENSE)。第三方软件和素材保留各自的版权和许可。完整源码归档不含已安装的依赖目录、编译后的工作台、模型权重、容器镜像或实例数据。

## 从哪里核对依赖

- **Python**　[项目声明](pyproject.toml)区分运行、可选与开发依赖。[uv.lock](uv.lock) 固定解析结果。按目标平台核对实际发行包的 METADATA、许可文件和原生库。
- **网页**　[前端锁文件](frontend/package-lock.json)登记依赖和工具版本。核对主页面、独立 Worker 和静态资源。表格预览使用 SheetJS 的 `xlsx`，应单独检查其原件、版权和许可，不能只查主页面的模块汇总。
- **运行时和构建工具**　[供应链锁](release/supply-chain.lock.json)登记 CPython、PostgreSQL、uv 等原件。只在构建机使用的工具与实际随包文件分开核对。
- **受管网关**　按 [go.mod](deploy/gateway/go.mod) 和 [go.sum](deploy/gateway/go.sum) 查实际链接的模块。校验和只用于确认内容一致。

## 图片、字体与示例

星轨标志（[orbit.svg](frontend/src/shared/orbit.svg)）和天文台插图（[observatory.svg](frontend/src/shared/observatory.svg)）均为项目自有，随项目按 [MIT 许可](LICENSE)分发。工作台首页截图取自隔离测试环境，画面中的普通成员使用合成账号。示例资料中的澄湖图书馆为虚构场景。页面排版优先使用设备上的系统字体。PDF 预览还会从 `pdfjs-dist` 复制字符映射、标准字体和 WebAssembly 资源，这些文件有各自的许可。

## 单机包中的文件

先查看安装包根目录的 `LICENSE` 和 `DEPENDENCIES.txt`。逐项核对以下文件。

- CPython 的 `python/lib/python3.12/LICENSE.txt` 和 PostgreSQL 的 `postgres/COPYRIGHT`。
- `python/lib/python3.12/site-packages/` 下各个 `*.dist-info` 目录及随发行包提供的原生库声明。
- `site/assets/dependency-licenses.txt` 和 `site/assets/pdfjs/` 下的 `cmaps/LICENSE`、`standard_fonts/LICENSE_FOXIT`、`standard_fonts/LICENSE_LIBERATION` 及 `wasm/LICENSE_*`。独立脚本及复制的资源可能没有出现在汇总中。

### 表格预览与文档预览

**SheetJS**　表格预览脚本 `spreadsheet.worker` 使用 [SheetJS CE](https://sheetjs.com/) 的 `xlsx`。按锁文件的 `resolved` 和 `integrity` 核对原包，保留以下两条来源标识。当前锁定原包的 `LICENSE` 与 `dist/LICENSE` 内容相同，分发时保留其中一份完整原文及其附录。

- `xlsx.mjs` 文件头为 `xlsx.js (C) 2013-present SheetJS -- http://sheetjs.com`。
- `LICENSE` 附录署名为 `Copyright (C) 2012-present   SheetJS LLC`，采用 [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)。

**文档预览**　检查 JSZip 浏览器构建内嵌的依赖，包括 pako、lie、immediate 和 setimmediate。pako 的根许可文件和 `lib/zlib/` 源文件头分别包含 MIT 和 Zlib 声明，需一并核对。锁定的间接依赖清单与网页实际包含的模块可能不同。

**构建和核验**　[前端构建配置](frontend/vite.config.ts)将主页面和 Word 预览页的许可合并到 `assets/dependency-licenses.txt`，再从同一份锁文件对应的原包追加 SheetJS 文件头和许可全文、JSZip 内嵌组件的许可以及 pako 的 Zlib 声明。单机容器中的文件位于 `/app/workbench-site/assets/`。升级依赖后，对照主页面、独立脚本和复制资源复核许可原文、附录、文件头及适用的 NOTICE，记录原件摘要和对应的构建文件。若有缺项，先补齐构建输入，再重新制包。

## 再分发前的检查

下列条目用于定位需要关注的依赖。应按本次实际交付的文件核对完整清单。

- 数据库驱动 `psycopg`、`psycopg-binary` 和 `psycopg-pool` 采用 LGPL-3.0-only。`psycopg-binary` 的上游源码在同版 Psycopg 仓库的 `psycopg_c/`，另需 `tools/ci/` 的转换和构建脚本。Linux 二进制包还使用 [libxcrypt](https://github.com/besser82/libxcrypt/blob/v4.5.2/LICENSING)（LGPL-2.1-or-later）和 libkeyutils（库源码声明 LGPL 第 2 版或更高，随附第 2.1 版文本）。详见[对应源码与重新构建](docs/development/workbench_package.md#替换依赖与重新构建)。
- Pillow 的 `*.dist-info/licenses/LICENSE` 按组件列出随附声明。分发含 FreeType 和 JPEG 库的构建时，核对 [FreeType](https://spdx.org/licenses/FTL.html) 与 [IJG](https://spdx.org/licenses/IJG.html) 条款及[安装指南中的署名](deploy/quickstart.md#随包许可)。
- `pypdfium2` 包含 PDFium 及其依赖的多份许可。按实际平台的二进制包逐项保留适用的许可和声明。
- `pathspec`、`lightningcss` 和网关模块 `github.com/go-sql-driver/mysql` 涉及 MPL-2.0。`tqdm` 声明 MPL-2.0 和 MIT。分发前确认涉及的文件及对应源码的提供方式。
- 工作台的 `docx-preview`、`pdfjs-dist` 和 `xlsx` 声明 Apache-2.0。项目分发 DOMPurify 时选用 Apache-2.0，分发 JSZip 时选用 MIT。保留上游原始许可文件及各内嵌组件的独立声明。
- 模型、分词器数据、字体和基础镜像按所选来源及版本单独核对。接入能力的配置不授予再分发这些资源的权利。

交付构建产物时，请随产物保留适用的版权、许可全文和 NOTICE 文件，核对源码提供及修改标注要求。升级依赖或更改目标平台后重新检查。
