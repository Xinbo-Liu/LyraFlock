# 第一次修改工作台

这项练习只改一处附件菜单文案。完成后，菜单、粘贴失败提示和拖放失败提示应该使用一致的说法。做练习只需 Git、Node.js 和 npm。要完整构建项目，还需要 Python 和 uv。

如果只是想增加一个智能体，可以先看看能否[直接在工作台创建](../getting_started.md#创建自己的智能体)。要修改内置角色或执行机制，请按[智能体开发路径](changes.md#新增智能体)查找相关实现和测试。本页只涉及界面文案。

## 先跑通本地检查

打开完整克隆的 Git 仓库，从根目录开始操作。按[工具链版本](../../release/current.json)准备 Node.js 和 npm，确认可以访问锁定的依赖源，或本机已有所需缓存。先找出文案定义的位置和使用它的组件，在修改前运行一次相关测试。

```sh
git grep -n -e '添加到本条消息' -e 'attachToMessageLabel' -- frontend/src docs src/business_workbench/interaction.md
cd frontend
npm ci --include=dev --strict-allow-scripts=true --ignore-scripts=false --dangerously-allow-all-scripts=false --no-audit --no-fund
npm test -- src/chat/ConversationPage.knowledge.test.tsx
```

确认用例「粘贴和拖放读取失败时指向可见的附件菜单项」通过。安装失败先核对版本、缓存和锁文件，不要为消除报错改锁或放开脚本权限。

## 追踪一次文件选择

1. 在 [ChatAttachments.tsx](../../frontend/src/chat/ChatAttachments.tsx) 找到 `attachToMessageLabel`，试改为「仅附在本条消息」。保留回形针「添加附件」和输入框「添加会话附件」的可访问名称。
2. 在 [ConversationPage.tsx](../../frontend/src/chat/ConversationPage.tsx) 找到 `addFiles` 以及剪贴板、拖放失败时的两个提示。它们引用同一个常量，无需另写两份新文案。不要改动文件选择和授权逻辑。
3. 在 `frontend/` 重跑上面的测试，确认失配出现在菜单文字断言。更新[对应预期](../../frontend/src/chat/ConversationPage.knowledge.test.tsx)，保留对两种失败提示的断言，再跑一次，确认通过。
4. 对照[用户入门](../getting_started.md#提问并查看原文)、[离线练习](../examples/README.md#逐份核对)和[附件说明](../../src/business_workbench/interaction.md#消息附件)修订用词。若有已部署改动的隔离站点，在桌面和手机核对[排版](../frontend/workbench.md#文字与阅读密度)、键盘焦点、长文件名、预览、草稿和受限提示。

## 验证并交付

交付前按同一份工具链版本准备 uv、Python 和锁定依赖。以下命令从**仓库根目录**开始。完整前端构建会通过 uv 核对工作台 OpenAPI 与客户端类型。

```sh
uv sync --frozen --all-extras --no-editable
cd frontend
npm test
npm run build
```

确认测试、接口和 TypeScript 检查通过，查看 `dist/frontend-build-manifest.json`。若接口检查失败，核对 Python 环境与[接口来源](../../src/business_workbench/README.md#接口与验证)，不要手改派生类型。按[文档维护约定](../governance/writing_conventions.md#按改动选择检查)检查改动的说明，提交前阅读完整源码中的[贡献指南](../../CONTRIBUTING.md)。

- **改后端或字段**　从[修改与排障路径](changes.md)选择实现与测试。练习加字段可直接看[目录属性](changes.md#增加数据库字段)。
- **制备安装包**　用同一干净提交构建，按[单机制包](workbench_package.md)准备前端和离线材料。制包器会构建项目 wheel。
- **只有源码 ZIP**　保留 `release/source-manifest.json` 和原文件用于核验。开发时使用对应提交的 Git 检出，改动后不要沿用原摘要。

[回到文档中心](../README.md) · [项目首页](../../README.md)
