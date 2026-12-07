# 日常发布的四语自动翻译

来源：Owner 在 2026-12-07 本聊天批准的 AC；沿用 TRANSLATION_GUIDE.md 的忠实、术语、文件格式和作者声音约束。

## 验收标准

- `[auto]` 根目录 posts 与 `pages/*.md` 的中文内容新增或修改后，OpenAI 直接从中文生成 `.en.md`、`.ko.md`、`.de.md`、`.fr.md`；不是从英文转译。
- `[auto]` 翻译标题、正文、标签及可见的 `summary`、`description`、`eyebrow`、`linkTitle`；保留 `eyebrow: Now`。
- `[auto]` 未改译文复用缓存，缺失/过期译文逐语言更新；纯译文变更不触发付费翻译。空变更列表不转成全量扫描。
- `[auto]` 中文源文件保持逐字节不变。文章已有 slug 与页面固定地址保持稳定，日期及 translationKey 对齐；不把中文 aliases/url/lang 复制到目标语言。
- `[auto]` 草稿和忽略文件不翻译；草稿转回未发布、源文件删除时，沿用四语清理规则。无正文的页面只翻译可见信息。
- `[auto]` API、截断、空结果、元信息缺失或结构检查失败时，先尝试既有备用模型；失败后保留旧译文、继续其他语言、明确列出文件/语言并使 workflow 报错。
- `[human] needs-human-review` 母语自然度、忠实度、作者语气和信仰表达，不能由自动结构检查认证。

## 发布路径

1. 中文内容进入 `main`，触发 `Sync Blog Posts`。
2. 先运行无 API 的回归测试，然后只处理本次新增/修改的中文源文件。
3. 按英、韩、德、法依次生成；每种语言使用当前 `source_hash` 和 `source_metadata_hash` 判断缓存，日期原始格式也计入元信息 hash。新文章优先采用英文 slug；若英文首发失败，其他语言先用基于源文件路径的共同稳定 slug，英文补齐时沿用，避免后续搬动网址。
4. 成功的译文通过结构检查后原子替换并提交回本内容仓库；随后同步到网站仓库并触发既有 Hugo 部署。
5. 译文会出现在同一个 Obsidian Git 仓库中；本地通过既有同步拉取这些提交。本 workflow 不直接访问电脑上的 Obsidian。

英文继续用既有 `gpt-4o`，失败时用 `gpt-4o-mini`；韩/德/法共用这两个模型及既有重试上限。使用原有 `BLOG_TRANSLATOR` secret，不改变凭据、账单配置或网站基础设施。费用取决于本次实际缺失/过期的语言和文章长度。

OpenAI SDK 与测试使用的 HTTP 库固定为已验证的 `openai==2.48.0`、`httpx==0.28.1`，避免不同 Python 环境自动安装不同主版本。后续升级先通过同一套无 API 测试。

## 既有缓存与例外

- 历史 Claude 译文只有正文 `source_hash` 时，全量扫描仍可命中缓存，不批量重译或改写历史译文。
- 本次明确变更的中文源文件，如果译文尚无元信息 hash，则各语言刷新一次，避免只改标题/简介却留下旧译文。以后按正文和元信息 hash 精确判断。
- 手动 `workflow_dispatch` 会全量查缺补漏；`--dry-run` 可先预览用量，不写文件、不调用 API。
- Owner 已批准的两篇旧演讲短页面仍受 `partial_translations.yaml` 保护。源文件变化时保留四语短页面，并报需要作者原话范围的人工 review；通用翻译器不能把它们扩写为演讲全文。
- 某种语言失败不会阻止其他语言完成，也不删除其旧译文。沿用现有行为，中文和已完成的译文仍可同步，但这次 workflow 标为失败；Owner 应检查失败清单后重跑。

## 验证

```bash
python -m unittest discover -s tests
python scripts/translate.py --dry-run --verbose
```

测试使用临时源文件和 OpenAI 替身，覆盖 posts、pages、元信息、长文分块、缓存迁移、纯译文变更、缺失语言、失败/备用模型、结构损坏、草稿/删除与固定 URL。真实翻译质量仍需人工 review。
